"""Tiny in-memory stand-ins for the foodies_core facade (only what the tools touch)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace as NS
from uuid import UUID, uuid4

from foodies_core.models import Constraints

from foodies_agent.context import CurrentUser, RequestContext

SPICE_ROUTE = NS(id=uuid4(), name="Spice Route", name_ar="سبايس روت", cuisine="indian", district="Olaya")
TANDOOR = NS(id=uuid4(), name="Tandoor House", name_ar="بيت التندور", cuisine="indian", district="Malqa")


class NotFound(Exception):
    code = "not_found"
    message = "Not found"


def settings(**kw):
    base = dict(provider="openrouter", model="google/gemini-3.5-flash-lite", reasoning_effort=None,
                thinking_enabled=False, thinking_budget=None, genui_enabled=False,
                persona_prompt="You are warm and concise.", updated_at=datetime(2026, 11, 28, tzinfo=UTC))
    base.update(kw)
    return NS(**base)


class Restaurants:
    async def find(self, query, limit=3):
        return [NS(**vars(TANDOOR), score=0.93)] if "tandoor" in query.lower() else []

    async def get(self, rid):
        for r in (SPICE_ROUTE, TANDOOR):
            if r.id == rid:
                return r
        raise NotFound()

    async def resolve_location(self, lat, lng):
        return NS(inside=TANDOOR, nearby=[NS(**vars(TANDOOR), distance_m=12.4)])


class Conversations:
    def __init__(self):
        self.current = {}

    async def set_current_restaurant(self, conv_id, rid):
        self.current[conv_id] = rid
        return NS(id=conv_id, current_restaurant_id=rid)


class Recommendations:
    async def recommend(self, restaurant_id, query="", category=None, max_price=None, limit=5):
        self.last = dict(restaurant_id=restaurant_id, query=query, max_price=max_price, limit=limit)
        cand = NS(id=uuid4(), name="Murgh Makhani", category="main", price=Decimal("42.00"), spice_level=2,
                  is_vegetarian=False, allergens=["dairy"], score=4.2,
                  reason="You rated the Butter Chicken at Spice Route 5★ — this is the closest match here.",
                  warnings=[])
        return NS(restaurant_id=restaurant_id, candidates=[cand],
                  hidden=[{"reason": "contains peanut", "count": 1, "names": ["Peanut Chaat"]}])


def pref(kind, subject, value=None, strength=1):
    return NS(id=uuid4(), kind=kind, subject=subject, value=value, strength=strength, status="active")


class Preferences:
    def __init__(self, active=()):
        self._active = list(active)

    async def active(self):
        return list(self._active)

    async def remember_change(self, kind, subject, strength=1, value=None, source="stated", evidence=None,
                              conversation_id=None):
        new = pref(kind, subject, value, strength)
        old = next((p for p in self._active if p.kind == kind and p.subject == subject), None)
        self._active = [p for p in self._active if p is not old] + [new]
        return NS(preference=new, previous=old)

    async def constraints(self):
        return Constraints(allergens={"peanut"})


class Menu:
    async def get(self, item_id):
        return next(d for d in await self.search(None) if d.name == "Peanut Chaat")

    async def search(self, restaurant_id, **kw):
        dishes = [NS(id=uuid4(), name=f"Dish {n}", category="main", price=Decimal("30.5"), spice_level=1,
                     is_vegetarian=True, is_vegan=False, is_available=True, allergens=[], ingredients=[], tags=[],
                     dish_family="curry", description="x" * 300, name_ar="") for n in range(20)]
        dishes[0].name, dishes[0].allergens = "Peanut Chaat", ["peanut"]
        return dishes


class Orders:
    def __init__(self):
        self.rows = []

    async def recent(self, limit=5):
        return self.rows[-limit:]

    async def cancel(self, order_id):
        row = next(r for r in self.rows if r.id == order_id)
        row.lifecycle = row.status = "cancelled"
        return row

    async def propose(self, restaurant_id, lines, conversation_id=None):
        row = NS(id=uuid4(), conversation_id=conversation_id, lifecycle="draft", status="draft",
                 restaurant_name="Tandoor House", total=Decimal("10"),
                 items=[NS(id=uuid4(), name="Dish", quantity=li.quantity, line_total=Decimal("10")) for li in lines])
        self.rows.append(row)
        return row


def make_ctx(current=None, location=None, active_prefs=()):
    foodies = NS(restaurants=Restaurants(), conversations=Conversations(), recommendations=Recommendations(),
                 preferences=Preferences(active_prefs), menu=Menu(), orders=Orders())
    user = CurrentUser(id=UUID(int=11), email="layla@foodies.demo", role="user", jwt="t")
    return RequestContext(user=user, foodies=foodies, conversation_id=uuid4(), settings=settings(),
                          current_restaurant=current, location=location)
