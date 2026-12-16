"""Google Gemini via the google-genai SDK."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, AsyncIterator

from google import genai
from google.genai import errors, types

from .base import (NETWORK_ERROR, Provider, ProviderError, is_network_error, Step, ToolCall, ToolSession, parse_json_loose,
                   rejects, split_system, stub, usage_of, with_context)

log = logging.getLogger("jarvis.gemini")

_LEVELS = {"low": types.ThinkingLevel.LOW, "medium": types.ThinkingLevel.MEDIUM, "high": types.ThinkingLevel.HIGH}
_NO_LEVEL: set[str] = set()  # models that reject a thinking level (older ones think with a budget, or not at all)
_NO_SYSTEM_INSTRUCTION_MODELS: set[str] = set()  # models rejecting developer/system instruction (cached after HTTP 400)


def _norm_model(model: str) -> str:
    return (model or "").strip().lower().removeprefix("models/").rsplit("/", 1)[-1]


def _supports_system_instruction(model: str) -> bool:
    m = _norm_model(model)
    return bool(m) and m not in _NO_SYSTEM_INSTRUCTION_MODELS and (model or "").strip() not in _NO_SYSTEM_INSTRUCTION_MODELS and not m.startswith("gemma-")


def _is_system_instruction_unsupported(exc: Exception) -> bool:
    if isinstance(exc, errors.APIError):
        status = getattr(exc, "code", None)
        msg = str(getattr(exc, "message", "") or getattr(exc, "status", "") or exc).lower()
    elif isinstance(exc, ProviderError):
        status = exc.status
        msg = str(exc).lower()
    else:
        status = getattr(exc, "code", getattr(exc, "status", None))
        msg = str(exc).lower()
        if status is None and ("400" in msg or "invalid_argument" in msg):
            status = 400
    if status != 400:
        return False
    return (
        "developer instruction is not enabled" in msg
        or ("system_instruction" in msg and any(w in msg for w in ("not enabled", "not supported", "unsupported", "invalid", "unknown", "cannot")))
        or ("system instruction" in msg and any(w in msg for w in ("not enabled", "not supported", "unsupported", "invalid", "unknown", "cannot")))
    )


def _inline_system_into_contents(contents: Any, system: str) -> Any:
    """Prepend system instructions onto the first user turn when a model rejects system_instruction."""
    clean = (system or "").strip()
    if not clean:
        return contents
    banner = f"[System Instructions]\n{clean}\n\n"
    if isinstance(contents, str):
        return banner + contents
    if isinstance(contents, list) and all(hasattr(c, "role") and hasattr(c, "parts") for c in contents):
        out = list(contents)
        for idx, c in enumerate(out):
            if getattr(c, "role", None) == "user":
                parts = list(getattr(c, "parts", None) or [])
                if parts and getattr(parts[0], "text", None) is not None:
                    first = parts[0]
                    kwargs = {"text": banner + first.text}
                    if getattr(first, "thought", None) is not None:
                        kwargs["thought"] = first.thought
                    parts[0] = types.Part(**kwargs)
                else:
                    parts.insert(0, types.Part(text=banner.rstrip()))
                out[idx] = types.Content(role="user", parts=parts)
                return out
        return [types.Content(role="user", parts=[types.Part(text=f"[System Instructions]\n{clean}")]), *out]
    if isinstance(contents, list):
        return [f"[System Instructions]\n{clean}", *contents]
    return contents


def _thinking(model: str, effort: str) -> types.ThinkingConfig | None:
    if model in _NO_LEVEL:
        return None
    return types.ThinkingConfig(include_thoughts=effort != "low", thinking_level=_LEVELS.get(effort, types.ThinkingLevel.MEDIUM))


EMBED_DIM = 256
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
GEMINI_API_VERSION = "v1beta"
GEMINI_REQUEST_TIMEOUT_MS = 25_000
MODELS_CACHE_TTL_S = 60.0
_BATCH = 100
_SKIP = re.compile(r"tts|image|audio|live|embedding|exp|vision|learnlm|gemma|aqa|robotics|computer-use|transcribe|preview")

# Always excluded from interactive chat pickers: media/voice/embedding/deprecated-preview endpoints.
_ALWAYS_EXCLUDE_CHAT = re.compile(
    r"(?:^|[-_])(?:live|tts|transcribe|image|embedding|learnlm|robotics|computer-use|vision|aqa|imagen|veo|exp)(?:$|[-_0-9])"
    r"|^(?:nano-banana|gemini-omni|genie-|aqa|imagen|veo|antigravity-preview)",
    re.I,
)
# Paid-only or deprecated models excluded when gemini_free_tier_only=True.
_FREE_TIER_EXCLUDE = re.compile(
    r"^(?:gemini-4-(?:carbon|neon|argon)(?:\b|$)|gemini-3\.1-pro(?:\b|$)|gemini-2\.5-pro(?:\b|$)|gemini-2\.5-flash$)",
    re.I,
)
_FREE_TIER_ORDER = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
)


def _version_key(name: str) -> tuple[float, int]:
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name) or re.search(r"-(\d+(?:\.\d+)?)(?:-|$)", name)
    return (float(m.group(1)) if m else 0.0, 0 if "preview" in name else 1)


def _chat_rank_key(name: str) -> tuple[Any, ...]:
    n = _norm_model(name)
    for idx, preferred in enumerate(_FREE_TIER_ORDER):
        if n == preferred:
            return (0, idx, 0.0, 0, n)
    if "gemini" in n and "flash" in n and not _SKIP.search(n.replace("preview", "")):
        return (1, 0, -_version_key(n)[0], 1 if "lite" in n else 0, 1 if "preview" in n else 0, n)
    if "gemini" in n and "flash" in n:
        return (1, 1, -_version_key(n)[0], 1 if "lite" in n else 0, 1 if "preview" in n else 0, n)
    if not n.startswith("gemma-"):
        return (2, 0, -_version_key(n)[0], 0, 1 if "preview" in n else 0, n)
    return (3, 0, -_version_key(n)[0], 0, 0, n)


def _retry_after(msg: str) -> float | None:
    m = re.search(r"retry in ([\d.]+)\s*(ms|s)", msg, re.I)
    if not m:
        return None
    v = float(m.group(1))
    return v / 1000 if m.group(2).lower() == "ms" else v


def _usage(r: Any) -> dict[str, int]:
    m = getattr(r, "usage_metadata", None)
    if m is None:
        return usage_of()
    out = (m.candidates_token_count or 0) + (getattr(m, "thoughts_token_count", 0) or 0)
    return usage_of(m.prompt_token_count, out, getattr(m, "cached_content_token_count", 0))


def _declarations(tools: list[dict[str, Any]]) -> list[types.FunctionDeclaration]:
    return [types.FunctionDeclaration(name=t["name"], description=t["description"], parameters_json_schema=t["parameters"]) for t in tools]


def _err(e: Exception) -> ProviderError:
    if isinstance(e, errors.APIError):
        msg = str(e.message or e.status or "")
        if e.code == 429:
            everything = f"{msg} {e.details}"
            limit = re.search(r"limit:\s*(\d+)", everything, re.I)
            is_zero = (limit and int(limit.group(1)) == 0) or "billing" in everything.lower() or "free tier is not available" in everything.lower()
            if is_zero:
                return ProviderError("Quota reached (limit 0 — billing/paid tier required).", 429, None)
            period = "per day" if "PerDay" in everything else "per minute" if "PerMinute" in everything else ""
            quota = f" (limit {limit.group(1)} requests{' ' + period if period else ''})" if limit else ""
            daily = " The daily free quota resets at midnight Pacific time." if period == "per day" else ""
            return ProviderError(f"Quota reached{quota}.{daily}", 429, _retry_after(everything))
        return ProviderError(msg or f"error {e.code}", e.code)
    if is_network_error(e):  # dropped connection, stale keep-alive, timeout, DNS: worth retrying
        return ProviderError(f"connection problem ({type(e).__name__}: {e})", NETWORK_ERROR)
    return ProviderError(f"{type(e).__name__}: {e}")


class GeminiProvider(Provider):
    id = "gemini"

    def __init__(self, api_key: str, *, free_tier_only: bool = True) -> None:
        self.free_tier_only = free_tier_only
        self._models_raw_cache: list[Any] | None = None
        self._models_raw_at: float = 0.0
        http_cls = getattr(types, "HttpOptions", None)
        if http_cls is not None:
            retry_cls = getattr(types, "HttpRetryOptions", None)
            opts_kw: dict[str, Any] = {
                "base_url": GEMINI_BASE_URL,
                "api_version": GEMINI_API_VERSION,
                "timeout": GEMINI_REQUEST_TIMEOUT_MS,
            }
            if retry_cls is not None:
                opts_kw["retry_options"] = retry_cls(attempts=1, http_status_codes=[])
            self.client = genai.Client(api_key=api_key, vertexai=False, http_options=http_cls(**opts_kw))
        else:
            self.client = genai.Client(api_key=api_key)

    @staticmethod
    def is_excluded_chat_model(name: str, *, free_tier_only: bool = True) -> bool:
        n = _norm_model(name)
        if not n or _ALWAYS_EXCLUDE_CHAT.search(n):
            return True
        if free_tier_only:
            if _FREE_TIER_EXCLUDE.search(n):
                return True
            if n.startswith("gemini-2.5-flash-") and not n.startswith("gemini-2.5-flash-lite"):
                return True
        return False

    @classmethod
    def is_allowed_chat_model(cls, name: str, *, free_tier_only: bool = True, allow_gemma: bool = False) -> bool:
        n = _norm_model(name)
        if cls.is_excluded_chat_model(n, free_tier_only=free_tier_only):
            return False
        if free_tier_only and not allow_gemma and n.startswith("gemma-"):
            return False
        return True

    @classmethod
    def filter_chat_models(cls, models: list[dict[str, Any]], *, free_tier_only: bool = True) -> list[dict[str, Any]]:
        eligible = [m for m in models if not cls.is_excluded_chat_model(m["name"], free_tier_only=free_tier_only)]
        if free_tier_only:
            non_gemma = [m for m in eligible if not _norm_model(m["name"]).startswith("gemma-")]
            if non_gemma:
                eligible = non_gemma
        return sorted(eligible, key=lambda m: _chat_rank_key(m["name"]))

    async def list_models(self, *, free_tier_only: bool | None = None, force_refresh: bool = False) -> list[dict[str, Any]]:
        raw = getattr(self, "_models_raw_cache", None)
        cached_at = getattr(self, "_models_raw_at", 0.0)
        if force_refresh or raw is None or (time.monotonic() - cached_at) >= MODELS_CACHE_TTL_S:
            try:
                raw = await asyncio.to_thread(lambda: list(self.client.models.list()))
            except Exception as e:  # noqa: BLE001
                raise _err(e) from e
            self._models_raw_cache = raw
            self._models_raw_at = time.monotonic()
        fto = self.free_tier_only if free_tier_only is None else free_tier_only
        chats: list[dict[str, Any]] = []
        embeds: list[dict[str, Any]] = []
        for m in raw:
            name = (m.name or "").removeprefix("models/")
            actions = list(m.supported_actions or [])
            if "embedContent" in actions:
                embeds.append({"name": name, "display_name": m.display_name or name, "kind": "embed"})
            if "generateContent" in actions:
                chats.append({"name": name, "display_name": m.display_name or name, "kind": "chat"})
        return self.filter_chat_models(chats, free_tier_only=fto) + sorted(embeds, key=lambda x: x["name"])

    async def stream_chat(self, model: str, system: str, history: list[tuple[str, str]]) -> AsyncIterator[str]:
        static, dynamic = split_system(system)
        base_contents = [types.Content(role=r, parts=[types.Part(text=t)]) for r, t in with_context(history, dynamic)]
        inline = bool(static) and not _supports_system_instruction(model)
        retried_inline = False
        while True:
            req_contents = _inline_system_into_contents(base_contents, static) if inline else base_contents
            config = types.GenerateContentConfig(system_instruction=None if inline else (static or None), temperature=0.7)
            yielded = False
            try:
                stream = await self.client.aio.models.generate_content_stream(model=model, contents=req_contents, config=config)
                last = None
                async for chunk in stream:
                    last = chunk
                    if chunk.text:
                        yielded = True
                        yield chunk.text
                if last is not None:
                    self._usage(model, _usage(last))
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if not yielded and not inline and not retried_inline and static and _is_system_instruction_unsupported(e):
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(model)
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(_norm_model(model))
                    log.info("gemini: model %s does not support system_instruction; retrying inline", model)
                    inline = True
                    retried_inline = True
                    continue
                raise _err(e) from e

    async def generate_json(self, model: str, prompt: str, schema: dict[str, Any], system: str = "") -> Any:
        # The schema is enforced by Gemini itself (guaranteed JSON); background jobs think as little as possible.
        inline = bool(system) and not _supports_system_instruction(model)
        retried_inline = False
        while True:
            req_prompt = _inline_system_into_contents(prompt, system) if (inline and system) else prompt
            config = types.GenerateContentConfig(
                system_instruction=None if inline else (system or None),
                response_mime_type="application/json",
                response_json_schema=schema,
                temperature=0.1,
                thinking_config=_thinking(model, "low"),
            )
            try:
                r = await self.client.aio.models.generate_content(model=model, contents=req_prompt, config=config)
            except Exception as e:  # noqa: BLE001
                if not inline and not retried_inline and _is_system_instruction_unsupported(e):
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(model)
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(_norm_model(model))
                    log.info("gemini: model %s does not support system_instruction; retrying inline", model)
                    inline = True
                    retried_inline = True
                    continue
                err = _err(e)
                if not (config.thinking_config and rejects(err, "think")):
                    raise err from e
                _NO_LEVEL.add(model)
                config.thinking_config = None
                try:
                    r = await self.client.aio.models.generate_content(model=model, contents=req_prompt, config=config)
                except Exception as e2:  # noqa: BLE001
                    if not inline and not retried_inline and _is_system_instruction_unsupported(e2):
                        _NO_SYSTEM_INSTRUCTION_MODELS.add(model)
                        _NO_SYSTEM_INSTRUCTION_MODELS.add(_norm_model(model))
                        log.info("gemini: model %s does not support system_instruction; retrying inline", model)
                        inline = True
                        retried_inline = True
                        continue
                    raise _err(e2) from e2
            self._usage(model, _usage(r))
            return parse_json_loose(r.text or "")

    async def embed(self, model: str, texts: list[str], task: str) -> list[list[float]]:
        out: list[list[float]] = []
        config = types.EmbedContentConfig(task_type=task, output_dimensionality=EMBED_DIM)
        for i in range(0, len(texts), _BATCH):
            batch = texts[i : i + _BATCH]
            try:
                r = await self.client.aio.models.embed_content(model=model, contents=batch, config=config)
                vectors = [list(x.values or []) for x in (r.embeddings or [])]
                if len(vectors) != len(batch):
                    # Some models (e.g. gemini-embedding-2) treat a list as one multi-part input and
                    # return a single vector, so embed each text on its own.
                    vectors = []
                    for text in batch:
                        one = await self.client.aio.models.embed_content(model=model, contents=text, config=config)
                        vectors.append(list((one.embeddings or [None])[0].values or []))
            except Exception as e:  # noqa: BLE001
                raise _err(e) from e
            out.extend(vectors)
        return out

    @classmethod
    def pick_chat(cls, models: list[dict[str, Any]], free_tier_only: bool = True) -> str:
        ranked = cls.filter_chat_models([m for m in models if m.get("kind") == "chat"], free_tier_only=free_tier_only)
        return ranked[0]["name"] if ranked else ""

    @classmethod
    def pick_utility(cls, models: list[dict[str, Any]], chat_model: str, free_tier_only: bool = True) -> str:
        ranked = cls.filter_chat_models([m for m in models if m.get("kind") == "chat"], free_tier_only=free_tier_only)
        lites = [m["name"] for m in ranked if "flash-lite" in _norm_model(m["name"])]
        if lites:
            return lites[0]
        return chat_model if (not chat_model or cls.is_allowed_chat_model(chat_model, free_tier_only=free_tier_only)) else (ranked[0]["name"] if ranked else chat_model)

    @staticmethod
    def pick_embed(models: list[dict[str, Any]]) -> str:
        pool = [m["name"] for m in models if m["kind"] == "embed"]
        stable = [n for n in pool if "gemini-embedding" in n and "preview" not in n]
        preferred = stable or [n for n in pool if "gemini-embedding" in n]
        return max(preferred, key=_version_key) if preferred else (pool[0] if pool else "")

    @classmethod
    def fallbacks(cls, models: list[dict[str, Any]], primary: str, free_tier_only: bool = True) -> list[str]:
        ranked = [
            m["name"] for m in cls.filter_chat_models([m for m in models if m.get("kind") == "chat"], free_tier_only=free_tier_only)
            if m["name"] != primary
        ]
        # Free-tier quota is per model, and the lite models have the most of it: always end on one.
        full = [n for n in ranked if "lite" not in _norm_model(n)][:3]
        lite = [n for n in ranked if "lite" in _norm_model(n)][:2]
        return list(dict.fromkeys(full + lite))

    @classmethod
    def pick_advisor(cls, models: list[dict[str, Any]], chat_model: str, free_tier_only: bool = True) -> str:
        ranked = [m["name"] for m in cls.filter_chat_models([m for m in models if m.get("kind") == "chat"], free_tier_only=free_tier_only)]
        if not free_tier_only:
            pros = [n for n in ranked if any(tok in _norm_model(n) for tok in ("pro", "carbon", "neon", "argon"))]
            if pros:
                return pros[0]
        return ranked[0] if ranked else chat_model

    def tool_session(self, system: str, history: list[tuple[str, str]], tools: list[dict[str, Any]]) -> ToolSession:
        return _GeminiTools(self, system, history, tools)

    async def describe_image(self, model: str, prompt: str, png: bytes, system: str = "") -> str:
        parts = [types.Part.from_bytes(data=png, mime_type="image/jpeg"), prompt]
        inline = bool(system) and not _supports_system_instruction(model)
        retried_inline = False
        while True:
            req_contents = _inline_system_into_contents(parts, system) if (inline and system) else parts
            cfg = types.GenerateContentConfig(system_instruction=system) if (system and not inline) else None
            try:
                if cfg is not None:
                    r = await self.client.aio.models.generate_content(model=model, contents=req_contents, config=cfg)
                else:
                    r = await self.client.aio.models.generate_content(model=model, contents=req_contents)
                return r.text or ""
            except Exception as e:  # noqa: BLE001
                if not inline and not retried_inline and _is_system_instruction_unsupported(e):
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(model)
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(_norm_model(model))
                    log.info("gemini: model %s does not support system_instruction; retrying inline", model)
                    inline = True
                    retried_inline = True
                    continue
                raise _err(e) from e


class _GeminiTools(ToolSession):
    def __init__(self, provider: GeminiProvider, system: str, history: list[tuple[str, str]], tools: list[dict[str, Any]]) -> None:
        self.p = provider
        self.client = provider.client
        static, dynamic = split_system(system)
        self.static_system = static
        # The fixed instructions and tools come first and stay identical between requests, so Gemini's
        # implicit cache can reuse them; what changes rides at the end, in the latest user turn.
        self.contents = [types.Content(role=r, parts=[types.Part(text=t)]) for r, t in with_context(history, dynamic)]
        self.declarations = _declarations(tools)
        self.config = types.GenerateContentConfig(
            system_instruction=static or None,
            temperature=0.4,
            tools=[types.Tool(function_declarations=self.declarations)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

    def add_tools(self, tools: list[dict[str, Any]]) -> None:
        have = {d.name for d in self.declarations}
        self.declarations += _declarations([t for t in tools if t["name"] not in have])
        self.config.tools = [types.Tool(function_declarations=self.declarations)]

    def trim_results(self, keep: int) -> int:
        import json

        responses = [p for c in self.contents if c.role == "user" for p in (c.parts or []) if p.function_response is not None]
        shrunk = 0
        for part in responses[:-keep] if keep else responses:
            raw = json.dumps(part.function_response.response or {}, ensure_ascii=False, default=str)
            small = stub(raw)
            if small != raw:
                part.function_response.response = json.loads(small)
                shrunk += 1
        return shrunk

    async def step(self, model: str) -> Step:
        inline = bool(self.static_system) and not _supports_system_instruction(model)
        retried_inline = False
        while True:
            self.config.thinking_config = _thinking(model, self.effort)
            self.config.system_instruction = None if inline else (self.static_system or None)
            req_contents = _inline_system_into_contents(self.contents, self.static_system) if inline else self.contents
            try:
                r = await self.client.aio.models.generate_content(model=model, contents=req_contents, config=self.config)
                break
            except Exception as e:  # noqa: BLE001
                if not inline and not retried_inline and _is_system_instruction_unsupported(e):
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(model)
                    _NO_SYSTEM_INSTRUCTION_MODELS.add(_norm_model(model))
                    log.info("gemini: model %s does not support system_instruction; retrying inline", model)
                    inline = True
                    retried_inline = True
                    continue
                err = _err(e)
                if not (self.config.thinking_config and rejects(err, "think")):
                    raise err from e
                _NO_LEVEL.add(model)  # this model doesn't take a thinking level: carry on without one
                self.config.thinking_config = None
                try:
                    r = await self.client.aio.models.generate_content(model=model, contents=req_contents, config=self.config)
                    break
                except Exception as e2:  # noqa: BLE001
                    if not inline and not retried_inline and _is_system_instruction_unsupported(e2):
                        _NO_SYSTEM_INSTRUCTION_MODELS.add(model)
                        _NO_SYSTEM_INSTRUCTION_MODELS.add(_norm_model(model))
                        log.info("gemini: model %s does not support system_instruction; retrying inline", model)
                        inline = True
                        retried_inline = True
                        continue
                    raise _err(e2) from e2
        self.p._usage(model, _usage(r))
        if not r.candidates or r.candidates[0].content is None:
            reason = getattr(r.prompt_feedback, "block_reason", None) if r.prompt_feedback else None
            raise ProviderError(f"The model returned no answer{f' (blocked: {reason})' if reason else ''}.")
        content = r.candidates[0].content
        self.contents.append(content)  # as-is, so thought signatures are preserved
        calls = [
            ToolCall(id=fc.id or f"call{i}", name=fc.name or "", args=dict(fc.args or {}))
            for i, fc in enumerate(r.function_calls or [])
        ]
        text = "" if calls else "".join(p.text for p in (content.parts or []) if p.text and not getattr(p, "thought", False))
        thought = " ".join(p.text for p in (content.parts or []) if p.text and getattr(p, "thought", False)).strip()
        return Step(text=text, calls=calls, thought=thought)

    def add_results(self, results: list[tuple[ToolCall, dict[str, Any]]]) -> None:
        parts = []
        for call, result in results:
            part = types.Part.from_function_response(name=call.name, response=result)
            if part.function_response is not None and not call.id.startswith("call"):
                part.function_response.id = call.id
            parts.append(part)
        self.contents.append(types.Content(role="user", parts=parts))
