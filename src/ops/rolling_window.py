"""服务端提交额度 = 滚动 24 小时窗口（实测 10 条/24h），不是日历日。

2026-12-16 实测证据（`data/ops/events.jsonl`，30 条 live note 全量）：
- 三次服务端 403 "You've reached your daily limit for writing notes." 分别发生在
  12-12 09:28、12-14 15:22、12-16 00:52 UTC；三次的**前 24 小时提交数都恰好是 10**。
- 30 次成功提交时，前 24 小时计数分布是 0..9 各 3 次；**计数 ≥10 时成功数为 0**。
- 反证：若按 UTC 日历日计，12-16 被拒时当天只发了 3 条（3 < 5），公式下限 5 无法解释；
  按 PST 日历日也不成立。只有「滚动 24h」能同时解释三次拒绝。

后果（这是本赛事资格线唯一的物理约束）：
- 日历日模型在 UTC 零点把额度重置成 5~9，于是一开轮就打满窗口、吃 403，再把
  `day_caps[当天]` 收紧到「已成功数」，**当天剩余时间全部自我锁死**。12-16 就是这样
  只发了 3 条（日志报 WEEK 1 UNREACHABLE），而窗口在当天 16:18 后其实会逐条放行。
- 按 10/24h 的物理上限，35/周（5/天）是可达的，前提是**分散落点**而不是零点倾泻。

本模块只做读数与预测：不写 state.json、不改 gate/判据。
"""
from __future__ import annotations

import json
import os
import time

WINDOW_HOURS = 24.0
#: 实测上限。10 条/24h 是「成功 10 条后第 11 条必被拒」的硬边界。
DEFAULT_LIMIT = 10


def limit_from_env() -> int:
    try:
        return max(1, int(os.getenv("SERVER_WINDOW_LIMIT", str(DEFAULT_LIMIT)) or DEFAULT_LIMIT))
    except ValueError:
        return DEFAULT_LIMIT


def enabled() -> bool:
    """WINDOW_QUOTA 开关（默认开；显式 0/false/no/off 才关回日历日模型）。"""
    raw = os.getenv("WINDOW_QUOTA", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def safety_from_env() -> int:
    """预留条数：默认 0（10 条实测可发满），调大可换更稳的节奏。"""
    try:
        return max(0, int(os.getenv("WINDOW_SAFETY", "0") or 0))
    except ValueError:
        return 0


def load_submit_times(log_path: str) -> list[float]:
    """从 events.jsonl 取所有 live 成功提交的时间戳（升序）。

    events.jsonl 是提交事实的唯一权威来源（state.days 只有 post_id、没有时间，
    且 commit 发生在提交成功之后）。test-mode 提交不占 X 侧额度，必须排除。
    文件不存在或单行损坏时跳过，绝不抛异常中断跑批。
    """
    times: list[float] = []
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("decision") != "submitted":
                    continue
                if e.get("test_mode"):
                    continue
                ts = e.get("ts")
                if isinstance(ts, (int, float)):
                    times.append(float(ts))
    except OSError:
        return []
    times.sort()
    return times


def count_in_window(times: list[float], now: float | None = None,
                    hours: float = WINDOW_HOURS) -> int:
    now = time.time() if now is None else now
    lo = now - hours * 3600.0
    return sum(1 for t in times if lo <= t <= now)


def remaining(times: list[float], now: float | None = None,
              limit: int | None = None, hours: float = WINDOW_HOURS) -> int:
    lim = limit_from_env() if limit is None else limit
    return max(0, lim - count_in_window(times, now, hours) - safety_from_env())


def next_slot_at(times: list[float], now: float | None = None,
                 limit: int | None = None, hours: float = WINDOW_HOURS) -> float | None:
    """窗口内最新的一条滑出窗口、从而腾出一个名额的时刻（epoch 秒）。

    窗口未满时返回 now（现在就能发）。
    """
    now = time.time() if now is None else now
    lim = limit_from_env() if limit is None else limit
    lo = now - hours * 3600.0
    in_win = sorted(t for t in times if lo <= t <= now)
    if len(in_win) < lim:
        return now
    # 需要滑出 len - lim + 1 条才有空位
    need = len(in_win) - lim + 1
    return in_win[need - 1] + hours * 3600.0


def describe(times: list[float], now: float | None = None,
             limit: int | None = None) -> str:
    now = time.time() if now is None else now
    lim = limit_from_env() if limit is None else limit
    used = count_in_window(times, now)
    rem = remaining(times, now, lim)
    nxt = next_slot_at(times, now, lim)
    if nxt is None:
        return f"rolling 24h: {used}/{lim} used, remaining {rem}"
    when = time.strftime("%H:%M UTC", time.gmtime(nxt)) if nxt > now else "now"
    return f"rolling 24h: {used}/{lim} used, remaining {rem}, next slot {when}"
