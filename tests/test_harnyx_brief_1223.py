"""Tests for the 2026-12-23 research-quality fix.

Probe on a real post: Harnyx returned 11 citations and the writer still
refused with NOT ENOUGH EVIDENCE, because the prompt only ever saw bare URLs.
These tests lock in the two changes that address it:
  1. the task-API engine is asked a claim-shaped question, not a keyword bag;
  2. the engine's synthesised answer reaches the prompt as a clearly labelled
     secondary brief (not a citable source).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import research  # noqa: E402
from note_writer.harnyx import brief, citation_sources  # noqa: E402


def test_engine_query_uses_claim_for_harnyx():
    q = research._engine_query(
        "harnyx", "FED WILL INTO MARKETS", "The Fed will buy $10 billion in bonds."
    )
    assert q.startswith("Verify this social-media claim")
    assert "$10 billion" in q


def test_engine_query_falls_back_to_keywords_without_claim():
    assert research._engine_query("harnyx", "fed markets", None) == "fed markets"
    assert research._engine_query("harnyx", "fed markets", "") == "fed markets"


def test_engine_query_truncates_long_claim():
    q = research._engine_query("harnyx", "kw", "x" * 2000)
    assert len(q) <= 700 + 200


def test_brief_reads_output_and_honours_limit(monkeypatch):
    monkeypatch.setenv("HARNYX_BRIEF_CHARS", "50")
    assert brief({"output": "A" * 80}) == "A" * 50
    monkeypatch.setenv("HARNYX_BRIEF_CHARS", "0")
    assert brief({"output": "kept"}) == ""
    assert brief(None) == ""


def test_citation_sources_uses_env_snippet_chars(monkeypatch):
    monkeypatch.setenv("HARNYX_SNIPPET_CHARS", "600")
    res = {"task_id": "t1", "citations": [
        {"url": "https://www.bls.gov/x", "title": "BLS", "excerpts": ["E" * 900]},
    ]}
    items = citation_sources(res)
    assert items[0]["snippet"] == "E" * 600


def test_format_sources_block_includes_labelled_brief():
    r = research.ResearchResult(
        urls=["https://www.bls.gov/x"], available=True,
        sources=[research.SourceItem(url="https://www.bls.gov/x", title="BLS")],
        brief="Payrolls rose 150,000 in November (secondary summary).",
    )
    block = research.format_sources_block(r)
    assert "https://www.bls.gov/x" in block
    assert "Research brief" in block
    assert "NOT a citable source" in block
    assert "Payrolls rose 150,000" in block


def test_format_sources_block_without_brief_is_unchanged():
    r = research.ResearchResult(urls=["https://www.bls.gov/x"], available=True)
    assert "Research brief" not in research.format_sources_block(r)


def test_engine_runs_in_production_but_not_under_stub(monkeypatch):
    """Engine must still run when the caller passes no web_fetch (production),
    and must be skipped when a stub is injected (test isolation).

    Regression: the first version sampled the flag *after* the function had
    replaced ``web_fetch`` with its own requests fetcher, so the engine was
    skipped in production too (probe_0223 showed `harnyx:skipped_stub_fetch`).
    """
    monkeypatch.setenv("SEARCH_BACKENDS", "harnyx")
    calls: list[str] = []

    def fake_engine(name, query, attempts, claim=None):
        calls.append(name)
        return [research.SourceItem(url="https://www.bls.gov/x", title="BLS")]

    monkeypatch.setattr(research, "_engine_sources", fake_engine)
    items = research.web_search_sources("q", web_fetch=None)
    assert calls == ["harnyx"] and items[0].url == "https://www.bls.gov/x"

    calls.clear()
    items = research.web_search_sources("q", web_fetch=lambda *a, **k: "")
    assert calls == [] and items == []


def test_insufficient_credits_opens_cooldown(monkeypatch):
    """Live 2026-12-23: tasks intermittently failed with
    `insufficient_credits ... The account has insufficient credits`. Hammering it
    once per post wastes round-trips and pollutes the usage log that doubles as
    the side-prize evidence, so a failure must open a cooldown.
    """
    from note_writer import harnyx as H

    monkeypatch.setenv("HARNYX_API_KEY", "k")
    monkeypatch.setenv("HARNYX_COOLDOWN_SEC", "1800")
    H._COOLDOWN_UNTIL = 0.0

    def fake_call(method, path, payload=None, headers=None):
        if method == "POST":
            return {"id": "t", "status": "failed",
                    "error": {"code": "insufficient_credits", "message": "no credits"}}
        return {}

    monkeypatch.setattr(H, "_json_call", fake_call)
    assert H.research("q") is None
    assert H.in_cooldown() is True
    assert H.available() is False
    assert H.cooldown_remaining() > 0
    H._COOLDOWN_UNTIL = 0.0


def test_page_excerpt_picks_sentence_with_query_terms(monkeypatch):
    """Page text is what lets the writer see the deciding figure."""
    from note_writer import research as R

    html = ("<html><body><p>Welcome to our site.</p>"
            "<p>Consumer prices rose 2.6% year over year in November 2026, "
            "the Bureau of Labor Statistics said.</p>"
            "<p>Other unrelated marketing copy goes here.</p></body></html>")

    def fake_page(url, timeout):
        return html

    got = R.page_excerpt("https://www.bls.gov/x", ["consumer", "prices", "inflation"],
                         page_fetch=fake_page)
    assert "2.6%" in got and "Bureau of Labor Statistics" in got


def test_page_excerpt_caches_and_fails_soft():
    from note_writer import research as R

    R._EXCERPT_CACHE.clear()
    assert R.page_excerpt("https://example.com/x", ["t"], page_fetch=lambda u, t: "") == ""
    def boom(u, t): raise RuntimeError("nope")
    assert R.page_excerpt("https://example.com/y", ["t"], page_fetch=boom) == ""
