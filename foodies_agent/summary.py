"""Admin AI summary of a user's taste profile (POST /admin/users/{id}/summary)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import litellm

from foodies_agent.agent import get_settings, resolve_model

SYSTEM = (
    "Summarise this diner's taste profile for a restaurant-platform admin in about 5 short bullet points. "
    "Output only the bullets: no title, preamble or closing line. "
    "Lead with active stated preferences and allergies, then learned taste signals, then changes over time. "
    "Spice signals that come from sides or drinks are low weight; never let them contradict an active "
    "stated spice preference. Spice levels: 0 no heat, 1 mild, 2 medium, 3 hot. Facts only from the data."
)
SPICE_LABELS = {"0": "no heat", "1": "mild", "2": "medium", "3": "hot"}


def _value(p: Any) -> str:
    if not p.value:
        return ""
    label = SPICE_LABELS.get(p.value) if p.kind == "spice" else None
    return f" = {p.value}" + (f" ({label})" if label else "")


def profile_text(detail: Any) -> str:
    """Compact plain-text view of an AdminUserDetail (pure)."""
    lines = [f"User: {detail.profile.display_name} <{detail.profile.email}>", "", "Active preferences:"]
    active = [p for p in detail.preferences if p.status == "active"]
    older = [p for p in detail.preferences if p.status != "active"]
    for p in active:
        lines.append(f"- {p.kind} {p.subject}{_value(p)} (strength {p.strength}, "
                     f"{p.source}, since {p.created_at:%Y-%m-%d})")
    lines += ["", "Earlier (superseded or retracted):"]
    for p in older:
        lines.append(f"- {p.kind} {p.subject}{_value(p)} ({p.status}, "
                     f"{p.created_at:%Y-%m-%d})")
    lines += ["", "Top taste signals:"]
    for a in detail.affinities[:10]:
        lines.append(f"- {float(a.score):+.2f} {a.attribute_type} {a.attribute_value}")
    lines += ["", "Orders and ratings:"]
    for o in detail.orders[:10]:
        rated = ", ".join(
            f"{li.name}{' ★' + str(li.rating.stars) if li.rating else ''}"
            + (f' "{li.rating.comment}"' if li.rating and li.rating.comment else "")
            for li in o.items
        )
        lines.append(f"- {o.created_at:%Y-%m-%d} {o.restaurant_name} ({o.status}): {rated}")
    return "\n".join(lines)


async def generate_summary(foodies: Any, user_id: UUID) -> Any:
    detail = await foodies.admin.user_detail(user_id)
    spec = await resolve_model(await get_settings())
    resp = await litellm.acompletion(
        **spec.litellm_kwargs(),
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": profile_text(detail)}],
    )
    text = (resp.choices[0].message.content or "").strip()
    return await foodies.admin.save_summary(user_id, text, spec.model)
