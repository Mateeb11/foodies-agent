"""Builds the ADK agent + runner from the admin settings, with short-lived caches.

- Settings are read with the service-role core facade and cached for 30 s, so admin changes apply quickly.
- One agent/runner is cached per (settings.updated_at, resolved model), so a settings change rebuilds it.
- ADK sessions live in Postgres schema `adk` (DatabaseSessionService); without SUPABASE_DB_URL an
  in-memory session service is used (local dev and tests).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, InMemorySessionService
from google.genai import types

from foodies_agent.config import ENV
from foodies_agent.instructions import (
    build_static_instruction,
    genui_active,
    load_genui_prompt,
    make_instruction_provider,
)
from foodies_agent.model import ModelSpec, build_model, resolve
from foodies_agent.tools import tools_for

log = logging.getLogger(__name__)

APP_NAME = "foodies"


# ---------------------------------------------------------------- core facades

_service_facade: Any = None


def core_config():
    from foodies_core import CoreConfig

    return CoreConfig.from_env()


async def service_facade() -> Any:
    """Service-role facade: only `.settings` (and provider keys) are used with it."""
    global _service_facade
    if _service_facade is None:
        from foodies_core import Foodies

        _service_facade = await Foodies.for_service(core_config())
    return _service_facade


async def user_facade(user: Any) -> Any:
    from foodies_core import Foodies

    return await Foodies.for_user(core_config(), user.jwt, user_id=user.id)


# ---------------------------------------------------------------- settings (30 s cache)

@dataclass
class _Cached:
    value: Any
    at: float


_settings_cache: _Cached | None = None
_settings_lock = asyncio.Lock()


async def get_settings(force: bool = False) -> Any:
    global _settings_cache
    async with _settings_lock:
        if force or _settings_cache is None or time.monotonic() - _settings_cache.at > ENV.settings_ttl_s:
            svc = await service_facade()
            _settings_cache = _Cached(await svc.settings.get(), time.monotonic())
        return _settings_cache.value


def invalidate_settings() -> None:
    global _settings_cache
    _settings_cache = None


async def resolve_model(settings: Any) -> ModelSpec:
    async def get_key(provider: str) -> str | None:
        return await (await service_facade()).settings.get_key(provider)

    return await resolve(settings, get_key, ENV.openrouter_api_key)


# ---------------------------------------------------------------- ADK sessions

_session_service: BaseSessionService | None = None


def asyncpg_url(db_url: str) -> str:
    for prefix in ("postgresql://", "postgres://"):
        if db_url.startswith(prefix):
            return "postgresql+asyncpg://" + db_url[len(prefix):]
    return db_url


def session_service() -> BaseSessionService:
    global _session_service
    if _session_service is None:
        if ENV.supabase_db_url:
            from google.adk.sessions import DatabaseSessionService

            _session_service = DatabaseSessionService(
                db_url=asyncpg_url(ENV.supabase_db_url),
                # ADK creates its tables in schema `adk`, not `public`.
                connect_args={"server_settings": {"search_path": "adk"}},
                pool_pre_ping=True,
            )
        else:
            log.warning("SUPABASE_DB_URL not set: ADK sessions are in memory only")
            _session_service = InMemorySessionService()
    return _session_service


# ---------------------------------------------------------------- agent / runner

@dataclass
class AgentBundle:
    runner: Runner
    spec: ModelSpec
    genui_on: bool


_bundles: dict[tuple, AgentBundle] = {}


def build_agent(settings: Any, spec: ModelSpec, genui_prompt: str | None) -> LlmAgent:
    genui_on = genui_active(settings, genui_prompt)
    return LlmAgent(
        name="foodies",
        model=build_model(spec),
        instruction=make_instruction_provider(build_static_instruction(settings, genui_prompt)),
        tools=tools_for(settings, genui_on),
        generate_content_config=types.GenerateContentConfig(temperature=0.4),
    )


async def get_bundle(settings: Any) -> AgentBundle:
    spec = await resolve_model(settings)
    key = (settings.updated_at, spec.model, spec.api_key, tuple(sorted(map(str, spec.extra.items()))))
    bundle = _bundles.get(key)
    if bundle is None:
        genui_prompt = load_genui_prompt()
        agent = build_agent(settings, spec, genui_prompt)
        runner = Runner(agent=agent, app_name=APP_NAME, session_service=session_service(),
                        auto_create_session=True)
        bundle = AgentBundle(runner=runner, spec=spec, genui_on=genui_active(settings, genui_prompt))
        _bundles.clear()  # keep only the current configuration
        _bundles[key] = bundle
    return bundle
