"""Admin summary input: spice values carry their meaning so the model cannot call level 3 "mild"."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

from foodies_agent.summary import profile_text


def test_profile_text_labels_spice_levels():
    at = datetime(2026, 11, 1, tzinfo=UTC)
    prefs = [NS(kind="spice", subject="spice", value="3", strength=1, source="stated", status="active", created_at=at),
             NS(kind="spice", subject="spice", value="2", strength=1, source="stated", status="superseded",
                created_at=at),
             NS(kind="budget", subject="budget", value="45", strength=1, source="stated", status="active",
                created_at=at)]
    detail = NS(profile=NS(display_name="Layla", email="layla@foodies.demo"), preferences=prefs,
                affinities=[], orders=[])
    text = profile_text(detail)
    assert "- spice spice = 3 (hot) (strength 1" in text
    assert "- spice spice = 2 (medium) (superseded" in text
    assert "- budget budget = 45 (strength 1" in text
