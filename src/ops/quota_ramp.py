"""服务端日上限爬坡预测（goal: 让「5/天」这件事可解释、可预测、可执行）。

官方配额算法（arXiv 2609.40067 App. A，RUNBOOK §5.1）：

    if 近10条 CRNH >= 8:  base = 2
    elif 近5条 CRNH >= 3: base = 5
    elif T < 20:          base = 10
    else:                 base = HR 分段（15~500）
    cap = max(5, min(base, 5 * DN))        DN = 近30天日均提交数
    cap = min(cap, 65)                     赛事硬顶

2026-12-12 实测第 6 条被 403 拒、服务端 cap=5。代入公式：T=10、近30天 10 条、
DN=10/30=0.33、5*DN=1.67 -> max(5, min(10, 1.67)) = **5**。
即「5/天」是公式的下限，不是 X 侧故障，也不是可以找 organizer 提额的临时默认值。
唯一能抬升它的动作是**每天真实提交**（DN 只随历史提交量变化）。

本模块只做预测与可观测性：不读写 state.json，不改任何判据或 cap 值。
"""
from __future__ import annotations

import math
from collections import deque
from datetime import UTC, date, datetime, timedelta

from ops.quota import QuotaState

WINDOW_DAYS = 30
DN_MULTIPLIER = 5
FLOOR = 5
HARD_CAP = 65
#: 周线 35 条 -> 平均每天 5 条；cap 低于它就凑不满周线。
#: 2026-12-11 官方把领奖周线从 100 降到 35 → 平均每天 35/7 = 5 条。
#: 注意 5 恰好等于 WI=0 的基础配额（cap=min(WI+5, hit_rate*200)），也就是说
#: 零 CRH 的队伍在资格线上市零余量：一天都不能少。拿到 CRH 才能有缓冲。
WEEKLY_TARGET_PER_DAY = 5
#: 早于该日期的提交一律视为准入期 test-mode note，不计入 X 侧配额。
#: 依据：实测 2026-12-12 第 6 条被 403、服务端 cap=5。若把 11-28~12-03 的 41 条
#: 也算进去（合计 51 条，DN=1.7 -> 应给 8/天），无法解释服务端的 5
#: ⇒ 只有「准入期 test-mode 不计」能解释。
#: 2026-12-12 修正：原先写 date(2026,12,12) 会把 12-11 UTC 那天真实的 5 条 live note
#: 一起漏掉（events 里 5 条全为 test_mode=False，其中 4 条是新加坡凌晨 01:56~02:17
#: = UTC 17:56~18:17 提交的），使本地 DN 只算 5 条、把爬坡日期推后。
#: 改为 12-11：那天起全部为 live note，与服务端窗口一致。
LIVE_START = date(2026, 12, 11)


def _as_date(now: datetime | date | None) -> date:
    if now is None:
        return datetime.now(UTC).date()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now.astimezone(UTC).date()
    return now


def _counted(state: QuotaState, key: str) -> int:
    """某日计入配额的历史提交数。

    只数 live（计分期）的 note：准入期 test-mode note 不进 X 侧配额，见 LIVE_START。
    """
    if datetime.strptime(key, "%Y-%m-%d").date() < LIVE_START:
        return 0
    posts = state.days.get(key) or []
    test_days = getattr(state, "test_days", {}) or {}
    return max(0, len(posts) - len(test_days.get(key, [])))


def counted_in_window(state: QuotaState, today: datetime | date | None = None,
                      window: int = WINDOW_DAYS) -> int:
    d = _as_date(today)
    return sum(_counted(state, (d - timedelta(days=i)).isoformat()) for i in range(window))


def base_for(hr: float | None, total_notes: int, crnh_recent10: int = 0,
             crnh_recent5: int = 0, hr_recent: float | None = None) -> int:
    """官方 base 分段（cap 的天花板）。hr/total 取自 live note 的实时状态。"""
    if crnh_recent10 >= 8:
        return 2
    if crnh_recent5 >= 3:
        return 5
    if total_notes < 20:
        return 10
    h = hr or 0.0
    if h < 0.05:
        if hr is None:
            # HR 未定义 ≠ HR=0：全部 note 都还是 pending 时官方 14d HR 没有分母，
            # 服务端当日上限公式本身带 max(5, ...) 地板，所以这里按 5 估，
            # 不按 round(300×0)=0。2026-12-15：21 条全 pending 时本地报 base 0/day
            # 的吓人文案就是这条边界造成的（实际服务端仍放行了当天第 6 条）。
            return 5
        return round(300 * max(hr_recent if hr_recent is not None else h, h))
    if h < 0.10:
        return round(15 + 700 * (h - 0.05))
    if h < 0.15:
        return round(50 + 3000 * (h - 0.10))
    if h < 0.20:
        return round(200 + 6000 * (h - 0.15))
    return 500


def cap_for(dn_average: float, base: int | None = None) -> int:
    """当日上限：max(5, floor(min(5x DN, base)))，再压赛事硬顶 65。

    取整用 **floor**：官方原文是
    `WL = max(5, floor(min(DN_30 * 5, WL_L)))`（AI Note Writer API 文档）。
    原先用 round 会在 DN*5 = 5.5 这类边界上多算 1 条，把爬坡日期算早一天。
    """
    raw = DN_MULTIPLIER * max(0.0, dn_average)
    if base is not None:
        raw = min(float(base), raw)
    return max(FLOOR, min(HARD_CAP, math.floor(raw)))


def project_caps(state: QuotaState, today: datetime | date | None = None,
                 days: int = 56, base: int | None = None) -> list[tuple[date, int]]:
    """假设「每天发满当日上限」，逐日预测服务端上限。

    这是一个上界式情景（真实执行会因无帖/被 gate 拒而少发，DN 爬得更慢），
    用途是判断节奏和上限是否足够，不是承诺。
    """
    d0 = _as_date(today)
    window: deque[tuple[int, int]] = deque()
    for i in range(WINDOW_DAYS - 1, -1, -1):
        day = d0 - timedelta(days=i)
        c = _counted(state, day.isoformat())
        if c:
            window.append((i, c))
    total = sum(c for _, c in window)
    out: list[tuple[date, int]] = []
    for step in range(1, days + 1):
        # 窗口是「近 30 天（含今天）」；step 天后，第 (step-30) 天以前的要滑出。
        while window and window[0][0] <= step - WINDOW_DAYS - 1:
            _, c = window.popleft()
            total -= c
        cap = cap_for(total / WINDOW_DAYS, base)
        out.append((d0 + timedelta(days=step), cap))
        window.append((step, cap))
        total += cap
    return out


def first_day_reaching(caps: list[tuple[date, int]], target: int) -> date | None:
    for day, cap in caps:
        if cap >= target:
            return day
    return None


def ramp_note(state: QuotaState, today: datetime | date | None = None,
              base_floor: int = WEEKLY_TARGET_PER_DAY) -> str:
    """一行可执行提示：今天多少、什么时候能到 15/天（周线 100 的最低门槛）。"""
    d0 = _as_date(today)
    caps = project_caps(state, d0, days=56, base=base_floor)
    today_cap_now = cap_for(counted_in_window(state, d0) / WINDOW_DAYS, base_floor)
    reach = first_day_reaching(caps, WEEKLY_TARGET_PER_DAY)
    if reach is None:
        return (f"cap ramp: {today_cap_now}/day now (formula floor min(5x30d-avg, base)); "
                f"even filling the cap daily it stays <{WEEKLY_TARGET_PER_DAY}/day for 56d")
    in_days = (reach - d0).days
    return (f"cap ramp: {today_cap_now}/day now -> {WEEKLY_TARGET_PER_DAY}/day in {in_days}d "
            f"({reach.isoformat()}) IF the cap is filled every day; "
            f"30d-avg drives it, so a skipped UTC day delays this date")