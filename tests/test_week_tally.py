"""AoE 周界与事件精确聚合（2026-12-15，对应手册 §35）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from ops import week_tally as wt


def test_aoe_boundaries_are_twelve_hours_offset_from_utc_dates():
    # W1 起点是 UTC 12-12 12:00（= AoE 12-12 00:00）
    assert wt.aoe_week_index(datetime(2026, 12, 12, 11, 59, tzinfo=UTC)) is None
    assert wt.aoe_week_index(datetime(2026, 12, 12, 12, 0, tzinfo=UTC)) == 1
    # 周界末：12-19 11:59 UTC 仍属 W1，12:01 UTC 已进 W2（UTC 日期切法会都算 W1）
    assert wt.aoe_week_index(datetime(2026, 12, 19, 11, 59, tzinfo=UTC)) == 1
    assert wt.aoe_week_index(datetime(2026, 12, 19, 12, 1, tzinfo=UTC)) == 2
    # W8 = UTC 2027-01-30 12:00 ~ 2027-02-06 12:00（= AoE 02-05 全天结束）
    assert wt.aoe_week_index(datetime(2027, 2, 6, 11, 59, tzinfo=UTC)) == 8
    assert wt.aoe_week_index(datetime(2027, 2, 6, 12, 1, tzinfo=UTC)) is None


def test_naive_datetime_is_treated_as_utc():
    assert wt.aoe_week_index(datetime(2026, 12, 13, 0, 0)) == 1


def test_counts_only_accepted_live_submissions(tmp_path):
    path = tmp_path / "events.jsonl"
    base = datetime(2026, 12, 15, 8, 0, tzinfo=UTC).timestamp()
    rows = [
        # 计入：UTC 12-15 08:00 = AoE 12-14 20:00，属 W1
        {"ts": base, "decision": "submitted", "note_id": "1"},
        {"ts": base + 1, "decision": "submitted", "note_id": "2"},
        # 不计入：test_mode
        {"ts": base + 2, "decision": "submitted", "note_id": "3", "test_mode": True},
        # 不计入：未真正提交
        {"ts": base + 3, "decision": "dry"},
        {"ts": base + 4, "decision": "gated", "note_id": None},
        # 不计入：W2 边界之后
        {"ts": datetime(2026, 12, 19, 12, 5, tzinfo=UTC).timestamp(),
         "decision": "submitted", "note_id": "4"},
        # 坏行不应炸
        {"ts": "not-a-number", "decision": "submitted", "note_id": "5"},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    weeks = wt.counts_from_events(str(path))
    assert weeks[0]["count"] == 2
    assert weeks[1]["count"] == 1
    assert sum(w["count"] for w in weeks) == 3


def test_summary_line_reports_current_week():
    weeks = [{"week": k, "count": 0, "target": 35, "met": False} for k in range(1, 9)]
    weeks[0]["count"] = 16
    line = wt.summary_line(weeks, datetime(2026, 12, 15, 10, 0, tzinfo=UTC))
    assert "AoE week 1/8" in line
    assert "16/35" in line
    assert "met 0/8" in line
