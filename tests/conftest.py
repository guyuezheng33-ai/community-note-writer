"""Test isolation guards.

`note_writer.research` keeps two module-level mutable caches: the 10-minute
outlet-RSS snapshot (`_NEWS_CACHE`) and the Tavily cooldown gate (`_TAVILY_GATE`).
Without a reset they leak across tests in collection order: a test that fills the
snapshot makes a later "hermetic / no sources" assertion see available sources and
fail (observed 2026-12-24 as an order-dependent failure of
`test_hermetic_web_fetch_does_not_call_real_providers`, green in isolation).

The autouse fixture below clears both before every test so results do not depend on
collection order. It is defensive: if the import fails the fixture becomes a no-op
rather than breaking collection.
"""
import pytest


@pytest.fixture(autouse=True)
def _reset_research_module_caches():
    try:
        from note_writer import research  # noqa: WPS433 (local import by design)
    except Exception:  # pragma: no cover - import problems surface elsewhere
        yield
        return

    news = getattr(research, "_NEWS_CACHE", None)
    if isinstance(news, dict):
        news["at"] = 0.0
        news["items"] = []
    gate = getattr(research, "_TAVILY_GATE", None)
    if isinstance(gate, dict):
        gate["next_ok"] = 0.0

    yield

    if isinstance(news, dict):
        news["at"] = 0.0
        news["items"] = []
    if isinstance(gate, dict):
        gate["next_ok"] = 0.0
