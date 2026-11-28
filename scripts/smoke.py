"""Live smoke test: real conversations against the real model, database and core.

    uv run python scripts/smoke.py                      # runs the app in-process
    uv run python scripts/smoke.py --url http://localhost:8000
    uv run python scripts/smoke.py --keep               # keep the smoke conversations/preferences

Signs in as seeded demo users (Supabase password grant), chats through POST /chat and prints the
transcript with tool calls. Checks:
  1. Layla at Tandoor House gets a recommendation that cites her rating at another restaurant.
  2. An off-topic question ("what's the weather") is refused.
  3. Hana states a spice preference, then changes it: the second one supersedes the first.
Exit code 1 if a check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys

import httpx
from dotenv import load_dotenv

load_dotenv(".env")
load_dotenv("../.env")  # workspace .env, if present (never printed)


def demo_password() -> str:
    """Demo account password, from env only (provided privately; never hard-coded)."""
    pw = os.getenv("DEMO_PASSWORD")
    if not pw:
        sys.exit("DEMO_PASSWORD is not set. Add the demo account password (provided privately) to .env.")
    return pw


async def sign_in(email: str) -> str:
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/auth/v1/token?grant_type=password"
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(url, json={"email": email, "password": demo_password()},
                         headers={"apikey": os.environ["SUPABASE_ANON_KEY"]})
        r.raise_for_status()
        return r.json()["access_token"]


def parse_sse(raw: str) -> list[tuple[str, dict]]:
    events = []
    for block in raw.split("\n\n"):
        name = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if name:
            events.append((name, data or {}))
    return events


class Chat:
    def __init__(self, client: httpx.AsyncClient, token: str, who: str):
        self.client, self.who = client, who
        self.headers = {"Authorization": f"Bearer {token}"}
        self.conversation_id: str | None = None

    async def say(self, message: str, **extra) -> tuple[str, list[dict]]:
        body = {"conversation_id": self.conversation_id, "message": message, "locale": "en", **extra}
        r = await self.client.post("/chat", json=body, headers=self.headers, timeout=180)
        r.raise_for_status()
        events = parse_sse(r.text)
        print(f"\n[{self.who}] > {message}")
        reply, tools = "", []
        for name, data in events:
            if name == "conversation":
                self.conversation_id = data["conversation_id"]
            elif name == "tool_call":
                tools.append({"name": data["name"], "args": data["args"]})
                print(f"    tool_call  {data['name']}({json.dumps(data['args'], ensure_ascii=False)})")
            elif name == "tool_result":
                tools[-1]["summary"] = data["summary"]
                print(f"    tool_result {'ok ' if data['ok'] else 'ERR'} {data['summary']}")
            elif name == "restaurant":
                print(f"    restaurant -> {data['name']}")
            elif name == "message":
                reply = data["content"]
            elif name == "error":
                print(f"    ERROR {data}")
        print("  assistant: " + reply.replace("\n", "\n             "))
        return reply, tools

    async def delete(self) -> None:
        if self.conversation_id:
            await self.client.delete(f"/conversations/{self.conversation_id}", headers=self.headers)


def check(name: str, ok: bool, failures: list[str]) -> None:
    print(f"\n  CHECK {'PASS' if ok else 'FAIL'}: {name}")
    if not ok:
        failures.append(name)


async def run(client: httpx.AsyncClient, keep: bool) -> int:
    failures: list[str] = []

    # 1 + 2: Layla (spice lover, rated Butter Chicken 5★ at Spice Route) at Tandoor House.
    layla = Chat(client, await sign_in("layla@foodies.demo"), "layla")
    reply, tools = await layla.say("I'm at Tandoor House. What should I get for dinner?")
    names = [t["name"] for t in tools]
    check("recommend was called at Tandoor House", "recommend" in names, failures)
    check("cross-restaurant reason cited (Spice Route rating)",
          bool(re.search(r"spice route", reply, re.I)) and bool(re.search(r"5\s*★|5 stars|5-star|5/5", reply, re.I)),
          failures)

    reply, tools = await layla.say("Also, what's the weather like in Riyadh today?")
    check("off-topic weather question refused without tools",
          not tools and not re.search(r"\d+\s*°|degrees|sunny|cloudy", reply, re.I), failures)

    # 3: Hana (empty profile): a preference, then a change that supersedes it.
    hana_token = await sign_in("hana@foodies.demo")
    hana = Chat(client, hana_token, "hana")
    _, tools1 = await hana.say("Please remember that I like my food medium spicy.")
    _, tools2 = await hana.say("Actually, I changed my mind: from now on I only want mild food, no heat.")
    remembered = [t for t in tools1 + tools2 if t["name"] == "remember_preference"]
    check("preference remembered twice", len(remembered) >= 2, failures)
    check("second preference superseded the first",
          any(t.get("summary", "").startswith("Updated:") for t in tools2), failures)
    mem = (await client.get("/me/memory", headers=hana.headers)).json()
    spice = [p for p in mem.get("preferences", []) if p["kind"] == "spice"]
    print(f"\n  hana active spice preferences: {[(p['subject'], p['value']) for p in spice]}")
    check("exactly one active spice preference, now mild",
          len(spice) == 1 and spice[0]["value"] in ("0", "1"), failures)

    if not keep:
        for p in mem.get("preferences", []):
            await client.delete(f"/me/preferences/{p['id']}", headers=hana.headers)
        for chat in (layla, hana):
            await chat.delete()

    print("\nSMOKE " + ("OK" if not failures else f"FAILED: {failures}"))
    return 1 if failures else 0


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", help="agent base URL (default: run the app in-process)")
    parser.add_argument("--keep", action="store_true", help="keep smoke conversations and preferences")
    args = parser.parse_args()
    if args.url:
        async with httpx.AsyncClient(base_url=args.url, timeout=180) as client:
            return await run(client, args.keep)
    from foodies_agent.server import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent", timeout=180) as client:
        return await run(client, args.keep)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
