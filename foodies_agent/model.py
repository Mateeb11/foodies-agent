"""Admin settings → LiteLLM model.

OpenRouter uses the platform key from the environment; other providers use the admin's key, read from
Vault through foodies_core (service role). Swapping provider/model is a settings change, not a deploy.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from google.adk.models.lite_llm import LiteLlm

# Listed first in the admin model picker for OpenRouter, with friendly labels.
FEATURED_OPENROUTER_MODELS = [
    {"id": "google/gemini-3.5-flash-lite", "name": "Gemini Flash-Lite (latest)"},
    {"id": "google/gemini-3.8-flash", "name": "Gemini Flash (latest)"},
]

PREFIX = {"openrouter": "openrouter", "gemini": "gemini", "openai": "openai", "anthropic": "anthropic"}
DEFAULT_THINKING_BUDGET = 1024


class ProviderKeyMissing(Exception):
    code = "provider_key_missing"


@dataclass(frozen=True)
class ModelSpec:
    model: str                    # LiteLLM model string, e.g. "openrouter/google/gemini-3.5-flash-lite"
    api_key: str
    extra: dict[str, Any] = field(default_factory=dict)

    def litellm_kwargs(self) -> dict[str, Any]:
        return {"model": self.model, "api_key": self.api_key, **self.extra}


def model_extras(settings: Any) -> dict[str, Any]:
    """Reasoning effort / thinking options for the provider (pure; unit-tested per provider)."""
    provider = settings.provider
    if settings.thinking_enabled:
        # An explicit token budget wins over the effort level (providers accept one or the other).
        budget = settings.thinking_budget or DEFAULT_THINKING_BUDGET
        if provider == "openrouter":
            return {"extra_body": {"reasoning": {"max_tokens": budget}}}
        if provider in ("anthropic", "gemini"):
            return {"thinking": {"type": "enabled", "budget_tokens": budget}}
    # Thinking disabled (or not budget-based, e.g. OpenAI): pass the effort only; never force-disable.
    return {"reasoning_effort": settings.reasoning_effort} if settings.reasoning_effort else {}


async def resolve(
    settings: Any,
    get_key: Callable[[str], Awaitable[str | None]],
    platform_key: str,
) -> ModelSpec:
    provider = settings.provider
    if provider not in PREFIX:
        raise ValueError(f"Unknown provider {provider!r}")
    if provider == "openrouter":
        key = platform_key
    else:
        key = await get_key(provider)
    if not key:
        raise ProviderKeyMissing(f"No API key configured for {provider}.")
    return ModelSpec(model=f"{PREFIX[provider]}/{settings.model}", api_key=key, extra=model_extras(settings))


def order_models(models: list[dict]) -> list[dict]:
    """Featured models first (friendly labels), then the rest sorted by id."""
    featured = {m["id"] for m in FEATURED_OPENROUTER_MODELS}
    rest = sorted((m for m in models if m["id"] not in featured), key=lambda m: m["id"])
    return [*FEATURED_OPENROUTER_MODELS, *rest]


def build_model(spec: ModelSpec) -> LiteLlm:
    return LiteLlm(**spec.litellm_kwargs())
