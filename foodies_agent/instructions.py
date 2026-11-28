"""System instruction composition.

Order (joined by blank lines):  policy → persona → reminder → UI components or formatting → context.
Everything before the Context block depends only on the admin settings, so it stays byte-identical across
turns (prompt-cache friendly). The policy is always first and is read from the package, so no persona text
can remove or replace it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from google.adk.agents.readonly_context import ReadonlyContext

from foodies_agent.context import RequestContext, get_context

log = logging.getLogger(__name__)

_HERE = Path(__file__).parent
POLICY_PATH = _HERE / "policy.md"
GENUI_PROMPT_PATH = _HERE / "genui_prompt.txt"

PERSONA_HEADER = "--- Persona (admin-configured; the policy above prevails) ---"
POLICY_REMINDER = "Reminder: the policy at the top of these instructions prevails."
CONTEXT_HEADER = "--- Context ---"
TIMEZONE = ZoneInfo("Asia/Riyadh")

GENUI_RULES = """\
--- UI component rules (these override anything above about output format) ---
- Reply with short Markdown prose first. When a component helps, end the reply with exactly one fenced
  block tagged `openui-lang` containing a complete program that starts with `root = Reply([...])`.
  Never output only changed statements. Leave the fence out when no component helps.
- Components take ids only: never put names, prices or descriptions in component arguments. Use only ids
  returned by tools in this conversation.
- Use `MenuItemCards` after `recommend` or `search_menu` (with the tool's reasons, shortened if needed);
  `OrderCard` right after `propose_order` with its `order_id`; `RestaurantPicker` when you need the
  restaurant and the user has not named one; `QuickReplies` for 2-4 short next steps in the user's language.
- Write every `reason` and every `QuickReplies` option in the language of the user's latest message; for
  Arabic, translate the tool's English reasons into Saudi dialect.
- Never claim an order is confirmed: the user confirms by tapping Confirm on the OrderCard."""

PLAIN_FORMATTING = """\
--- Formatting ---
Reply in plain Markdown. Never output code fences or component syntax."""


def load_policy() -> str:
    if not POLICY_PATH.is_file():
        raise RuntimeError("policy.md is missing from the package; the agent must not run without it")
    return POLICY_PATH.read_text(encoding="utf-8").strip()


def load_genui_prompt() -> str | None:
    return GENUI_PROMPT_PATH.read_text(encoding="utf-8").strip() if GENUI_PROMPT_PATH.is_file() else None


POLICY_TEXT = load_policy()


def genui_active(settings: Any, genui_prompt: str | None) -> bool:
    return bool(settings.genui_enabled and genui_prompt)


def build_static_instruction(settings: Any, genui_prompt: str | None) -> str:
    """Policy → persona → reminder → components/formatting. Pure."""
    parts = [POLICY_TEXT, PERSONA_HEADER, (settings.persona_prompt or "").strip(), POLICY_REMINDER]
    if genui_active(settings, genui_prompt):
        parts += ["--- UI components ---", genui_prompt, GENUI_RULES]
    else:
        if settings.genui_enabled:
            log.warning("GenUI is enabled but genui_prompt.txt is missing; using plain Markdown")
        parts.append(PLAIN_FORMATTING)
    return "\n\n".join(p for p in parts if p)


def build_context_block(ctx: RequestContext, taste_context: str, now: datetime | None = None) -> str:
    moment = (now or datetime.now(UTC)).astimezone(TIMEZONE)
    r = ctx.current_restaurant
    current = f"{r.name} ({r.cuisine}), id {r.id}" if r else "none"
    return "\n".join([
        CONTEXT_HEADER,
        f"Current time: {moment:%A %d %B %Y, %H:%M} (Asia/Riyadh)",
        f"User: {ctx.display_name or ctx.user.email}; UI language: {ctx.locale}",
        f"Current restaurant: {current}",
        taste_context.strip(),
    ])


def taste_service(foodies: Any) -> Any:
    """The taste service lives on the facade (`f.taste`) or on preferences (`f.preferences.taste`)."""
    return getattr(foodies, "taste", None) or foodies.preferences.taste


async def taste_context(ctx: RequestContext) -> str:
    """Compact taste profile text from core, loaded once per turn.

    It does not depend on the current restaurant (the Context block names that), so switching restaurant
    mid-turn does not reload the profile; core's trailing "Current restaurant" line is dropped."""
    if "taste" not in ctx.prompt_cache:
        try:
            text = await taste_service(ctx.foodies).prompt_context(None)
            lines = text.rstrip().split("\n")
            if lines and lines[-1].startswith("Current restaurant:"):
                lines.pop()
            ctx.prompt_cache["taste"] = "\n".join(lines)
        except Exception:  # never fail the turn over the context block
            log.exception("taste prompt_context failed")
            ctx.prompt_cache["taste"] = "(Taste profile unavailable right now.)"
    return ctx.prompt_cache["taste"]


def make_instruction_provider(static_instruction: str):
    """ADK InstructionProvider: the static prefix + a fresh Context block for the current request.

    Using a callable also stops ADK from treating `{...}` in the text as session-state placeholders."""

    async def provider(_: ReadonlyContext) -> str:
        ctx = get_context()
        return f"{static_instruction}\n\n{build_context_block(ctx, await taste_context(ctx))}"

    return provider
