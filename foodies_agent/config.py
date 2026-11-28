"""Environment configuration for the agent service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class AgentEnv:
    supabase_jwks_url: str = ""
    supabase_db_url: str = ""          # session pooler URL; empty → in-memory ADK sessions (dev/tests)
    openrouter_api_key: str = ""
    allowed_origins: list[str] = field(default_factory=list)
    settings_ttl_s: float = 30.0

    @classmethod
    def from_env(cls) -> AgentEnv:
        origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173")
        return cls(
            supabase_jwks_url=os.getenv("SUPABASE_JWKS_URL", ""),
            supabase_db_url=os.getenv("SUPABASE_DB_URL", ""),
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
            allowed_origins=[o.strip() for o in origins.split(",") if o.strip()],
        )


ENV = AgentEnv.from_env()
