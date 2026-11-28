import pytest

from foodies_agent.model import ProviderKeyMissing, build_model, model_extras, resolve
from tests.fakes import settings


def keys(**stored):
    async def get_key(provider):
        return stored.get(provider)
    return get_key


async def test_openrouter_uses_platform_key():
    spec = await resolve(settings(), keys(), "platform-key")
    assert spec.model == "openrouter/google/gemini-3.5-flash-lite"
    assert spec.api_key == "platform-key" and spec.extra == {}


@pytest.mark.parametrize("provider,model,expected", [
    ("gemini", "gemini-3.8-flash", "gemini/gemini-3.8-flash"),
    ("openai", "gpt-5.5-mini", "openai/gpt-5.5-mini"),
    ("anthropic", "claude-sonnet-5", "anthropic/claude-sonnet-5"),
])
async def test_other_providers_use_vault_key(provider, model, expected):
    spec = await resolve(settings(provider=provider, model=model), keys(**{provider: "admin-key"}), "platform")
    assert spec.model == expected and spec.api_key == "admin-key"


async def test_missing_provider_key_raises():
    with pytest.raises(ProviderKeyMissing):
        await resolve(settings(provider="openai", model="gpt-5.5"), keys(), "platform")


async def test_missing_platform_key_raises():
    with pytest.raises(ProviderKeyMissing):
        await resolve(settings(), keys(), "")


def test_reasoning_effort_passed_through():
    assert model_extras(settings(reasoning_effort="high")) == {"reasoning_effort": "high"}
    assert model_extras(settings(provider="openai", reasoning_effort="low")) == {"reasoning_effort": "low"}


def test_thinking_openrouter_uses_reasoning_max_tokens():
    extra = model_extras(settings(thinking_enabled=True, thinking_budget=2048, reasoning_effort="high"))
    assert extra == {"extra_body": {"reasoning": {"max_tokens": 2048}}}


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
def test_thinking_budget_for_anthropic_and_gemini(provider):
    extra = model_extras(settings(provider=provider, thinking_enabled=True, thinking_budget=None))
    assert extra == {"thinking": {"type": "enabled", "budget_tokens": 1024}}


def test_thinking_disabled_sends_nothing_extra():
    assert model_extras(settings(provider="anthropic")) == {}


async def test_build_model_carries_key_and_extras():
    spec = await resolve(settings(reasoning_effort="medium"), keys(), "platform-key")
    llm = build_model(spec)
    assert llm.model == "openrouter/google/gemini-3.5-flash-lite"
    assert llm._additional_args["api_key"] == "platform-key"
    assert llm._additional_args["reasoning_effort"] == "medium"
