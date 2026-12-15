"""按官方口径（AoE，UTC-12）精确统计每周提交数。

为什么需要独立模块：`ops/eligibility.py` 的 `weekly_progress()` 用 `state.days` 的
**UTC 日期**切周，而官方按 **AoE（UTC-12）** 的周界计分——W1 = UTC 2026-12-12 12:00
到 2026-12-19 12:00。两者在周界当天会相差最多 12 小时的提交（例如 12-19 13:00 UTC
提交的 note 在 eligibility 里算 W1，在官方算 W2）。

`state.days` 里只有"哪天提交了哪些帖"，没有时刻；`events.jsonl` 有每条事件的
epoch 时间戳（`ts`，UTC 秒）和 `decision`，因此精确统计走事件流。

本模块只做统计，不改任何判据、cap 或提交行为。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

SCORING_WEEKS = 8
WEEK_TARGET = 35
WEEKS_NEEDED = 6

# 官方按 AoE（UTC-12）划分周界：W1 从 AoE 2026-12-12 00:00 开始
# = UTC 2026-12-12 12:00。8 周后结束于 UTC 2027-02-05 12:00。
AOE_W1_START_UTC = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
WEEK = timedelta(days=7)


def aoe_week_index(ts: datetime) -> int | None:
    """UTC 时间戳落在第几周（1..8）；计分期外返回 None。"""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    delta = ts.astimezone(UTC) - AOE_W1_START_UTC
    if delta < timedelta(0):
        return None
    k = int(delta // WEEK) + 1
    return k if k <= SCORING_WEEKS else None


def week_window(k: int) -> tuple[datetime, datetime]:
    """第 k 周的 UTC 起止（含起点，不含终点）。"""
    if not 1 <= k <= SCORING_WEEKS:
        raise ValueError(f"week index must be 1..{SCORING_WEEKS}")
    start = AOE_W1_START_UTC + WEEK * (k - 1)
    return start, start + WEEK


def _submitted_at(event: dict) -> datetime | None:
    """只认真正被服务端接受的提交事件。"""
    if event.get("decision") != "submitted":
        return None
    if not event.get("note_id"):
        return None
    if event.get("test_mode"):
        return None
    ts = event.get("ts")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    return datetime.fromtimestamp(float(ts), tz=UTC)


def counts_from_events(path: str) -> list[dict]:
    """读 events.jsonl，返回 8 周的 AoE 精确提交数。"""
    per_week = [0] * SCORING_WEEKS
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = _submitted_at(event)
            if ts is None:
                continue
            k = aoe_week_index(ts)
            if k is not None:
                per_week[k - 1] += 1
    out = []
    for k in range(1, SCORING_WEEKS + 1):
        start, end = week_window(k)
        out.append({"week": k, "start_utc": start.isoformat(), "end_utc": end.isoformat(),
                    "count": per_week[k - 1], "target": WEEK_TARGET,
                    "met": per_week[k - 1] >= WEEK_TARGET})
    return out


def summary_line(weeks: list[dict], now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    current = aoe_week_index(now)
    met = sum(1 for w in weeks if w["met"])
    if current is None:
        return f"AoE weeks: {met}/{SCORING_WEEKS} met (outside scoring period)"
    w = weeks[current - 1]
    left = (week_window(current)[1] - now).total_seconds() / 3600.0
    return (f"AoE week {current}/{SCORING_WEEKS}: {w['count']}/{WEEK_TARGET} "
            f"(met {met}/{SCORING_WEEKS}, need {WEEKS_NEEDED}) · "
            f"{left:.1f}h left in week")
