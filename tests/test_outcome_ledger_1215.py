"""逐条结果台账（src/ops/outcome_ledger.py）的口径测试（2026-12-15）。

锁死四件事，防止后续重构把「测量」悄悄改坏：
  1. snowflake 解出的创建时间必须和提交时间自洽（判定时延靠它算）；
  2. 首判时刻只记第一次翻转，之后再翻（判定被撤回）不得覆盖；
  3. vanish（删稿）不进分母 —— 否则删掉坏 note 会伪造出高命中率；
  4. Wilson 区间在 k=0 时下界必须是 0，不允许出现负数或点估计冒充区间。
"""

from __future__ import annotations

import json

import pytest

from ops.outcome_ledger import (
    SNOWFLAKE_EPOCH_MS,
    append_snapshot,
    bucket_by,
    build_ledger,
    load_features,
    normalize_status,
    read_snapshots,
    snowflake_ms,
    summarize,
    take_snapshot,
    wilson,
)


def _id(ts: float) -> str:
    return str((int(ts * 1000) - SNOWFLAKE_EPOCH_MS) << 22)


BASE = 1797300000.0


def test_snowflake_roundtrip_matches_creation_ms():
    note_id = _id(BASE)
    assert snowflake_ms(note_id) == int(BASE * 1000)


def test_snowflake_rejects_garbage():
    assert snowflake_ms("abc") is None
    assert snowflake_ms("") is None
    assert snowflake_ms("0") is None


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("", "pending"),
        (None, "pending"),
        ("needs_more_ratings", "pending"),
        ("CURRENTLY_RATED_HELPFUL", "crh"),
        ("currently_rated_helpful", "crh"),
        ("  CURRENTLY_RATED_NOT_HELPFUL  ", "crnh"),
        ("weird", "pending"),
    ],
)
def test_normalize_status(raw, expect):
    assert normalize_status(raw) == expect


def test_first_decision_is_sticky_but_current_tracks_latest():
    live = _id(BASE - 3600)
    snaps = [
        {"ts": BASE, "notes": [{"id": live, "post_id": "p", "status": "pending"}]},
        {"ts": BASE + 1800, "notes": [{"id": live, "post_id": "p", "status": "crh"}]},
        # 判定被撤回：首判仍算 CRH，但 current 回到 pending。
        {
            "ts": BASE + 7200,
            "notes": [{"id": live, "post_id": "p", "status": "pending"}],
        },
    ]
    row = build_ledger(snaps, {})[0]
    assert row["first_decided_status"] == "crh"
    assert row["first_decided_ts"] == BASE + 1800
    assert abs(row["latency_h"] - 1.5) < 1e-6
    assert row["current_status"] == "pending"

    s = summarize(build_ledger(snaps, {}))
    # 首判为 CRH，即使 current 被撤回，命中率仍按首判计（与官方「计分期达成过」一致）。
    assert s["crh"] == 1 and s["n_live"] == 1


def test_vanished_note_excluded_from_denominator():
    kept = _id(BASE - 3600)
    gone = _id(BASE - 7200)
    snaps = [
        {
            "ts": BASE,
            "notes": [
                {"id": kept, "post_id": "p1", "status": "pending"},
                {"id": gone, "post_id": "p2", "status": "crnh"},
            ],
        },
        {
            "ts": BASE + 600,
            "notes": [{"id": kept, "post_id": "p1", "status": "pending"}],
        },
    ]
    rows = build_ledger(snaps, {})
    by_id = {r["id"]: r for r in rows}
    assert by_id[gone]["vanished"] is True
    s = summarize(rows)
    assert s["n_live"] == 1 and s["n_vanished"] == 1
    assert s["crh"] == 0 and s["crnh"] == 0  # 删掉的那条不计分
    assert s["hit_rate"] == 0.0


def test_summarize_empty_ledger_does_not_divide_by_zero():
    s = summarize([])
    assert s["n_live"] == 0 and s["hit_rate"] == 0.0 and s["pending"] == 0
    assert s["hit_given_decided"] is None


def test_wilson_bounds():
    lo, hi = wilson(0, 22)
    assert lo == 0.0
    assert 0.13 < hi < 0.16
    lo2, hi2 = wilson(5, 50)
    assert 0.04 < lo2 < 0.06 and 0.20 < hi2 < 0.24
    lo3, hi3 = wilson(3, 3)
    assert 0.42 < lo3 < 0.46 and hi3 == 1.0, (lo3, hi3)
    assert wilson(0, 0) == (0.0, 1.0)


def test_bucket_by_edges_and_passthrough():
    rows = [
        {
            "req": 1,
            "first_decided_ts": None,
            "first_decided_status": None,
            "current_status": "pending",
        },
        {
            "req": 4,
            "first_decided_ts": BASE,
            "first_decided_status": "crh",
            "current_status": "crh",
        },
        {
            "req": 9,
            "first_decided_ts": BASE,
            "first_decided_status": "crnh",
            "current_status": "crnh",
        },
        {
            "req": 6,
            "first_decided_ts": None,
            "current_status": "pending",
            "vanished": True,
        },
    ]
    out = {b["bucket"]: b for b in bucket_by(rows, "req", [3, 5])}
    assert out["<3"]["n"] == 1 and out["<3"]["decided"] == 0
    assert out["3-5"]["crh"] == 1 and out["3-5"]["decided"] == 1
    assert out[">=5"]["n"] == 1  # vanish 的不进任何桶
    assert sum(b["n"] for b in out.values()) == 3


def test_load_features_only_submitted_and_extracts_fields(tmp_path):
    p = tmp_path / "events.jsonl"
    lines = [
        {
            "decision": "submitted",
            "note_id": "111",
            "post_id": "9",
            "ts": 100.0,
            "claim_score": -0.5,
            "note_request_count": 3,
            "engagement": {"impression_count": 1500000, "like_count": 5},
            "note_text": "x" * 120 + " https://a.b",
            "misleading_tags": ["t1", "t2"],
            "test_mode": False,
        },
        {"decision": "note", "note_id": "222", "post_id": "8"},
        {"decision": "submitted", "note_id": "", "post_id": "7"},
    ]
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    feats = load_features(str(p))
    assert set(feats) == {"111"}
    f = feats["111"]
    assert f["req"] == 3 and f["post_impressions"] == 1500000
    assert f["chars"] == 132 and f["has_url"] is True
    assert f["tags"] == "t1,t2" and f["test_mode"] is False


def test_snapshot_append_read_roundtrip_tolerates_bad_lines(tmp_path):
    p = tmp_path / "ledger.jsonl"
    snap = take_snapshot(
        [{"id": "123", "status": "CURRENTLY_RATED_HELPFUL", "info": {"post_id": "77"}}],
        ts=1234.0,
    )
    append_snapshot(str(p), snap)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    append_snapshot(str(p), take_snapshot([{"id": "456", "status": None}], ts=1300.0))
    snaps = read_snapshots(str(p))
    assert [s["ts"] for s in snaps] == [1234.0, 1300.0]
    assert snaps[0]["notes"][0]["status"] == "crh"
    assert snaps[0]["notes"][0]["post_id"] == "77"
    assert snap["n"] == 1


def test_snapshot_drops_rows_without_id():
    snap = take_snapshot(
        [{"id": "", "status": "pending"}, {"status": "pending"}], ts=1.0
    )
    assert snap["n"] == 0 and snap["notes"] == []
