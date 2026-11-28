"""Builds the ADK agent + runner from the admin settings, with short-lived caches.

- Settings are read with the service-role core facade and cached for 30 s, so admin changes apply quickly.
- One agent/runner is cached per (settings.updated_at, resolved model), so a settings change rebuilds it.
- ADK sessions live in Postgres schema `adk` (DatabaseSessionService); without SUPABASE_DB_URL an
  in-memory session service is used (local dev and tests).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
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
_http: httpx.AsyncClient | None = None


@functools.cache
def core_config():
    from foodies_core import CoreConfig

    return CoreConfig.from_env()


def http_client() -> httpx.AsyncClient:
    """One pooled HTTP/2 client for every Supabase request.

    Building a Supabase client per request (as `Foodies.for_user` does) creates two httpx clients, each with
    its own TLS context and connection pool, and never closes them. On a 512 MB / 0.1 CPU instance that
    cost ~0.3 s per request and leaked enough native memory to hit the limit under load.
    """
    global _http
    if _http is None:
        _http = httpx.AsyncClient(
            http2=True, follow_redirects=True, timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _http


async def close_http_client() -> None:
    global _http
    if _http is not None:
        await _http.aclose()
        _http = None


def _supabase(key: str, jwt: str | None = None) -> Any:
    """A Supabase client that sends requests through the shared HTTP client (cheap to build per request)."""
    from supabase import AsyncClient, AsyncClientOptions

    headers = {"Authorization": f"Bearer {jwt}"} if jwt else {}
    options = AsyncClientOptions(headers=headers, auto_refresh_token=False, persist_session=False,
                                 httpx_client=http_client())
    client = AsyncClient(core_config().supabase_url, key, options)
    if jwt:
        client.postgrest.auth(jwt)  # every query runs as the user (RLS)
    return client


async def service_facade() -> Any:
    """Service-role facade: only `.settings` (and provider keys) are used with it."""
    global _service_facade
    if _service_facade is None:
        from foodies_core import Foodies
        from foodies_core.supabase_repo import SupabaseRepositories

        cfg = core_config()
        if not cfg.service_role_key:
            raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY is required for the service facade")
        _service_facade = Foodies(SupabaseRepositories(_supabase(cfg.service_role_key)), None)
    return _service_facade


async def user_facade(user: Any) -> Any:
    """Core facade bound to the user's JWT (same as `Foodies.for_user`, minus the per-request HTTP client)."""
    from foodies_core import Foodies
    from foodies_core.supabase_repo import SupabaseRepositories

    return Foodies(SupabaseRepositories(_supabase(core_config().anon_key, user.jwt)), user.id)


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
