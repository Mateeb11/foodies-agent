"""HTTP layer: auth, admin gating, error mapping, JSON numbers — with a fake core facade."""

from decimal import Decimal
from types import SimpleNamespace as NS
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from foodies_core.errors import NotFound

from foodies_agent import server
from foodies_agent.auth import current_user
from foodies_agent.context import CurrentUser


def _user(role):
    return CurrentUser(id=UUID(int=1), email="x@foodies.demo", role=role, jwt="t")


@pytest.fixture
def client(monkeypatch):
    calls = {}

    async def key_status():
        return [NS(provider="openai", has_key=False), NS(provider="gemini", has_key=True)]

    async def update(patch):
        calls["patch"] = patch
        return {"provider": patch.provider, "model": patch.model}

    async def get_order(order_id):
        raise NotFound("Order not found")

    async def cards(ids):
        return [{"id": str(ids[0]), "price": Decimal("12.50")}]

    async def start(title):
        return {"id": str(UUID(int=9)), "title": title}

    async def users():
        return []

    async def overview():
        return {"users_total": 5, "revenue": Decimal("1301.00"), "avg_rating": 4.4, "recent": []}

    fake = NS(settings=NS(key_status=key_status, update=update), orders=NS(get=get_order), menu=NS(cards=cards),
              conversations=NS(start=start), admin=NS(users=users, overview=overview))

    async def facade(user):
        return fake

    monkeypatch.setattr(server, "user_facade", facade)
    role = {"value": "user"}
    server.app.dependency_overrides[current_user] = lambda: _user(role["value"])
    yield TestClient(server.app), role, calls
    server.app.dependency_overrides.clear()


def test_health_needs_no_token():
    assert TestClient(server.app).get("/health").json() == {"ok": True}


def test_missing_token_is_401():
    r = TestClient(server.app).get("/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"


def test_admin_routes_reject_users(client):
    c, role, _ = client
    r = c.get("/admin/users")
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_allowed"


def test_admin_overview_is_admin_only(client):
    c, role, _ = client
    r = c.get("/admin/overview")
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_allowed"
    role["value"] = "admin"
    r = c.get("/admin/overview")
    assert r.status_code == 200
    assert r.json() == {"users_total": 5, "revenue": 1301.0, "avg_rating": 4.4, "recent": []}  # money as a number


def test_core_errors_map_to_http(client):
    c, _, _ = client
    r = c.get(f"/orders/{UUID(int=5)}")
    assert r.status_code == 404 and r.json() == {"error": {"code": "not_found", "message": "Order not found"}}


def test_money_is_a_json_number(client):
    c, _, _ = client
    r = c.get(f"/menu-items?ids={UUID(int=7)}")
    assert r.json()[0]["price"] == 12.5


def test_switching_to_provider_without_key_is_422(client):
    c, role, calls = client
    role["value"] = "admin"
    r = c.put("/admin/settings", json={"provider": "openai", "model": "gpt-5.5"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "provider_key_missing"
    r = c.put("/admin/settings", json={"provider": "gemini", "model": "gemini-3.8-flash"})
    assert r.status_code == 200 and calls["patch"].provider == "gemini"


def test_admin_cannot_chat_or_start_conversations(client):
    c, role, _ = client
    role["value"] = "admin"
    r = c.post("/chat", json={"message": "hi"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "admin_cannot_chat"
    r = c.post("/conversations", json={})
    assert r.status_code == 403 and r.json()["error"]["code"] == "admin_cannot_chat"
    assert c.get("/admin/users").status_code == 200  # admin endpoints unchanged


def test_users_can_start_conversations(client):
    c, _, _ = client
    r = c.post("/conversations", json={"title": "Dinner"})
    assert r.status_code == 200 and r.json()["title"] == "Dinner"


def test_openrouter_models_list_featured_gemini_first(client, monkeypatch):
    c, role, _ = client
    role["value"] = "admin"
    data = [{"id": "z/model", "name": "Z"}, {"id": "google/gemini-3.8-flash", "name": "Google: Gemini 3.8 Flash"},
            {"id": "a/model", "name": "A"}, {"id": "google/gemini-3.5-flash-lite", "name": "Google: Flash Lite"}]

    class FakeClient:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return NS(raise_for_status=lambda: None, json=lambda: {"data": data})

    monkeypatch.setattr(server.httpx, "AsyncClient", FakeClient)
    server._models_cache.clear()
    models = c.get("/admin/models?provider=openrouter").json()
    server._models_cache.clear()
    assert models == [
        {"id": "google/gemini-3.5-flash-lite", "name": "Gemini Flash-Lite (latest)"},
        {"id": "google/gemini-3.8-flash", "name": "Gemini Flash (latest)"},
        {"id": "a/model", "name": "A"},
        {"id": "z/model", "name": "Z"},
    ]
