"""Optional post-age guard for the live scoring period.

Official tips suggest: "Consider adding a safeguard that posts are less than
8 hours old when publishing a note." This module implements that guard as an
explicit opt-in. It does NOT change selection_score, gates, thresholds, the
ClaimOpinion bucket, or any note text. When disabled (the default), behaviour
is byte-for-byte identical to before.

Missing timestamps degrade to "keep" rather than "drop": a guard must never
silently discard posts because of malformed feed data.
"""
import math
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

ENV_KEY = "MAX_POST_AGE_HOURS"


def max_age_hours_from_env(env: dict[str, str] | None = None) -> float:
    """Read the opt-in threshold. 0 (or invalid) means disabled."""
    raw = (env if env is not None else os.environ).get(ENV_KEY, "0")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):  # NaN / inf must never become an active guard
        return 0.0
    return value if value > 0 else 0.0


def is_too_old(
    created_at: datetime | None, max_age_hours: float, now: datetime | None = None
) -> bool:
    """True only when a positive threshold is set and the post is older."""
    if max_age_hours <= 0 or created_at is None:
        return False
    current = now or datetime.now(UTC)
    moment = created_at
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    age_hours = (current - moment).total_seconds() / 3600.0
    return age_hours > max_age_hours


def filter_by_age(
    posts: Iterable[Any], max_age_hours: float, now: datetime | None = None
) -> tuple[list[Any], int]:
    """Drop posts whose `.post.created_at` exceeds the threshold.

    Returns (kept, dropped_count). Disabled => all posts kept, zero dropped.
    """
    if max_age_hours <= 0:
        return list(posts), 0
    kept: list[Any] = []
    dropped = 0
    for item in posts:
        created = getattr(getattr(item, "post", None), "created_at", None)
        if is_too_old(created, max_age_hours, now=now):
            dropped += 1
        else:
            kept.append(item)
    return kept, dropped
