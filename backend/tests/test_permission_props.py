"""Property-based tests for the JARVIS permission engine.

Tag: Feature: jarvis-desktop-assistant

Tasks 34-37 — four Hypothesis properties that must hold for all inputs:
  34  Property 1: permission tier enforcement is total
  35  Property 2: locked capabilities cannot be silently allowed
  36  Property 3: information-flow escalation
  37  Property 4: secret scrubbing round-trip
"""
from __future__ import annotations

import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from hypothesis import given, settings, assume
from hypothesis import strategies as st

from jarvis_backend import permissions
from jarvis_backend.tools import BY_NAME, TOOLS, ToolSpec
from jarvis_backend.api import scrub

# ---------------------------------------------------------------------------
# Shared strategies
# ---------------------------------------------------------------------------

_AUTONOMY = st.sampled_from(["supervised", "standard", "full"])
_CAP_IDS = list(permissions.CAPABILITIES.keys())
_POLICY_VALS = st.sampled_from(list(permissions.POLICIES))
_ALL_TOOL_NAMES = list(BY_NAME.keys())
_SENDS_OUT_TOOLS = [n for n in _ALL_TOOL_NAMES if n in permissions.SENDS_OUT]

# Simple JSON-serialisable leaves
_LEAF = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-999, max_value=999),
    st.text(max_size=30),
)
# Recursive JSON structures (depth limited to avoid OOM)
_JSON_VALUE = st.recursive(
    _LEAF,
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(st.text(min_size=1, max_size=10), children, max_size=5),
    ),
    max_leaves=20,
)

_SCRUB_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs")),
    max_size=30,
)
_SCRUB_LEAF = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-999, max_value=999),
    _SCRUB_TEXT,
)
# Exclude control characters in scrub JSON payloads so json.dumps() does not
# synthesize \u00XX hex escapes (e.g. \u0000 matching secret='0000').
_SCRUB_JSON_VALUE = st.recursive(
    _SCRUB_LEAF,
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(
            st.text(alphabet=st.characters(blacklist_categories=("Cc", "Cs")), min_size=1, max_size=10),
            children,
            max_size=5,
        ),
    ),
    max_leaves=20,
)

# A saved_permissions dict: maps capability ids to random policy values
_SAVED = st.dictionaries(
    st.sampled_from(_CAP_IDS),
    _POLICY_VALS,
    max_size=len(_CAP_IDS),
)


# ---------------------------------------------------------------------------
# Property 1 (Task 34): decide() is total — always returns a valid outcome
# ---------------------------------------------------------------------------

class TestPermissionsTotal:
    """Tag: Feature: jarvis-desktop-assistant, Property 1: permission tier enforcement is total"""

    @given(
        tool_name=st.sampled_from(_ALL_TOOL_NAMES),
        args=st.dictionaries(st.text(min_size=1, max_size=15), _LEAF, max_size=8),
        saved=_SAVED,
        full_control=st.booleans(),
        autonomy=_AUTONOMY,
        read_private=st.booleans(),
    )
    @settings(max_examples=200)
    def test_permissions_total(self, tool_name, args, saved, full_control, autonomy, read_private):
        """decide() always returns (outcome in {allow,ask,block}, cap in CAPABILITIES|None) and never raises.

        Tag: Feature: jarvis-desktop-assistant, Property 1: permission tier enforcement is total
        """
        spec = BY_NAME[tool_name]
        result = permissions.decide(spec, args, saved, full_control,
                                    read_private=read_private, autonomy=autonomy)
        assert isinstance(result, tuple) and len(result) == 2, f"bad shape: {result}"
        outcome, cap = result
        assert outcome in ("allow", "ask", "block"), f"unknown outcome {outcome!r}"
        assert cap is None or cap in permissions.CAPABILITIES, f"unknown cap {cap!r}"


# ---------------------------------------------------------------------------
# Property 2 (Task 35): locked capabilities are NEVER silently allowed
# ---------------------------------------------------------------------------

LOCKED_CAPS = [cap for cap, (_, locked, _tier) in permissions.CAPABILITIES.items() if locked]

class TestLockedNeverAllow:
    """Tag: Feature: jarvis-desktop-assistant, Property 2: locked capabilities cannot be silently allowed"""

    @given(
        cap=st.sampled_from(LOCKED_CAPS),
        saved=_SAVED | st.fixed_dictionaries({cap: st.just("allow") for cap in LOCKED_CAPS}
                                             | {cap: _POLICY_VALS for cap in _CAP_IDS}),
        full_control=st.booleans(),
        autonomy=_AUTONOMY,
    )
    @settings(max_examples=200)
    def test_locked_never_allow(self, cap, saved, full_control, autonomy):
        """policy() must never return allow for a locked capability, regardless of saved/full_control/autonomy.

        Tag: Feature: jarvis-desktop-assistant, Property 2: locked capabilities cannot be silently allowed
        """
        result = permissions.policy(cap, saved, full_control, autonomy)
        assert result != "allow", (
            f"policy() returned allow for LOCKED cap {cap!r} "
            f"(saved={saved.get(cap)!r}, full_control={full_control}, autonomy={autonomy!r})"
        )

    @given(
        cap=st.sampled_from(LOCKED_CAPS),
        autonomy=_AUTONOMY,
        full_control=st.booleans(),
    )
    @settings(max_examples=100)
    def test_locked_explicit_allow_in_saved_still_blocked(self, cap, autonomy, full_control):
        """Even when saved explicitly stores allow for a locked cap, policy returns ask not allow.

        Tag: Feature: jarvis-desktop-assistant, Property 2: locked capabilities cannot be silently allowed
        """
        saved = {cap: "allow"}
        result = permissions.policy(cap, saved, full_control, autonomy)
        assert result != "allow", (
            f"policy() returned allow for LOCKED {cap!r} with saved=allow"
        )


# ---------------------------------------------------------------------------
# Property 3 (Task 36): information-flow escalation
# ---------------------------------------------------------------------------

class TestInfoFlowEscalation:
    """Tag: Feature: jarvis-desktop-assistant, Property 3: information-flow escalation"""

    @given(
        tool_name=st.sampled_from(_SENDS_OUT_TOOLS) if _SENDS_OUT_TOOLS else st.just("call_api"),
        args=st.dictionaries(st.text(min_size=1, max_size=10), _LEAF, max_size=5),
        saved=_SAVED,
        full_control=st.booleans(),
        autonomy=_AUTONOMY,
    )
    @settings(max_examples=150)
    def test_info_flow_escalation(self, tool_name, args, saved, full_control, autonomy):
        """When read_private=True and the tool is in SENDS_OUT, decide() must return
        (ask, send_data_out) — the HIGH locked cap overrides any saved preference.

        Tag: Feature: jarvis-desktop-assistant, Property 3: information-flow escalation
        """
        spec = BY_NAME[tool_name]
        outcome, cap = permissions.decide(spec, args, saved, full_control,
                                          read_private=True, autonomy=autonomy)
        assert cap == "send_data_out", (
            f"cap should be send_data_out but got {cap!r} for tool={tool_name!r} "
            f"with read_private=True"
        )
        # send_data_out is locked HIGH → outcome must be ask or block, never allow
        assert outcome in ("ask", "block"), (
            f"outcome for send_data_out must be ask/block but got {outcome!r}"
        )

    @given(
        tool_name=st.sampled_from(_SENDS_OUT_TOOLS) if _SENDS_OUT_TOOLS else st.just("call_api"),
        args=st.dictionaries(st.text(min_size=1, max_size=10), _LEAF, max_size=5),
    )
    @settings(max_examples=100)
    def test_no_escalation_without_private_read(self, tool_name, args):
        """Without read_private, SENDS_OUT tools map to their own base capability, not send_data_out.

        Tag: Feature: jarvis-desktop-assistant, Property 3: information-flow escalation (negative case)
        """
        spec = BY_NAME[tool_name]
        _, cap = permissions.decide(spec, args, None, False, read_private=False)
        assert cap != "send_data_out", (
            f"unexpected send_data_out escalation for {tool_name!r} with read_private=False"
        )


# ---------------------------------------------------------------------------
# Property 4 (Task 37): scrub() removes the secret and its URL-encoded form
# ---------------------------------------------------------------------------

class TestScrubRemovesSecrets:
    """Tag: Feature: jarvis-desktop-assistant, Property 4: secret scrubbing round-trip"""

    @given(
        secret=st.text(min_size=4, max_size=40, alphabet=st.characters(
            whitelist_categories=("Lu", "Ll", "Nd"),
            whitelist_characters="-_",
        )).filter(lambda s: s not in ("null", "true", "false", "data", "injected", "nested")),
        value=_SCRUB_JSON_VALUE,
        inject_as=st.sampled_from(["plain", "url_encoded", "both"]),
    )
    @settings(max_examples=200)
    def test_scrub_removes_secret(self, secret, value, inject_as):
        """scrub(value, [secret]) must contain neither the plaintext secret
        nor its URL-encoded form in the output string representation.

        Tag: Feature: jarvis-desktop-assistant, Property 4: secret scrubbing round-trip
        """
        import json

        encoded = urllib.parse.quote(secret, safe="")
        assume(len(secret) >= 4)

        # Inject the secret into a fresh structure alongside the original value
        if inject_as == "plain":
            inject_text = secret
        elif inject_as == "url_encoded":
            inject_text = encoded
        else:
            inject_text = f"{secret} and {encoded}"

        payload = {"data": value, "injected": inject_text, "nested": {"k": inject_text}}

        result = scrub(payload, [secret])
        result_str = json.dumps(result, ensure_ascii=False)

        assert secret not in result_str, (
            f"secret {secret!r} still present after scrub"
        )
        # URL-encoded form must also be absent (scrub should handle the encoded variant)
        # NOTE: if the secret and encoded form are identical (e.g. alphanumeric) or
        # if scrub only handles the plain form, the encoded form is covered by the plain check.
        if encoded != secret:
            assert encoded not in result_str, (
                f"URL-encoded secret {encoded!r} still present after scrub"
            )

    @given(
        secret=st.text(min_size=4, max_size=20, alphabet=st.characters(
            whitelist_categories=("Lu", "Ll", "Nd"),
        )),
    )
    @settings(max_examples=100)
    def test_scrub_nested_structure(self, secret):
        """scrub handles dicts, lists, and strings recursively.

        Tag: Feature: jarvis-desktop-assistant, Property 4: secret scrubbing round-trip
        """
        import json

        assume(len(secret) >= 4)
        payload = {
            "a": secret,
            "b": [secret, {"c": secret}],
            "d": f"prefix_{secret}_suffix",
        }
        result = scrub(payload, [secret])
        result_str = json.dumps(result, ensure_ascii=False)
        assert secret not in result_str, f"secret survived scrub in nested structure"
