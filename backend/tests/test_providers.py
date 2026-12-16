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
import time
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
        kwargs = genai.Client.call_args.kwargs
        self.assertEqual(kwargs["api_key"], self.KEY)
        self.assertIs(kwargs["vertexai"], False)
        self.assertEqual(kwargs["http_options"].api_version, "v1beta")
        self.assertEqual(kwargs["http_options"].base_url, "https://generativelanguage.googleapis.com")
        self.assertEqual(kwargs["http_options"].timeout, 25_000)
        self.assertIsNotNone(kwargs["http_options"].retry_options)
        self.assertEqual(kwargs["http_options"].retry_options.attempts, 1)
        self.assertEqual(kwargs["http_options"].retry_options.http_status_codes, [])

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

    def test_free_tier_filter_excludes_paid_deprecated_and_non_chat_and_ranks(self):
        catalog = [
            "models/antigravity-preview-05-2026",
            "models/gemini-4-carbon",
            "models/gemini-4-neon",
            "models/gemini-4-argon",
            "models/gemini-3.1-pro-preview",
            "models/gemini-2.5-pro",
            "models/gemini-2.5-flash",
            "models/gemini-2.5-flash-lite",
            "models/gemini-3.8-flash-tts",
            "models/gemini-4-live",
            "models/nano-banana-pro-preview",
            "models/gemini-omni-2",
            "models/genie-3",
            "models/imagen-3.0",
            "models/veo-2.0",
            "models/aqa",
            "models/gemma-3-27b-it",
            "models/gemini-3.5-flash-lite",
            "models/gemini-3.6-flash",
            "models/gemini-4-hydrogen",
            "models/gemini-3.8-flash",
            "models/gemini-3.1-flash-lite",
        ]
        raw = [SimpleNamespace(name=n, display_name=n.removeprefix("models/"), supported_actions=["generateContent"]) for n in catalog]
        raw.append(SimpleNamespace(name="models/gemini-embedding-001", display_name="Embed", supported_actions=["embedContent"]))

        p, _ = self.make(models=raw)
        listed_free = _run(p.list_models(free_tier_only=True))
        chat_free = [m["name"] for m in listed_free if m["kind"] == "chat"]
        self.assertEqual(
            chat_free,
            [
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-2.5-flash-lite",
            ],
        )
        self.assertEqual([m["name"] for m in listed_free if m["kind"] == "embed"], ["gemini-embedding-001"])

        # Unlocking paid models includes pro/carbon/neon/argon/2.5-flash, while keeping non-chat and broken preview excluded
        listed_all = _run(p.list_models(free_tier_only=False))
        chat_all = [m["name"] for m in listed_all if m["kind"] == "chat"]
        for expected_paid in ("gemini-4-carbon", "gemini-4-neon", "gemini-3.1-pro-preview", "gemini-2.5-pro", "gemini-2.5-flash"):
            self.assertIn(expected_paid, chat_all)
        for always_excluded in ("antigravity-preview-05-2026", "gemini-4-live", "gemini-3.8-flash-tts", "nano-banana-pro-preview", "imagen-3.0", "veo-2.0", "aqa"):
            self.assertNotIn(always_excluded, chat_all)

    def test_pick_chat_prefers_stable_and_free_tier_over_antigravity(self):
        raw_chat = [
            {"name": "antigravity-preview-05-2026", "display_name": "antigravity-preview-05-2026", "kind": "chat"},
            {"name": "gemini-2.5-flash-lite", "display_name": "Gemini 2.5 Flash Lite", "kind": "chat"},
            {"name": "gemini-3.6-flash", "display_name": "Gemini 3.6 Flash", "kind": "chat"},
            {"name": "gemini-4-hydrogen", "display_name": "Gemini 4 Hydrogen", "kind": "chat"},
        ]
        self.assertEqual(GeminiProvider.pick_chat(raw_chat, free_tier_only=True), "gemini-4-hydrogen")
        stable_25 = [
            {"name": "antigravity-preview-05-2026", "display_name": "antigravity", "kind": "chat"},
            {"name": "gemini-2.5-flash", "display_name": "Gemini 2.5 Flash", "kind": "chat"},
            {"name": "gemini-2.5-pro", "display_name": "Gemini 2.5 Pro", "kind": "chat"},
        ]
        self.assertEqual(GeminiProvider.pick_chat(stable_25, free_tier_only=False), "gemini-2.5-flash")

    def test_zero_limit_429_maps_to_immediate_failover_without_retry(self):
        from google.genai import errors
        from jarvis_backend.llm import LLM

        p, _ = self.make(
            stream_error=errors.ClientError(429, "Quota exceeded for metric, limit: 0, please check billing", {})
        )
        with self.assertRaises(ProviderError) as cm:
            _run(p.stream_chat("gemini-4-carbon", "s", [("user", "h")]).__anext__())
        self.assertEqual(cm.exception.status, 429)
        self.assertIsNone(cm.exception.retry_after)
        llm = object.__new__(LLM)
        self.assertIsNone(llm._retry_wait(cm.exception, 0))

    def test_503_uses_single_http_attempt_without_backoff_and_maps_immediately(self):
        from jarvis_backend.llm import LLM

        attempts = 0

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(
                503,
                json={
                    "error": {
                        "code": 503,
                        "message": "This model is currently experiencing high demand.",
                        "status": "UNAVAILABLE",
                    }
                },
            )

        async def _check():
            p = GeminiProvider(self.KEY)
            try:
                p.client._api_client._async_httpx_client = httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                )
                t0 = time.monotonic()
                with self.assertRaises(ProviderError) as cm:
                    await p.stream_chat("gemini-4-hydrogen", "s", [("user", "hi")]).__anext__()
                elapsed = time.monotonic() - t0
                return cm.exception, elapsed
            finally:
                await p.aclose()

        exc, elapsed = _run(_check())
        self.assertEqual(attempts, 1)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(exc.status, 503)
        self.assertTrue(exc.transient)
        self.assertIsNone(exc.retry_after)
        llm = object.__new__(LLM)
        self.assertIsNone(llm._retry_wait(exc, 0, provider_id="gemini"))

    def test_list_models_60s_ttl_cache_and_force_refresh(self):
        calls = 0

        def fake_list():
            nonlocal calls
            calls += 1
            return [
                SimpleNamespace(
                    name="models/gemini-4-hydrogen",
                    display_name="Gemini 4 Hydrogen",
                    supported_actions=["generateContent"],
                    input_token_limit=65536,
                ),
            ]

        p, client = self.make()
        client.models.list = fake_list

        clock = [1000.0]
        with mock.patch("jarvis_backend.providers.gemini.time.monotonic", side_effect=lambda: clock[0]):
            first = _run(p.list_models())
            second = _run(p.list_models())
            self.assertEqual(calls, 1)
            self.assertEqual(first, second)

            forced = _run(p.list_models(force_refresh=True))
            self.assertEqual(calls, 2)
            self.assertEqual(len(forced), 1)

            clock[0] += 61.0
            expired = _run(p.list_models())
            self.assertEqual(calls, 3)
            self.assertEqual(expired[0]["name"], "gemini-4-hydrogen")


class RegistryTest(unittest.TestCase):
    def test_six_provider_ids_map_to_concrete_classes(self):
        for pid in SIX:
            self.assertIn(pid, PRESETS, pid)
            cls = registry()[pid]
            self.assertIsInstance(cls, type)
            self.assertTrue(issubclass(cls, Provider))
            self.assertFalse(getattr(cls, "__abstractmethods__", None), f"{cls} is abstract")
        self.assertIs(registry()["gemini"], GeminiProvider)
        self.assertIs(registry()["anthropic"], AnthropicProvider)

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
