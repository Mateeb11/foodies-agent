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

    fake = NS(settings=NS(key_status=key_status, update=update), orders=NS(get=get_order), menu=NS(cards=cards))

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
