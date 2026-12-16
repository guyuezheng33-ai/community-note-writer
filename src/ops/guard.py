"""每日守护（2026-12-05）：断线报警、周进度表、计分期 test-mode 报警。

所有文案写死在本文件，RUN SUMMARY 原样打印；RUNBOOK.md §3/§4 按这些前缀逐字匹配：
  ALERT ZERO_SUBMIT      连续 N 天没有计数提交（计分期内只认 live）
  ALERT FEED_PAUSE_RISK  连续 >=7 天任何模式都没有提交（官方 14 天不活跃暂停 API feed）
  ALERT TEST_MODE_IN_SCORING_PERIOD  计分期内 TEST_MODE=true，提交不计分、不计周线
  ALERT HALTED_TODAY     当日已因服务端拒绝停机（见 ops/submit_guard.py）
  WEEK                   周进度行
原因分类（cause）只来自 events.jsonl 与 state.json 的客观记录，不做推测：
  HALTED / NOT_RUN / FEED_EMPTY / SUBMIT_REJECTED / QUOTA_EXHAUSTED / ALL_REFUSED /
  LLM_ERROR / ALL_GATED / DRY_RUN_ONLY / TEST_MODE_ONLY / UNKNOWN
"""
from __future__ import annotations

import math
import os
from collections import Counter
from datetime import UTC, date, datetime, timedelta

from ops import eligibility, quota

_REFUSALS = ("NOT ENOUGH EVIDENCE", "NO NOTE NEEDED")


def zero_days_threshold() -> int:
    raw = os.getenv("ALERT_ZERO_SUBMIT_DAYS", "").strip()
    try:
        return max(1, int(raw)) if raw else 2
    except ValueError:
        return 2


def _day_of(ts) -> str | None:
    try:
        return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return None


def events_by_day(events: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in events:
        d = _day_of(e.get("ts"))
        if d:
            out.setdefault(d, []).append(e)
    return out


def counted_submissions(state: quota.QuotaState, day: str) -> int:
    """计分期内只认 live；计分期前任何提交都算"活跃"。"""
    d = datetime.strptime(day, "%Y-%m-%d").date()
    if d >= eligibility.SCORING_START:
        return quota.live_daily_count(state, day)
    return quota.daily_count(state, day)


def classify_day(day: str, day_events: list[dict], state: quota.QuotaState) -> str:
    """一天为什么没有计数提交。优先级从上到下，命中即返回。"""
    if day in state.halts:
        return "HALTED"
    if not day_events:
        return "NOT_RUN"
    subs = [e for e in day_events if e.get("stage") == "submit"]
    runs = [e for e in day_events if e.get("stage") == "run"]
    run_dec = Counter(str(e.get("decision")) for e in runs)
    sub_dec = Counter(str(e.get("decision")) for e in subs)
    if run_dec.get("halted"):
        return "HALTED"
    if sub_dec.get("submitted") and quota.daily_count(state, day) > quota.live_daily_count(state, day):
        return "TEST_MODE_ONLY"
    if sub_dec.get("rejected") or sub_dec.get("error"):
        return "SUBMIT_REJECTED"
    if not subs:
        if run_dec.get("empty_feed"):
            return "FEED_EMPTY"
        if run_dec.get("quota_exhausted"):
            return "QUOTA_EXHAUSTED"
        return "FEED_EMPTY" if runs else "NOT_RUN"
    if sub_dec.get("dry") and not sub_dec.get("submitted"):
        return "DRY_RUN_ONLY"
    skips = [e for e in subs if e.get("decision") == "skip"]
    gated = sub_dec.get("gated", 0)
    refused = sum(1 for e in skips if str(e.get("reason") or "").strip() in _REFUSALS)
    errored = len(skips) - refused
    if errored and errored >= max(refused, gated):
        return "LLM_ERROR"
    if gated and gated >= refused:
        return "ALL_GATED"
    if refused:
        return "ALL_REFUSED"
    if sub_dec.get("blocked"):
        return "QUOTA_EXHAUSTED"
    if sub_dec.get("reserved") or sub_dec.get("reserve_dropped"):
        # 2026-12-16 质量储备：领先资格线时低分 note 被有意不提交。
        return "QUALITY_HELD"
    return "UNKNOWN"


def _streak(state: quota.QuotaState, by_day: dict[str, list[dict]], today: date, counter) -> list[str]:
    """从 today 往回数连续"0 提交"的日子；不早于有记录的最早一天。"""
    known = set(state.days) | set(by_day)
    if not known:
        return []
    earliest = min(datetime.strptime(d, "%Y-%m-%d").date() for d in known)
    days = []
    cur = today
    while cur >= earliest:
        key = cur.isoformat()
        if counter(state, key) > 0:
            break
        days.append(key)
        cur -= timedelta(days=1)
    return days


def alert_lines(state: quota.QuotaState, events: list[dict], today: date | None = None,
                test_mode: bool | None = None) -> list[str]:
    today = today or datetime.now(UTC).date()
    by_day = events_by_day(events)
    lines: list[str] = []
    tkey = today.isoformat()
    if tkey in state.halts:
        h = state.halts[tkey]
        lines.append(f"ALERT HALTED_TODAY: {h.get('reason')} (since {h.get('ts')})")
    if test_mode and today >= eligibility.SCORING_START and \
            today <= eligibility.SCORING_START + timedelta(days=7 * eligibility.SCORING_WEEKS - 1):
        lines.append("ALERT TEST_MODE_IN_SCORING_PERIOD: TEST_MODE=true during 2026-12-12..2027-02-05; "
                     "these notes do NOT count for CRH or the weekly line. See RUNBOOK 5 (12-12 card).")
    n = zero_days_threshold()
    zero = _streak(state, by_day, today, counted_submissions)
    if len(zero) >= n:
        causes = Counter(classify_day(d, by_day.get(d, []), state) for d in zero)
        detail = ", ".join(f"{k}={v}" for k, v in causes.most_common())
        per_day = "; ".join(f"{d}:{classify_day(d, by_day.get(d, []), state)}" for d in sorted(zero)[-7:])
        lines.append(f"ALERT ZERO_SUBMIT: {len(zero)} consecutive day(s) with 0 counted submissions "
                     f"(threshold {n}). causes: {detail}. last days: {per_day}")
    any_zero = _streak(state, by_day, today, lambda s, d: quota.daily_count(s, d))
    if len(any_zero) >= 7:
        left = eligibility.ZERO_STREAK_CRITICAL - len(any_zero)
        lines.append(f"ALERT FEED_PAUSE_RISK: {len(any_zero)} consecutive day(s) with no submission of any kind; "
                     f"official rule pauses the API feed after 14 inactive days "
                     f"({'PAUSE THRESHOLD REACHED' if left <= 0 else f'{left} day(s) left'}).")
    return lines


def week_lines(state: quota.QuotaState, today: date | None = None, cap: int | None = None) -> list[str]:
    """周进度表：week k/8 · n/35（2026-12-11 起）· gap · days_left · need/day。只认 live 提交。"""
    today = today or datetime.now(UTC).date()
    k = eligibility.week_index(today)
    prog = eligibility.weekly_progress(state, today)
    met = sum(1 for w in prog if w["met"])
    lines = []
    if k is None:
        start = eligibility.SCORING_START
        if today < start:
            lines.append(f"WEEK pre-scoring: scoring starts {start.isoformat()} "
                         f"({(start - today).days} day(s) left); week line counts live notes only")
        else:
            lines.append(f"WEEK post-scoring: met {met}/{eligibility.SCORING_WEEKS} weeks "
                         f"(need {eligibility.WEEKS_NEEDED})")
        return lines
    w = prog[k - 1]
    _, end = eligibility.week_bounds(k)
    days_left = (end - today).days + 1
    gap = max(0, eligibility.WEEK_TARGET - w["count"])
    need = math.ceil(gap / days_left) if gap else 0
    limit = eligibility.daily_limit(state, today, cap)
    reach = "" if need <= limit else f" · UNREACHABLE at today's cap {limit}"
    lines.append(f"WEEK {k}/{eligibility.SCORING_WEEKS} · {w['count']}/{eligibility.WEEK_TARGET} · "
                 f"gap {gap} · {days_left} day(s) left incl. today · need {need}/day{reach} · "
                 f"weeks met {met}/{eligibility.SCORING_WEEKS} (need {eligibility.WEEKS_NEEDED})")
    if not eligibility.eligibility_possible(state, today):
        lines.append("ALERT ELIGIBILITY_IMPOSSIBLE: >=6 weeks at "
                     f"{eligibility.WEEK_TARGET}/week can no longer be met")
    table = " | ".join(f"w{x['week']}:{x['count']}{'*' if x['met'] else ''}" for x in prog)
    lines.append(f"WEEK table (live notes, * = met): {table}")
    return lines
