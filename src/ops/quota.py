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

    def to_dict(self) -> dict:
        # ``reserved`` is in-flight state, deliberately NOT persisted: a crash
        # must not leave a post permanently blocked by a stale reservation.
        return {"days": self.days, "seen": self.seen, "attempted": self.attempted}

    @classmethod
    def from_dict(cls, raw: dict) -> "QuotaState":
        return cls(
            days={str(k): list(v) for k, v in (raw.get("days") or {}).items()},
            seen=list(raw.get("seen") or []),
            attempted=list(raw.get("attempted") or []),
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


def can_submit(
    state: QuotaState,
    post_id: str,
    now: datetime | None = None,
    cap: int | None = None,
) -> tuple[bool, str]:
    """Pure decision: would submitting this post right now be allowed?"""
    day = utc_day(now)
    limit = effective_cap(cap)
    if post_id in state.seen:
        return False, "duplicate_post"
    if daily_count(state, day) >= limit:
        return False, f"daily_cap_reached:{daily_count(state, day)}/{limit}"
    return True, "ok"


def record(state: QuotaState, post_id: str, now: datetime | None = None) -> QuotaState:
    """Mutate state after a SUCCESSFUL submission only."""
    day = utc_day(now)
    state.days.setdefault(day, []).append(post_id)
    if post_id not in state.seen:
        state.seen.append(post_id)
    return state


def mark_attempted(state: QuotaState, post_id: str) -> bool:
    """Record a refused/gated post so future feeds do not re-rank it.

    Returns True if newly added. Never touches ``seen``: a refused post is NOT
    a submitted post, and the one-note-per-post idempotency rule stays intact.
    """
    if not post_id or post_id in state.seen or post_id in state.attempted:
        return False
    state.attempted.append(post_id)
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
) -> tuple[bool, str]:
    """Atomically claim a slot (call while holding the caller's lock)."""
    if post_id in state.reserved:
        return False, "already_in_flight"
    ok, reason = can_submit(state, post_id, now, cap)
    if ok:
        state.reserved.append(post_id)
    return ok, reason


def commit(state: QuotaState, post_id: str, now: datetime | None = None) -> QuotaState:
    """Turn a reservation into a recorded submission."""
    if post_id in state.reserved:
        state.reserved.remove(post_id)
    return record(state, post_id, now)


def release(state: QuotaState, post_id: str) -> None:
    """Give the slot back when the submission failed."""
    if post_id in state.reserved:
        state.reserved.remove(post_id)


def prune(state: QuotaState, today: str | None = None, keep_days: int = KEEP_DAYS) -> QuotaState:
    """Drop old per-day buckets; ``seen`` is intentionally never pruned."""
    from datetime import timedelta

    anchor = datetime.strptime(today or utc_day(), "%Y-%m-%d")
    cutoff = (anchor - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    state.days = {d: v for d, v in state.days.items() if d >= cutoff}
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


def weekly_counts(state: QuotaState) -> dict[str, int]:
    """Notes per ISO week - the prize eligibility check (>=100 in >=6 of 8 weeks)."""
    out: dict[str, int] = {}
    for day, posts in state.days.items():
        d = datetime.strptime(day, "%Y-%m-%d")
        key = f"{d.isocalendar().year}-W{d.isocalendar().week:02d}"
        out[key] = out.get(key, 0) + len(posts)
    return out
