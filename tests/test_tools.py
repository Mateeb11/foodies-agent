import inspect
from types import SimpleNamespace as NS
from uuid import uuid4

from foodies_agent import tools
from foodies_agent.context import set_context
from tests.fakes import SPICE_ROUTE, TANDOOR, make_ctx, pref, settings


async def test_tools_need_a_current_restaurant():
    set_context(make_ctx(current=None))
    for call in (tools.recommend(), tools.search_menu(), tools.propose_order(items=[])):
        assert await call == {"ok": False, "error": "no_restaurant"}


async def test_find_and_set_restaurant_updates_context():
    ctx = make_ctx()
    set_context(ctx)
    found = await tools.find_restaurant("tandoor house")
    assert found["ok"] and found["matches"][0]["name"] == "Tandoor House"
    res = await tools.set_current_restaurant(found["matches"][0]["id"])
    assert res == {"ok": True, "restaurant": {"id": str(TANDOOR.id), "name": "Tandoor House", "cuisine": "indian"}}
    assert ctx.current_restaurant is TANDOOR
    assert ctx.foodies.conversations.current[ctx.conversation_id] == TANDOOR.id


async def test_core_errors_are_returned_not_raised():
    set_context(make_ctx())
    res = await tools.set_current_restaurant("00000000-0000-4000-a000-000000000999")
    assert res["ok"] is False and res["error"] == "not_found"
    assert (await tools.set_current_restaurant("not-a-uuid"))["error"] == "invalid_restaurant_id"


async def test_resolve_location_requires_pin():
    set_context(make_ctx())
    assert (await tools.resolve_location())["error"] == "no_location"
    set_context(make_ctx(location={"lat": 24.7, "lng": 46.6}))
    res = await tools.resolve_location()
    assert res["inside"]["name"] == "Tandoor House" and res["nearby"][0]["distance_m"] == 12


async def test_recommend_is_compact_and_keeps_reason():
    ctx = make_ctx(current=TANDOOR)
    set_context(ctx)
    res = await tools.recommend(request="something creamy", max_price=50, limit=20)
    cand = res["candidates"][0]
    assert cand["reason"].startswith("You rated the Butter Chicken at Spice Route 5★")
    assert cand["price"] == 42.0 and isinstance(cand["price"], float)
    assert set(cand) == {"id", "name", "category", "price", "spice_level", "is_vegetarian", "allergens",
                         "reason", "warnings"}
    assert res["hidden"] == [{"reason": "contains peanut", "count": 1, "names": ["Peanut Chaat"]}]
    assert ctx.foodies.recommendations.last["limit"] == 8  # clamped
    assert tools.summarize("recommend", res) == "1 picks, 1 hidden for your safety/diet"


async def test_search_menu_caps_results_and_descriptions():
    set_context(make_ctx(current=TANDOOR))
    res = await tools.search_menu(query="")
    assert len(res["items"]) == tools.MAX_MENU_RESULTS and res["more"] == 7
    assert all(len(i["description"]) <= 110 for i in res["items"])


async def test_search_menu_reports_items_hidden_for_allergies():
    set_context(make_ctx(current=TANDOOR))
    res = await tools.search_menu(query="peanut")
    assert "Peanut Chaat" not in [i["name"] for i in res["items"]]
    assert res["hidden"] == [{"reason": "contains peanut", "count": 1, "names": ["Peanut Chaat"]}]
    assert tools.summarize("search_menu", res).endswith("1 hidden for your safety/diet")


async def test_get_menu_item_gives_the_reason_a_dish_is_hidden():
    set_context(make_ctx(current=TANDOOR))
    res = await tools.get_menu_item(item_id=str(TANDOOR.id))
    assert res["item"]["name"] == "Peanut Chaat"
    assert res["item"]["hidden_reason"] == "contains peanut"


async def test_remember_preference_reports_supersede():
    old = pref("spice", "spice", "2")
    ctx = make_ctx(active_prefs=[old])
    ctx.prompt_cache["x"] = "stale"
    set_context(ctx)
    res = await tools.remember_preference("spice", "spice", value="3", evidence="I want it hotter")
    assert res["ok"] and res["superseded"] is True and res["preference"]["value"] == "3"
    assert ctx.prompt_cache == {}  # dynamic context reloads after a memory change
    assert tools.summarize("remember_preference", res) == "Updated: spice spice = 3"
    new = await tools.remember_preference("allergy", "peanut", strength=-2)
    assert new["superseded"] is False


def test_confirm_order_only_without_genui():
    assert tools.confirm_order not in tools.tools_for(settings(), genui_on=True)
    assert tools.confirm_order in tools.tools_for(settings(), genui_on=False)


def test_tool_signatures_hide_context():
    for fn in tools.BASE_TOOLS + [tools.confirm_order]:
        params = inspect.signature(fn).parameters
        assert not {"user_id", "conversation_id", "ctx", "location"} & set(params), fn.__name__
        assert fn.__doc__, fn.__name__


def test_adk_builds_declarations_for_all_tools():
    from google.adk.tools import FunctionTool

    for fn in tools.BASE_TOOLS + [tools.confirm_order]:
        decl = FunctionTool(fn)._get_declaration()
        assert decl.name == fn.__name__


async def test_propose_order_replaces_the_earlier_draft_in_the_conversation():
    ctx = make_ctx(current=TANDOOR)
    set_context(ctx)
    other = await ctx.foodies.orders.propose(TANDOOR.id, [], conversation_id=uuid4())  # another chat
    item = {"menu_item_id": str(uuid4())}
    first = await tools.propose_order(items=[item])
    second = await tools.propose_order(items=[item, item])
    rows = {str(r.id): r for r in ctx.foodies.orders.rows}
    assert rows[first["order_id"]].lifecycle == "cancelled"
    assert rows[second["order_id"]].lifecycle == "draft" and other.lifecycle == "draft"


async def test_naming_a_restaurant_in_recommend_sets_it_in_one_step():
    ctx = make_ctx(current=None)
    set_context(ctx)
    res = await tools.recommend(request="", restaurant="Tandoor House")
    assert res["ok"] and res["restaurant"] == "Tandoor House"
    assert ctx.current_restaurant.id == TANDOOR.id
    assert ctx.foodies.conversations.current[ctx.conversation_id] == TANDOOR.id
    menu = await tools.search_menu(restaurant=str(TANDOOR.id))
    assert menu["ok"] and menu["restaurant"] == "Tandoor House"


async def test_unknown_or_ambiguous_restaurant_name_is_reported():
    ctx = make_ctx(current=None)
    set_context(ctx)
    assert await tools.recommend(restaurant="Burger Palace") == {"ok": False, "error": "restaurant_not_found"}

    async def two(query, limit=3):
        return [NS(**vars(TANDOOR), score=1.0), NS(**vars(SPICE_ROUTE), score=1.0)]

    ctx.foodies.restaurants.find = two
    res = await tools.recommend(restaurant="indian")
    assert res["error"] == "restaurant_ambiguous" and len(res["matches"]) == 2
    assert ctx.current_restaurant is None
