"""Supported AI providers. Users bring their own key (or a local server) and choose models in Settings."""
from __future__ import annotations

from typing import Any

from .base import Provider, ProviderError
from .router import RouteDecision, classify_workload, route_task

PRESETS: dict[str, dict[str, Any]] = {
    "gateway": {
        "name": "Local AI gateway (OpenAI-compatible)",
        "needs_key": False,
        "base_url": "http://127.0.0.1:20128/v1",  # not localhost: on Windows that tries IPv6 first
        "key_hint": "Start your OpenAI-compatible gateway, set its base URL, and paste its key if it uses one.",
        "embeddings": True,
        "featured": True,
        "badge": "SELF-HOSTED",
    },
    "gemini": {
        "name": "Google Gemini",
        "needs_key": True,
        "base_url": "",
        "key_hint": "Create a key at aistudio.google.com (has a free tier).",
        "embeddings": True,
    },
    "openai": {
        "name": "OpenAI",
        "needs_key": True,
        "base_url": "https://api.openai.com/v1",
        "key_hint": "Create a key at platform.openai.com/api-keys.",
        "embeddings": True,
    },
    "anthropic": {
        "name": "Anthropic Claude",
        "needs_key": True,
        "base_url": "",
        "key_hint": "Create a key at console.anthropic.com. Claude has no embeddings, so memory uses keyword search.",
        "embeddings": False,
    },
    "openrouter": {
        "name": "OpenRouter",
        "needs_key": True,
        "base_url": "https://openrouter.ai/api/v1",
        "key_hint": "One key for hundreds of models. Create it at openrouter.ai/keys.",
        "embeddings": True,
    },
    "ollama": {
        "name": "Ollama (local, free)",
        "needs_key": False,
        "base_url": "http://127.0.0.1:11434/v1",  # not localhost: on Windows that tries IPv6 first
        "key_hint": "Runs models on this PC. Install from ollama.com, then e.g. `ollama pull llama3.2` and `ollama pull nomic-embed-text`.",
        "embeddings": True,
    },
    "custom": {
        "name": "Other OpenAI-compatible",
        "needs_key": False,
        "base_url": "",
        "key_hint": "Groq, DeepSeek, Together, Mistral, LM Studio and others: enter their OpenAI-compatible base URL and key.",
        "embeddings": True,
    },
    "kiro": {
        "name": "Kiro (Amazon Q via ACP)",
        "needs_key": False,
        "base_url": "",
        "key_hint": "Requires Kiro CLI installed and signed in (kiro-cli login).",
        "embeddings": False,
        "featured": True,
        "badge": "KIRO",
    },
}


def provider_class(provider_id: str) -> type[Provider]:
    """The concrete class behind a provider id (OpenAI-compatible servers all share one)."""
    registry = _registry()
    if provider_id not in PRESETS:
        raise ProviderError(f"Unknown provider '{provider_id}'.")
    return registry[provider_id]


class _KiroSentinel:
    """Sentinel: Kiro uses ACP, not the LLM provider interface."""
    id = "kiro"
    supports_embeddings = False
    can_embed = False
    embed_model = ""
    ready = False


def _registry() -> dict[str, type[Provider]]:
    """Every selectable provider id -> the class that serves it."""
    from .anthropic import AnthropicProvider
    from .gemini import GeminiProvider
    from .openai_compat import OpenAICompatProvider

    compat = {pid: OpenAICompatProvider for pid in PRESETS if pid != "kiro"}
    return {**compat, "gemini": GeminiProvider, "anthropic": AnthropicProvider,
            "kiro": _KiroSentinel}


def make_provider(provider_id: str, api_key: str, base_url: str, *, free_tier_only: bool = True) -> Provider:
    if provider_id not in PRESETS:
        raise ProviderError(f"Unknown provider '{provider_id}'.")
    if provider_id == "gemini":
        from .gemini import GeminiProvider

        return GeminiProvider(api_key, free_tier_only=free_tier_only)
    if provider_id == "anthropic":
        from .anthropic import AnthropicProvider

        return AnthropicProvider(api_key)
    from .openai_compat import OpenAICompatProvider

    url = (base_url or PRESETS[provider_id]["base_url"]).strip()
    if not url:
        raise ProviderError("Enter the provider's base URL in Settings (it usually ends with /v1).")
    headers = {"X-Title": "JARVIS"} if provider_id == "openrouter" else None
    return OpenAICompatProvider(provider_id, url, api_key, headers)


registry = _registry
"""Every provider id -> its concrete class (an importable, testable mapping)."""


__all__ = ["PRESETS", "Provider", "ProviderError", "RouteDecision", "classify_workload", "make_provider", "provider_class", "registry", "route_task"]
