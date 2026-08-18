from __future__ import annotations

from typing import Any

from .anthropic import AnthropicProvider
from .base import EmbeddingProvider, ProviderConfigError
from .local_embedding import LocalEmbeddingProvider
from .openai_compatible import OpenAICompatibleProvider


_PROVIDER_MAP: dict[str, type] = {
    "anthropic": AnthropicProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "OpenAI": OpenAICompatibleProvider,
    # OpenAI-compatible aliases (same protocol, different preset names)
    "minimax": OpenAICompatibleProvider,
    "MiniMax": OpenAICompatibleProvider,
    "custom_openai_compatible": OpenAICompatibleProvider,
    "local": LocalEmbeddingProvider,
}


def _normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy and new config shapes into a common form."""
    provider = config.get("provider", "")
    api_key = config.get("api_key") or config.get("apiKey", "")
    base_url = config.get("base_url") or config.get("baseUrl", "")
    model = config.get("model") or config.get("model_name", "")
    return {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
    }


def create_chat_provider(config: dict[str, Any]) -> Any:
    cfg = _normalize_config(config)
    provider_name = cfg["provider"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]

    if not api_key:
        raise ProviderConfigError(f"API key is required for provider '{provider_name}'.")

    cls = _PROVIDER_MAP.get(provider_name)
    if cls is None:
        known = ", ".join(sorted(_PROVIDER_MAP.keys()))
        raise ProviderConfigError(
            f"Unknown provider '{provider_name}'. Known providers: {known}."
        )
    return cls(api_key=api_key, base_url=base_url)


def create_embedding_provider(config: dict[str, Any]) -> Any:
    cfg = _normalize_config(config)
    provider_name = cfg["provider"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]

    # Local provider does not require API key
    if provider_name != "local":
        if not api_key:
            raise ProviderConfigError(f"API key is required for provider '{provider_name}'.")

    cls = _PROVIDER_MAP.get(provider_name)
    if cls is None:
        known = ", ".join(sorted(_PROVIDER_MAP.keys()))
        raise ProviderConfigError(
            f"Unknown provider '{provider_name}'. Known providers: {known}."
        )

    # Local provider uses model_name as constructor arg
    if provider_name == "local":
        model_name = cfg.get("model", "BAAI/bge-small-zh-v1.5")
        return cls(model_name=model_name)

    return cls(api_key=api_key, base_url=base_url)
