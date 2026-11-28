"""FastAPI app: user + admin HTTP API, SSE chat. All app data goes through foodies_core."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import httpx
from fastapi import FastAPI, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from foodies_core.errors import FoodiesError
from pydantic import BaseModel, Field

from foodies_agent import chat
from foodies_agent.agent import (
    APP_NAME,
    close_http_client,
    get_bundle,
    get_settings,
    invalidate_settings,
    session_service,
    user_facade,
)
from foodies_agent.auth import Admin, AuthError, Diner, User, _jwks_client
from foodies_agent.config import ENV
from foodies_agent.instructions import taste_service
from foodies_agent.model import ProviderKeyMissing, order_models
from foodies_agent.summary import generate_summary

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
for _noisy in ("LiteLLM", "httpx"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)



async def _warm_up() -> None:
    """Do the first-request work (settings, model client, JWKS keys, DB pool) before a user waits for it:
    on a 0.1 CPU instance it takes several seconds."""
    try:
        await get_bundle(await get_settings())
        await asyncio.to_thread(lambda: _jwks_client().get_jwk_set())
        await session_service().list_sessions(app_name=APP_NAME, user_id="warm-up")
    except Exception:
        logging.getLogger(__name__).warning("warm-up failed", exc_info=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(_warm_up())
    yield
    task.cancel()
    await close_http_client()


app = FastAPI(title="Foodies agent", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ENV.allowed_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATUS_BY_CODE = {"not_found": 404, "not_allowed": 403, "invalid_input": 422, "conflict": 409,
                  "upstream_error": 502}


# ---------------------------------------------------------------- errors / JSON

def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


@app.exception_handler(AuthError)
async def _auth_error(_: Request, exc: AuthError):
    return error(exc.status, exc.code, exc.message)


@app.exception_handler(FoodiesError)
async def _core_error(_: Request, exc: FoodiesError):
    return error(STATUS_BY_CODE.get(exc.code, 500), exc.code, exc.message)


@app.exception_handler(ProviderKeyMissing)
async def _key_missing(_: Request, exc: ProviderKeyMissing):
    return error(422, "provider_key_missing", str(exc))


def _plain(obj: Any) -> Any:
    """Pydantic models → python objects, so Decimals become JSON numbers (not strings)."""
    if isinstance(obj, BaseModel):
        return _plain(obj.model_dump(mode="python"))
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_plain(v) for v in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    return obj


def out(obj: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(jsonable_encoder(_plain(obj)), status_code=status)


# ---------------------------------------------------------------- health / me

@app.get("/health")
async def health():
    return {"ok": True}


async def _me(f: Any, user: Any) -> dict:
    p = await f.profiles.me()
    return {"id": p.id, "email": p.email, "display_name": p.display_name, "locale": p.locale, "role": user.role}


@app.get("/me")
async def get_me(user: User):
    return out(await _me(await user_facade(user), user))


class MePatch(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=80)
    locale: Literal["en", "ar"] | None = None


@app.patch("/me")
async def patch_me(body: MePatch, user: User):
    f = await user_facade(user)
    await f.profiles.update_me(display_name=body.display_name, locale=body.locale)
    return out(await _me(f, user))


@app.get("/me/memory")
async def my_memory(user: User):
    profile = await taste_service(await user_facade(user)).profile(top=10)
    return out({"preferences": profile.preferences, "affinities": profile.affinities[:10],
                "recent_ratings": profile.recent_ratings[:5]})


@app.delete("/me/preferences/{preference_id}")
async def forget_preference(preference_id: UUID, user: User):
    return out(await (await user_facade(user)).preferences.forget(preference_id))


# ---------------------------------------------------------------- restaurants / menu

@app.get("/restaurants")
async def restaurants(user: User, lat: float | None = None, lng: float | None = None):
    f = await user_facade(user)
    if lat is not None and lng is not None:
        return out(await f.restaurants.nearby(lat, lng, limit=100))
    return out(await f.restaurants.list())


@app.get("/menu-items")
async def menu_items(user: User, ids: str = Query("")):
    try:
        id_list = [UUID(x) for x in ids.split(",") if x.strip()]
    except ValueError:
        return error(422, "invalid_input", "ids must be UUIDs")
    if len(id_list) > 20:
        return error(422, "invalid_input", "At most 20 ids")
    return out(await (await user_facade(user)).menu.cards(id_list) if id_list else [])


# ---------------------------------------------------------------- conversations

class NewConversation(BaseModel):
    title: str | None = Field(None, max_length=120)


class RenameConversation(BaseModel):
    title: str = Field(min_length=1, max_length=120)


@app.get("/conversations")
async def conversations(user: User):
    return out(await (await user_facade(user)).conversations.list_mine())


@app.post("/conversations")
async def new_conversation(body: NewConversation, user: Diner):
    return out(await (await user_facade(user)).conversations.start(title=body.title or "New chat"))


@app.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, user: User):
    f = await user_facade(user)
    conv = await f.conversations.get(conversation_id)
    current = await f.restaurants.get(conv.current_restaurant_id) if conv.current_restaurant_id else None
    return out({"conversation": conv, "current_restaurant": current,
                "messages": await f.conversations.transcript(conversation_id)})


@app.patch("/conversations/{conversation_id}")
async def rename_conversation(conversation_id: UUID, body: RenameConversation, user: User):
    return out(await (await user_facade(user)).conversations.rename(conversation_id, body.title))


@app.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: UUID, user: User):
    await (await user_facade(user)).conversations.delete(conversation_id)
    try:  # the ADK session (model-facing history) goes too
        await session_service().delete_session(app_name=APP_NAME, user_id=str(user.id), session_id=str(conversation_id))
    except Exception:
        logging.getLogger(__name__).warning("could not delete ADK session %s", conversation_id)
    return Response(status_code=204)


@app.post("/chat")
async def post_chat(body: chat.ChatRequest, user: Diner):
    ctx, text = await chat.prepare(body, user)
    return StreamingResponse(
        chat.stream(ctx, text),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class FeedbackIn(BaseModel):
    helpful: bool
    comment: str | None = Field(None, max_length=1000)


@app.post("/messages/{message_id}/feedback")
async def feedback(message_id: UUID, body: FeedbackIn, user: User):
    f = await user_facade(user)
    return out(await f.conversations.feedback(message_id, body.helpful, body.comment))


# ---------------------------------------------------------------- orders

class RatingBody(BaseModel):
    order_item_id: UUID
    stars: int = Field(ge=1, le=5)
    comment: str | None = Field(None, max_length=500)


class RatingsIn(BaseModel):
    ratings: list[RatingBody] = Field(min_length=1)


@app.get("/orders")
async def orders(user: User):
    return out(await (await user_facade(user)).orders.recent(limit=20))


@app.get("/orders/{order_id}")
async def get_order(order_id: UUID, user: User):
    return out(await (await user_facade(user)).orders.get(order_id))


@app.post("/orders/{order_id}/confirm")
async def confirm_order(order_id: UUID, user: User):
    return out(await (await user_facade(user)).orders.confirm(order_id))


@app.post("/orders/{order_id}/cancel")
async def cancel_order(order_id: UUID, user: User):
    return out(await (await user_facade(user)).orders.cancel(order_id))


@app.post("/orders/{order_id}/ratings")
async def rate_order(order_id: UUID, body: RatingsIn, user: User):
    from foodies_core.models import RatingIn

    ratings = [RatingIn(**r.model_dump()) for r in body.ratings]
    return out(await (await user_facade(user)).ratings.rate(order_id, ratings))


# ---------------------------------------------------------------- admin

Provider = Literal["openrouter", "gemini", "openai", "anthropic"]
KeyProvider = Literal["gemini", "openai", "anthropic"]


class SettingsPatch(BaseModel):
    provider: Provider | None = None
    model: str | None = Field(None, min_length=1, max_length=200)
    reasoning_effort: Literal["low", "medium", "high"] | None = None
    thinking_enabled: bool | None = None
    thinking_budget: int | None = Field(None, ge=128, le=32000)
    genui_enabled: bool | None = None
    persona_prompt: str | None = Field(None, max_length=8000)


class KeyIn(BaseModel):
    api_key: str = Field(min_length=8, max_length=500)


@app.get("/admin/settings")
async def admin_settings(user: Admin):
    f = await user_facade(user)
    return out({"settings": await f.settings.get(), "keys": await f.settings.key_status(),
                "platform_key_provider": "openrouter"})


@app.put("/admin/settings")
async def update_settings(body: SettingsPatch, user: Admin):
    from foodies_core.models import AgentSettingsPatch

    f = await user_facade(user)
    patch = body.model_dump(exclude_unset=True)
    provider = patch.get("provider")
    if provider and provider != "openrouter":
        keys = {k.provider: k.has_key for k in await f.settings.key_status()}
        if not keys.get(provider):
            return error(422, "provider_key_missing", f"Add an API key for {provider} first.")
    updated = await f.settings.update(AgentSettingsPatch(**patch))
    invalidate_settings()
    return out(updated)


@app.put("/admin/provider-keys/{provider}", status_code=204)
async def set_provider_key(provider: KeyProvider, body: KeyIn, user: Admin):
    await (await user_facade(user)).settings.set_key(provider, body.api_key.strip())
    invalidate_settings()
    return Response(status_code=204)


@app.delete("/admin/provider-keys/{provider}", status_code=204)
async def delete_provider_key(provider: KeyProvider, user: Admin):
    await (await user_facade(user)).settings.delete_key(provider)
    invalidate_settings()
    return Response(status_code=204)


STATIC_MODELS = {
    "gemini": ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.5-pro"],
    "openai": ["gpt-5.5-mini", "gpt-5.5"],
    "anthropic": ["claude-sonnet-5", "claude-haiku-5"],
}
_models_cache: dict[str, tuple[float, list]] = {}


@app.get("/admin/models")
async def admin_models(user: Admin, provider: Provider = "openrouter"):
    if provider != "openrouter":
        return [{"id": m, "name": m} for m in STATIC_MODELS[provider]]
    cached = _models_cache.get(provider)
    if cached and time.monotonic() - cached[0] < 3600:
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("https://openrouter.ai/api/v1/models")
            resp.raise_for_status()
    except httpx.HTTPError:
        return error(502, "upstream_error", "Could not load the model list.")
    models = order_models([{"id": m["id"], "name": m.get("name", m["id"])} for m in resp.json()["data"]])
    _models_cache[provider] = (time.monotonic(), models)
    return models


@app.get("/admin/conversations")
async def admin_conversations(user: Admin, user_id: UUID | None = None,
                              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    f = await user_facade(user)
    return out(await f.admin.conversations(user_id=user_id, limit=limit, offset=offset))


@app.get("/admin/conversations/{conversation_id}")
async def admin_conversation(conversation_id: UUID, user: Admin):
    conv, messages = await (await user_facade(user)).admin.transcript(conversation_id)
    return out({"conversation": conv, "messages": messages})


@app.get("/admin/overview")
async def admin_overview(user: Admin):
    """Platform-wide numbers for the admin landing page (one core call, aggregated in core)."""
    return out(await (await user_facade(user)).admin.overview())


@app.get("/admin/feedback/stats")
async def admin_feedback(user: Admin):
    return out(await (await user_facade(user)).admin.feedback_stats())


@app.get("/admin/users")
async def admin_users(user: Admin):
    return out(await (await user_facade(user)).admin.users())


@app.get("/admin/users/{user_id}")
async def admin_user(user_id: UUID, user: Admin):
    return out(await (await user_facade(user)).admin.user_detail(user_id))


@app.post("/admin/users/{user_id}/summary")
async def admin_summary(user_id: UUID, user: Admin, refresh: bool = False):
    f = await user_facade(user)
    if not refresh:
        existing = (await f.admin.user_detail(user_id)).summary
        if existing is not None:
            return out(existing)
    return out(await generate_summary(f, user_id))
