"""Provider abstraction: construction, chat, error taxonomy, key validation and key safety — all mocked.

No live API key is needed: every HTTP layer (httpx for the OpenAI-compatible and Anthropic
providers, the google-genai client for Gemini) is replaced with mocks.
"""
import asyncio
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from jarvis_backend.providers import PRESETS, Provider, ProviderError, make_provider, registry  # noqa: E402
from jarvis_backend.providers.anthropic import AnthropicProvider  # noqa: E402
from jarvis_backend.providers.base import NETWORK_ERROR, NO_REPLY  # noqa: E402
from jarvis_backend.providers.gemini import GeminiProvider  # noqa: E402
from jarvis_backend.providers.openai_compat import OpenAICompatProvider  # noqa: E402
from jarvis_backend.settings import SettingsStore  # noqa: E402

SIX = ["gemini", "openai", "anthropic", "openrouter", "ollama", "gateway"]


def _mock_http(provider, handler):
    """Swap a provider's httpx client for one that never touches the network."""
    old = provider.http
    provider.http = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=old.headers, timeout=old.timeout)
    return provider


def _run(coro):
    return asyncio.run(coro)


def _drain(agen):
    """Collect all text from an async generator inside one event loop."""

    async def go():
        return "".join([chunk async for chunk in agen])

    return asyncio.run(go())


def _sse(lines):
    return "\n".join(lines) + "\n"


def _chat_sse(*texts):
    return _sse([f'data: {json.dumps({"choices": [{"delta": {"content": t}}]})}' for t in texts] + ["data: [DONE]"])


class OpenAICompatProviderTest(unittest.TestCase):
    """Covers openai, openrouter, ollama, gateway, custom — all served by OpenAICompatProvider."""

    PID = "openai"
    KEY = "sk-VERYSECRET-0123456789"

    def make(self, handler, pid=None, key=None):
        p = make_provider(pid or self.PID, key if key is not None else self.KEY, PRESETS[pid or self.PID]["base_url"])
        self.addCleanup(_run, p.aclose())
        return _mock_http(p, handler)

    def test_construction_sets_auth_header(self):
        p = make_provider(self.PID, self.KEY, PRESETS[self.PID]["base_url"])
        self.addCleanup(_run, p.aclose())
        self.assertIsInstance(p, OpenAICompatProvider)
        self.assertEqual(p.http.headers["Authorization"], f"Bearer {self.KEY}")
        self.assertNotIn("X-Title", p.http.headers)

    def test_openrouter_gets_title_header_and_is_selectable(self):
        p = make_provider("openrouter", self.KEY, PRESETS["openrouter"]["base_url"])
        self.addCleanup(_run, p.aclose())
        self.assertEqual(p.http.headers["X-Title"], "JARVIS")
        self.assertIn("openrouter", PRESETS)

    def test_ollama_needs_no_key_and_uses_ipv4_loopback(self):
        p = make_provider("ollama", "", "")
        self.addCleanup(_run, p.aclose())
        self.assertNotIn("Authorization", p.http.headers)
        self.assertEqual(PRESETS["ollama"]["base_url"], "http://127.0.0.1:11434/v1")

    def test_gateway_needs_no_key(self):
        p = make_provider("gateway", "", PRESETS["gateway"]["base_url"])
        self.addCleanup(_run, p.aclose())
        self.assertNotIn("Authorization", p.http.headers)

    def test_chat_happy_path(self):
        p = self.make(lambda req: httpx.Response(200, text=_chat_sse("Hello", " world"),
                                                 headers={"content-type": "text/event-stream"}))
        out = _drain(p.stream_chat("gpt-4o-mini", "You are JARVIS.", [("user", "hi")]))
        self.assertEqual(out, "Hello world")

    def test_chat_happy_path_for_ollama(self):
        p = self.make(lambda req: httpx.Response(200, text=_chat_sse("Hi", " there"),
                                                 headers={"content-type": "text/event-stream"}), pid="ollama")
        out = _drain(p.stream_chat("llama3.2", "s", [("user", "hi")]))
        self.assertEqual(out, "Hi there")

    def test_generate_json_happy_path(self):
        def handler(req):
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": "yes"}'}}], "usage": {}})

        p = self.make(handler)
        out = _run(p.generate_json("gpt-4o-mini", 'Reply {"ok": "yes"}.',
                                   {"type": "object", "properties": {"ok": {"type": "string"}}}))
        self.assertEqual(out, {"ok": "yes"})

    def test_embed_happy_path(self):
        def handler(req):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

        p = self.make(handler)
        out = _run(p.embed("text-embedding-3-small", ["hello"], "chat"))
        self.assertEqual(out, [[0.1, 0.2]])

    def test_malformed_json_raises_typed_error_not_valueerror(self):
        p = self.make(lambda req: httpx.Response(200, text="not json at all", headers={"content-type": "text/plain"}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.generate_json("gpt-4o-mini", "x", {"type": "object"}))
        self.assertEqual(cm.exception.status, 502)  # bad gateway: the server's reply was unusable

    def test_malformed_sse_lines_are_skipped(self):
        garbage = _sse(["data: {broken json", "data: [DONE]"])
        body = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n' + garbage
        p = self.make(lambda req: httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}))
        out = _drain(p.stream_chat("m", "s", [("user", "h")]))
        self.assertEqual(out, "ok")

    def test_429_is_a_typed_transient_error(self):
        p = self.make(lambda req: httpx.Response(429, json={"error": {"message": "rate limited"}},
                                                   headers={"retry-after": "30"}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.generate_json("m", "x", {"type": "object"}))
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(cm.exception.retry_after, 30.0)
        self.assertTrue(cm.exception.transient)

    def test_500_is_a_typed_transient_error(self):
        p = self.make(lambda req: httpx.Response(500, json={"error": {"message": "upstream broke"}}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.generate_json("m", "x", {"type": "object"}))
        self.assertEqual(cm.exception.status, 500)
        self.assertTrue(cm.exception.transient)

    def test_401_is_a_typed_permanent_error(self):
        p = self.make(lambda req: httpx.Response(401, json={"error": {"message": "bad key"}}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.generate_json("m", "x", {"type": "object"}))
        self.assertEqual(cm.exception.status, 401)
        self.assertFalse(cm.exception.transient)

    def test_timeout_is_a_typed_network_error(self):
        def handler(req):
            raise httpx.ConnectTimeout("took too long")

        p = self.make(handler)
        with self.assertRaises(ProviderError) as cm:
            _run(p.generate_json("m", "x", {"type": "object"}))
        self.assertEqual(cm.exception.status, NETWORK_ERROR)

    def test_timeout_during_stream_is_a_typed_network_error(self):
        def handler(req):
            raise httpx.ReadTimeout("stream stalled")

        p = self.make(handler)
        with self.assertRaises(ProviderError) as cm:
            _run(p.stream_chat("m", "s", [("user", "h")]).__anext__())
        self.assertEqual(cm.exception.status, NETWORK_ERROR)

    def test_validate_key_true_path(self):
        def handler(req):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}, {"id": "text-embedding-3-small"}]})

        p = self.make(handler)
        r = _run(p.validate_key())
        self.assertTrue(r["ok"])
        self.assertEqual(r["models"], 2)
        self.assertEqual(r["error"], "")

    def test_validate_key_false_path(self):
        p = self.make(lambda req: httpx.Response(401, json={"error": {"message": "invalid key"}}))
        r = _run(p.validate_key())
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)
        self.assertIn("invalid key", r["error"])

    def test_validate_key_when_server_is_down(self):
        def handler(req):
            raise httpx.ConnectError("refused")

        p = self.make(handler)
        r = _run(p.validate_key())
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], NETWORK_ERROR)

    def test_list_models_classifies_kinds(self):
        def handler(req):
            return httpx.Response(200, json={"data": [{"id": "llama3.2"}, {"id": "nomic-embed-text"},
                                                      {"id": "whisper-1"}, {"id": "dall-e-3"}]})

        p = self.make(handler, pid="ollama")
        models = _run(p.list_models())
        kinds = {m["name"]: m["kind"] for m in models}
        self.assertEqual(kinds.get("llama3.2"), "chat")
        self.assertEqual(kinds.get("nomic-embed-text"), "embed")
        self.assertNotIn("whisper-1", kinds)
        self.assertNotIn("dall-e-3", kinds)


class AnthropicProviderTest(unittest.TestCase):
    KEY = "sk-ant-VERYSECRET-9876"

    def make(self, handler):
        p = AnthropicProvider(self.KEY)
        self.addCleanup(_run, p.aclose())
        return _mock_http(p, handler)

    def test_construction_sets_key_header(self):
        p = AnthropicProvider(self.KEY)
        self.addCleanup(_run, p.aclose())
        self.assertEqual(p.http.headers["x-api-key"], self.KEY)

    def test_chat_happy_path(self):
        lines = ['data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello"}}',
                 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":" there"}}',
                 'data: {"type":"message_stop"}']
        p = self.make(lambda req: httpx.Response(200, text=_sse(lines), headers={"content-type": "text/event-stream"}))
        out = _drain(p.stream_chat("claude-sonnet-4-5", "You are JARVIS.", [("user", "hi")]))
        self.assertEqual(out, "Hello there")

    def test_malformed_sse_lines_are_skipped(self):
        lines = ["data: {broken", 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}',
                 'data: {"type":"message_stop"}']
        p = self.make(lambda req: httpx.Response(200, text=_sse(lines), headers={"content-type": "text/event-stream"}))
        out = _drain(p.stream_chat("m", "s", [("user", "h")]))
        self.assertEqual(out, "ok")

    def test_429_is_a_typed_error(self):
        p = self.make(lambda req: httpx.Response(429, json={"error": {"message": "rate limited"}},
                                                   headers={"retry-after": "12"}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.stream_chat("m", "s", [("user", "h")]).__anext__())
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(cm.exception.retry_after, 12.0)

    def test_529_overloaded_is_a_typed_error(self):
        p = self.make(lambda req: httpx.Response(529, json={"error": {"message": "overloaded"}}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.stream_chat("m", "s", [("user", "h")]).__anext__())
        self.assertEqual(cm.exception.status, 529)

    def test_timeout_is_a_typed_network_error(self):
        def handler(req):
            raise httpx.ConnectTimeout("no route")

        p = self.make(handler)
        with self.assertRaises(ProviderError) as cm:
            _run(p.stream_chat("m", "s", [("user", "h")]).__anext__())
        self.assertEqual(cm.exception.status, NETWORK_ERROR)

    def test_validate_key_true_path(self):
        def handler(req):
            return httpx.Response(200, json={"data": [{"id": "claude-sonnet-4-5", "display_name": "Sonnet"}]})

        p = self.make(handler)
        r = _run(p.validate_key())
        self.assertTrue(r["ok"])
        self.assertEqual(r["models"], 1)

    def test_validate_key_false_path(self):
        p = self.make(lambda req: httpx.Response(401, json={"error": {"message": "invalid x-api-key"}}))
        r = _run(p.validate_key())
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)


def _fake_gemini_client(models=None, stream_texts=("Hello", " gemini"), stream_error=None, list_error=None):
    client = mock.MagicMock()

    def _list():
        if list_error:
            raise list_error
        return models or []

    client.models.list = _list

    async def _stream(*a, **k):
        if stream_error:
            raise stream_error

        async def gen():
            for t in stream_texts:
                yield SimpleNamespace(text=t, usage_metadata=None)
        return gen()

    client.aio.models.generate_content_stream = _stream
    return client


class GeminiProviderTest(unittest.TestCase):
    KEY = "AIzaVERYSECRET1234"

    def make(self, **kw):
        client = _fake_gemini_client(**kw)
        patcher = mock.patch("google.genai.Client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        p = GeminiProvider(self.KEY)
        return p, client

    def test_construction_passes_key_to_sdk(self):
        import google.genai as genai

        p, client = self.make()
        genai.Client.assert_called_with(api_key=self.KEY)

    def test_chat_happy_path(self):
        p, _ = self.make(stream_texts=("Hello", " gemini"))
        out = _drain(p.stream_chat("gemini-2.5-flash", "s", [("user", "hi")]))
        self.assertEqual(out, "Hello gemini")

    def test_chat_error_is_typed(self):
        from google.genai import errors

        p, _ = self.make(stream_error=errors.ClientError(429, "quota exceeded", {}))
        with self.assertRaises(ProviderError) as cm:
            _run(p.stream_chat("m", "s", [("user", "h")]).__anext__())
        self.assertEqual(cm.exception.status, 429)

    def test_validate_key_true_path(self):
        models = [SimpleNamespace(name="models/gemini-2.5-flash", display_name="Flash",
                                  supported_actions=["generateContent", "embedContent"])]
        p, _ = self.make(models=models)
        r = _run(p.validate_key())
        self.assertTrue(r["ok"])

    def test_validate_key_false_path(self):
        from google.genai import errors

        p, _ = self.make(list_error=errors.ClientError(401, "API key not valid", {}))
        r = _run(p.validate_key())
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)


class RegistryTest(unittest.TestCase):
    def test_six_provider_ids_map_to_concrete_classes(self):
        for pid in SIX:
            self.assertIn(pid, PRESETS, pid)
            cls = registry()[pid]
            self.assertIsInstance(cls, type)
            self.assertTrue(issubclass(cls, Provider))
            self.assertFalse(getattr(cls, "__abstractmethods__", None), f"{cls} is abstract")

    def test_make_provider_builds_each(self):
        for pid in SIX:
            p = make_provider(pid, "k", PRESETS[pid]["base_url"])
            self.addCleanup(_run, p.aclose())
            self.assertIsInstance(p, Provider)
            self.assertEqual(p.id, pid)

    def test_unknown_provider_is_rejected(self):
        with self.assertRaises(ProviderError):
            make_provider("nope", "", "")


class KeySafetyTest(unittest.TestCase):
    """Validates: no provider ever logs a full key; only the last 4 characters are ever shown."""

    KEY = "sk-VERYSECRET-0123456789"

    def _capture(self):
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        grab = Grab()
        root = logging.getLogger()
        root.addHandler(grab)
        self.addCleanup(root.removeHandler, grab)
        return records

    def test_no_full_key_in_logs_during_requests(self):
        logs = self._capture()

        def handler(req):
            # the key rides in the Authorization header; logs must not repeat it
            return httpx.Response(429, json={"error": {"message": "rate limited"}}, headers={"retry-after": "1"})

        p = make_provider("openai", self.KEY, PRESETS["openai"]["base_url"])
        self.addCleanup(_run, p.aclose())
        _mock_http(p, handler)
        with self.assertRaises(ProviderError):
            _run(p.generate_json("m", "x", {"type": "object"}))
        for msg in logs:
            self.assertNotIn(self.KEY, msg)
            self.assertNotIn(self.KEY[3:-4], msg)

    def test_settings_show_only_last_four(self):
        with tempfile.TemporaryDirectory() as d:
            s = SettingsStore(Path(d) / "settings.dat")
            s.set_provider("openai")
            s.set_api_key("openai", self.KEY)
            pub = s.public()
            self.assertEqual(pub["api_key_hint"], f"…{self.KEY[-4:]}")
            raw = (Path(d) / "settings.dat").read_bytes()
            self.assertNotIn(self.KEY.encode(), raw)  # DPAPI: never plaintext on disk

    def test_key_round_trips_through_dpapi(self):
        with tempfile.TemporaryDirectory() as d:
            s = SettingsStore(Path(d) / "settings.dat")
            s.set_provider("openrouter")
            s.set_api_key("openrouter", self.KEY)
            again = SettingsStore(Path(d) / "settings.dat")
            self.assertEqual(again.api_key("openrouter"), self.KEY)


# Tests that would need a real key. Skipped unless JARVIS_LIVE_KEY_TESTS=1 (and the key is in the env).
_live = os.environ.get("JARVIS_LIVE_KEY_TESTS") == "1"


@unittest.skipIf(not _live, "needs a real API key; set JARVIS_LIVE_KEY_TESTS=1 to run")
class LiveKeyTest(unittest.TestCase):
    def test_openai_key_validates(self):
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            self.skipTest("OPENAI_API_KEY not set")
        p = make_provider("openai", key, PRESETS["openai"]["base_url"])
        r = _run(p.validate_key())
        self.assertTrue(r["ok"], r)


if __name__ == "__main__":
    unittest.main()
