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
