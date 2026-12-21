"""2026-12-21 软档限额闸（用户选 C 折中方案的配套刹车）。

覆盖：
  1. 未设 SOFT_NOTE_DAILY_CAP → 不拦（老行为不变）
  2. 窗口内已有 N 条软稿且达到上限 → 软标签新稿被拦
  3. 硬错误标签的稿不受限额约束
  4. tags=None（无法证明是硬错误）按软稿处理
"""
import json
import os
import time

import pytest

from note_writer import gate as g


def _write_events(path, entries):
    with open(path, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def _soft_submit(post_id="100", ts=None):
    now = time.time() if ts is None else ts
    return [
        {"ts": now - 5, "stage": "llm", "post_id": post_id, "decision": "note",
         "misleading_tags": ["missing_important_context"]},
        {"ts": now, "stage": "submit", "post_id": post_id, "decision": "submitted"},
    ]


@pytest.fixture
def events_file(tmp_path, monkeypatch):
    p = tmp_path / "events.jsonl"
    _write_events(p, [])
    monkeypatch.setenv("EVENTS_PATH", str(p))
    return p


def test_cap_zero_never_blocks(events_file, monkeypatch):
    monkeypatch.setenv("SOFT_NOTE_DAILY_CAP", "0")
    monkeypatch.setattr(g, "soft_notes_in_window", lambda **kw: 99)
    assert g.check_soft_lane_cap(["missing_important_context"]) == (True, "")


def test_soft_note_blocked_at_cap(events_file, monkeypatch):
    monkeypatch.setenv("SOFT_NOTE_DAILY_CAP", "2")
    entries = _soft_submit("100") + _soft_submit("200")
    _write_events(events_file, entries)
    ok, reason = g.check_soft_lane_cap(["missing_important_context"])
    assert not ok
    assert "soft notes" in reason


def test_hard_tag_note_unaffected(events_file, monkeypatch):
    monkeypatch.setenv("SOFT_NOTE_DAILY_CAP", "2")
    entries = _soft_submit("100") + _soft_submit("200")
    _write_events(events_file, entries)
    assert g.check_soft_lane_cap(["factual_error"]) == (True, "")


def test_unknown_tags_treated_as_soft(events_file, monkeypatch):
    monkeypatch.setenv("SOFT_NOTE_DAILY_CAP", "1")
    _write_events(events_file, _soft_submit("300"))
    ok, reason = g.check_soft_lane_cap(None)
    assert not ok and "1/1" in reason


def test_gate_reports_soft_lane_reason(events_file, monkeypatch):
    """gate() 要把软档超限变成"提交前 fail-fast"，reason 带 soft lane cap 前缀。"""
    monkeypatch.setenv("SOFT_NOTE_DAILY_CAP", "1")
    monkeypatch.setenv("MIN_CLAIM_SCORE", "-9")
    monkeypatch.setenv("CLAIM_HARD_FLOOR", "-9")
    monkeypatch.setenv("TAG_HARD_ERROR_REQUIRED", "false")
    _write_events(events_file, _soft_submit("400"))
    monkeypatch.setattr(g, "check_note_grounding", lambda *a, **k: type("G", (), {"ok": True, "reason": ""})())
    monkeypatch.setattr(g, "verify_urls", lambda *a, **k: (True, []))
    monkeypatch.setattr(g, "evaluate_claim_opinion", lambda *a, **k: 0.0)
    res = g.gate("The figure was 12 percent, not 40 percent. https://example.com/a",
                 "400", context_text="post text", tags=["missing_important_context"])
    assert not res.passed
    assert "soft lane cap" in res.reason
