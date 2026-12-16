"""资格线节奏（官方 AoE 周界）：本周按时间推进应达到多少条，现在差多少。

为什么需要（2026-12-16 审计，见根目录 WIN_ASSESSMENT.md §3）：
  * 领奖硬门槛是「8 周里至少 6 周、每周 >=35 条」。周界按 AoE（UTC-12）：
    W1 = UTC 2026-12-12 12:00 → 2026-12-19 12:00（ops/week_tally.py）。
  * RUN SUMMARY 原有的 WEEK 行按 **UTC 日期**切周，把 12-12 00:xx UTC 的 5 条资格轮
    note 算进了 W1，显示 25/35；官方口径只有 20/35。按 UTC 行判断"还差 10 条"会少交 5 条。
  * 质量储备策略（main.py QUALITY_RESERVE）要判断低于质量线的 note 此刻该不该交：
    low_claim_release（第二版）按写作上限分 slack / tight 两种局面，见该函数。
    tight 默认数量优先（tight_rescue_hours，12-16 负责人授权）。
  * recent_decided：最新 10 条已定论 note 里的 CRNH 数（官方 NH_10 ≥8 → 每天 2 条），只读。
  * 写作上限可能在本地不知情时从 10 掉到 5：observed_limit / effective_limit 从额度类 403
    反推实际上限。

节奏线（全部可用 env 覆盖）：
    goal       = 35 + ELIGIBILITY_BUFFER（默认 3，防删稿/计数口径差）
    required(t) = ceil(goal × min(1, (已过天数 + PACE_LOOKAHEAD_DAYS) / 7))
                  （默认提前 1 天：一整天跑不起来也不会掉到线下）
    周末前 PACE_EMERGENCY_HOURS（默认 36h）内：required = goal
    本周计数默认扣除已删稿（PACE_COUNT_DELETED=true 恢复为含删稿）
计分期外（W1 之前 / W8 之后）返回 required=None，调用方必须按"不限制"处理（fail-open）。

只读：只读 events.jsonl 与 outcome_ledger.jsonl，不写任何文件，不改 gate/阈值/排序。
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ops import week_tally

HOURS_PER_WEEK = 7 * 24.0


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def buffer() -> int:
    return max(0, int(_env_float("ELIGIBILITY_BUFFER", 3)))


def lookahead_days() -> float:
    return min(7.0, max(0.0, _env_float("PACE_LOOKAHEAD_DAYS", 1.0)))


def emergency_hours() -> float:
    return min(HOURS_PER_WEEK, max(0.0, _env_float("PACE_EMERGENCY_HOURS", 36.0)))


def tight_rescue_hours() -> float:
    """tight 局面下，周末前多少小时起放开低分 note 补位。

    2026-12-16 负责人授权定为默认 168（整周）= 数量优先：上限 5/24h 时，35 条/周要求
    几乎每个名额都补上；官方公式里的 `DN_30×5` 又要求近 30 天 ≥36 条，上限才可能高于 5。
    所以只要本周还够得着，过闸门的 note 都交。设 36 回到质量优先（只在周末前 36h 补位）。
    只影响 tight，不改 slack 的节奏线。
    """
    if not os.getenv("TIGHT_RESCUE_HOURS", "").strip():
        return HOURS_PER_WEEK
    return min(HOURS_PER_WEEK, max(0.0, _env_float("TIGHT_RESCUE_HOURS", HOURS_PER_WEEK)))


@dataclass(frozen=True)
class WeekPace:
    week: int | None          # 1..8；计分期外 None
    count: int                # 本 AoE 周计数（默认保守口径：扣除已删稿，见 snapshot）
    start: datetime | None
    end: datetime | None
    target: int = week_tally.WEEK_TARGET
    submitted: int | None = None   # 本 AoE 周全部成功提交（含后来删除的）；None = 同 count

    @property
    def goal(self) -> int:
        return self.target + buffer()

    @property
    def count_all(self) -> int:
        """乐观口径：删稿也算。12-16 榜单显示删掉的 note 仍计入 total/CRNH（资格轮 10 条、CRNH 1）。"""
        return max(self.count, self.submitted if self.submitted is not None else self.count)

    def hours_left(self, now: datetime | None = None) -> float | None:
        if self.end is None:
            return None
        now = now or datetime.now(UTC)
        return max(0.0, (self.end - now).total_seconds() / 3600.0)

    def required(self, now: datetime | None = None) -> int | None:
        """此刻应已达到的条数；计分期外 None（调用方按不限制处理）。"""
        if self.week is None or self.start is None:
            return None
        now = now or datetime.now(UTC)
        left = self.hours_left(now) or 0.0
        if left <= emergency_hours():
            return self.goal
        elapsed_days = max(0.0, (now - self.start).total_seconds() / 86400.0)
        frac = min(1.0, (elapsed_days + lookahead_days()) / 7.0)
        return math.ceil(self.goal * frac)

    def deficit(self, extra_submitted: int = 0, now: datetime | None = None) -> int | None:
        """还差几条才回到节奏线上；<=0 表示领先。计分期外 None。"""
        req = self.required(now)
        if req is None:
            return None
        return req - (self.count + max(0, extra_submitted))

    def line(self, window_desc: str = "", now: datetime | None = None) -> str:
        now = now or datetime.now(UTC)
        if self.week is None:
            return "WEEK-AoE (official): outside scoring period (no weekly line in force)"
        gap = max(0, self.target - self.count)
        left = self.hours_left(now) or 0.0
        req = self.required(now)
        state = "BEHIND pace line" if (req is not None and self.count < req) else "on/above pace line"
        head = f"WEEK-AoE (official) {self.week}/{week_tally.SCORING_WEEKS} · {self.count}/{self.target}"
        if self.count_all != self.count:
            head += f" ({self.count_all} if deleted notes count)"
        parts = [head, f"gap {gap}", f"{left:.1f}h left", f"pace line now {req} (goal {self.goal}) → {state}"]
        if window_desc:
            parts.append(window_desc)
        return " · ".join(parts)


def ledger_path_for(events_path: str) -> str:
    """逐条台账与 events.jsonl 同目录（outcome_ledger.py 的默认落盘位置）。"""
    return os.path.join(os.path.dirname(os.path.abspath(events_path)), "outcome_ledger.jsonl")


def ledger_snapshots(ledger_path: str) -> list[dict]:
    """逐条台账的全部快照（按文件顺序）；缺失或损坏的行跳过，绝不抛异常。"""
    import json

    out: list[dict] = []
    try:
        with open(ledger_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    snap = json.loads(line)
                except ValueError:
                    continue
                if isinstance(snap, dict) and isinstance(snap.get("notes"), list) and snap.get("ts"):
                    out.append(snap)
    except OSError:
        return []
    return out


def _latest_ledger_ids(ledger_path: str) -> tuple[float, set[str]] | None:
    """逐条台账最后一次快照：(快照时刻, 当时服务端还列出的 note id 集合)。缺失返回 None。"""
    snaps = ledger_snapshots(ledger_path)
    if not snaps:
        return None
    last = snaps[-1]
    ids = {str(n.get("id")) for n in last["notes"] if isinstance(n, dict) and n.get("id")}
    return float(last["ts"]), ids


def _note_order(n: dict) -> int:
    raw = str(n.get("id") or "")
    return int(raw) if raw.isdigit() else -1


def recent_decided(ledger_path: str, k: int = 10) -> tuple[int, int, float | None]:
    """最新一次台账快照里，最新 k 条已定论（crh/crnh）note 中的 (条数, CRNH 数, 快照时刻)。

    官方写作上限：最近 10 条已定论 note 中 CRNH ≥8 → 每天 2 条（资格线不可能达成）；
    最近 5 条中 ≥3 → 每天 5 条。只读当前状态：翻回 NMR 的不算；已删除的 note 不在快照里，
    官方是否计入未知。note id 是 snowflake（随时间递增），按 id 倒序取"最新"。
    """
    snaps = ledger_snapshots(ledger_path)
    if not snaps:
        return 0, 0, None
    last = snaps[-1]
    decided = [n for n in last["notes"]
               if isinstance(n, dict) and str(n.get("status") or "").lower() in ("crh", "crnh")]
    decided.sort(key=_note_order, reverse=True)
    top = decided[:max(0, int(k))]
    crnh = sum(1 for n in top if str(n.get("status")).lower() == "crnh")
    return len(top), crnh, float(last["ts"])


def deleted_in_week(events_path: str, k: int, ledger_path: str | None = None) -> list[str]:
    """本周已提交、但在最近一次台账快照里不见了的 note（删稿）。

    官方榜与资格线是否扣除已删除 note 没有明文（本账号榜上总数与 events 不一致）。
    节奏线按保守口径把它们当作"不算数"，所以删稿只会让节奏线要求更多提交、绝不更少。
    只认快照时刻之前（留 10 分钟余量）提交的 note，快照之后提交的不会被误判为删除。
    """
    import json

    ledger_path = ledger_path or ledger_path_for(events_path)
    latest = _latest_ledger_ids(ledger_path)
    if latest is None:
        return []
    snap_ts, ids = latest
    start, end = week_tally.week_window(k)
    gone = []
    try:
        with open(events_path, encoding="utf-8") as fh:
            for line in fh:
                if '"submitted"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                ts = week_tally._submitted_at(e)
                if ts is None or not (start <= ts < end):
                    continue
                if ts.timestamp() > snap_ts - 600:
                    continue
                nid = str(e.get("note_id"))
                if nid not in ids:
                    gone.append(nid)
    except OSError:
        return []
    return gone


def snapshot(events_path: str, now: datetime | None = None,
             ledger_path: str | None = None) -> WeekPace:
    """读 events.jsonl 得到当前 AoE 周的计数（扣除已删稿）；文件缺失按 0 计，绝不抛异常。"""
    now = now or datetime.now(UTC)
    k = week_tally.aoe_week_index(now)
    if k is None:
        return WeekPace(None, 0, None, None)
    start, end = week_tally.week_window(k)
    try:
        weeks = week_tally.counts_from_events(events_path)
        raw = int(weeks[k - 1]["count"])
    except (OSError, ValueError, IndexError, KeyError):
        raw = 0
    count = raw
    if os.getenv("PACE_COUNT_DELETED", "").strip().lower() not in ("1", "true", "yes"):
        count -= len(deleted_in_week(events_path, k, ledger_path))
    return WeekPace(k, max(0, count), start, end, submitted=max(0, raw))


def capacity_left(window_remaining: int, limit: int, hours_left: float) -> int:
    """本周剩余时间里服务端最多还能放行多少条（上界）：现在空着的名额 + 之后每 24h 再放 limit 条。

    是上界：没算补位延迟与供给不足，所以"超过上界"可以可靠地判定这周已经保不住。
    """
    return max(0, int(window_remaining)) + int(max(0, limit) * max(0.0, hours_left) / 24.0)


@dataclass(frozen=True)
class ReleaseDecision:
    release: bool          # True = 低分 note 现在就交
    regime: str            # slack（上限够留缓冲）/ tight（上限 ×7 < 周目标+缓冲）/ off（计分期外）
    reason: str


def low_claim_release(p: WeekPace, extra_submitted: int, limit: int, window_remaining: int,
                      now: datetime | None = None) -> ReleaseDecision:
    """低于质量线的 note 此刻要不要交（2026-12-16 第二版，按写作上限分两种局面）。

    第一版只看"是否落后于节奏线 38"。上限掉到 5 条/24h 时一周最多 35 条，永远"落后"，
    储备永远不生效——这是负责人指出的真实缺陷。现在：
      * 本周已不可能达标（差额 > 剩余放行上界）→ 不交：低分 note 救不回这一周，只增加 CRNH 风险；
      * slack 局面（limit×7 ≥ 35+缓冲，例如 10 条/24h）→ 落后节奏线就交，领先就不交（资格线优先）；
      * tight 局面（例如 5 条/24h：滚动窗口下 35 条/周要求几乎每个名额一空出就补上）
        → 默认数量优先（TIGHT_RESCUE_HOURS 默认 168）：只要本周还够得着就交；
          设 TIGHT_RESCUE_HOURS=36 改为质量优先，只在周末前 36h 补位。
    """
    now = now or datetime.now(UTC)
    if p.week is None:
        return ReleaseDecision(True, "off", "outside scoring period")
    extra = max(0, int(extra_submitted))
    gap = p.target - (p.count + extra)                 # 保守口径：删稿不算
    gap_opt = p.target - (p.count_all + extra)         # 乐观口径：删稿也算
    left = p.hours_left(now) or 0.0
    cap = capacity_left(max(0, int(window_remaining) - extra), limit, left)
    regime = "slack" if limit * 7 >= p.goal else "tight"
    # "救不回"必须在两种口径下都成立：官方是否计删稿没有明文，只按保守口径判死会
    # 让低分 note 更早被扣下，方向反而不保守。
    if gap_opt > cap:
        return ReleaseDecision(False, regime,
                               f"week {p.week} unreachable (needs {gap_opt} even if deleted notes count, "
                               f"server can release ≤{cap}); quality first")
    if regime == "slack":
        d = p.deficit(extra, now)
        if d is not None and d > 0:
            return ReleaseDecision(True, regime, f"behind the pace line by {d}")
        return ReleaseDecision(False, regime, f"ahead of the pace line by {-(d or 0)}")
    rescue_h = tight_rescue_hours()
    if left <= rescue_h and gap > 0:
        need = f"{gap}" if gap == gap_opt else f"{gap} ({gap_opt} if deleted notes count)"
        if rescue_h >= HOURS_PER_WEEK:
            return ReleaseDecision(True, regime,
                                   f"tight limit {limit}/24h: volume first while week {p.week} is reachable "
                                   f"(needs {need}, ≤{cap} releasable in {left:.0f}h)")
        return ReleaseDecision(True, regime,
                               f"end-of-week rescue: needs {need}, ≤{cap} releasable in {left:.0f}h")
    return ReleaseDecision(False, regime,
                           f"tight limit {limit}/24h: quality first (needs {gap}, {left:.0f}h left)")


def _parse_utc(raw) -> float | None:
    try:
        return datetime.strptime(str(raw), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except (TypeError, ValueError):
        return None


def observed_limit(times: list[float], rejections: dict, now_ts: float,
                   ttl_hours: float | None = None) -> int | None:
    """从服务端额度类 403 反推当前写作上限：被拒时刻前 24h 的成功数。

    官方公式在总数 >=20 后会把上限换算成 max(5, …)，什么时候切换、T 怎么数都无法从本地
    确定，只能靠"第一次在窗口计数 <10 时被拒"来发现。观测 TTL 默认 24h（OBSERVED_LIMIT_TTL_HOURS）：
    上限也可能因新 CRH 回升，过期后按 .env 的上限重新试探。若被拒之后又在计数 >= 该值时
    提交成功，说明上限已经回升，这条观测作废。
    """
    from ops import rolling_window

    ttl = ttl_hours if ttl_hours is not None else _env_float("OBSERVED_LIMIT_TTL_HOURS", 24.0)
    best = None
    for items in (rejections or {}).values():
        for r in items or []:
            if not isinstance(r, dict) or r.get("kind") != "quota":
                continue
            ts = _parse_utc(r.get("ts"))
            if ts is None or ts > now_ts or now_ts - ts > ttl * 3600.0:
                continue
            n = rolling_window.count_in_window(times, ts)
            if n <= 0:
                continue
            raised = any(t > ts and rolling_window.count_in_window(times, t) - 1 >= n for t in times)
            if raised:
                continue
            best = n if best is None else min(best, n)
    return best


def effective_limit(times: list[float], rejections: dict, now_ts: float | None = None) -> int:
    """实际按此上限排程：min(.env 的 SERVER_WINDOW_LIMIT, 最近观测到的服务端上限)。"""
    import time as _time

    from ops import rolling_window

    env_limit = rolling_window.limit_from_env()
    obs = observed_limit(times, rejections, _time.time() if now_ts is None else now_ts)
    return env_limit if obs is None else max(1, min(env_limit, obs))


def weeks_met(events_path: str) -> int:
    try:
        return sum(1 for w in week_tally.counts_from_events(events_path) if w["met"])
    except (OSError, ValueError):
        return 0


def alert_lines(p: WeekPace, window_limit: int, window_remaining: int,
                now: datetime | None = None) -> list[str]:
    """写死的周线告警（RUNBOOK §4 按前缀匹配）。"""
    now = now or datetime.now(UTC)
    if p.week is None:
        return []
    gap = p.target - p.count
    if gap <= 0:
        return []
    left = p.hours_left(now) or 0.0
    # 上界：现在空着的名额 + 剩余时间里按窗口速率最多能再放出的名额。
    ceiling = window_remaining + int(window_limit * max(0.0, left - 0.0) / 24.0)
    lines = []
    if gap > ceiling:
        gap_opt = p.target - p.count_all
        tail = (f" Still reachable if deleted notes count (needs {max(0, gap_opt)})."
                if gap_opt <= ceiling else "")
        lines.append(f"ALERT WEEK_UNREACHABLE: AoE week {p.week} needs {gap} more in {left:.1f}h, "
                     f"but the rolling window can release at most ~{ceiling}. This week is likely lost; "
                     f"protect the next one (RUNBOOK 4.10).{tail}")
    elif left <= 24.0:
        lines.append(f"ALERT WEEK_CLOSING: AoE week {p.week} needs {gap} more in {left:.1f}h. "
                     "Keep the scheduled runner going; do not pause (RUNBOOK 4.10).")
    return lines


def week_start_for(now: datetime) -> datetime | None:
    k = week_tally.aoe_week_index(now)
    return None if k is None else week_tally.week_window(k)[0]


__all__ = [
    "ReleaseDecision",
    "WeekPace",
    "alert_lines",
    "buffer",
    "capacity_left",
    "deleted_in_week",
    "effective_limit",
    "emergency_hours",
    "ledger_path_for",
    "ledger_snapshots",
    "lookahead_days",
    "low_claim_release",
    "observed_limit",
    "recent_decided",
    "snapshot",
    "tight_rescue_hours",
    "timedelta",
    "week_start_for",
    "weeks_met",
]
