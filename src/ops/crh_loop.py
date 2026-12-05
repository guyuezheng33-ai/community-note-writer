"""CRH 反馈闭环（改造二，2026-12-05）：跨天回看 → 统计 → 倾斜规则 → 停手条件。

读取（全部是本地文件，不联网、不提交）：
  --events   data/ops/events.jsonl      main.py 每次 run 追加的审计日志
  --state    data/ops/state.json        配额/幂等/拒绝记账
  --receipts <file> [<file> ...]        `python src/check_scores.py --json --out <file>`
                                        （计分期加 --live）落盘的官方回执；可多份，同 note id 以后读为准
输出（固定位置，见 CRH-LOOP.md §1）：
  data/ops/crh_loop/daily.csv           按 UTC 日累积表
  data/ops/crh_loop/by_domain.csv       按来源域 High 率 / CRH 率
  data/ops/crh_loop/by_topic.csv        按误导标签组合 High 率 / CRH 率
  data/ops/domain_tilt.json             倾斜规则产出的降权域；main.py 下次 run 自动读取
  data/ops/crh_loop/summary.json        本次统计的机器可读摘要（含 STOP 判定）

数字来源边界（不许越过）：
  * submitted / refused / gated_no_candidate / error / rejected 只来自 events.jsonl；
  * high / medium / low 只来自回执 test_result.evaluation_outcome 的 ClaimOpinion 桶；
  * crh / crnh 只来自回执 status 字段（CURRENTLY_RATED_HELPFUL / CURRENTLY_RATED_NOT_HELPFUL，
    大小写与连字符不敏感）。没有回执就是空，不推算、不补零以外的任何值。

运行：
  .venv\\Scripts\\python.exe src\\ops\\crh_loop.py --receipts data\\ops\\receipts\\live_20261213.json
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from note_writer.domain_prior import normalize_domain
from ops import quota, telemetry

_PROJECT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
OUT_DIR = os.path.join(_PROJECT, "data", "ops", "crh_loop")
TILT_PATH = os.path.join(_PROJECT, "data", "ops", "domain_tilt.json")

DAILY_COLUMNS = ["date", "submitted", "refused", "gated_no_candidate", "error",
                 "high", "medium", "low", "crh", "crnh",
                 # 以下为扩展列（CRH-LOOP.md §1 逐列解释）
                 "rejected", "evaluated", "status_pending", "mode", "providers"]
GROUP_COLUMNS = ["key", "notes", "evaluated", "high", "medium", "low", "high_rate",
                 "crh", "crnh", "crh_rate", "first_date", "last_date"]

_REFUSALS = ("NOT ENOUGH EVIDENCE", "NO NOTE NEEDED")
_TWITTER_EPOCH_MS = 1288834974657


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


@dataclass(frozen=True)
class TiltRule:
    """倾斜规则（写死默认值，env 可覆盖；CRH-LOOP.md §3 逐条解释）。"""
    days: int = 3              # TILT_DAYS：该域最近 N 个"有已评估 note 的日子"
    high_threshold: float = 0.30  # TILT_HIGH_THRESHOLD：每一天 High 率都低于它
    min_notes: int = 3         # TILT_MIN_NOTES：这 N 天合计已评估 note 数下限（防单条噪声）
    min_crnh: int = 2          # TILT_MIN_CRNH：规则 B，CRNH >= 该值且 CRH == 0 也降权

    @classmethod
    def from_env(cls) -> TiltRule:
        return cls(days=max(1, _env_int("TILT_DAYS", 3)),
                   high_threshold=_env_float("TILT_HIGH_THRESHOLD", 0.30),
                   min_notes=max(1, _env_int("TILT_MIN_NOTES", 3)),
                   min_crnh=max(1, _env_int("TILT_MIN_CRNH", 2)))


@dataclass(frozen=True)
class StopRule:
    """停手条件（CRH-LOOP.md §4）。任何一条命中，summary 打印 STOP 行。"""
    max_rejected_today: int = 3   # SUBMIT_MAX_CONSECUTIVE_REJECTIONS 同值
    crnh_floor: int = 3           # STOP_CRNH_FLOOR：累计 CRNH >= 该值且 CRNH > CRH
    low_share: float = 0.30       # STOP_LOW_SHARE：近 3 个有回执日 Low 占比上限
    low_min_evaluated: int = 10   # STOP_LOW_MIN_EVALUATED：Low 占比判定的样本下限

    @classmethod
    def from_env(cls) -> StopRule:
        return cls(max_rejected_today=max(1, _env_int("SUBMIT_MAX_CONSECUTIVE_REJECTIONS", 3)),
                   crnh_floor=max(1, _env_int("STOP_CRNH_FLOOR", 3)),
                   low_share=_env_float("STOP_LOW_SHARE", 0.30),
                   low_min_evaluated=max(1, _env_int("STOP_LOW_MIN_EVALUATED", 10)))


# ---------------------------------------------------------------- receipts

def claim_bucket(note: dict) -> str | None:
    for o in (note.get("test_result") or {}).get("evaluation_outcome") or []:
        ev = (o.get("evaluator_type") or "ClaimOpinion").strip().lower()
        if ev == "claimopinion":
            b = (o.get("evaluator_score_bucket") or "").strip().upper()
            return b or None
    return None


def crh_status(note: dict) -> str | None:
    """'crh' / 'crnh' / None。只认官方状态字符串，其他（needs_more_ratings 等）= None。"""
    raw = str(note.get("status") or "").strip().upper().replace("-", "_").replace(" ", "_")
    if raw == "CURRENTLY_RATED_HELPFUL":
        return "crh"
    if raw == "CURRENTLY_RATED_NOT_HELPFUL":
        return "crnh"
    return None


def snowflake_day(note_id: str) -> str | None:
    """X 的 id 是 snowflake：(id >> 22) + 1288834974657 = 创建毫秒时间戳。"""
    try:
        ms = (int(note_id) >> 22) + _TWITTER_EPOCH_MS
        return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def load_receipts(paths: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in paths or []:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
        items = raw.get("data", raw) if isinstance(raw, dict) else raw
        for n in items or []:
            nid = str(n.get("id") or "")
            if nid:
                out[nid] = n
    return out


def note_domains(note: dict) -> list[str]:
    from note_writer.gate import URL_RE

    text = (note.get("info") or {}).get("text") or ""
    return sorted({d for d in (normalize_domain(u) for u in URL_RE.findall(text)) if d})


def note_topic(note: dict) -> str:
    tags = (note.get("info") or {}).get("misleading_tags") or []
    tags = sorted(str(t) for t in tags if t)
    return "|".join(tags) if tags else "untagged"


# ---------------------------------------------------------------- events

def _day(ts) -> str | None:
    try:
        return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return None


def note_day_index(events: list[dict]) -> dict[str, str]:
    """note_id -> 提交日（来自 submitted 事件）。"""
    out = {}
    for e in events:
        if e.get("stage") == "submit" and e.get("decision") == "submitted" and e.get("note_id"):
            d = _day(e.get("ts"))
            if d:
                out[str(e["note_id"])] = d
    return out


def build_daily(events: list[dict], receipts: dict[str, dict]) -> list[dict]:
    rows: dict[str, dict] = defaultdict(lambda: {c: 0 for c in DAILY_COLUMNS})
    modes: dict[str, set] = defaultdict(set)
    providers: dict[str, set] = defaultdict(set)
    for e in events:
        if e.get("stage") != "submit":
            continue
        d = _day(e.get("ts"))
        if not d:
            continue
        r = rows[d]
        dec = e.get("decision")
        if e.get("provider"):
            providers[d].add(f"{e.get('provider')}:{e.get('model')}")
        if dec == "submitted":
            r["submitted"] += 1
            modes[d].add("test" if e.get("test_mode", True) else "live")
        elif dec == "skip":
            if str(e.get("reason") or "").strip() in _REFUSALS:
                r["refused"] += 1
            else:
                r["error"] += 1
        elif dec == "gated":
            r["gated_no_candidate"] += 1
        elif dec == "error":  # 2026-12-05 前的旧事件：提交失败只记 error
            r["error"] += 1
        elif dec == "rejected":
            r["rejected"] += 1
    by_note_day = note_day_index(events)
    for nid, n in receipts.items():
        d = by_note_day.get(nid) or snowflake_day(nid)
        if not d:
            continue
        r = rows[d]
        b = claim_bucket(n)
        if b in ("HIGH", "MEDIUM", "LOW"):
            r[b.lower()] += 1
            r["evaluated"] += 1
        s = crh_status(n)
        if s:
            r[s] += 1
        else:
            r["status_pending"] += 1
    out = []
    for d in sorted(rows):
        r = rows[d]
        r["date"] = d
        r["mode"] = "+".join(sorted(modes[d])) or "-"
        r["providers"] = "+".join(sorted(providers[d])) or "-"
        out.append(r)
    return out


def _group(receipts: dict[str, dict], day_of: dict[str, str], keyer) -> list[dict]:
    acc: dict[str, dict] = {}
    for nid, n in receipts.items():
        d = day_of.get(nid) or snowflake_day(nid) or ""
        keys = keyer(n)
        if isinstance(keys, str):
            keys = [keys]
        for k in keys or ["(no url)"]:
            a = acc.setdefault(k, {"key": k, "notes": 0, "evaluated": 0, "high": 0, "medium": 0,
                                   "low": 0, "crh": 0, "crnh": 0, "first_date": d, "last_date": d})
            a["notes"] += 1
            b = claim_bucket(n)
            if b in ("HIGH", "MEDIUM", "LOW"):
                a[b.lower()] += 1
                a["evaluated"] += 1
            s = crh_status(n)
            if s:
                a[s] += 1
            if d:
                a["first_date"] = min(a["first_date"] or d, d)
                a["last_date"] = max(a["last_date"] or d, d)
    out = []
    for a in acc.values():
        a["high_rate"] = round(a["high"] / a["evaluated"], 4) if a["evaluated"] else ""
        decided = a["crh"] + a["crnh"]
        a["crh_rate"] = round(a["crh"] / decided, 4) if decided else ""
        out.append(a)
    out.sort(key=lambda a: (-a["notes"], a["key"]))
    return out


def domain_day_high(receipts: dict[str, dict], day_of: dict[str, str]) -> dict[str, dict[str, list[int]]]:
    """domain -> day -> [high, evaluated]。"""
    out: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for nid, n in receipts.items():
        b = claim_bucket(n)
        if b not in ("HIGH", "MEDIUM", "LOW"):
            continue
        d = day_of.get(nid) or snowflake_day(nid)
        if not d:
            continue
        for dom in note_domains(n):
            cell = out[dom][d]
            cell[1] += 1
            cell[0] += int(b == "HIGH")
    return out


def tilt(receipts: dict[str, dict], day_of: dict[str, str], by_domain: list[dict],
         rule: TiltRule) -> list[dict]:
    """规则 A：最近 rule.days 个有评估的日子，每天 High 率 < 阈值，且合计评估数 >= min_notes。
    规则 B：累计 CRNH >= min_crnh 且 CRH == 0。命中任一即降权（不拒绝）。"""
    out = []
    per_day = domain_day_high(receipts, day_of)
    for dom, days in per_day.items():
        recent = sorted(days)[-rule.days:]
        if len(recent) < rule.days:
            continue
        rates = [days[d][0] / days[d][1] for d in recent]
        total = sum(days[d][1] for d in recent)
        if total >= rule.min_notes and all(r < rule.high_threshold for r in rates):
            out.append({"domain": dom, "rule": "A_high_rate", "days": recent,
                        "high_rates": [round(r, 3) for r in rates], "evaluated": total})
    flagged = {o["domain"] for o in out}
    for g in by_domain:
        if g["key"] in flagged or g["key"] == "(no url)":
            continue
        if g["crnh"] >= rule.min_crnh and g["crh"] == 0:
            out.append({"domain": g["key"], "rule": "B_crnh_only", "crnh": g["crnh"], "crh": 0})
    out.sort(key=lambda o: o["domain"])
    return out


def stop_checks(daily: list[dict], state: quota.QuotaState, rule: StopRule,
                today: str | None = None) -> list[str]:
    today = today or quota.utc_day()
    lines = []
    rej_today = len(state.rejections.get(today, []))
    if today in state.halts or rej_today >= rule.max_rejected_today:
        lines.append(f"STOP 1 rejected_today={rej_today} (limit {rule.max_rejected_today})"
                     f"{' halted' if today in state.halts else ''}: do not run main.py again today; "
                     "report to owner (RUNBOOK 4.6).")
    crh = sum(r["crh"] for r in daily)
    crnh = sum(r["crnh"] for r in daily)
    if crnh >= rule.crnh_floor and crnh > crh:
        lines.append(f"STOP 2 crnh={crnh} > crh={crh} (floor {rule.crnh_floor}): official rule lowers the "
                     "writing limit after Not Helpful ratings; pause and report to owner before next run.")
    with_eval = [r for r in daily if r["evaluated"]][-3:]
    ev = sum(r["evaluated"] for r in with_eval)
    low = sum(r["low"] for r in with_eval)
    if ev >= rule.low_min_evaluated and low / ev > rule.low_share:
        lines.append(f"STOP 3 low_share={low}/{ev}={low / ev:.3f} > {rule.low_share} over last "
                     f"{len(with_eval)} receipt day(s): pause and report to owner before next run.")
    return lines


def _write_csv(path: str, rows: list[dict], cols: list[str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def run(events_path, state_path: str, receipt_paths: list[str], out_dir: str = OUT_DIR,
        tilt_path: str = TILT_PATH, today: str | None = None) -> dict:
    paths = [events_path] if isinstance(events_path, str) else list(events_path)
    events = [e for p in paths for e in telemetry.read_events(p)]
    state = quota.load(state_path)
    receipts = load_receipts(receipt_paths)
    day_of = note_day_index(events)
    daily = build_daily(events, receipts)
    by_domain = _group(receipts, day_of, note_domains)
    by_topic = _group(receipts, day_of, note_topic)
    trule, srule = TiltRule.from_env(), StopRule.from_env()
    tilted = tilt(receipts, day_of, by_domain, trule)
    stops = stop_checks(daily, state, srule, today)

    _write_csv(os.path.join(out_dir, "daily.csv"), daily, DAILY_COLUMNS)
    _write_csv(os.path.join(out_dir, "by_domain.csv"), by_domain, GROUP_COLUMNS)
    _write_csv(os.path.join(out_dir, "by_topic.csv"), by_topic, GROUP_COLUMNS)
    os.makedirs(os.path.dirname(tilt_path), exist_ok=True)
    generated = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(tilt_path, "w", encoding="utf-8") as fh:
        json.dump({"generated_utc": generated, "rule": trule.__dict__, "downweighted": tilted},
                  fh, ensure_ascii=False, indent=2)
    unknown_status = Counter(str(n.get("status")) for n in receipts.values() if crh_status(n) is None)
    summary = {
        "generated_utc": generated, "events": paths, "receipts": receipt_paths,
        "receipt_notes": len(receipts), "days": len(daily),
        "totals": {c: sum(r[c] for r in daily) for c in DAILY_COLUMNS
                   if c not in ("date", "mode", "providers")},
        "downweighted_domains": [t["domain"] for t in tilted],
        "non_crh_status_values": dict(unknown_status),
        "stop": stops, "tilt_rule": trule.__dict__, "stop_rule": srule.__dict__,
    }
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Cross-day CRH feedback loop (offline, read-only inputs).")
    ap.add_argument("--events", nargs="+", default=[os.path.join(_PROJECT, telemetry.DEFAULT_LOG_PATH)])
    ap.add_argument("--state", default=os.path.join(_PROJECT, quota.DEFAULT_STATE_PATH))
    ap.add_argument("--receipts", nargs="*", default=[])
    ap.add_argument("--out-dir", default=OUT_DIR)
    ap.add_argument("--tilt-path", default=TILT_PATH)
    args = ap.parse_args()
    s = run(args.events, args.state, args.receipts, args.out_dir, args.tilt_path)
    t = s["totals"]
    print(f"CRH-LOOP days={s['days']} receipt_notes={s['receipt_notes']}")
    print("CRH-LOOP totals: " + " ".join(f"{k}={v}" for k, v in t.items()))
    print(f"CRH-LOOP downweighted domains ({len(s['downweighted_domains'])}): "
          + (", ".join(s["downweighted_domains"]) or "none"))
    if s["non_crh_status_values"]:
        print(f"CRH-LOOP status values not counted as crh/crnh: {s['non_crh_status_values']}")
    for line in s["stop"]:
        print(line)
    if not s["stop"]:
        print("CRH-LOOP no STOP condition met")
    print(f"CRH-LOOP wrote {args.out_dir}\\daily.csv, by_domain.csv, by_topic.csv, summary.json and {args.tilt_path}")


if __name__ == "__main__":
    main()
