"""Key storage and provider connectivity validation — all HTTP mocked, no live key.

Validates: Requirements 14.3 (a changed provider address requires key re-entry) and 14.5
(keys are validated before they are saved; a failure reports the connection/HTTP error).
"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from jarvis_backend import llm as llm_mod  # noqa: E402
from jarvis_backend.llm import LLM  # noqa: E402
from jarvis_backend.providers import make_provider  # noqa: E402
from jarvis_backend.providers.base import NETWORK_ERROR  # noqa: E402
from jarvis_backend.settings import SettingsStore, redact_key  # noqa: E402

KEY = "sk-live-1234567890abcd"
ALT_URL = "http://127.0.0.1:9999/v1"


def _run(coro):
    return asyncio.run(coro)


def _mocked_make(handler):
    """make_provider, but the provider's httpx client never touches the network."""
    real = make_provider

    def wrapper(provider_id, api_key, base_url):
        p = real(provider_id, api_key, base_url)
        old = p.http
        p.http = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=old.headers, timeout=old.timeout)
        return p

    return wrapper


class ValidateKeyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SettingsStore(Path(self.dir.name) / "settings.dat")
        self.store.set_provider("openai")
        self.llm = LLM(self.store)

    def tearDown(self):
        self.dir.cleanup()

    def test_validate_key_success_path(self):
        """Validates: Requirements 14.5 — connectivity is confirmed before the choice is saved."""
        def handler(req):
            self.assertIn("Bearer " + KEY, req.headers.get("authorization", ""))
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}, {"id": "text-embedding-3-small"}]})

        with mock.patch.object(llm_mod, "make_provider", _mocked_make(handler)):
            r = _run(self.llm.validate_key("openai", KEY, "https://api.openai.com/v1"))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["models"], 2)
        self.assertEqual(r["error"], "")

    def test_validate_key_failure_returns_http_status_and_error(self):
        def handler(req):
            return httpx.Response(401, json={"error": {"message": f"key {KEY} is invalid"}})

        with mock.patch.object(llm_mod, "make_provider", _mocked_make(handler)), \
                self.assertLogs("jarvis.llm", level="WARNING"):
            r = _run(self.llm.validate_key("openai", KEY, "https://api.openai.com/v1"))
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)
        self.assertIn("is invalid", r["error"])

    def test_validate_key_connection_error(self):
        def handler(req):
            raise httpx.ConnectError("refused")

        with mock.patch.object(llm_mod, "make_provider", _mocked_make(handler)):
            r = _run(self.llm.validate_key("openai", KEY, ALT_URL))
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], NETWORK_ERROR)

    def test_validate_key_never_raises_on_missing_base_url(self):
        r = _run(self.llm.validate_key("custom", KEY, ""))
        self.assertFalse(r["ok"])
        self.assertIn("base URL", r["error"])

    def test_no_full_key_in_error_or_logs(self):
        """Validates: only a key's last four characters ever reach an error message or a log record."""
        def handler(req):
            return httpx.Response(401, json={"error": {"message": f"the key {KEY} was rejected"}})

        with mock.patch.object(llm_mod, "make_provider", _mocked_make(handler)), \
                self.assertLogs("jarvis.llm", level="WARNING") as logs:
            r = _run(self.llm.validate_key("openai", KEY, "https://api.openai.com/v1"))
        captured = json.dumps(r) + "\n".join(logs.output)
        self.assertNotIn(KEY, captured)
        self.assertIn(redact_key(KEY), r["error"])


class KeyStorageTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "settings.dat"
        self.store = SettingsStore(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_key_round_trip_and_hint_only(self):
        """Validates: Requirements 14.5 — the key survives save/load encrypted, the UI sees last-4 only."""
        self.store.set_provider("openai")
        self.store.set_api_key("openai", KEY)
        again = SettingsStore(self.path)  # a restart: decrypt from DPAPI
        self.assertEqual(again.api_key("openai"), KEY)
        self.assertTrue(again.public()["has_api_key"])
        payload = json.dumps(again.public())
        self.assertNotIn(KEY, payload)
        self.assertEqual(again.public()["api_key_hint"], "…" + KEY[-4:])
        # the key is DPAPI-encrypted on disk, not plain text
        self.assertNotIn(KEY.encode(), self.path.read_bytes())

    def test_changed_address_requires_re_entry(self):
        """Validates: Requirements 14.3 — an address change invalidates the old key."""
        self.store.set_api_key("gateway", KEY)  # default gateway address
        base = self.store.provider_cfg("gateway")["base_url"]
        self.assertEqual(self.store.api_key("gateway"), KEY)
        with self.store._lock:  # the key was saved earlier, not together with this address change
            self.store._data["key_binding"]["gateway"]["at"] = 0.0
        self.store.set_provider_cfg("gateway", base_url=ALT_URL)  # changed address, no new key
        self.assertNotEqual(base, self.store.provider_cfg("gateway")["base_url"])
        self.assertEqual(self.store.api_key("gateway"), "")  # old key not silently reused
        self.store.set_provider("gateway")
        self.assertFalse(self.store.public()["has_api_key"])
        # the key entered after the change works
        self.store.set_api_key("gateway", KEY)
        self.assertEqual(self.store.api_key("gateway"), KEY)

    def test_key_and_address_saved_together_stay_bound(self):
        """A key entered in the same save as a new address (the settings-save flow) is kept."""
        self.store.set_provider_cfg("openai", base_url=ALT_URL)  # move the address first
        self.store.set_api_key("openai", KEY)
        self.store.set_provider_cfg("openai", base_url="http://127.0.0.1:9998/v1")  # same save, new address
        self.assertEqual(self.store.api_key("openai"), KEY)

    def test_reentered_key_works_after_address_change(self):
        self.store.set_provider_cfg("openai", base_url=ALT_URL)
        self.store.set_api_key("openai", KEY)
        again = SettingsStore(self.path)
        self.assertEqual(again.api_key("openai"), KEY)

    def test_legacy_key_without_binding_is_adopted(self):
        """A key from before address binding gets bound to the address it was used at."""
        self.store.set_api_key("openai", KEY)
        # strip the binding, as an older install would have stored it
        with self.store._lock:
            self.store._data["key_binding"].pop("openai")
            self.store._save()
        again = SettingsStore(self.path)
        self.assertEqual(again.api_key("openai"), KEY)  # adopted: usable at the current address
        again.set_provider_cfg("openai", base_url=ALT_URL)
        self.assertEqual(again.api_key("openai"), "")  # but not after it moves

    def test_corrupt_settings_renamed_not_crashed(self):
        self.path.write_bytes(b"this is not DPAPI output")
        store = SettingsStore(self.path)
        self.assertEqual(store.provider, "gemini")  # defaults
        self.assertEqual(store.api_key("openai"), "")
        self.assertIn("unreadable", store.load_error or "")
        self.assertTrue(self.path.with_suffix(".unreadable").exists())
        self.assertFalse(self.path.exists())
        # and the next save works normally
        store.set_api_key("openai", KEY)
        self.assertEqual(SettingsStore(self.path).api_key("openai"), KEY)


if __name__ == "__main__":
    unittest.main()
