"""只读日报：最近 N 小时的跑批结果 + 当前窗口 / 周进度 / 写作上限 + 逐条台账，一次输出。

执行方按固定时间原样回传这份输出，不自行汇总、不自行解读（见根目录 EXECUTOR_PROMPT.md）。

用法（note-writer\\ 下）：
    .venv\\Scripts\\python.exe src\\ops\\daily_digest.py              # 最近 12 小时
    .venv\\Scripts\\python.exe src\\ops\\daily_digest.py --hours 24
    .venv\\Scripts\\python.exe src\\ops\\daily_digest.py --json
不联网、不写任何文件。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import UTC, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ops import pace, quota, slot_status, telemetry, week_tally

_PROJECT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

RUN_DECISIONS = ("complete", "quota_exhausted", "halted", "empty_feed", "filters_empty",
                 "budget_exhausted", "run_note_cap")
SUBMIT_DECISIONS = ("submitted", "rejected", "gated", "skip", "reserved", "reserve_dropped",
                    "blocked", "dry", "media_downgrade")
_REFUSALS = ("NOT ENOUGH EVIDENCE", "NO NOTE NEEDED")
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _iso(ts: float | None) -> str | None:
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _bucket(reason) -> str:
    """把原因原文归到一个短类别：拒答按官方两种决定归类；其余把数字换成 #，取冒号/括号前的部分。"""
    text = " ".join(str(reason or "").split())
    if not text:
        return "(none)"
    upper = text.upper()
    for marker in _REFUSALS:
        if marker in upper:
            return marker
    text = _NUM.sub("#", text)
    return text.split(":", 1)[0].split(" (", 1)[0][:48] or "(none)"


def _events_between(path: str, t0: float, t1: float) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                ts = e.get("ts") if isinstance(e, dict) else None
                if isinstance(ts, (int, float)) and t0 <= ts <= t1:
                    out.append(e)
    except OSError:
        return []
    return out


def _ledger_summary(ledger_path: str) -> dict:
    snaps = pace.ledger_snapshots(ledger_path)
    if not snaps:
        return {"snapshot_utc": None, "live": None, "crh": None, "crnh": None, "pending": None,
                "vanished": None}
    last = snaps[-1]
    now_ids = {str(n.get("id")) for n in last["notes"] if isinstance(n, dict) and n.get("id")}
    ever = {str(n.get("id")) for s in snaps for n in s["notes"] if isinstance(n, dict) and n.get("id")}
    st = Counter(str(n.get("status") or "pending").lower() for n in last["notes"] if isinstance(n, dict))
    crh, crnh = st.get("crh", 0), st.get("crnh", 0)
    return {"snapshot_utc": _iso(float(last["ts"])), "live": len(now_ids), "crh": crh, "crnh": crnh,
            "pending": len(now_ids) - crh - crnh, "vanished": sorted(ever - now_ids)}


def _weeks(events_path: str, now: datetime) -> list[dict]:
    """已开始的官方 AoE 周：含删稿计数与扣除删稿后的计数（周线 35，哪个口径算数官方未明示）。"""
    try:
        weeks = week_tally.counts_from_events(events_path)
    except OSError:
        return []
    cur = week_tally.aoe_week_index(now)
    rows = []
    for w in weeks:
        start, _ = week_tally.week_window(w["week"])
        if start > now:
            continue
        excl = max(0, w["count"] - len(pace.deleted_in_week(events_path, w["week"])))
        rows.append({"week": w["week"], "count": w["count"], "excl_deleted": excl,
                     "target": w["target"], "current": w["week"] == cur})
    return rows


def digest(events_path: str, state_path: str, hours: float = 12.0, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    t1 = now.timestamp()
    t0 = t1 - max(0.0, float(hours)) * 3600.0
    submit: Counter = Counter()
    gated: Counter = Counter()
    skipped: Counter = Counter()
    rejected: Counter = Counter()
    runs: Counter = Counter()
    run_ids: set[str] = set()
    for e in _events_between(events_path, t0, t1):
        if e.get("run_id"):
            run_ids.add(str(e["run_id"]))
        stage, dec = e.get("stage"), str(e.get("decision") or "")
        if stage == "submit":
            submit[dec] += 1
            if dec == "gated":
                gated[_bucket(e.get("reason"))] += 1
            elif dec == "skip":
                skipped[_bucket(e.get("reason"))] += 1
            elif dec == "rejected":
                rejected[str(e.get("kind") or "?")] += 1
        elif stage == "run":
            runs[dec] += 1
    return {
        "from_utc": _iso(t0),
        "to_utc": _iso(t1),
        "hours": float(hours),
        "runs": len(run_ids),
        "run_decisions": {k: runs.get(k, 0) for k in RUN_DECISIONS},
        "submit": {k: submit.get(k, 0) for k in SUBMIT_DECISIONS},
        "rejected_kinds": dict(rejected.most_common()),
        "gated_reasons": dict(gated.most_common(5)),
        "skip_reasons": dict(skipped.most_common(5)),
        "ledger": _ledger_summary(pace.ledger_path_for(events_path)),
        "weeks": _weeks(events_path, now),
        "status": slot_status.collect(events_path, state_path, now),
    }


def _fmt(d: dict) -> str:
    return " · ".join(f"{k} {v}" for k, v in d.items()) if d else "none"


def format_lines(d: dict) -> list[str]:
    led = d["ledger"]
    van = led["vanished"]
    vanished = "n/a" if van is None else f"{len(van)}" + (f" ({', '.join(van)})" if van else "")
    lines = [
        f"DIGEST last {d['hours']:g}h: {d['from_utc']} → {d['to_utc']}",
        f"runs {d['runs']} ({_fmt(d['run_decisions'])})",
        f"submit: {_fmt(d['submit'])}",
        f"rejected kinds: {_fmt(d['rejected_kinds'])}",
        f"gated reasons (top 5): {_fmt(d['gated_reasons'])}",
        f"skip reasons (top 5): {_fmt(d['skip_reasons'])}",
        (f"ledger {led['snapshot_utc']}: live {led['live']} · CRH {led['crh']} · CRNH {led['crnh']} · "
         f"pending {led['pending']} · vanished since tracking began {vanished}"),
        "weeks: " + (" · ".join(
            f"W{w['week']} {w['count']}/{w['target']} ({w['excl_deleted']} excl. deleted)"
            + (" current" if w["current"] else (" met" if w["count"] >= w["target"] else " short"))
            for w in d["weeks"]) or "none started"),
    ]
    lines.extend(slot_status.format_lines(d["status"]))
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only daily digest")
    ap.add_argument("--hours", type=float, default=12.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--events", default=os.getenv("OPS_LOG_PATH") or os.path.join(_PROJECT, telemetry.DEFAULT_LOG_PATH))
    ap.add_argument("--state", default=os.getenv("OPS_STATE_PATH") or os.path.join(_PROJECT, quota.DEFAULT_STATE_PATH))
    args = ap.parse_args()
    d = digest(args.events, args.state, args.hours)
    if args.json:
        print(json.dumps(d, ensure_ascii=False, default=str))
    else:
        for line in format_lines(d):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
