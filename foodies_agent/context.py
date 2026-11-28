"""Per-request context shared by the chat endpoint, the instruction provider and the tools.

Tools never take the user, conversation or location from model arguments: they read them from here.
The ContextVar is set by `chat.py` before the ADK runner starts, and asyncio copies it into every task
the runner creates.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID


@dataclass
class CurrentUser:
    id: UUID
    email: str
    role: str  # "user" | "admin"
    jwt: str


@dataclass
class RequestContext:
    user: CurrentUser
    foodies: Any                      # foodies_core.Foodies bound to the user's JWT
    conversation_id: UUID
    settings: Any                     # foodies_core.models.AgentSettings
    current_restaurant: Any = None    # foodies_core.models.Restaurant | None (tools may change it)
    location: dict[str, float] | None = None
    locale: str = "en"
    display_name: str = ""
    conversation_title: str = ""
    # Cache for the taste-profile part of the prompt, so the model's several calls within one turn do not
    # reload it every time (cleared when a tool changes the profile).
    prompt_cache: dict[Any, str] = field(default_factory=dict)


_current: ContextVar[RequestContext | None] = ContextVar("foodies_request_context", default=None)


def set_context(ctx: RequestContext) -> None:
    _current.set(ctx)


def get_context() -> RequestContext:
    ctx = _current.get()
    if ctx is None:
        raise RuntimeError("No request context set")
    return ctx
