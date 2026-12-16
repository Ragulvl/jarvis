"""Provider-agnostic access to the user's chosen AI: chat streaming, structured JSON, embeddings.

Switching is automatic. Busy or rate-limited models (429 / 5xx) are put on a cooldown and the next
candidate is tried immediately; a model whose daily quota is used up is skipped until the quota resets
(remembered across restarts); a model the provider no longer offers is skipped. When every model of the
chosen provider is out, the local gateway (if installed) answers instead. The user is told which model
answered.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from .providers import PRESETS, Provider, ProviderError, make_provider, provider_class
from .providers.base import NETWORK_ERROR, NO_REPLY, Step, ToolCall, tools_unsupported
from . import gateway
from .settings import KEY_REBIND_S, SettingsStore, redact_key  # noqa: F401 - KEY_REBIND_S re-exported for the settings-save flow
from .usage import QuotaTracker, next_reset

log = logging.getLogger("jarvis.llm")

T = TypeVar("T")
_COOLDOWN_S = 120.0
_MAX_COOLDOWN_S = 1800.0
# A busy model is retried inside the same reply (honoring the server's Retry-After, or a short
# doubling wait) before JARVIS moves to the next candidate. The 120 s -> 1800 s exponential backoff
# above is the cross-request cooldown: how long a model that keeps failing is avoided for.
_RETRY_TRIES = 2
_RETRY_BASE_S = 1.0
_RETRY_MAX_S = 30.0
FIRST_RESPONSE_TIMEOUT_S = 30.0
MODELS_CACHE_TTL_S = 60.0
_GONE_S = 6 * 3600.0  # a model the provider says doesn't exist (any more) is skipped this long
_GONE = re.compile(r"not found|not supported|isn't supported|is not available|no longer available|deprecated|unknown model|"
                   r"does not exist|decommissioned", re.I)
MORE_TOOLS = "more_tools"  # the tool-search tool (toolsearch.py); handled here, inside the agent loop
TRIM_AFTER_ROUNDS = 4
KEEP_RESULTS = 4  # overloaded models can hang for minutes before admitting it


class LLMNotConfigured(Exception):
    """No provider key / model has been set up yet."""


class LLMError(Exception):
    """The provider returned an error; the message is the real reason."""


class ToolsUnsupported(LLMError):
    """The selected model cannot call tools; chat still works without actions."""


class AgentIncomplete(LLMError):
    """Tools ran, but the model could not produce its final reply afterwards."""


async def _timed(aw: Awaitable[T], seconds: float = FIRST_RESPONSE_TIMEOUT_S) -> T:
    try:
        return await asyncio.wait_for(aw, seconds)
    except asyncio.TimeoutError as e:
        raise ProviderError(f"no reply within {seconds:.0f}s", NO_REPLY) from e


def describe(e: ProviderError, provider: str, model: str | None) -> LLMError:
    name = PRESETS.get(provider, {}).get("name", provider)
    where = f"{name}{f' ({model})' if model else ''}"
    if e.status == 429:
        wait = f" Try again in about {max(1, round(e.retry_after))}s." if e.retry_after else " Try again shortly."
        return LLMError(f"{where}: {e}{wait}")
    if e.status == NETWORK_ERROR:
        return LLMError(f"{where}: the connection dropped before an answer arrived ({e}). Please try again; your internet connection may be unstable.")
    if e.status == NO_REPLY:
        return LLMError(f"{where} sent {e}, so I stopped waiting. Your internet connection or the model is slow right now; try again in a moment.")
    if e.status in (500, 502, 503, 504, 529):
        return LLMError(f"{where} is overloaded right now (error {e.status}). Try again in a moment.")
    if e.status == 401:
        return LLMError(f"{where} rejected the API key: {e}")
    if e.status == 403:
        return LLMError(f"{where} refused the request (403): {e}")
    return LLMError(f"{where}: {e}" + (f" (HTTP {e.status})" if e.status else ""))


class LLM:
    def __init__(self, settings: SettingsStore) -> None:
        self.settings = settings
        self._provider: Provider | None = None
        self._signature: tuple[str, str, str] | None = None
        self._models_cache: list[dict[str, Any]] | None = None
        self._models_retry_at = 0.0
        self._cooldown: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._backup: tuple[tuple[str, str], Provider, str] | None = None
        self._backup_retry_at = 0.0
        self._told: dict[tuple[str, str], float] = {}
        self._extra_providers: dict[str, tuple[tuple[str, str], Provider]] = {}
        self._extra_models: dict[str, tuple[list[dict[str, Any]], float]] = {}
        self._models_ttl_cache: dict[tuple[str, str, str], tuple[list[dict[str, Any]], float]] = {}
        self._models_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._provider_cooldown: dict[str, tuple[float, str]] = {}
        self.usage: QuotaTracker | None = None  # set by the app once the database is open

    # ---------- configuration ----------

    @property
    def provider_id(self) -> str:
        return self.settings.provider

    def _make(self, pid: str, key: str, base: str) -> Provider:
        if pid == "gemini":
            fto = bool(self.settings.get("gemini_free_tier_only")) if hasattr(self, "settings") else True
            return make_provider(pid, key, base, free_tier_only=fto)
        return make_provider(pid, key, base)

    def provider(self) -> Provider:
        pid = self.provider_id
        key = self.settings.api_key(pid)
        base = self.settings.provider_cfg(pid)["base_url"]
        if PRESETS[pid]["needs_key"] and not key:
            raise LLMNotConfigured(f"No API key is set for {PRESETS[pid]['name']}. Add it in Settings.")
        fto = bool(self.settings.get("gemini_free_tier_only")) if pid == "gemini" else True
        sig = (pid, key, f"{base}|fto={int(fto)}" if pid == "gemini" else base)
        if sig != self._signature or self._provider is None:
            old = self._provider
            try:
                self._provider = self._make(pid, key, base)
            except ProviderError as e:
                raise LLMNotConfigured(str(e)) from e
            self._provider.on_usage = self._tokens
            self._signature = sig
            self._models_cache = None
            self._models_retry_at = 0.0
            self._cooldown.clear()
            if old is not None:
                try:
                    asyncio.get_running_loop().create_task(old.aclose())
                except RuntimeError:
                    pass
        return self._provider

    @property
    def chat_model(self) -> str:
        m = self.settings.provider_cfg()["chat_model"]
        if not m:
            raise LLMNotConfigured("No chat model is selected. Choose one in Settings.")
        return m

    _CLOUD_AUX_FALLBACK = ("gemini", "openai", "openrouter")
    _DEFAULT_CLOUD_EMBEDS = {"openai": "text-embedding-3-small"}

    def _usable_aux_candidate(self, cand: str) -> bool:
        if cand not in PRESETS:
            return False
        if not PRESETS[cand]["needs_key"]:
            base = (self.settings.provider_cfg(cand).get("base_url") or PRESETS[cand]["base_url"] or "").strip()
            return bool(base)
        return bool(self.settings.api_key(cand))

    def resolve_embed_provider(self) -> tuple[str, str] | None:
        """Resolve (provider_id, embed_model_or_empty_to_discover) for semantic memory, or None if keyword-only."""
        pid = self.provider_id
        if PRESETS[pid]["embeddings"]:
            m = self.settings.provider_cfg(pid)["embed_model"]
            if m:
                return pid, m
        pref = str(self.settings.get("embed_provider") or "").strip().lower()
        cands: list[str] = []
        if pref and pref in PRESETS and PRESETS[pref]["embeddings"]:
            cands.append(pref)
        elif pid == "kiro":
            cands.extend(self._CLOUD_AUX_FALLBACK)
        for cand in cands:
            if not self._usable_aux_candidate(cand):
                continue
            model = self.settings.provider_cfg(cand).get("embed_model") or self._DEFAULT_CLOUD_EMBEDS.get(cand, "")
            return cand, model
        return None

    @property
    def embed_model(self) -> str:
        """Configured or resolved embedding model, or empty when keyword search applies."""
        resolved = self.resolve_embed_provider()
        return resolved[1] if resolved else self.settings.provider_cfg()["embed_model"]

    @property
    def can_embed(self) -> bool:
        return self.resolve_embed_provider() is not None

    def provider_for(self, pid: str | None = None) -> Provider:
        """Return an active Provider instance for `pid` without changing saved default provider."""
        target = pid or self.provider_id
        if target == self.provider_id:
            return self.provider()
        key = self.settings.api_key(target)
        base = self.settings.provider_cfg(target)["base_url"]
        if PRESETS[target]["needs_key"] and not key:
            raise LLMNotConfigured(f"No API key is set for {PRESETS[target]['name']}. Add it in Settings.")
        extras = getattr(self, "_extra_providers", None)
        if extras is None:
            extras = self._extra_providers = {}
        fto = bool(self.settings.get("gemini_free_tier_only")) if target == "gemini" else True
        sig = (key, f"{base}|fto={int(fto)}" if target == "gemini" else base)
        cached = extras.get(target)
        if cached is not None and cached[0] == sig:
            return cached[1]
        if cached is not None:
            old = cached[1]
            try:
                asyncio.get_running_loop().create_task(old.aclose())
            except RuntimeError:
                pass
        try:
            prov = self._make(target, key, base)
        except ProviderError as e:
            raise LLMNotConfigured(str(e)) from e
        prov.on_usage = self._tokens
        extras[target] = (sig, prov)
        return prov

    def chat_model_for(self, pid: str | None = None) -> str:
        target = pid or self.provider_id
        if target == self.provider_id:
            return self.chat_model
        m = self.settings.provider_cfg(target)["chat_model"]
        if not m:
            raise LLMNotConfigured(f"No chat model is selected for {PRESETS.get(target, {}).get('name', target)}.")
        return m

    def is_provider_ready(self, pid: str | None = None) -> bool:
        target = pid or self.provider_id
        if target == self.provider_id:
            return self.ready
        if target not in PRESETS or target == "kiro":
            return False
        has_key = bool(self.settings.api_key(target)) or not PRESETS[target]["needs_key"]
        return has_key and bool(self.settings.provider_cfg(target)["chat_model"])

    def cool_provider(self, pid: str, seconds: float = 60.0, reason: str = "") -> None:
        cd = getattr(self, "_provider_cooldown", None)
        if cd is None:
            cd = self._provider_cooldown = {}
        cd[pid] = (time.monotonic() + max(1.0, seconds), reason)

    def provider_cooling_info(self, pid: str | None = None) -> tuple[int, str]:
        target = pid or self.provider_id
        cd = getattr(self, "_provider_cooldown", {})
        entry = cd.get(target)
        if entry:
            left = entry[0] - time.monotonic()
            if left > 0:
                return (round(left), entry[1] or "cooldown")
        model = self.settings.provider_cfg(target).get("chat_model", "") if hasattr(self, "settings") else ""
        if model:
            st = self.model_state(model)
            if st.get("cooling_s", 0) > 0:
                # Only treat the whole provider as cooling if cached models show no ready fallback left.
                models = (self._models_cache if target == self.provider_id else getattr(self, "_extra_models", {}).get(target, ([], 0.0))[0]) or []
                if not models:
                    for sig_k, (cached_m, _) in (getattr(self, "_models_ttl_cache", {}) or {}).items():
                        if sig_k and sig_k[0] == target and cached_m:
                            models = cached_m
                            break
                cls = provider_class(target) if target in PRESETS else None
                fto_kw = {"free_tier_only": bool(self.settings.get("gemini_free_tier_only"))} if target == "gemini" else {}
                fb = cls.fallbacks(models, model, **fto_kw) if (cls and models) else []
                if not any(self.model_state(n).get("cooling_s", 0) == 0 for n in [model, *fb]):
                    return (int(st["cooling_s"]), "overloaded / cooldown")
        return (0, "")

    @property
    def ready(self) -> bool:
        pid = self.provider_id
        has_key = bool(self.settings.api_key(pid)) or not PRESETS[pid]["needs_key"]
        return has_key and bool(self.settings.provider_cfg(pid)["chat_model"])

    # ---------- models ----------

    async def validate_key(self, provider_id: str | None = None, api_key: str | None = None,
                           base_url: str | None = None) -> dict[str, Any]:
        """A cheap connectivity check (the models list) of a provider/key/URL before it is saved
        (Requirement 14.5). Never raises: the outcome is {ok, error, status, models}. The key's last
        four characters are the only part that can reach the error or the log."""
        pid = provider_id or self.provider_id
        key = api_key if api_key is not None else self.settings.api_key(pid)
        base = base_url if base_url is not None else self.settings.provider_cfg(pid)["base_url"]
        try:
            p = make_provider(pid, key, base)
        except ProviderError as e:
            return {"ok": False, "error": str(e), "status": 400, "models": 0}
        try:
            out = await p.validate_key()
        finally:
            await p.aclose()
        if key and out.get("error"):
            # a provider sometimes echoes the key back inside its error message
            out["error"] = out["error"].replace(key, redact_key(key))
            log.warning("provider key check failed", extra={"fields": {"provider": pid, "key": redact_key(key),
                                                                      "error": out["error"][:200]}})
        return out

    async def list_models(
        self,
        provider_id: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Models for the current provider (cached 60s), or for a candidate provider/key/URL being validated."""
        candidate_creds = api_key is not None or base_url is not None
        if candidate_creds:
            pid = provider_id or self.provider_id
            p = self._make(
                pid,
                api_key if api_key is not None else self.settings.api_key(pid),
                base_url if base_url is not None else self.settings.provider_cfg(pid)["base_url"],
            )
            try:
                return await p.list_models(force_refresh=True) if pid == "gemini" else await p.list_models()
            except ProviderError as e:
                raise describe(e, pid, None) from e
            finally:
                await p.aclose()

        pid = provider_id or self.provider_id
        ttl_cache = getattr(self, "_models_ttl_cache", None)
        if ttl_cache is None:
            ttl_cache = self._models_ttl_cache = {}
        locks = getattr(self, "_models_locks", None)
        if locks is None:
            locks = self._models_locks = {}

        if hasattr(self, "settings"):
            key = self.settings.api_key(pid)
            base = self.settings.provider_cfg(pid)["base_url"]
            fto = bool(self.settings.get("gemini_free_tier_only")) if pid == "gemini" else True
            sig = (pid, key, f"{base}|fto={int(fto)}" if pid == "gemini" else base)
        else:
            sig = (pid, "", "")

        if not force_refresh and sig in ttl_cache:
            cached, cached_at = ttl_cache[sig]
            if (time.monotonic() - cached_at) < MODELS_CACHE_TTL_S:
                if pid == "gemini":
                    self.reconcile_gemini_chat_model(cached)
                return [dict(m) for m in cached]

        lock = locks.setdefault(sig, asyncio.Lock())
        async with lock:
            if not force_refresh and sig in ttl_cache:
                cached, cached_at = ttl_cache[sig]
                if (time.monotonic() - cached_at) < MODELS_CACHE_TTL_S:
                    if pid == "gemini":
                        self.reconcile_gemini_chat_model(cached)
                    return [dict(m) for m in cached]

            if provider_id is not None and provider_id != self.provider_id:
                p = self.provider_for(pid)
            else:
                p = self.provider()
            try:
                if force_refresh and getattr(p, "id", None) == "gemini":
                    models = await p.list_models(force_refresh=True)
                else:
                    models = await p.list_models()
            except ProviderError as e:
                raise describe(e, pid, None) from e

            ttl_cache[sig] = (list(models), time.monotonic())
            if pid == self.provider_id:
                self._models_cache = models
            else:
                extra = getattr(self, "_extra_models", None)
                if extra is None:
                    extra = self._extra_models = {}
                extra[pid] = (models, time.monotonic())
            if pid == "gemini":
                self.reconcile_gemini_chat_model(models)
            return [dict(m) for m in models]

    def invalidate_models_cache(self, provider_id: str | None = None) -> None:
        if provider_id is None or provider_id == self.provider_id:
            self._models_cache = None
            self._models_retry_at = 0.0
            if self._provider is not None and hasattr(self._provider, "_models_raw_cache"):
                self._provider._models_raw_cache = None
                self._provider._models_raw_at = 0.0
            self._provider = None
            self._signature = None
        ttl_cache = getattr(self, "_models_ttl_cache", None)
        if ttl_cache is not None:
            for k in list(ttl_cache):
                if provider_id is None or k[0] == provider_id:
                    ttl_cache.pop(k, None)
        extra = getattr(self, "_extra_models", None)
        if extra is not None:
            if provider_id is None:
                extra.clear()
            else:
                extra.pop(provider_id, None)
        ep = getattr(self, "_extra_providers", None)
        if ep is not None:
            if provider_id is None:
                ep.clear()
            else:
                ep.pop(provider_id, None)

    def reconcile_gemini_chat_model(self, models: list[dict[str, Any]]) -> str | None:
        """Migrate an excluded/deprecated saved Gemini chat_model onto the top working ranked model."""
        if not hasattr(self, "settings") or not models:
            return None
        from .providers.gemini import GeminiProvider

        fto = bool(self.settings.get("gemini_free_tier_only"))
        chat_models = [m for m in models if m.get("kind") == "chat"]
        if not chat_models:
            return None
        saved = str(self.settings.provider_cfg("gemini").get("chat_model") or "").strip()
        live_names = {m["name"] for m in chat_models}
        best = GeminiProvider.pick_chat(models, free_tier_only=fto)
        if not best:
            return None
        if saved and GeminiProvider.is_allowed_chat_model(saved, free_tier_only=fto) and saved in live_names:
            return saved
        if saved != best:
            log.info("gemini: migrated incompatible saved chat_model '%s' -> '%s'", saved or "(unset)", best)
            self.settings.set_provider_cfg("gemini", chat_model=best)
        return best

    def default_models(self, provider_id: str, models: list[dict[str, Any]]) -> dict[str, str]:
        cls = provider_class(provider_id)
        if provider_id == "gemini":
            fto = bool(self.settings.get("gemini_free_tier_only")) if hasattr(self, "settings") else True
            return {
                "chat_model": cls.pick_chat(models, free_tier_only=fto),  # type: ignore[call-arg]
                "embed_model": cls.pick_embed(models),
            }
        return {"chat_model": cls.pick_chat(models), "embed_model": cls.pick_embed(models) if PRESETS[provider_id]["embeddings"] else ""}

    async def _models(self, provider_id: str | None = None) -> list[dict[str, Any]]:
        target = provider_id or self.provider_id
        if target == self.provider_id:
            # A failed fetch (e.g. the gateway was still starting) is retried, not remembered: the list
            # is what the backup models come from, and without it every reply rides on one model.
            if self._models_cache is None and time.monotonic() >= self._models_retry_at:
                try:
                    await self.list_models()
                except LLMError:
                    self._models_retry_at = time.monotonic() + 30.0
            return self._models_cache or []
        extra = getattr(self, "_extra_models", None)
        if extra is None:
            extra = self._extra_models = {}
        cached_models, retry_at = extra.get(target, (None, 0.0))
        if cached_models is None and time.monotonic() >= retry_at:
            try:
                cached_models = await self.list_models(provider_id=target)
                extra[target] = (cached_models, 0.0)
            except (LLMError, LLMNotConfigured):
                extra[target] = (None, time.monotonic() + 30.0)
                return []
        return cached_models or []

    # ---------- fallback ----------

    def model_state(self, name: str) -> dict[str, Any]:
        """Whether JARVIS is avoiding a model right now (it failed recently) and for how long."""
        left = self._usable_at(name) - time.monotonic()
        return {"cooling_s": max(0, round(left)), "recent_failures": self._failures.get(name, 0)}

    def _usable_at(self, name: str) -> float:
        """The monotonic time a model is usable again: a recent failure, or a used-up quota JARVIS remembers."""
        at = self._cooldown.get(name, 0.0)
        if self.usage:
            try:
                until = self.usage.blocked_until(name)
            except Exception:  # noqa: BLE001 - quota bookkeeping must never break a reply
                until = None
            if until:
                at = max(at, time.monotonic() + until - time.time())
        return at

    async def test_model(self, name: str) -> dict[str, Any]:
        """One tiny request to a specific model: does it answer, and how fast."""
        p = self.provider()
        start = time.monotonic()
        try:
            await _timed(p.generate_json(name, 'Reply with {"ok": "yes"}.', {"type": "object", "properties": {"ok": {"type": "string"}},
                                                                             "required": ["ok"]}), 30.0)
        except ProviderError as e:
            if e.transient:
                self._cool(name, e)
            return {"model": name, "ok": False, "error": str(describe(e, self.provider_id, name))}
        self._ok(name)
        return {"model": name, "ok": True, "ms": round((time.monotonic() - start) * 1000)}

    def _available(self, names: list[str]) -> list[str]:
        now = time.monotonic()
        at = {n: self._usable_at(n) for n in names}
        ready = [n for n in names if at[n] <= now]
        # Busy models are still tried last, soonest-available first; ones out for the day or gone are not tried at all
        # while anything else is left (asking them again only costs seconds per reply).
        cooling = sorted((n for n in names if n not in ready and at[n] - now < 3600), key=lambda n: at[n])
        out = ready + cooling
        return out or sorted(names, key=lambda n: at[n])[:1]

    @staticmethod
    def _gone(e: ProviderError) -> bool:
        """The provider doesn't offer this model (any more): skip it rather than fail the reply."""
        return not e.transient and (e.status == 404 or e.status in (400, 403) and bool(_GONE.search(str(e))))

    def _drop(self, model: str, e: ProviderError) -> None:
        log.warning("model unavailable; skipping it", extra={"fields": {"model": model, "error": str(e)[:200]}})
        self._cooldown[model] = time.monotonic() + _GONE_S

    def _retry_wait(self, e: ProviderError, attempt: int, provider_id: str | None = None) -> float | None:
        """Seconds to wait before trying a busy model once more inside the same reply; None to move on.
        The server's Retry-After is honored when present, capped so one reply never blocks for minutes."""
        msg = str(e).lower()
        if e.status == 429 and (
            "limit 0" in msg
            or "limit: 0" in msg
            or "billing" in msg
            or ("quota" in msg and "minute" not in msg)
        ):
            return None  # a zero-limit or used-up daily quota does not come back in seconds; skip to the next model
        if e.status == 503 and (provider_id == "gemini" or "unavailable" in msg or "high demand" in msg):
            return None  # overloaded 503 on Gemini should fail over immediately and cool the model instead of stalling
        if e.status == NETWORK_ERROR or not e.transient or attempt >= _RETRY_TRIES:
            return None
        return min(e.retry_after or _RETRY_BASE_S * 2 ** attempt, _RETRY_MAX_S)

    def _cool(self, model: str, e: ProviderError) -> None:
        """Back off from a busy model; models that keep failing are avoided for longer."""
        if e.status == NETWORK_ERROR:  # the model is fine; the connection was not
            self._cooldown[model] = time.monotonic() + 10.0
            return
        n = self._failures.get(model, 0) + 1
        self._failures[model] = n
        backoff = min(_COOLDOWN_S * 2 ** (n - 1), _MAX_COOLDOWN_S)
        low = str(e).lower()
        is_daily_or_zero = (
            e.status == 429
            and (
                "limit 0" in low
                or "limit: 0" in low
                or "billing" in low
                or ("quota" in low and "minute" not in low)
            )
        )
        if is_daily_or_zero:
            # A zero-quota paid model or used-up daily quota comes back at reset (or later), not in minutes.
            self._cooldown[model] = time.monotonic() + max(next_reset() - time.time(), _MAX_COOLDOWN_S)
        else:
            self._cooldown[model] = time.monotonic() + max(e.retry_after or 0, backoff if not e.retry_after else 0, 5.0)
        if e.status == 429 and self.usage:
            try:
                self.usage.rejected(model, str(e), e.retry_after)
            except Exception:  # noqa: BLE001 - quota bookkeeping must never break a reply
                log.exception("could not record a quota rejection")

    async def backup(self) -> tuple[Provider, str] | None:
        """The local gateway as a backup when every model of the chosen provider is out: started if it isn't running.
        None when the chosen provider is the gateway itself, or it isn't installed or doesn't answer."""
        if self.provider_id == "gateway":
            return None
        cfg = self.settings.provider_cfg("gateway")
        base = (cfg.get("base_url") or PRESETS["gateway"]["base_url"]).strip()
        if time.monotonic() < self._backup_retry_at:
            return None
        if not await gateway.reachable(base):
            # Not running: start it in the background (a cold start takes minutes) and use it from a later reply on.
            if gateway.installed():
                gateway.start_soon(base)
            self._backup_retry_at = time.monotonic() + 60.0
            return None
        sig = (base, self.settings.api_key("gateway"))
        if self._backup is None or self._backup[0] != sig:
            p = make_provider("gateway", sig[1], base)
            try:
                models = await _timed(p.list_models(), 10.0)
            except ProviderError:
                self._backup_retry_at = time.monotonic() + 300.0
                await p.aclose()
                return None
            model = cfg.get("chat_model") or provider_class("gateway").pick_chat(models)
            if not model:
                await p.aclose()
                return None
            p.on_usage = self._tokens
            self._backup = (sig, p, model)
        return self._backup[1], self._backup[2]

    def _switched(self, on_notice: Callable[[str], None] | None, preferred: str, model: str) -> None:
        """Say once in a while (not on every reply) that another model answered, and why."""
        if not on_notice or time.monotonic() < self._told.get((preferred, model), 0.0):
            return
        self._told[(preferred, model)] = time.monotonic() + 3600.0
        until = self.usage.blocked_until(preferred) if self.usage else None
        if until:
            back = time.strftime("%H:%M", time.localtime(until))
            on_notice(f"{preferred} has used up today's quota (back at {back}), so {model} is answering until then.")
        else:
            on_notice(f"{preferred} is busy right now; this reply came from {model}.")

    def _via_backup(self, on_notice: Callable[[str], None] | None, model: str) -> None:
        log.info("answering through the gateway", extra={"fields": {"model": model}})
        if on_notice:
            on_notice(f"Every {PRESETS[self.provider_id]['name']} model is busy or out of quota; this reply came through the "
                      f"local gateway ({model}).")

    async def advise(self, prompt: str, provider_id: str | None = None) -> str | None:
        """Ask the strongest available model (the provider's pick) for a short review; None if it can't answer."""
        pid = provider_id or self.provider_id
        p = self.provider_for(pid) if provider_id else self.provider()
        primary = self.chat_model_for(pid) if provider_id else self.chat_model
        try:
            models = await self._models(pid) if provider_id else await self._models()
            fto_kw = {"free_tier_only": p.free_tier_only} if hasattr(p, "free_tier_only") else {}
            advisor = p.pick_advisor(models, primary, **fto_kw)
        except LLMError:
            advisor = primary
        schema = {"type": "object", "properties": {"on_track": {"type": "boolean"}, "advice": {"type": "string"}},
                  "required": ["on_track", "advice"]}
        try:
            out = await self._first_success(self._available(list(dict.fromkeys([advisor, primary]))),
                                            lambda m: p.generate_json(m, prompt, schema), timeout=45.0)
        except (LLMError, ProviderError):
            return None
        advice = str((out or {}).get("advice") or "").strip()
        return advice or None

    def _tokens(self, model: str, usage: dict[str, int]) -> None:
        if self.usage:
            self.usage.record_tokens(model, usage)

    def _ok(self, model: str) -> None:
        self._failures.pop(model, None)
        if self.usage:
            try:
                self.usage.record(model)
            except Exception:  # noqa: BLE001
                log.exception("could not record usage")

    async def quota_view(self) -> dict[str, Any]:
        """Today's per-model counts for the models JARVIS would use, plus any it used today."""
        names: list[str] = []
        try:
            p = self.provider()
            fto_kw = {"free_tier_only": p.free_tier_only} if hasattr(p, "free_tier_only") else {}
            names = [self.chat_model] + p.fallbacks(await self._models(), self.chat_model, **fto_kw)
        except LLMError:
            pass
        if self.embed_model:
            names.append(self.embed_model)
        snap = self.usage.snapshot(names) if self.usage else {"models": []}
        return {**snap, "provider": self.provider_id, "provider_name": PRESETS.get(self.provider_id, {}).get("name", self.provider_id)}

    async def _chat_candidates(self, provider_id: str | None = None, model_override: str | None = None) -> list[str]:
        pid = provider_id or self.provider_id
        p = self.provider_for(pid) if provider_id else self.provider()
        primary = model_override or (self.chat_model_for(pid) if provider_id else self.chat_model)
        models = await (self._models(pid) if provider_id else self._models())
        fto_kw = {"free_tier_only": p.free_tier_only} if hasattr(p, "free_tier_only") else {}
        return self._available([primary] + p.fallbacks(models, primary, **fto_kw))

    async def _utility_candidates(self) -> list[str]:
        p = self.provider()
        primary = self.chat_model
        models = await self._models()
        fto_kw = {"free_tier_only": p.free_tier_only} if hasattr(p, "free_tier_only") else {}
        utility = p.pick_utility(models, primary, **fto_kw) if models else primary
        names = [utility] + p.fallbacks(models, primary, **fto_kw) + [primary]
        return self._available(list(dict.fromkeys(n for n in names if n)))

    async def _first_success(self, candidates: list[str], call: Callable[[str], Awaitable[T]], timeout: float = FIRST_RESPONSE_TIMEOUT_S,
                             backup_call: Callable[[Provider, str], Awaitable[T]] | None = None,
                             on_notice: Callable[[str], None] | None = None,
                             provider_id: str | None = None) -> T:
        last: ProviderError | None = None
        last_model = candidates[0] if candidates else None
        queue, attempts, retried = list(candidates), {}, set()
        while queue:
            model = queue.pop(0)
            try:
                result = await _timed(call(model), timeout)
                self._ok(model)
                return result
            except ProviderError as e:
                if self._gone(e):
                    self._drop(model, e)
                    last, last_model = e, model
                    continue
                if not e.transient:
                    raise describe(e, self.provider_id, model) from e
                if e.status == NETWORK_ERROR and model not in retried:
                    retried.add(model)
                    queue.insert(0, model)
                    await asyncio.sleep(0.3)
                    continue
                if (wait := self._retry_wait(e, attempts.get(model, 0), provider_id=provider_id)) is not None:
                    attempts[model] = attempts.get(model, 0) + 1
                    queue.insert(0, model)
                    await asyncio.sleep(wait)
                    continue
                self._cool(model, e)
                last, last_model = e, model
        if backup_call and (b := await self.backup()):
            try:
                out = await _timed(backup_call(*b), timeout)
            except ProviderError as e:
                log.warning("the gateway could not answer either", extra={"fields": {"error": str(e)[:200]}})
            else:
                self._via_backup(on_notice, b[1])
                return out
        raise describe(last, self.provider_id, last_model) if last else LLMError("No model is available.")

    # ---------- operations ----------

    async def stream_chat(
        self,
        system: str,
        history: list[tuple[str, str]],
        on_notice: Callable[[str], None] | None = None,
        provider_id: str | None = None,
        model_override: str | None = None,
        on_model: Callable[[str], None] | None = None,
    ) -> AsyncIterator[str]:
        pid = provider_id or self.provider_id
        p = self.provider_for(pid) if provider_id else self.provider()
        preferred = model_override or (self.chat_model_for(pid) if provider_id else self.chat_model)
        candidates = await (self._chat_candidates(pid, model_override) if (provider_id or model_override) else self._chat_candidates())
        last: ProviderError | None = None
        last_model = candidates[0]
        queue, attempts, retried = list(candidates), {}, set()
        while queue:
            model = queue.pop(0)
            started = False
            try:
                stream = p.stream_chat(model, system, history).__aiter__()
                while True:
                    try:
                        text = await (stream.__anext__() if started else _timed(stream.__anext__()))
                    except StopAsyncIteration:
                        break
                    if not text:
                        continue
                    if not started:
                        if on_model:
                            on_model(model)
                        if model != preferred:
                            self._switched(on_notice, preferred, model)
                    started = True
                    yield text
                self._ok(model)
                return
            except ProviderError as e:
                if not started and self._gone(e):
                    self._drop(model, e)
                    last, last_model = e, model
                    continue
                if started or not e.transient:
                    raise describe(e, pid, model) from e
                if e.status == NETWORK_ERROR and model not in retried:
                    retried.add(model)
                    queue.insert(0, model)
                    await asyncio.sleep(0.3)
                    continue
                if not started and (wait := self._retry_wait(e, attempts.get(model, 0), provider_id=getattr(p, "id", None))) is not None:
                    attempts[model] = attempts.get(model, 0) + 1
                    queue.insert(0, model)
                    await asyncio.sleep(wait)
                    continue
                self._cool(model, e)
                last, last_model = e, model
        if b := await self.backup():
            bp, bm = b
            started = False
            try:
                async for text in bp.stream_chat(bm, system, history):
                    if text and not started:
                        started = True
                        if on_model:
                            on_model(bm)
                        self._via_backup(on_notice, bm)
                    yield text
                return
            except ProviderError as e:
                if started:
                    raise describe(e, "gateway", bm) from e
                log.warning("the gateway could not answer either", extra={"fields": {"error": str(e)[:200]}})
        raise describe(last, pid, last_model) if last else LLMError("No model is available.")

    async def generate_json(self, prompt: str, schema: dict[str, Any]) -> Any:
        if self.provider_id == "kiro":
            pref = str(self.settings.get("embed_provider") or "").strip().lower()
            cands = [p for p in ([pref, *self._CLOUD_AUX_FALLBACK] if pref else list(self._CLOUD_AUX_FALLBACK))]
            for pid in dict.fromkeys(cands):
                if not self._usable_aux_candidate(pid):
                    continue
                key = self.settings.api_key(pid)
                base = self.settings.provider_cfg(pid)["base_url"]
                aux = make_provider(pid, key, base)
                try:
                    model = self.settings.provider_cfg(pid).get("chat_model") or ""
                    if not model:
                        models = await aux.list_models()
                        cls = provider_class(pid)
                        chat = cls.pick_chat(models)
                        model = cls.pick_utility(models, chat) or chat
                    if not model:
                        continue
                    return await aux.generate_json(model, prompt, schema)
                except ProviderError as e:
                    raise describe(e, pid, None) from e
                finally:
                    await aux.aclose()
            raise LLMNotConfigured("No auxiliary cloud model is configured for Kiro JSON extraction.")
        p = self.provider()
        return await self._first_success(await self._utility_candidates(), lambda m: p.generate_json(m, prompt, schema),
                                         backup_call=lambda bp, bm: bp.generate_json(bm, prompt, schema),
                                         provider_id=getattr(p, "id", None))

    async def embed(self, texts: list[str], task: str) -> list[list[float]]:
        resolved = self.resolve_embed_provider()
        if resolved is None:
            raise LLMNotConfigured("No embedding model is selected.")
        target_pid, model = resolved
        transient = target_pid != self.provider_id
        p = (
            make_provider(target_pid, self.settings.api_key(target_pid), self.settings.provider_cfg(target_pid)["base_url"])
            if transient
            else self.provider()
        )
        try:
            if not model:
                try:
                    models = await p.list_models()
                except ProviderError as e:
                    raise describe(e, target_pid, None) from e
                model = provider_class(target_pid).pick_embed(models)
                if not model:
                    raise LLMNotConfigured(f"No embedding model is available for {PRESETS[target_pid]['name']}.")
                self.settings.set_provider_cfg(target_pid, embed_model=model)
            for attempt in range(3):
                try:
                    out = await p.embed(model, texts, task)
                    self._ok(model)
                    break
                except ProviderError as e:
                    if attempt == 2 or not e.transient:
                        raise describe(e, target_pid, model) from e
                    await asyncio.sleep(1.0 * (attempt + 1))
            if len(out) != len(texts):
                raise LLMError(f"The provider returned {len(out)} embeddings for {len(texts)} inputs.")
            return out
        finally:
            if transient:
                await p.aclose()

    async def run_agent(
        self,
        system: str,
        history: list[tuple[str, str]],
        tools: list[dict[str, Any]],
        execute: Callable[[ToolCall], Awaitable[dict[str, Any]]],
        on_notice: Callable[[str], None] | None = None,
        max_rounds: int | Callable[[], int] = 8,
        find_tools: Callable[[str], list[dict[str, Any]]] | None = None,
        effort: Callable[[], str] | None = None,
        on_thought: Callable[[str], None] | None = None,
        advise: Callable[[int, list[tuple[ToolCall, dict[str, Any]]]], Awaitable[str | None]] | None = None,
        on_step: Callable[[], None] | None = None,
        provider_id: str | None = None,
        model_override: str | None = None,
        on_model: Callable[[str], None] | None = None,
    ) -> str:
        """Let the model call tools until it produces a final answer. Returns that answer.

        The first step may fall back to any available model. Later steps (after tools ran) can
        only move to another model when the session is portable; see _next_step."""
        pid = provider_id or self.provider_id
        p = self.provider_for(pid) if provider_id else self.provider()
        preferred = model_override or (self.chat_model_for(pid) if provider_id else self.chat_model)
        session = p.tool_session(system, history, tools)
        if effort:
            session.effort = effort()
        model = None
        step: Step | None = None
        last: ProviderError | None = None
        last_model = preferred
        queue, attempts, retried = await (self._chat_candidates(pid, model_override) if (provider_id or model_override) else self._chat_candidates()), {}, set()
        while queue:
            candidate = queue.pop(0)
            try:
                step = await _timed(session.step(candidate))
                model = candidate
                self._ok(candidate)
                break
            except ProviderError as e:
                if tools_unsupported(e):
                    raise ToolsUnsupported(str(e)) from e
                if self._gone(e):
                    self._drop(candidate, e)
                    last, last_model = e, candidate
                    continue
                if not e.transient:
                    raise describe(e, pid, candidate) from e
                if e.status == NETWORK_ERROR and candidate not in retried:
                    retried.add(candidate)
                    queue.insert(0, candidate)
                    await asyncio.sleep(0.3)
                    continue
                if (wait := self._retry_wait(e, attempts.get(candidate, 0), provider_id=getattr(p, "id", None))) is not None:
                    attempts[candidate] = attempts.get(candidate, 0) + 1
                    queue.insert(0, candidate)
                    await asyncio.sleep(wait)
                    continue
                self._cool(candidate, e)
                last, last_model = e, candidate
        if (step is None or model is None) and (b := await self.backup()):
            bp, bm = b
            backup_session = bp.tool_session(system, history, tools)
            backup_session.effort = session.effort
            backup_session.via_backup = True  # its later steps stay on the gateway
            try:
                step = await _timed(backup_session.step(bm))
                model, session = bm, backup_session
                self._via_backup(on_notice, bm)
            except ProviderError as e:
                log.warning("the gateway could not answer either", extra={"fields": {"error": str(e)[:200]}})
        if step is None or model is None:
            if last is not None and last.status == 429:
                raise LLMError(f"Every available {PRESETS[pid]['name']} model is out of quota right now. {last} "
                               "Try again later, or connect a key with more quota in Settings.")
            raise describe(last, pid, last_model) if last else LLMError("No model is available.")
        if on_model:
            on_model(model)
        if model != preferred and not getattr(session, "via_backup", False):
            self._switched(on_notice, preferred, model)

        rounds = 0
        while rounds < (max_rounds() if callable(max_rounds) else max_rounds):  # a planned task may raise the limit
            rounds += 1
            log.info("agent step", extra={"fields": {"model": model, "round": rounds, "calls": [c.name for c in step.calls],
                                                     "text_chars": len(step.text or "")}})
            if on_step:
                on_step()
            if step.thought and on_thought:
                on_thought(step.thought)
            if not step.calls:
                return step.text
            results = []
            for call in step.calls:
                if call.name == MORE_TOOLS and find_tools:  # tool search: load the tools asked for, from the next step on
                    found = find_tools(str(call.args.get("need") or ""))
                    session.add_tools(found)
                    results.append((call, {"ok": True, "loaded": [{"name": t["name"], "does": t["description"][:120]} for t in found]
                                           or "Nothing matches; try other words, or do without."}))
                else:
                    results.append((call, await execute(call)))
            if results and rounds + 1 >= (max_rounds() if callable(max_rounds) else max_rounds):
                # The next step is the last one allowed: it must answer from what was gathered, not start something new.
                last_call, last_result = results[-1]
                results[-1] = (last_call, {**last_result, "last_step": "This is your final step: answer the user now from "
                                           "everything gathered so far, with no more tool calls, and say what is still unknown."})
            if advise and results:  # now and then, a stronger model reviews the task; its note rides on the last result
                note = await advise(rounds, results)
                if note:
                    last_call, last = results[-1]
                    results[-1] = (last_call, {**last, "advisor": note})
            session.add_results(results)
            if rounds >= TRIM_AFTER_ROUNDS:  # a long task: old tool results shrink to stubs, keeping requests small
                session.trim_results(keep=KEEP_RESULTS)
            if effort:
                session.effort = effort()
            step, model = await (
                self._next_step(session, model, on_notice, provider_id=pid)
                if provider_id
                else self._next_step(session, model, on_notice)
            )
            if on_model:
                on_model(model)
        return step.text or "I stopped after several steps without finishing; tell me if you want me to keep going."

    async def _next_step(
        self,
        session: Any,
        model: str,
        on_notice: Callable[[str], None] | None,
        provider_id: str | None = None,
    ) -> tuple[Step, str]:
        """One more step of a task whose tools already ran. A busy model gets one retry; a used-up
        quota does not come back in seconds, so it gets none. Then, if the session can move between
        models, a backup model finishes the task instead of the whole reply failing."""
        pid = provider_id or self.provider_id
        try:
            step = await _timed(session.step(model), 60.0)
            self._ok(model)
            return step, model
        except ProviderError as e:
            err = e
        fast_fail_503 = err.status == 503 and self._retry_wait(err, 0, provider_id=pid) is None
        if err.transient and err.status != 429 and not fast_fail_503:
            await asyncio.sleep(min(err.retry_after or 3.0, 20.0))
            try:
                step = await _timed(session.step(model), 60.0)
                self._ok(model)
                return step, model
            except ProviderError as e:
                err = e
        if err.transient:
            self._cool(model, err)
            if session.portable and not getattr(session, "via_backup", False):
                cands = await (self._chat_candidates(pid) if provider_id else self._chat_candidates())
                backups = [m for m in cands if m != model][:3]
                for other in backups:
                    try:
                        step = await _timed(session.step(other), 60.0)
                    except ProviderError as e:
                        if not e.transient:
                            break
                        self._cool(other, e)
                        continue
                    self._ok(other)
                    if on_notice:
                        on_notice(f"{model} stopped answering mid-task; {other} finished it.")
                    return step, other
        # Actions already ran; the caller reports them even though the model can't finish.
        raise AgentIncomplete(str(describe(err, pid, model))) from err

    async def describe_image(self, prompt: str, image: bytes, light: bool = False) -> str:
        """light: a quick, narrow look (finding a button to click) on the utility model, which has a higher
        free-tier rate limit, so clicking around an app does not use up the main model's quota."""
        p = self.provider()
        candidates = await (self._utility_candidates() if light else self._chat_candidates())
        return await self._first_success(candidates, lambda m: p.describe_image(m, prompt, image), timeout=60.0)
