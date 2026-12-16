"""一次只读状态读数：滚动窗口名额 + 官方 AoE 周进度 + 节奏线。供调度脚本与人工查看。

用法（note-writer\\ 下）：
    .venv\\Scripts\\python.exe src\\ops\\slot_status.py          # 一行可读
    .venv\\Scripts\\python.exe src\\ops\\slot_status.py --json   # 机器可读（scripts/run_fill.ps1 用）

退出码：0 正常；3 当天有停机记录（state.halts[今天]）；4 有运行锁（另一个 main.py 在跑）。
不联网、不写文件。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ops import pace, quota, rolling_window, telemetry

_PROJECT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))


def collect(events_path: str, state_path: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    ts = now.timestamp()
    times = rolling_window.load_submit_times(events_path)
    st = quota.load(state_path)
    env_limit = rolling_window.limit_from_env()
    observed = pace.observed_limit(times, st.rejections, ts)
    limit = pace.effective_limit(times, st.rejections, ts)
    used = rolling_window.count_in_window(times, ts)
    remaining = rolling_window.remaining(times, ts, limit)
    nxt = rolling_window.next_slot_at(times, ts, limit)
    p = pace.snapshot(events_path, now)
    day = quota.utc_day(now)
    deleted = pace.deleted_in_week(events_path, p.week) if p.week else []
    rel = pace.low_claim_release(p, 0, limit, remaining, now)
    n_dec, n_crnh, snap_ts = pace.recent_decided(pace.ledger_path_for(events_path))
    return {
        "ledger_snapshot_utc": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(snap_ts)) if snap_ts else None),
        "ledger_age_hours": (round((ts - snap_ts) / 3600.0, 1) if snap_ts else None),
        "newest10_decided": n_dec,
        "newest10_crnh": n_crnh,
        "tight_rescue_hours": pace.tight_rescue_hours(),
        "env_limit": env_limit,
        "observed_limit": observed,
        "regime": rel.regime,
        "low_claim_release_now": rel.release,
        "low_claim_reason": rel.reason,
        "capacity_left_in_week": (pace.capacity_left(remaining, limit, p.hours_left(now) or 0.0)
                                  if p.week else None),
        "week_deleted_excluded": len(deleted),
        "now_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_limit": limit,
        "window_used": used,
        "window_remaining": remaining,
        "next_slot_utc": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(nxt)) if nxt else None),
        "aoe_week": p.week,
        "week_count": p.count,
        "week_count_if_deleted_count": p.count_all if p.week else None,
        "week_target": p.target,
        "week_goal": p.goal if p.week else None,
        "hours_left_in_week": (round(p.hours_left(now), 1) if p.week else None),
        "pace_required_now": p.required(now),
        "pace_deficit": p.deficit(0, now),
        "weeks_met": pace.weeks_met(events_path),
        "halted_today": day in st.halts,
        "lock_present": os.path.isfile(state_path + ".lock"),
        "alerts": pace.alert_lines(p, limit, remaining, now),
    }


def format_lines(s: dict) -> list[str]:
    """可读输出：第 1 行窗口与周进度，第 2 行写作上限与低分 note 去留，第 3 行台账，其后告警。"""
    lines = [
        (f"window {s['window_used']}/{s['window_limit']} remaining {s['window_remaining']} "
         f"next {s['next_slot_utc']} | AoE week {s['aoe_week']} {s['week_count']}/{s['week_target']} "
         f"(deleted excluded: {s['week_deleted_excluded']}; "
         f"{s['week_count_if_deleted_count']} if deleted notes count) "
         f"left {s['hours_left_in_week']}h pace line {s['pace_required_now']} deficit {s['pace_deficit']} "
         f"capacity≤{s['capacity_left_in_week']} | weeks met {s['weeks_met']} "
         f"| halted_today={s['halted_today']} lock={s['lock_present']}"),
        (f"limit {s['window_limit']}/24h (.env {s['env_limit']}, observed {s['observed_limit']}) · "
         f"regime {s['regime']} · tight rescue window {s['tight_rescue_hours']:.0f}h · low-claim notes now: "
         f"{'RELEASED' if s['low_claim_release_now'] else 'HELD'} — {s['low_claim_reason']}"),
        (f"ledger {s['ledger_snapshot_utc']} (age {s['ledger_age_hours']}h) · newest {s['newest10_decided']} "
         f"decided notes: CRNH {s['newest10_crnh']} (official: 8 of the last 10 decided → 2 notes/day)"),
    ]
    lines.extend(s["alerts"])
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only slot/week status")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--events", default=os.getenv("OPS_LOG_PATH") or os.path.join(_PROJECT, telemetry.DEFAULT_LOG_PATH))
    ap.add_argument("--state", default=os.getenv("OPS_STATE_PATH") or os.path.join(_PROJECT, quota.DEFAULT_STATE_PATH))
    args = ap.parse_args()
    s = collect(args.events, args.state)
    if args.json:
        print(json.dumps(s, ensure_ascii=False))
    else:
        for line in format_lines(s):
            print(line)
    if s["halted_today"]:
        return 3
    if s["lock_present"]:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
