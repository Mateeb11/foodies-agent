"""POST /chat: run one ADK turn and stream it to the browser as Server-Sent Events.

Events: conversation → (tool_call | tool_result | restaurant | delta)* → message | error → done.
The user message is logged before the model runs; the assistant message (with the tool calls made during
the turn) is logged after, through foodies_core, so admins can read the conversation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from google.adk.agents.run_config import RunConfig, StreamingMode
from google.genai import types
from pydantic import BaseModel, Field

from foodies_agent.agent import get_bundle, get_settings, user_facade
from foodies_agent.context import CurrentUser, RequestContext, set_context
from foodies_agent.model import ProviderKeyMissing
from foodies_agent.tools import summarize

log = logging.getLogger(__name__)

PING_EVERY_S = 15
_DONE = object()
# At most this many model turns run at once; later ones wait (with keep-alive pings) instead of piling up
# LLM streams and tool calls on a 512 MB / 0.1 CPU instance.
MAX_CONCURRENT_TURNS = int(os.getenv("MAX_CONCURRENT_TURNS", "4"))
_turns = asyncio.Semaphore(MAX_CONCURRENT_TURNS)


class Location(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class ChatRequest(BaseModel):
    conversation_id: UUID | None = None
    message: str = Field(min_length=1, max_length=4000)
    locale: Literal["en", "ar"] = "en"
    location: Location | None = None
    restaurant_id: UUID | None = None


# User-facing chat errors, in English and Saudi Arabic (the dialect the assistant speaks), by UI locale.
ERROR_MESSAGES = {
    "model_error": ("The assistant is unavailable right now. Please try again.",
                    "المساعد مو متاح الحين، جرّب مرة ثانية بعد شوي."),
    "provider_key_missing": ("The assistant isn't set up yet. Please try again later.",
                             "المساعد مو جاهز الحين، جرّب بعدين."),
    "internal_error": ("Something went wrong. Please try again.",
                       "صار خطأ، جرّب مرة ثانية."),
}


def error_event(code: str, locale: str) -> str:
    en, ar = ERROR_MESSAGES[code]
    return sse("error", {"code": code, "message": ar if locale == "ar" else en})


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def ratings_note(orders: list[Any], since: datetime | None) -> str | None:
    """Ratings the user gave with the order card's stars after the conversation's last message.

    Those taps do not go through the model, so without this note it would ask "how was it?" about a dish
    the user has just rated."""
    if since is None:
        return None
    rated = [
        f"★{li.rating.stars} {li.name}" + (f' ("{li.rating.comment}")' if li.rating.comment else "")
        for o in orders for li in o.items
        if li.rating is not None and li.rating.created_at > since
    ]
    return f"[Since your last reply the user rated in the app: {'; '.join(rated)}]" if rated else None


def model_message(req: ChatRequest, picked: Any, rated: str | None = None) -> str:
    """The text the model sees: the raw message plus bracketed notes for UI actions."""
    notes = [rated] if rated else []
    if req.location:
        notes.append(f"[User dropped a map pin at {req.location.lat:.5f}, {req.location.lng:.5f}]")
    if picked is not None:
        notes.append(f"[User picked restaurant: {picked.name} (id {picked.id})]")
    return "\n".join([*notes, req.message])


async def prepare(req: ChatRequest, user: CurrentUser) -> tuple[RequestContext, str]:
    """Everything before the model runs (errors here become normal JSON HTTP errors)."""
    f = await user_facade(user)
    since = None
    if req.conversation_id:
        conv = await f.conversations.get(req.conversation_id)
        since = conv.updated_at  # the conversation's last message (read before this one is logged)
    else:
        conv = await f.conversations.start(title=req.message.strip()[:60] or "New chat")
    picked = None
    if req.restaurant_id:
        picked = await f.restaurants.get(req.restaurant_id)
        conv = await f.conversations.set_current_restaurant(conv.id, req.restaurant_id)
    current = picked
    if current is None and conv.current_restaurant_id:
        current = await f.restaurants.get(conv.current_restaurant_id)

    async def name() -> str:
        try:
            return (await f.profiles.me()).display_name
        except Exception:
            return ""

    async def rated() -> str | None:
        if since is None:
            return None
        try:
            return ratings_note(await f.orders.recent(limit=5), since)
        except Exception:
            log.exception("reading recent ratings failed")
            return None

    # Independent: log the message, read the (cached) settings, the display name and new ratings concurrently.
    _, settings, display_name, rated_note = await asyncio.gather(
        f.conversations.log_user_message(conv.id, req.message), get_settings(), name(), rated())
    ctx = RequestContext(
        user=user, foodies=f, conversation_id=conv.id, settings=settings, current_restaurant=current,
        location=req.location.model_dump() if req.location else None, locale=req.locale,
        display_name=display_name, conversation_title=conv.title,
    )
    return ctx, model_message(req, picked, rated_note)


UI_FENCE = "```openui-lang"
ORDER_CARD = re.compile(r'OrderCard\(\s*"([^"]*)"')
FIX_ORDER_CARD = ("[Check: the order card in your last reply has no real order behind it. Call propose_order "
                  "with every item the user asked for, then reply again with the card for the returned order_id.]")


async def unknown_order_ids(ctx: RequestContext, content: str) -> list[str]:
    """OrderCard ids in a reply that are not one of the user's orders (e.g. invented by the model)."""
    unknown = []
    for order_id in ORDER_CARD.findall(content):
        try:
            await ctx.foodies.orders.get(UUID(order_id))
        except Exception:
            unknown.append(order_id)
    return unknown


def final_content(texts: list[str]) -> str:
    """Join the turn's text segments into the logged reply.

    The model sometimes writes a whole reply, UI block included, next to its tool calls and then the real
    reply after the results (e.g. an OrderCard with a placeholder id, then one with the draft's id). Only the
    last reply with a UI block is kept, so the user never sees the answer twice; short preambles stay.
    """
    texts = [t.strip() for t in texts if t.strip()]
    last_ui = max((i for i, t in enumerate(texts) if UI_FENCE in t), default=-1)
    return "\n\n".join(t for i, t in enumerate(texts) if i >= last_ui or UI_FENCE not in t)


async def run_turn(ctx: RequestContext, text: str) -> AsyncIterator[str]:
    """Produce the SSE frames for one turn (without pings)."""
    from foodies_core.models import ToolCallLog

    set_context(ctx)
    yield sse("conversation", {"conversation_id": str(ctx.conversation_id), "title": ctx.conversation_title})
    if ctx.current_restaurant is not None:  # e.g. picked on the map: the UI shows it before the model runs
        r = ctx.current_restaurant
        yield sse("restaurant", {"restaurant_id": str(r.id), "name": r.name, "name_ar": r.name_ar})
    try:
        bundle = await get_bundle(ctx.settings)
    except ProviderKeyMissing:
        log.error("provider key missing for %s", ctx.settings.provider)
        yield error_event("provider_key_missing", ctx.locale)
        return

    texts: list[str] = []
    logs: list[Any] = []
    calls: dict[str, tuple[str, dict]] = {}
    restaurant_id = ctx.current_restaurant.id if ctx.current_restaurant else None
    message = text
    try:
        for attempt in range(2):
            texts.clear()
            async for event in bundle.runner.run_async(
                user_id=str(ctx.user.id),
                session_id=str(ctx.conversation_id),
                new_message=types.Content(role="user", parts=[types.Part(text=message)]),
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            ):
                if event.error_code:
                    raise RuntimeError(f"model error {event.error_code}: {event.error_message}")
                parts = (event.content.parts if event.content else None) or []
                visible = "".join(p.text for p in parts if p.text and not p.thought)
                if event.partial:
                    if visible:
                        yield sse("delta", {"text": visible})
                    continue
                for fc in event.get_function_calls():
                    calls[fc.id] = (fc.name, dict(fc.args or {}))
                    yield sse("tool_call", {"id": fc.id, "name": fc.name, "args": fc.args or {}})
                for fr in event.get_function_responses():
                    result = dict(fr.response or {})
                    ok, summary = bool(result.get("ok")), summarize(fr.name, result)
                    name, args = calls.get(fr.id, (fr.name, {}))
                    logs.append(ToolCallLog(name=name, args=args, ok=ok, summary=summary))
                    yield sse("tool_result", {"id": fr.id, "name": fr.name, "ok": ok, "summary": summary})
                    r = ctx.current_restaurant
                    if r is not None and r.id != restaurant_id:
                        restaurant_id = r.id
                        yield sse("restaurant", {"restaurant_id": str(r.id), "name": r.name, "name_ar": r.name_ar})
                if visible and event.author == "foodies":
                    texts.append(visible)
            # An order card must show a real order; if the model invented one, ask it once to build the cart.
            if attempt == 0 and await unknown_order_ids(ctx, final_content(texts)):
                message = FIX_ORDER_CARD
                continue
            break
    except Exception:
        log.exception("chat turn failed")
        yield error_event("model_error", ctx.locale)
        return

    content = final_content(texts)
    if not content:
        yield error_event("model_error", ctx.locale)
        return
    msg = await ctx.foodies.conversations.log_assistant_message(ctx.conversation_id, content, logs)
    yield sse("message", {"message_id": str(msg.id), "content": content, "created_at": msg.created_at.isoformat()})


async def stream(ctx: RequestContext, text: str) -> AsyncIterator[str]:
    """Wrap run_turn with keep-alive pings and a guaranteed final `done` event."""
    queue: asyncio.Queue = asyncio.Queue()

    async def produce() -> None:
        try:
            async with _turns:
                async for frame in run_turn(ctx, text):
                    await queue.put(frame)
        except Exception:
            log.exception("chat stream failed")
            await queue.put(error_event("internal_error", ctx.locale))
        finally:
            await queue.put(_DONE)

    task = asyncio.create_task(produce())
    try:
        while True:
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=PING_EVERY_S)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            if frame is _DONE:
                break
            yield frame
        yield sse("done", {})
    finally:
        if not task.done():
            task.cancel()
