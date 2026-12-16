"""Zero-latency deterministic router for dual-provider workload selection (Auto: Gemini + Kiro)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

log = logging.getLogger("jarvis.router")

# Compiled patterns for <1 ms classification with zero network/LLM calls.
_CODE_FENCE = re.compile(r"```")
_STACK_TRACE = re.compile(
    r"(?:"
    r"Traceback \(most recent call last\)|"
    r"^\s*File [\"'][^\"']+[\"'], line \d+|"
    r"\b(?:SyntaxError|TypeError|ValueError|AttributeError|KeyError|ImportError|ModuleNotFoundError|"
    r"ReferenceError|NameError|IndexError|RuntimeError|ZeroDivisionError|AssertionError|"
    r"NullPointerException|Segfault|Segmentation fault)\b:|"
    r"\b(?:panicked at|stack\s*trace|traceback|compiler\s+error|build\s+error|lint\s+error|type\s+error)\b|"
    r"\berror\[E\d{4}\]|\bTS\d{4}:"
    r")",
    re.I | re.M,
)
_FILE_OR_PATH = re.compile(
    r"(?:"
    r"(?:^|[\s`\"'(\[])[^\s`\"'()<>|*?;]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|rs|cpp|cc|cxx|c|h|hpp|go|java|kt|cs|rb|php|sql|json|yaml|yml|toml|css|scss|html|sh|ps1|bat)\b|"
    r"[A-Za-z]:\\(?:[^\s\\/:*?\"<>|]+\\)*(?:Project|src|backend|agent|src-tauri|common|sdk|tests|components|views|providers|acp)\b|"
    r"(?:^|[\s`\"'(])(?:backend|agent|src|src-tauri|common|sdk|tests|components|views|providers|acp)/[^\s`\"')<>]+"
    r")",
    re.I,
)
_DEV_COMMANDS = re.compile(
    r"\b(?:"
    r"pytest|cargo(?:\s+(?:test|build|check|run|clippy|fmt))?|"
    r"npm(?:\s+(?:run|test|install|build|ci))?|npx\b|tsc\b|vite\b|vitest\b|jest\b|eslint\b|ruff\b|mypy\b|flake8\b|black\b|"
    r"pip\s+install|uv\s+(?:run|pip|sync)|"
    r"git\s+(?:diff|status|commit|log|branch|checkout|switch|merge|rebase|cherry-pick|blame|bisect|stash|reset|show)|"
    r"rustc\b|gcc\b|g\+\+|clang\b|cmake\b|docker\b"
    r")\b",
    re.I,
)
_CODING_TERMS = re.compile(
    r"(?:"
    r"\b(?:refactor(?:ing|ed|s)?|debug(?:ging|ged|s)?|implement(?:ing|ed|s)?|codebase|unit\s+tests?|integration\s+tests?|"
    r"test\s+suite|endpoint|pull\s+request|regex|algorithm|typescript|fastapi|pydantic|middleware|"
    r"database\s+schema|schema\s+migration|stacktrace|async\s+function|react\s+component|linter)\b|"
    r"\bfix(?:\s+the|\s+this|\s+a)?\s+(?:bug|issue|error|crash|regression|typecheck|failing\s+test|build)\b|"
    r"\b(?:PR|SQL|API\s+route)\b|"
    r"\b(?:write|review|explain|inspect|audit|create|edit)\s+(?:the\s+|this\s+|a\s+|an\s+|my\s+)?"
    r"(?:code|function|class|method|script|module|component|hook|endpoint|patch|diff|pr|commit|query|migration)\b"
    r")",
    re.I,
)
# Case-sensitive check for short uppercase acronyms so prose words like "pr..." never false-trigger.
_UPPER_CODING_ACRONYMS = re.compile(r"\b(?:PR|SQL|AST|ORM|SSE|CI/CD)\b")

_NEGATED_PREFIX = r"(?:(?<!\bnot\s)(?<!\bdon't\s)(?<!\bdo not\s)(?<!\bnever\s))"
_EXPLICIT_KIRO = re.compile(
    r"(?:^\s*@?kiro\s*[:,]|" + _NEGATED_PREFIX + r"\b(?:ask|use|with)\s+kiro\b)",
    re.I,
)
_EXPLICIT_GEMINI = re.compile(
    r"(?:^\s*@?gemini\s*[:,]|" + _NEGATED_PREFIX + r"\b(?:ask|use|with)\s+gemini\b)",
    re.I,
)


@dataclass(frozen=True)
class RouteDecision:
    """Result of routing a single user turn between providers."""

    provider: str
    reason: str
    fallback_from: str | None = None
    fallback_reason: str | None = None
    classification: str = "pinned"


def classify_workload(prompt: str) -> tuple[str, str]:
    """Classify a prompt into ('coding', reason) or ('general', reason) in <1 ms."""
    text = (prompt or "").strip()
    if not text:
        return ("general", "empty prompt")
    if _CODE_FENCE.search(text):
        return ("coding", "code block detected")
    if _STACK_TRACE.search(text):
        return ("coding", "error/stack trace detected")
    if _FILE_OR_PATH.search(text):
        return ("coding", "code file/path detected")
    if _DEV_COMMANDS.search(text):
        return ("coding", "dev/build/git command detected")
    if _CODING_TERMS.search(text) or _UPPER_CODING_ACRONYMS.search(text):
        return ("coding", "coding/engineering task detected")
    return ("general", "general/PC/quick workload")


def _explicit_override(prompt: str, coding_provider: str, general_provider: str) -> str | None:
    text = (prompt or "").strip()
    if not text:
        return None
    km = _EXPLICIT_KIRO.search(text)
    gm = _EXPLICIT_GEMINI.search(text)
    if km and gm:
        return coding_provider if km.start() <= gm.start() else general_provider
    if km:
        return coding_provider
    if gm:
        return general_provider
    return None


def _normalize_availability(available_providers: Mapping[str, Any] | Iterable[str]) -> dict[str, Any]:
    if isinstance(available_providers, Mapping):
        return {str(k).strip().lower(): v for k, v in available_providers.items()}
    return {str(k).strip().lower(): {"ready": True} for k in available_providers}


def _check_provider(pid: str, avail: Mapping[str, Any]) -> tuple[bool, str]:
    """Return (healthy, failure_reason) for a candidate provider."""
    if pid not in avail:
        return (False, "unavailable")
    info = avail[pid]
    if isinstance(info, bool):
        return (info, "" if info else "unavailable")
    if not isinstance(info, Mapping):
        return (bool(info), "" if info else "unavailable")

    reason = str(info.get("reason") or info.get("error") or "").strip()
    cooling_s = info.get("cooling_s") or 0
    if info.get("cooldown") or info.get("rate_limited") or info.get("quota_exhausted") or (isinstance(cooling_s, (int, float)) and cooling_s > 0):
        return (False, reason or "quota/rate-limit cooldown")
    if info.get("in_lockdown") or info.get("locked") or info.get("blocked"):
        return (False, reason or "in Kiro lockdown")
    if info.get("installed") is False:
        return (False, reason or "not installed")
    if info.get("logged_in") is False:
        return (False, reason or "not logged in")
    if info.get("lockdown_active") is False:
        return (False, reason or "Kiro lockdown inactive")
    if info.get("available") is False or info.get("configured") is False or info.get("ready") is False:
        return (False, reason or "unavailable")
    return (True, "")


def route_task(
    prompt: str,
    *,
    active_provider: str,
    smart_routing: bool,
    available_providers: Mapping[str, Any] | Iterable[str],
    manual_override: bool = False,
    coding_provider: str = "kiro",
    general_provider: str = "gemini",
) -> RouteDecision:
    """Deterministically route a user prompt across dual providers (Auto: Gemini + Kiro)."""
    avail = _normalize_availability(available_providers)
    coding = (coding_provider or "kiro").strip().lower()
    general = (general_provider or "gemini").strip().lower()
    active = (active_provider or general).strip().lower()

    if manual_override or not smart_routing:
        return RouteDecision(
            provider=active,
            reason="manual override" if manual_override else "smart routing disabled (pinned provider)",
            classification="pinned",
        )

    if active not in (coding, general):
        return RouteDecision(
            provider=active,
            reason=f"pinned external provider ({active})",
            classification="pinned",
        )

    explicit = _explicit_override(prompt, coding, general)
    if explicit:
        ok, err = _check_provider(explicit, avail)
        if ok:
            return RouteDecision(
                provider=explicit,
                reason=f"explicit user override ({explicit})",
                classification="explicit",
            )
        other = general if explicit == coding else coding
        other_ok, _ = _check_provider(other, avail)
        if other_ok:
            msg = f"router: {explicit} -> {other} (fallback: {err})"
            log.info(msg)
            return RouteDecision(
                provider=other,
                reason=msg,
                fallback_from=explicit,
                fallback_reason=err,
                classification="fallback",
            )
        return RouteDecision(
            provider=active,
            reason=f"{explicit} unavailable ({err}); keeping {active}",
            classification="single",
        )

    workload, why = classify_workload(prompt)
    desired = coding if workload == "coding" else general
    other = general if desired == coding else coding

    desired_ok, desired_err = _check_provider(desired, avail)
    if desired_ok:
        return RouteDecision(
            provider=desired,
            reason=why,
            classification=workload,
        )

    other_ok, _other_err = _check_provider(other, avail)
    if other_ok:
        msg = f"router: {desired} -> {other} (fallback: {desired_err})"
        log.info(msg)
        return RouteDecision(
            provider=other,
            reason=msg,
            fallback_from=desired,
            fallback_reason=desired_err,
            classification="fallback",
        )

    return RouteDecision(
        provider=active,
        reason=f"active provider ({active})",
        classification="single",
    )


__all__ = ["RouteDecision", "classify_workload", "route_task"]
