"""SSE translation of one ADK turn, with a scripted model and fake core services."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from uuid import uuid4

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from foodies_agent import agent as agent_mod
from foodies_agent import chat, tools
from foodies_agent.instructions import build_static_instruction, make_instruction_provider
from tests.fakes import TANDOOR, make_ctx, settings


class ScriptedLlm(BaseLlm):
    """1st call: stream a sentence, then call find_restaurant + set_current_restaurant. 2nd call: answer."""

    model: str = "scripted"
    calls: int = 0
    seen_instructions: list = []

    async def generate_content_async(self, llm_request, stream=False):
        self.calls += 1
        self.seen_instructions.append(llm_request.config.system_instruction)
        if self.calls == 1:
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Looking it up.")]),
                              partial=True)
            yield LlmResponse(content=types.Content(role="model", parts=[
                types.Part(text="Looking it up."),
                types.Part(function_call=types.FunctionCall(id="c1", name="set_current_restaurant",
                                                            args={"restaurant_id": str(TANDOOR.id)})),
            ]))
        else:
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Welcome to ")]),
                              partial=True)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Tandoor House!")]),
                              partial=True)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Welcome to Tandoor House!")]))


async def test_run_turn_emits_contract_events(monkeypatch):
    ctx = make_ctx()
    ctx.foodies.taste = NS(prompt_context=lambda current: _async("TASTE"))
    logged = {}

    async def log_assistant_message(conv_id, content, tool_calls):
        logged.update(content=content, tool_calls=tool_calls)
        return NS(id=uuid4(), created_at=datetime(2026, 11, 28, tzinfo=UTC))

    ctx.foodies.conversations.log_assistant_message = log_assistant_message
    llm = ScriptedLlm()
    agent = LlmAgent(name="foodies", model=llm, tools=tools.tools_for(settings(), False),
                     instruction=make_instruction_provider(build_static_instruction(settings(), None)))
    runner = Runner(agent=agent, app_name="foodies", session_service=InMemorySessionService(),
                    auto_create_session=True)

    async def fake_bundle(_settings):
        return agent_mod.AgentBundle(runner=runner, spec=None, genui_on=False)

    monkeypatch.setattr(chat, "get_bundle", fake_bundle)
    frames = [f async for f in chat.stream(ctx, "I'm at Tandoor House")]
    events = [(f.split("\n")[0][7:], json.loads(f.split("\n")[1][6:])) for f in frames]
    names = [n for n, _ in events]

    assert names[0] == "conversation" and names[-1] == "done"
    assert names == ["conversation", "delta", "tool_call", "tool_result", "restaurant", "delta", "delta",
                     "message", "done"]
    assert dict(events)["restaurant"]["name"] == "Tandoor House"
    assert dict(events)["tool_result"] == {"id": "c1", "name": "set_current_restaurant", "ok": True,
                                           "summary": "Now ordering from Tandoor House"}
    assert logged["content"] == "Looking it up.\n\nWelcome to Tandoor House!"
    assert [t.name for t in logged["tool_calls"]] == ["set_current_restaurant"]
    # Second model call sees the updated restaurant in the dynamic context block.
    assert f"Current restaurant: Tandoor House (indian), id {TANDOOR.id}" in llm.seen_instructions[1]


async def test_model_failure_yields_error_then_done(monkeypatch):
    ctx = make_ctx()

    class Broken:
        def run_async(self, **kw):
            raise RuntimeError("boom")

    async def fake_bundle(_settings):
        return agent_mod.AgentBundle(runner=Broken(), spec=None, genui_on=False)

    monkeypatch.setattr(chat, "get_bundle", fake_bundle)
    frames = [f async for f in chat.stream(ctx, "hi")]
    names = [f.split("\n")[0][7:] for f in frames]
    assert names == ["conversation", "error", "done"]
    assert '"model_error"' in frames[1]


async def test_errors_are_in_saudi_arabic_for_arabic_ui(monkeypatch):
    ctx = make_ctx()
    ctx.locale = "ar"

    class Broken:
        def run_async(self, **kw):
            raise RuntimeError("boom")

    async def fake_bundle(_settings):
        return agent_mod.AgentBundle(runner=Broken(), spec=None, genui_on=False)

    monkeypatch.setattr(chat, "get_bundle", fake_bundle)
    frames = [f async for f in chat.stream(ctx, "هلا")]
    error = json.loads(frames[1].split("data: ", 1)[1])
    assert error == {"code": "model_error", "message": chat.ERROR_MESSAGES["model_error"][1]}
    assert "مو متاح الحين" in error["message"]


async def test_a_picked_restaurant_is_announced_before_the_model_runs(monkeypatch):
    ctx = make_ctx(current=TANDOOR)

    class Broken:
        def run_async(self, **kw):
            raise RuntimeError("boom")

    async def fake_bundle(_settings):
        return agent_mod.AgentBundle(runner=Broken(), spec=None, genui_on=False)

    monkeypatch.setattr(chat, "get_bundle", fake_bundle)
    frames = [f async for f in chat.stream(ctx, "I'm at Tandoor House")]
    assert [f.split("\n")[0][7:] for f in frames] == ["conversation", "restaurant", "error", "done"]
    assert '"Tandoor House"' in frames[1]


async def _async(value):
    return value


def test_final_content_keeps_only_the_last_reply_with_a_ui_block():
    draft = 'Any allergies?\n\n```openui-lang\nroot = Reply([OrderCard("draft_order_id")])\n```'
    final = 'Any allergies?\n\n```openui-lang\nroot = Reply([OrderCard("5ae065e6")])\n```'
    assert chat.final_content([draft, final]) == final
    assert chat.final_content(["Looking it up.", "Here you go."]) == "Looking it up.\n\nHere you go."
    assert chat.final_content(["Looking it up.", "  ", final]) == "Looking it up.\n\n" + final


async def test_an_invented_order_card_makes_the_model_build_the_order(monkeypatch):
    ctx = make_ctx()
    real = uuid4()
    logged = {}

    async def get(order_id):
        if order_id != real:
            raise LookupError("not found")
        return NS(id=real)

    async def log_assistant_message(conv_id, content, tool_calls):
        logged.update(content=content)
        return NS(id=uuid4(), created_at=datetime(2026, 11, 28, tzinfo=UTC))

    ctx.foodies.orders.get = get
    ctx.foodies.conversations.log_assistant_message = log_assistant_message
    seen = []

    def reply(text):
        part = types.Part(text=text)
        return NS(error_code=None, partial=False, author="foodies", content=types.Content(parts=[part]),
                  get_function_calls=lambda: [], get_function_responses=lambda: [])

    class Runner_:
        async def run_async(self, new_message, **kw):
            seen.append(new_message.parts[0].text)
            order_id = "..." if len(seen) == 1 else real
            yield reply(f'Here you go.\n\n```openui-lang\nroot = Reply([OrderCard("{order_id}")])\n```')

    async def fake_bundle(_settings):
        return agent_mod.AgentBundle(runner=Runner_(), spec=None, genui_on=True)

    monkeypatch.setattr(chat, "get_bundle", fake_bundle)
    frames = [f async for f in chat.stream(ctx, "Chickpea bowl and a juice")]
    assert seen == ["Chickpea bowl and a juice", chat.FIX_ORDER_CARD]
    assert f'OrderCard("{real}")' in logged["content"] and '"..."' not in logged["content"]
    assert frames[-1].startswith("event: done")


def test_ratings_made_with_the_stars_since_the_last_reply_reach_the_model():
    last_reply = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    def line(name, stars=None, at=None, comment=None):
        rating = NS(stars=stars, comment=comment, created_at=at) if stars else None
        return NS(name=name, rating=rating)

    orders = [NS(items=[line("Butter Chicken", 5, datetime(2026, 11, 28, 12, 3, tzinfo=UTC), "Perfect"),
                        line("Garlic Naan", 4, datetime(2026, 11, 27, tzinfo=UTC)),  # rated before: already known
                        line("Lassi")])]
    note = chat.ratings_note(orders, last_reply)
    assert note == '[Since your last reply the user rated in the app: ★5 Butter Chicken ("Perfect")]'
    assert chat.ratings_note(orders, datetime(2026, 11, 28, 13, 0, tzinfo=UTC)) is None
    assert chat.ratings_note(orders, None) is None  # a new conversation has no "last reply"
    req = chat.ChatRequest(message="how was it?")
    assert chat.model_message(req, None, note) == f"{note}\nhow was it?"
