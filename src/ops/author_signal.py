"""作者风险画像：把 X 用户资料压成可观测的 tier，用来盯"冒充/讽刺/新号"这类 CRNH 陷阱。

背景（2026-12-12）：今天唯一被判 not helpful 的那条 note（Lead Stories 摆拍视频）说明
本地 claim 分不能防 CRNH。CRNH 是生死线（HR≥5% 才保得住 base 档），所以需要一个与
"claim 是否正确"正交的第二信号：**这个帖子是谁发的、像不像可信账号**。

本模块只产出观察与建议，不含任何 gate/阈值权重的修改：
  * `profile()` 是纯函数，输入 X user 对象，输出 {tier, flags, ...}；
  * 是否据此跳过一个候选，属于后续离线验证后的决策（RUNBOOK §6.2 阶段 B/C）。
"""
from __future__ import annotations

from datetime import UTC, datetime

#: 简介里出现这些词，通常意味着账号本身声明自己是"非真实/戏仿"，这类帖即便 claim
#: 判得准，也容易因"读者已知是玩笑"而判 not helpful。
SATIRE_HINTS = (
    "satire", "parody", "not real", "not a real", "fake", "fan account",
    "unofficial", "memes", "humor", "humour", "joke",
)

#: 可信账号的弱特征（只用于把风险压低，不单独作为"可信"结论）。
NEWS_HINTS = ("news", "reporter", "journalist", "editor", "correspondent", "official")

NEW_ACCOUNT_DAYS = 30
THIN_FOLLOWERS = 100
FOLLOW_RATIO = 10.0

_TIER_HIGH = 3


def _parse_dt(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)  # Python 3.11+ 原生接受末尾的 Z
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _as_int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def profile(user: dict | None, now: datetime | None = None) -> dict:
    """把 user 对象压成观察信号。字段缺失一律降级，不抛异常。"""
    now = now or datetime.now(UTC)
    if not isinstance(user, dict):
        return {"author_id": None, "tier": "unknown", "risk": 0, "flags": []}

    metrics = user.get("public_metrics") if isinstance(user.get("public_metrics"), dict) else {}
    followers = _as_int(metrics.get("followers_count"))
    following = _as_int(metrics.get("following_count"))
    tweets = _as_int(metrics.get("tweet_count"))

    created = _parse_dt(user.get("created_at"))
    age_days = max(0, (now - created).days) if created else None

    desc = str(user.get("description") or "").lower()
    name = str(user.get("name") or "").lower()
    handle = str(user.get("username") or "").lower()
    verified = bool(user.get("verified"))
    protected = bool(user.get("protected"))

    flags: list[str] = []
    risk = 0

    if age_days is not None and age_days < NEW_ACCOUNT_DAYS:
        flags.append("new_account")
        risk += 1
    if followers is not None and followers < THIN_FOLLOWERS:
        flags.append("thin_following")
        risk += 1
    if followers and following is not None and following / max(followers, 1) > FOLLOW_RATIO:
        flags.append("follow_heavy")
        risk += 1
    if any(h in desc for h in SATIRE_HINTS):
        flags.append("satire_hint")
        risk += 2
    if verified:
        flags.append("verified")
        risk -= 1
    if any(h in desc for h in NEWS_HINTS) or any(h in name for h in NEWS_HINTS):
        flags.append("news_like")
        risk -= 1
    if protected:
        flags.append("protected")

    risk = max(0, min(5, risk))
    tier = "high" if risk >= _TIER_HIGH else ("medium" if risk >= 1 else "low")
    return {
        "author_id": str(user.get("id") or "") or None,
        "username": handle or None,
        "age_days": age_days,
        "followers": followers,
        "following": following,
        "tweets": tweets,
        "verified": verified,
        "risk": risk,
        "tier": tier,
        "flags": flags,
    }


def summarize(profiles: list[dict]) -> dict:
    """一轮候选的画像分布，供 RUN SUMMARY 与离线关联使用。"""
    tiers = {"low": 0, "medium": 0, "high": 0, "unknown": 0}
    flag_counts: dict[str, int] = {}
    for p in profiles:
        tier = p.get("tier") or "unknown"
        tiers[tier] = tiers.get(tier, 0) + 1
        for f in p.get("flags") or []:
            flag_counts[f] = flag_counts.get(f, 0) + 1
    return {"tiers": tiers, "flags": flag_counts, "n": len(profiles)}


def format_line(summary: dict) -> str:
    t = summary.get("tiers") or {}
    parts = [f"{k}={v}" for k, v in t.items() if v]
    flags = summary.get("flags") or {}
    top = ", ".join(f"{k}={v}" for k, v in sorted(flags.items(), key=lambda kv: -kv[1])[:4])
    return (f"author profile: {summary.get('n', 0)} candidates · "
            + (" ".join(parts) if parts else "all unknown")
            + (f" · flags {top}" if top else ""))