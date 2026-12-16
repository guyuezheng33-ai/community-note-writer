"""领奖资格线守护：8 计分期里 >=6 周、每周 >=35 条 note。

官方原文（wsdmcup2027.github.io "To claim a prize" + 12-11 官方邮件，两处一致）：
  * 计分期 2026-12-12 → 2027-02-05（含端点共 56 天 = 8×7）。
  * 8 周里至少 6 周、每周提交 >=35 条 note，否则无论名次如何都无领奖资格。
  * 2026-12-11 之前是 100/周，之后改为 35/周（changce 记录见
    _claude/ELIGIBILITY_RULE_CHANGE_20261211.md）。

WEEK_TARGET=35 同时解释了观测到的每日配额：35/7 = 5。资格期 100/周（≈14/天）
在计分期统一降为 35/周（5/天），官方说明各队 feed 尺寸一致，故降幅对所有队相同。

周界解释（声明的假设，UNVERIFIED）：官方未明说周界对齐方式；此处按
「自 2026-12-12 起连续 7 天为一周」切块，8 块恰好铺满计分期。若官方按
ISO 周或其他对齐，仅需改 SCORING_START 一处；quota.weekly_counts 的 ISO
周口径保留作对照，不混用。

另两条保护：
  * 周中进度预警（产品规则）：当前周已过 e 天，提交数低于 35*e/7 的 80% 即 BEHIND。
  * 连续 14 天 0 提交 → CRITICAL。2026-12-05 起这是**官方事实**：14 天不活跃会暂停
    API feed（见 AUDIT.md §1 事实基线）。更早的 N 天断线报警见 ops/guard.py。

cap 自检：DAILY_NOTE_CAP × 7 < 35 时永远凑不满周线（即 cap<5），必须上报 organizer。
"""
from datetime import UTC, date, datetime, timedelta

from ops import quota_ramp, rolling_window
from ops.quota import QuotaState, effective_cap, today_cap

SCORING_START = date(2026, 12, 12)
SCORING_WEEKS = 8
WEEK_TARGET = 35
WEEKS_NEEDED = 6
PACE_WARN_RATIO = 0.8
ZERO_STREAK_CRITICAL = 14


def _as_date(now: datetime | date | None) -> date:
    if now is None:
        return datetime.now(UTC).date()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now.astimezone(UTC).date()
    return now


def week_index(day: datetime | date | None = None) -> int | None:
    """计分期内的周序号 1..8；期外返回 None。"""
    d = _as_date(day)
    delta = (d - SCORING_START).days
    if delta < 0 or delta >= SCORING_WEEKS * 7:
        return None
    return delta // 7 + 1


def week_bounds(k: int) -> tuple[date, date]:
    if not 1 <= k <= SCORING_WEEKS:
        raise ValueError(f"week index must be 1..{SCORING_WEEKS}")
    start = SCORING_START + timedelta(days=7 * (k - 1))
    return start, start + timedelta(days=6)


def weekly_progress(state: QuotaState, now: datetime | date | None = None) -> list[dict]:
    """8 周逐周提交数（只统计计分期内的日子；期外提交不计入周线）。"""
    today = _as_date(now)
    counts = [0] * SCORING_WEEKS
    test_days = getattr(state, "test_days", {}) or {}
    for day, posts in state.days.items():
        k = week_index(datetime.strptime(day, "%Y-%m-%d").date())
        if k is not None:
            # test-mode 提交不计入领奖周线（2026-12-05）：计分期里误开 TEST_MODE
            # 时周进度必须显示 0，而不是把 test note 算成进度。
            counts[k - 1] += max(0, len(posts) - len(test_days.get(day, [])))
    out = []
    for k in range(1, SCORING_WEEKS + 1):
        start, end = week_bounds(k)
        status = "done" if end < today else ("current" if start <= today <= end else "future")
        out.append({"week": k, "start": start.isoformat(), "end": end.isoformat(),
                    "count": counts[k - 1], "target": WEEK_TARGET,
                    "met": counts[k - 1] >= WEEK_TARGET, "status": status})
    return out


def weeks_met(state: QuotaState, now: datetime | date | None = None) -> int:
    return sum(1 for w in weekly_progress(state, now) if w["met"])


def eligibility_possible(state: QuotaState, now: datetime | date | None = None) -> bool:
    """已达标周数 + 剩余未结束周数 >= 6 才仍有可能拿到资格。"""
    today = _as_date(now)
    prog = weekly_progress(state, today)
    met = sum(1 for w in prog if w["met"])
    remaining = sum(1 for w in prog if w["status"] != "done" and not w["met"])
    return met + remaining >= WEEKS_NEEDED


def zero_submission_streak(state: QuotaState, now: datetime | date | None = None) -> int:
    """截至今日（含）连续 0 提交的天数，自最早有记录的日子起算。

    无任何提交历史时返回 0（尚未开始活动，谈不上断更）；今日已有提交则为 0。
    """
    today = _as_date(now)
    if not state.days:
        return 0
    earliest = min(datetime.strptime(d, "%Y-%m-%d").date() for d in state.days)
    max_streak = max(0, (today - earliest).days + 1)
    streak = 0
    while streak < max_streak and not state.days.get(
            (today - timedelta(days=streak)).isoformat()):
        streak += 1
    return streak


def pace_status(state: QuotaState, now: datetime | date | None = None) -> str:
    """当前周节奏：OK / BEHIND / PRE_SCORING / POST_SCORING。"""
    today = _as_date(now)
    k = week_index(today)
    if k is None:
        return "PRE_SCORING" if today < SCORING_START else "POST_SCORING"
    start, _ = week_bounds(k)
    elapsed = (today - start).days + 1
    count = weekly_progress(state, today)[k - 1]["count"]
    expected = WEEK_TARGET * elapsed / 7.0
    return "BEHIND" if count < PACE_WARN_RATIO * expected else "OK"


def daily_limit(state: QuotaState, today: date, cap: int | None = None) -> int:
    """当天真实可放行条数（资格线预警的 ×7 基数）。

    2026-12-16：窗口模式（WINDOW_QUOTA=1，默认开）下真正的物理上限是滚动 24h 的
    10 条，不是日历日 `day_caps`——后者只是一次 403 时的瞬时快照，用它算 ×7 会把
    「窗口内还能逐条放行」误报成 CAPPED(3×7=21)。见 ops/rolling_window.py。
    """
    if rolling_window.enabled():
        return rolling_window.limit_from_env()
    return today_cap(state, today.isoformat(), cap)


def format_line(state: QuotaState, now: datetime | date | None = None,
                cap: int | None = None) -> str:
    """main.py 每次 run 打印的一行资格状态。"""
    today = _as_date(now)
    k = week_index(today)
    # 服务端 403 收紧的当日上限比本地 .env 更硬（2026-12-12 实测 server cap=5）：
    # cap×7 资格预警必须按"实际能放行多少"算，否则会把 35/周误报成 70/周。
    configured = effective_cap(cap)
    limit = daily_limit(state, today, cap)
    server_bound = (not rolling_window.enabled()
                    and today.isoformat() in state.day_caps and limit < configured)
    parts = []
    if k is None:
        when = "starts 2026-12-12" if today < SCORING_START else "ended 2027-02-05"
        parts.append(f"eligibility: scoring period {when} (admission/off-period notes do not count)")
    else:
        w = weekly_progress(state, today)[k - 1]
        met = weeks_met(state, today)
        parts.append(f"eligibility: week {k}/{SCORING_WEEKS} · {w['count']}/{WEEK_TARGET} "
                     f"(met {met}/{SCORING_WEEKS}, need {WEEKS_NEEDED})")
        # 服务端 cap×7 < WEEK_TARGET 时，再怎么努力也凑不满本周 —— 报 CAPPED 而不是 BEHIND，
        # 免得把"物理上限"误读成"执行力不足"（2026-12-12：cap 5 -> 35/周）。
        if limit * 7 < WEEK_TARGET:
            parts.append(f"pace=CAPPED({limit * 7}/week max, not a discipline problem)")
        else:
            parts.append(f"pace={pace_status(state, today)}")
        # 周线余量可观测性（2026-12-08）：cap×7−WEEK_TARGET 是每周能承受
        # 拒答/gate/候选不足波动的容错条数。纯展示，不改任何判据或 cap 值。
        # 负余量已由下方 cap×7<WEEK_TARGET 专门预警覆盖，不在此重复显示。
        if limit * 7 >= WEEK_TARGET:
            parts.append(f"week_headroom=+{limit * 7 - WEEK_TARGET}")
        if not eligibility_possible(state, today):
            parts.append("IMPOSSIBLE: >=6 weeks can no longer be met")
    streak = zero_submission_streak(state, today)
    if streak >= ZERO_STREAK_CRITICAL:
        parts.append(f"CRITICAL zero-submission streak={streak}d (deactivation risk)")
    elif streak >= 7:
        parts.append(f"warn zero-submission streak={streak}d")
    if limit * 7 < WEEK_TARGET:
        if server_bound:
            parts.append(
                f"server cap {limit}/day x7={limit * 7} < {WEEK_TARGET}/week: "
                "X API 403 daily limit is the quota FORMULA floor "
                "max(5, min(base, 5x30d-avg)) — not a setting to request, and raising "
                "DAILY_NOTE_CAP cannot help; only real daily submissions raise it")
            parts.append(quota_ramp.ramp_note(state, today))
        else:
            parts.append(f"cap {limit}/day x7={limit * 7} < {WEEK_TARGET}/week: "
                         "raise DAILY_NOTE_CAP after admission or weekly line is unreachable")
    # ④ 可执行节奏提示：剩余未达标周需要的日均提交数，让"数学够"变成
    # 可执行的每日目标。只提示，不改 cap、不改官方门槛。
    if k is not None:
        missing = sum(1 for w in weekly_progress(state, today)
                      if w["status"] != "done" and not w["met"])
        if missing:
            need_per_day = -(-WEEK_TARGET // 7)  # ceil，目标仍是每周 WEEK_TARGET（=35）
            parts.append(f"weeks_left={missing} · target {need_per_day}/day to keep each week")
    return " | ".join(parts)