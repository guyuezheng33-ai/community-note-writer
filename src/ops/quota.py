"""Daily submission quota and idempotency.

Official rules re-fetched this round (wsdmcup2027.github.io + API overview):

  * Competition hard cap: 65 proposed notes per day, applied on top of X's
    writing limits.
  * X writing limit starts at 10/day for a new writer and scales with CRH rate;
    it can drop to 5 or 2 when recent notes are rated Not Helpful.
  * One note per post, ever.
  * Prize eligibility: >=100 notes/week in >=6 of the 8 scoring weeks.

Assumption (UNVERIFIED): the day boundary is UTC, because the API docs do not
state a timezone. DAILY_NOTE_CAP can be lowered to 10 during the admission
phase via .env; the 65 ceiling is always enforced.

State lives in data/ops/state.json (gitignored). It is machine state of the
automated pipeline, not human per-note selection.
"""
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime

HARD_DAILY_CAP = 65
DEFAULT_STATE_PATH = os.path.join("data", "ops", "state.json")
KEEP_DAYS = 120


@dataclass
class QuotaState:
    # UTC date -> list of post_ids submitted that day
    days: dict[str, list[str]] = field(default_factory=dict)
    # all post_ids ever submitted (idempotency across days)
    seen: list[str] = field(default_factory=list)
    # in-flight reservations so concurrent workers cannot both pass the cap
    reserved: list[str] = field(default_factory=list)
    # posts already attempted but refused/gated: exclude from future feeds so a
    # small eligible pool is not exhausted by re-ranking the same hard posts.
    # Separate from ``seen`` (submitted-only) to preserve idempotency semantics.
    attempted: list[str] = field(default_factory=list)
    # 2026-12-23：attempted 的过期时间戳（post_id -> ISO UTC）。旧设计"拒答即永久
    # 拉黑"，于是同一时段只有一个 400 帖池时，几轮之后好帖全被烧掉（实测 11:00
    # 那轮 400 帖只剩 2 条可用候选）。改为带 TTL 的软黑名单：默认 12 小时后重新
    # 参评，让"当时证据没召回到"的帖在检索通道变化后还有第二次机会。
    attempted_at: dict[str, str] = field(default_factory=dict)
    # --- 2026-12-05 配额退让（改造三），全部按 UTC 日分桶 ---
    # 服务端拒绝后当日动态上限：min(effective_cap, day_caps[day])。本地 cap 看不到
    # 服务端真实额度，只能在被拒后收紧，绝不放大。
    day_caps: dict[str, int] = field(default_factory=dict)
    # 服务端拒绝记账：[{ts, post_id, status, kind, detail}]
    rejections: dict[str, list[dict]] = field(default_factory=dict)
    # 当日连续被拒次数（成功提交清零，duplicate 不计）
    reject_streak: dict[str, int] = field(default_factory=dict)
    # 当日停机记录：{reason, kind, status, ts}；存在即当日不再取帖/写注/提交
    halts: dict[str, dict] = field(default_factory=dict)
    # test-mode 提交（仍占本地日 cap，但不计入领奖周线）
    test_days: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        # ``reserved`` is in-flight state, deliberately NOT persisted: a crash
        # must not leave a post permanently blocked by a stale reservation.
        return {"days": self.days, "seen": self.seen, "attempted": self.attempted,
                "attempted_at": self.attempted_at,
                "day_caps": self.day_caps, "rejections": self.rejections,
                "reject_streak": self.reject_streak, "halts": self.halts,
                "test_days": self.test_days}

    @classmethod
    def from_dict(cls, raw: dict) -> "QuotaState":
        return cls(
            days={str(k): list(v) for k, v in (raw.get("days") or {}).items()},
            seen=list(raw.get("seen") or []),
            attempted=list(raw.get("attempted") or []),
            attempted_at={str(k): str(v) for k, v in (raw.get("attempted_at") or {}).items()},
            day_caps={str(k): int(v) for k, v in (raw.get("day_caps") or {}).items()},
            rejections={str(k): list(v) for k, v in (raw.get("rejections") or {}).items()},
            reject_streak={str(k): int(v) for k, v in (raw.get("reject_streak") or {}).items()},
            halts={str(k): dict(v) for k, v in (raw.get("halts") or {}).items()},
            test_days={str(k): list(v) for k, v in (raw.get("test_days") or {}).items()},
        )


def utc_day(now: datetime | None = None) -> str:
    dt = now or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%d")


def effective_cap(configured: int | None = None) -> int:
    """Never allow a configured value above the official hard cap."""
    if configured is None:
        raw = os.getenv("DAILY_NOTE_CAP", "").strip()
        configured = int(raw) if raw else HARD_DAILY_CAP
    if configured < 0:
        raise ValueError("DAILY_NOTE_CAP must be >= 0")
    return min(configured, HARD_DAILY_CAP)


def daily_count(state: QuotaState, day: str) -> int:
    return len(state.days.get(day, []))


def today_cap(state: QuotaState, day: str | None = None, cap: int | None = None,
              ignore_day_cap: bool = False) -> int:
    """当日真实可用上限 = min(配置 cap, 服务端拒绝后收紧的 day_caps[day])。

    ignore_day_cap=True 供滚动窗口模式使用（2026-12-16）：服务端额度是 24h 滑动
    窗口（详见 ops/rolling_window.py），`day_caps[day]` 记的是「某次 403 时已成功
    条数」，用它压整日上限会把当天剩余额度全部锁死——这正是 12-16 只发 3 条的原因。
    窗口模式下由 rolling_window 计算真实剩余，日历日上限不再参与。
    """
    limit = effective_cap(cap)
    d = day or utc_day()
    if d in state.day_caps and not ignore_day_cap:
        limit = min(limit, max(0, int(state.day_caps[d])))
    return limit


def can_submit(
    state: QuotaState,
    post_id: str,
    now: datetime | None = None,
    cap: int | None = None,
    ignore_day_cap: bool = False,
) -> tuple[bool, str]:
    """Pure decision: would submitting this post right now be allowed?"""
    day = utc_day(now)
    limit = today_cap(state, day, cap, ignore_day_cap=ignore_day_cap)
    if post_id in state.seen:
        return False, "duplicate_post"
    if day in state.halts:
        return False, f"halted_today:{state.halts[day].get('kind', '?')}"
    if daily_count(state, day) + len(state.reserved) >= limit:
        tag = "server_cap_reached" if day in state.day_caps and limit < effective_cap(cap) \
            else "daily_cap_reached"
        return False, f"{tag}:{daily_count(state, day)}/{limit}"
    return True, "ok"


def record(state: QuotaState, post_id: str, now: datetime | None = None,
           test_mode: bool = False) -> QuotaState:
    """Mutate state after a SUCCESSFUL submission only."""
    day = utc_day(now)
    state.days.setdefault(day, []).append(post_id)
    if test_mode:
        state.test_days.setdefault(day, []).append(post_id)
    if post_id not in state.seen:
        state.seen.append(post_id)
    state.reject_streak[day] = 0
    return state


def live_daily_count(state: QuotaState, day: str) -> int:
    """当日 live（非 test-mode）提交数；领奖周线只认这个数。"""
    return max(0, len(state.days.get(day, [])) - len(state.test_days.get(day, [])))


def attempted_ttl_hours() -> float:
    """attempted 软黑名单有效期（小时）；<=0 表示永久（旧行为）。"""
    raw = os.getenv("ATTEMPTED_TTL_HOURS", "12").strip()
    if not raw:
        return 12.0
    try:
        return float(raw)
    except ValueError:
        return 12.0


def attempted_active(state: QuotaState, now: datetime | None = None,
                     ttl_hours: float | None = None) -> set[str]:
    """仍在有效期内的 attempted 帖 id 集合（用于 feed 屏蔽）。

    没有时间戳的历史条目按"已过期"处理：它们正是旧设计永久拉黑的那些帖，
    现在是让它们重新参评的机会。
    """
    ttl = attempted_ttl_hours() if ttl_hours is None else ttl_hours
    if ttl <= 0:
        return set(state.attempted)
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    active: set[str] = set()
    for post_id, stamp in state.attempted_at.items():
        try:
            then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        if then.tzinfo is None:
            then = then.replace(tzinfo=UTC)
        if (moment - then).total_seconds() < ttl * 3600:
            active.add(post_id)
    return active


def mark_attempted(state: QuotaState, post_id: str) -> bool:
    """Record a refused/gated post so future feeds do not re-rank it.

    Returns True if newly added. Never touches ``seen``: a refused post is NOT
    a submitted post, and the one-note-per-post idempotency rule stays intact.
    同时记时间戳，供 ``attempted_active`` 做过期判定。
    """
    if not post_id or post_id in state.seen:
        return False
    if post_id in state.attempted:
        # 已过期后重新参评又被拒：刷新时间戳即可，避免再被立即选中。
        state.attempted_at[post_id] = datetime.now(UTC).isoformat()
        return False
    state.attempted.append(post_id)
    state.attempted_at[post_id] = datetime.now(UTC).isoformat()
    return True


def merge_seen(state: QuotaState, post_ids) -> int:
    """Reconcile local state with notes_written from the API.

    The API is the authoritative record of what this writer already submitted;
    local state is only a cache. Returns the number of newly learned ids.
    """
    known = set(state.seen)
    added = 0
    for pid in post_ids:
        if pid and pid not in known:
            known.add(pid)
            state.seen.append(pid)
            added += 1
    return added


def reserve(
    state: QuotaState,
    post_id: str,
    now: datetime | None = None,
    cap: int | None = None,
    ignore_day_cap: bool = False,
) -> tuple[bool, str]:
    """Atomically claim a slot (call while holding the caller's lock)."""
    if post_id in state.reserved:
        return False, "already_in_flight"
    ok, reason = can_submit(state, post_id, now, cap, ignore_day_cap=ignore_day_cap)
    if ok:
        state.reserved.append(post_id)
    return ok, reason


def commit(state: QuotaState, post_id: str, now: datetime | None = None,
           test_mode: bool = False) -> QuotaState:
    """Turn a reservation into a recorded submission."""
    if post_id in state.reserved:
        state.reserved.remove(post_id)
    return record(state, post_id, now, test_mode=test_mode)


def release(state: QuotaState, post_id: str) -> None:
    """Give the slot back when the submission failed."""
    if post_id in state.reserved:
        state.reserved.remove(post_id)


def record_rejection(state: QuotaState, post_id: str, status: int | None, kind: str,
                     detail: str = "", now: datetime | None = None,
                     counts_toward_streak: bool = True) -> int:
    """服务端拒绝记账（绝不记成成功提交）。返回当日连续被拒次数。"""
    dt = now or datetime.now(UTC)
    day = utc_day(dt)
    state.rejections.setdefault(day, []).append({
        "ts": dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "post_id": post_id, "status": status, "kind": kind, "detail": (detail or "")[:300],
    })
    if counts_toward_streak:
        state.reject_streak[day] = state.reject_streak.get(day, 0) + 1
    return state.reject_streak.get(day, 0)


def tighten_day_cap(state: QuotaState, day: str, new_cap: int) -> int:
    """只收紧不放大：day_caps[day] = min(旧值, new_cap)。返回生效值。"""
    new_cap = max(0, int(new_cap))
    cur = state.day_caps.get(day)
    state.day_caps[day] = new_cap if cur is None else min(cur, new_cap)
    return state.day_caps[day]


def halt_day(state: QuotaState, day: str, reason: str, kind: str, status: int | None,
             now: datetime | None = None) -> None:
    dt = now or datetime.now(UTC)
    state.halts[day] = {"reason": reason, "kind": kind, "status": status,
                        "ts": dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}


def clear_halt(state: QuotaState, day: str) -> dict | None:
    """执行方确认已排除原因后（RUNBOOK §4）用 --resume-after-halt 调用；连续计数一并清零。"""
    state.reject_streak[day] = 0
    return state.halts.pop(day, None)


def prune(state: QuotaState, today: str | None = None, keep_days: int = KEEP_DAYS) -> QuotaState:
    """Drop old per-day buckets; ``seen`` is intentionally never pruned."""
    from datetime import timedelta

    anchor = datetime.strptime(today or utc_day(), "%Y-%m-%d")
    cutoff = (anchor - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    state.days = {d: v for d, v in state.days.items() if d >= cutoff}
    state.test_days = {d: v for d, v in state.test_days.items() if d >= cutoff}
    state.rejections = {d: v for d, v in state.rejections.items() if d >= cutoff}
    state.day_caps = {d: v for d, v in state.day_caps.items() if d >= cutoff}
    state.reject_streak = {d: v for d, v in state.reject_streak.items() if d >= cutoff}
    state.halts = {d: v for d, v in state.halts.items() if d >= cutoff}
    # attempted is intentionally never pruned either: a refused post should stay
    # out of future feeds for the whole run, same rationale as seen.
    return state


def load(path: str = DEFAULT_STATE_PATH) -> QuotaState:
    if not os.path.isfile(path):
        return QuotaState()
    with open(path, encoding="utf-8") as fh:
        return QuotaState.from_dict(json.load(fh))


def save(state: QuotaState, path: str = DEFAULT_STATE_PATH) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state.to_dict(), fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


DEFAULT_LOCK_STALE_SECONDS = 6 * 3600


def _lock_pid(lock: str) -> int:
    """读出锁文件里记录的 pid；读不到或没有 pid= 字段时返回 0。"""
    try:
        with open(lock, encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return 0
    for part in raw.replace(";", " ").split():
        if part.startswith("pid="):
            try:
                return int(part[len("pid="):])
            except ValueError:
                return 0
    return 0


def _pid_alive(pid: int) -> bool:
    """判断 pid 是否仍是一个存活进程。

    只用来区分「持有锁的 run 还在」和「持有锁的 run 已经被杀掉」。保守原则：
    任何不确定的情况都返回 True（当作还活着），否则会把正在跑的 run 的锁抢掉，
    两个进程同时写 state.json 有同帖重复提交的风险。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            kernel32.CloseHandle(handle)
            return True
        # 87 = ERROR_INVALID_PARAMETER，即该 pid 不存在；其他错误码按“可能存在”处理。
        return ctypes.get_last_error() != 87
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_run_lock(state_path: str, stale_seconds: int = DEFAULT_LOCK_STALE_SECONDS) -> tuple[bool, str]:
    """跨进程互斥：同一份 state.json 同时只允许一个 main.py 在跑。

    两个进程同时 load 同一份 state，会各自认为某帖未提交 → 同帖重复提交风险。
    锁文件 = state 路径 + '.lock'，内容为 pid 与 UTC 时间；超过 stale_seconds
    （默认 6h，远大于一次 run 的实际耗时）视为上次进程崩溃遗留，自动接管。
    """
    import time as _time

    lock = state_path + ".lock"
    parent = os.path.dirname(lock)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.isfile(lock):
        age = _time.time() - os.path.getmtime(lock)
        pid = _lock_pid(lock)
        # pid 读不出来时按“还活着”处理，退回纯年龄判断。
        holder_alive = _pid_alive(pid) if pid else True
        if age < stale_seconds and holder_alive:
            try:
                with open(lock, encoding="utf-8") as fh:
                    holder = fh.read().strip()
            except OSError:
                holder = "?"
            return False, f"another run holds {lock} ({holder}, age {int(age)}s)"
        os.remove(lock)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False, f"another run just acquired {lock}"
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"pid={os.getpid()} utc={datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return True, lock


def release_run_lock(state_path: str) -> None:
    lock = state_path + ".lock"
    try:
        os.remove(lock)
    except FileNotFoundError:
        pass


def weekly_counts(state: QuotaState) -> dict[str, int]:
    """Notes per ISO week - the prize eligibility check (>=100 in >=6 of 8 weeks)."""
    out: dict[str, int] = {}
    for day, posts in state.days.items():
        d = datetime.strptime(day, "%Y-%m-%d")
        key = f"{d.isocalendar().year}-W{d.isocalendar().week:02d}"
        out[key] = out.get(key, 0) + len(posts)
    return out
