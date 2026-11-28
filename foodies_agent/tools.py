"""ADK function tools. Each is a thin wrapper over one foodies_core service call.

- User, conversation and location come from the request context, never from model arguments.
- Results are small JSON dicts (`{"ok": true, ...}` / `{"ok": false, "error": ...}`); core errors are
  returned to the model, not raised, so it can recover (e.g. ask which restaurant).
- `summarize()` turns a result into the one-line `summary` used for SSE `tool_result` and the message log.
"""

from __future__ import annotations

import functools
import logging
from decimal import Decimal
from typing import Any
from uuid import UUID

from foodies_core.scoring import hard_filter
from pydantic import BaseModel, Field

from foodies_agent.context import RequestContext, get_context
from foodies_agent.instructions import taste_service

log = logging.getLogger(__name__)

MAX_MENU_RESULTS = 12


class OrderItem(BaseModel):
    menu_item_id: str = Field(description="Menu item id from recommend/search_menu")
    quantity: int = Field(1, ge=1, le=20)
    note: str | None = None


class ToolError(Exception):
    """A tool-level failure reported back to the model as `{"ok": false, "error": code, **extra}`."""

    def __init__(self, code: str, **extra: Any):
        super().__init__(code)
        self.extra = extra


def _tool(fn):
    """Catch errors and add `ok: true`. Keeps the original signature for ADK's schema."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return {"ok": True, **(await fn(*args, **kwargs))}
        except ToolError as exc:
            return {"ok": False, "error": str(exc), **exc.extra}
        except Exception as exc:  # core FoodiesError and anything unexpected
            code = getattr(exc, "code", None)
            if code is None:
                log.exception("tool %s failed", fn.__name__)
            message = getattr(exc, "message", None) or str(exc) or "unexpected error"
            return {"ok": False, "error": code or "upstream_error", "message": message[:200]}

    return wrapper


# ---------------------------------------------------------------- helpers

def _num(v: Any) -> Any:
    return float(v) if isinstance(v, Decimal) else v


def _uuid(value: str, what: str) -> UUID:
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise ToolError(f"invalid_{what}") from exc


def _restaurant(ctx: RequestContext) -> Any:
    if ctx.current_restaurant is None:
        raise ToolError("no_restaurant")
    return ctx.current_restaurant


def _match_view(m: Any) -> dict:
    return {"id": str(m.id), "name": m.name, "name_ar": m.name_ar, "cuisine": m.cuisine,
            "district": m.district, "score": round(float(getattr(m, "score", 1.0)), 2)}


async def _switch_restaurant(ctx: RequestContext, restaurant: Any) -> None:
    if ctx.current_restaurant is None or ctx.current_restaurant.id != restaurant.id:
        await ctx.foodies.conversations.set_current_restaurant(ctx.conversation_id, restaurant.id)
        ctx.current_restaurant = restaurant


async def _restaurant_for(ctx: RequestContext, ref: str | None) -> Any:
    """The restaurant a tool works on: `ref` (a name or id the user gave), else the current one.

    A named restaurant becomes the conversation's current restaurant, so naming one costs no extra
    find_restaurant / set_current_restaurant round trips. An unclear name returns the candidates."""
    ref = (ref or "").strip()
    if not ref:
        return _restaurant(ctx)
    try:
        rid = UUID(ref)
    except ValueError:
        rid = None
    if rid is not None:
        restaurant = await ctx.foodies.restaurants.get(rid)
    else:
        matches = await ctx.foodies.restaurants.find(ref)
        if not matches:
            raise ToolError("restaurant_not_found")
        top = matches[0]
        if len(matches) > 1 and matches[1].score > top.score - 0.1:
            raise ToolError("restaurant_ambiguous", matches=[_match_view(m) for m in matches])
        restaurant = top
    await _switch_restaurant(ctx, restaurant)
    return restaurant


def _order_view(order: Any) -> dict:
    return {
        "order_id": str(order.id),
        "restaurant": order.restaurant_name,
        "status": order.status,
        "items": [
            {"order_item_id": str(li.id), "name": li.name, "quantity": li.quantity,
             "line_total": _num(li.line_total)}
            for li in order.items
        ],
        "total": _num(order.total),
    }


def _pref_view(p: Any) -> dict:
    return {"id": str(p.id), "kind": p.kind, "subject": p.subject, "value": p.value, "strength": p.strength}


def _short(text: str | None, n: int = 110) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------------------------------------------------------------- restaurants

@_tool
async def find_restaurant(query: str) -> dict:
    """Find restaurants on the platform by name or cuisine (Arabic or English). Empty query lists all.

    Args:
        query: what the user called the restaurant, e.g. "spice route" or "سبايس روت" or "sushi".
    """
    matches = await get_context().foodies.restaurants.find(query)
    return {"matches": [_match_view(m) for m in matches]}


@_tool
async def set_current_restaurant(restaurant_id: str) -> dict:
    """Set the restaurant the user is ordering from in this conversation.

    Args:
        restaurant_id: id from find_restaurant or resolve_location.
    """
    ctx = get_context()
    rid = _uuid(restaurant_id, "restaurant_id")
    restaurant = await ctx.foodies.restaurants.get(rid)
    await _switch_restaurant(ctx, restaurant)
    return {"restaurant": {"id": str(restaurant.id), "name": restaurant.name, "cuisine": restaurant.cuisine}}


@_tool
async def resolve_location() -> dict:
    """Find which restaurant the user's dropped map pin is inside, plus the nearest ones."""
    ctx = get_context()
    if not ctx.location:
        raise ToolError("no_location")
    res = await ctx.foodies.restaurants.resolve_location(ctx.location["lat"], ctx.location["lng"])
    inside = {"id": str(res.inside.id), "name": res.inside.name} if res.inside else None
    return {
        "inside": inside,
        "nearby": [{"id": str(n.id), "name": n.name, "distance_m": round(n.distance_m)} for n in res.nearby],
    }


# ---------------------------------------------------------------- menu

@_tool
async def search_menu(
    query: str = "",
    category: str | None = None,
    max_price: float | None = None,
    vegetarian_only: bool = False,
    restaurant: str | None = None,
) -> dict:
    """Search the current restaurant's menu. Items that conflict with the user's allergies, diet or strong
    dislikes are removed from `items` and listed in `hidden` with the reason: those dishes ARE on the menu,
    so say they were left out and why (e.g. "it contains peanuts"), never that the restaurant lacks them.

    Args:
        query: words to match (dish, ingredient, style); empty lists everything.
        category: optional category filter, e.g. "main", "side", "drink", "dessert".
        max_price: optional maximum price in SAR.
        vegetarian_only: only vegetarian items.
        restaurant: optional restaurant name or id the user just named (e.g. "Tandoor House"); it becomes
            the current restaurant, so no find_restaurant / set_current_restaurant call is needed first.
            Leave empty to use the current restaurant.
    """
    ctx = get_context()
    restaurant = await _restaurant_for(ctx, restaurant)
    constraints = await ctx.foodies.preferences.constraints()
    items = await ctx.foodies.menu.search(
        restaurant.id, query=query, category=category,
        max_price=Decimal(str(max_price)) if max_price is not None else None,
        vegetarian_only=vegetarian_only, constraints=None,
    )
    items, hidden = hard_filter(items, constraints)
    return {
        "restaurant": restaurant.name,
        "hidden": [_hidden_view(h) for h in hidden],
        "items": [
            {"id": str(i.id), "name": i.name, "category": i.category, "price": _num(i.price),
             "spice_level": i.spice_level, "is_vegetarian": i.is_vegetarian, "allergens": list(i.allergens),
             "description": _short(i.description)}
            for i in items[:MAX_MENU_RESULTS]
        ],
        "more": max(0, len(items) - MAX_MENU_RESULTS),
    }


@_tool
async def get_menu_item(item_id: str) -> dict:
    """Full details of one menu item, including ingredients and allergens. `hidden_reason` is set when the
    dish clashes with the user's allergies, diet or strong dislikes (e.g. "contains sesame"): tell the user
    that reason whenever you mention the dish.

    Args:
        item_id: menu item id from search_menu or recommend.
    """
    ctx = get_context()
    i = await ctx.foodies.menu.get(_uuid(item_id, "item_id"))
    _, hidden = hard_filter([i], await ctx.foodies.preferences.constraints())
    return {"item": {
        "id": str(i.id), "name": i.name, "name_ar": i.name_ar, "description": i.description,
        "category": i.category, "price": _num(i.price), "is_vegetarian": i.is_vegetarian,
        "is_vegan": i.is_vegan, "spice_level": i.spice_level, "ingredients": list(i.ingredients),
        "allergens": list(i.allergens), "is_available": i.is_available,
        "hidden_reason": _hidden_view(hidden[0])["reason"] if hidden else None,
    }}


@_tool
async def recommend(
    request: str = "",
    category: str | None = None,
    max_price: float | None = None,
    limit: int = 5,
    restaurant: str | None = None,
) -> dict:
    """Personalised picks at the current restaurant, ranked using the user's preferences, allergies, past
    orders and ratings at ANY restaurant. Each candidate has a one-line `reason` to tell the user; `hidden`
    lists what was filtered out for safety/diet reasons.

    Args:
        request: what the user asked for, e.g. "something spicy" (optional).
        category: optional category filter, e.g. "main", "dessert", "drink".
        max_price: optional maximum price in SAR.
        limit: number of picks (1-8).
        restaurant: optional restaurant name or id the user just named (e.g. "Tandoor House"); it becomes
            the current restaurant, so no find_restaurant / set_current_restaurant call is needed first.
            Leave empty to use the current restaurant.
    """
    ctx = get_context()
    restaurant = await _restaurant_for(ctx, restaurant)
    rec = await ctx.foodies.recommendations.recommend(
        restaurant.id, query=request, category=category,
        max_price=Decimal(str(max_price)) if max_price is not None else None,
        limit=max(1, min(int(limit), 8)),
    )
    return {
        "restaurant": restaurant.name,
        "candidates": [
            {"id": str(c.id), "name": c.name, "category": c.category, "price": _num(c.price),
             "spice_level": c.spice_level, "is_vegetarian": c.is_vegetarian, "allergens": list(c.allergens),
             "reason": c.reason, "warnings": list(c.warnings)}
            for c in rec.candidates
        ],
        "hidden": [_hidden_view(h) for h in rec.hidden],
    }


def _hidden_view(h: Any) -> dict:
    if isinstance(h, dict):
        return {"reason": h.get("reason"), "count": h.get("count"), "names": h.get("names", [])[:5]}
    return {"reason": h.reason, "count": h.count, "names": list(h.names)[:5]}


# ---------------------------------------------------------------- memory

@_tool
async def remember_preference(
    kind: str,
    subject: str,
    strength: int = 1,
    value: str | None = None,
    evidence: str = "",
) -> dict:
    """Save a lasting preference to the user's taste profile (used at every restaurant). Saving the same
    kind+subject again replaces the old one.

    Args:
        kind: one of "allergy", "diet", "like", "dislike", "cuisine", "spice", "budget".
        subject: what it is about: allergen ("peanut", "gluten"), diet ("vegetarian"), ingredient or dish
            ("chicken", "mushroom"), cuisine ("indian"); use "spice" for spice and "budget" for budget.
        strength: -2..2 (2 love, 1 like, -1 dislike, -2 never). Allergies are -2, diets 2. When the user
            comes around on something they disliked ("I'm fine with mushrooms now"), save kind "like"; it
            replaces the dislike.
        value: spice level "0".."3" for kind spice; max SAR per main for kind budget; otherwise empty.
        evidence: the user's words, quoted briefly.
    """
    ctx = get_context()
    change = await ctx.foodies.preferences.remember_change(
        kind, subject, strength=strength, value=value, source="stated",
        evidence=evidence or None, conversation_id=ctx.conversation_id,
    )
    ctx.prompt_cache.clear()  # the taste profile changed
    result = {"preference": _pref_view(change.preference), "superseded": change.previous is not None}
    if change.previous is not None:
        result["previous"] = _pref_view(change.previous)
    return result


@_tool
async def forget_preference(kind: str, subject: str) -> dict:
    """Remove a preference the user withdrew (e.g. "I'm not vegetarian anymore").

    Args:
        kind: the preference kind, e.g. "diet".
        subject: the preference subject, e.g. "vegetarian".
    """
    ctx = get_context()
    retracted = await ctx.foodies.preferences.forget_by_subject(kind, subject)
    ctx.prompt_cache.clear()
    return {"retracted": _pref_view(retracted)}


@_tool
async def get_taste_profile() -> dict:
    """The user's saved preferences, strongest taste signals and recent ratings."""
    profile = await taste_service(get_context().foodies).profile(top=8)
    return {
        "preferences": [_pref_view(p) for p in profile.preferences],
        "affinities": [
            {"type": a.attribute_type, "value": a.attribute_value, "score": round(float(a.score), 2)}
            for a in profile.affinities
        ],
        "recent_ratings": [
            {"item": r.item_name, "restaurant": r.restaurant_name, "stars": r.stars, "comment": r.comment}
            for r in profile.recent_ratings[:5]
        ],
    }


# ---------------------------------------------------------------- orders

@_tool
async def propose_order(items: list[OrderItem]) -> dict:
    """Create a draft order at the current restaurant (not confirmed). Put mains, sides and drinks in one
    order. To change a cart, call this again with the full new list: it replaces the earlier draft.

    Args:
        items: lines with menu_item_id, quantity (default 1) and an optional note.
    """
    ctx = get_context()
    restaurant = _restaurant(ctx)
    if not items:
        raise ToolError("empty_order")
    from foodies_core.models import OrderLineIn  # lazy: the unit tests run without core installed

    lines = []
    for raw in items:
        item = raw if isinstance(raw, OrderItem) else OrderItem.model_validate(raw)
        lines.append(OrderLineIn(menu_item_id=_uuid(item.menu_item_id, "menu_item_id"),
                                 quantity=item.quantity, note=item.note))
    # One open cart per conversation: cancel earlier drafts so a stale OrderCard can't be confirmed.
    for old in await ctx.foodies.orders.recent(limit=10):
        if old.conversation_id == ctx.conversation_id and old.lifecycle == "draft":
            await ctx.foodies.orders.cancel(old.id)
    order = await ctx.foodies.orders.propose(restaurant.id, lines, conversation_id=ctx.conversation_id)
    return _order_view(order)


@_tool
async def get_order(order_id: str) -> dict:
    """Current status and contents of one of the user's orders.

    Args:
        order_id: the order id.
    """
    return _order_view(await get_context().foodies.orders.get(_uuid(order_id, "order_id")))


@_tool
async def confirm_order(order_id: str) -> dict:
    """Confirm (place) a draft order. Call only if the user's latest message explicitly confirms this exact
    order.

    Args:
        order_id: the draft order id from propose_order.
    """
    return _order_view(await get_context().foodies.orders.confirm(_uuid(order_id, "order_id")))


@_tool
async def cancel_order(order_id: str) -> dict:
    """Cancel one of the user's orders.

    Args:
        order_id: the order id.
    """
    return _order_view(await get_context().foodies.orders.cancel(_uuid(order_id, "order_id")))


BASE_TOOLS = [
    find_restaurant, set_current_restaurant, resolve_location, search_menu, get_menu_item, recommend,
    remember_preference, forget_preference, get_taste_profile, propose_order, get_order, cancel_order,
]


def tools_for(settings: Any, genui_on: bool) -> list:
    """`confirm_order` exists only without GenUI; with GenUI the user confirms in the OrderCard."""
    return BASE_TOOLS if genui_on else [*BASE_TOOLS, confirm_order]


# ---------------------------------------------------------------- summaries

def summarize(name: str, result: dict) -> str:
    """Human-readable one-liner (≤ 120 chars) for the UI progress chip and admin logs."""
    if not result.get("ok", False):
        text = f"{name} failed: {result.get('error', 'error')}"
    elif name == "find_restaurant":
        names = [m["name"] for m in result.get("matches", [])]
        text = f"Found {len(names)} restaurant(s): {', '.join(names)}" if names else "No matching restaurant"
    elif name == "set_current_restaurant":
        text = f"Now ordering from {result['restaurant']['name']}"
    elif name == "resolve_location":
        inside = result.get("inside")
        text = f"You are at {inside['name']}" if inside else f"{len(result.get('nearby', []))} restaurants nearby"
    elif name == "search_menu":
        text = f"{len(result.get('items', []))} menu item(s) found"
        hidden = sum(int(h.get("count") or 0) for h in result.get("hidden", []))
        if hidden:
            text += f", {hidden} hidden for your safety/diet"
    elif name == "get_menu_item":
        text = f"Looked up {result['item']['name']}"
    elif name == "recommend":
        hidden = sum(int(h.get("count") or 0) for h in result.get("hidden", []))
        text = f"{len(result.get('candidates', []))} picks"
        if hidden:
            text += f", {hidden} hidden for your safety/diet"
    elif name == "remember_preference":
        p = result["preference"]
        what = f"{p['kind']} {p['subject']}" + (f" = {p['value']}" if p.get("value") else "")
        text = ("Updated: " if result.get("superseded") else "Remembered: ") + what
    elif name == "forget_preference":
        p = result["retracted"]
        text = f"Forgot: {p['kind']} {p['subject']}"
    elif name == "get_taste_profile":
        text = f"Loaded taste profile ({len(result.get('preferences', []))} preferences)"
    elif name in ("propose_order", "get_order", "confirm_order", "cancel_order"):
        text = f"Order {result.get('status', '')}: {len(result.get('items', []))} item(s), {result.get('total')} SAR"
    else:
        text = f"{name} done"
    return _short(text, 120)
