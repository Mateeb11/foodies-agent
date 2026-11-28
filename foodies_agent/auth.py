"""Supabase access-token verification (ES256 via the project JWKS)."""

from __future__ import annotations

import asyncio
from functools import lru_cache
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, Header

from foodies_agent.config import ENV
from foodies_agent.context import CurrentUser


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


@lru_cache(maxsize=1)
def _jwks_client() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(ENV.supabase_jwks_url, cache_keys=True, lifespan=3600)


def verify_token(token: str, jwks: jwt.PyJWKClient | None = None) -> CurrentUser:
    """Verify a Supabase access token and return the user it identifies. Raises AuthError."""
    try:
        key = (jwks or _jwks_client()).get_signing_key_from_jwt(token)
        # Small leeway: a freshly issued token can look "not yet valid" with a few seconds of clock skew.
        claims = jwt.decode(token, key.key, algorithms=["ES256"], audience="authenticated", leeway=30)
        app_meta = claims.get("app_metadata") or {}
        return CurrentUser(
            id=UUID(claims["sub"]),
            email=claims.get("email", ""),
            role="admin" if app_meta.get("role") == "platform_admin" else "user",
            jwt=token,
        )
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise AuthError(401, "unauthorized", "Invalid or expired token.") from exc


async def current_user(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthError(401, "unauthorized", "Missing bearer token.")
    # PyJWKClient may fetch the key set over the network: keep it off the event loop.
    return await asyncio.to_thread(verify_token, authorization[7:].strip())


async def admin_user(user: Annotated[CurrentUser, Depends(current_user)]) -> CurrentUser:
    if user.role != "admin":
        raise AuthError(403, "not_allowed", "Admin only.")
    return user


async def diner_user(user: Annotated[CurrentUser, Depends(current_user)]) -> CurrentUser:
    """Chat is for diners: the platform admin manages the agent but does not order food."""
    if user.role == "admin":
        raise AuthError(403, "admin_cannot_chat", "Admin accounts cannot chat. Sign in with a diner account.")
    return user


User = Annotated[CurrentUser, Depends(current_user)]
Admin = Annotated[CurrentUser, Depends(admin_user)]
Diner = Annotated[CurrentUser, Depends(diner_user)]
