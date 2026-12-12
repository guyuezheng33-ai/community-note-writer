"""author_signal / author_context：作者风险画像的纯函数与取数解析。"""
from datetime import UTC, datetime

from cnapi import author_context
from ops import author_signal

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def _user(**kw) -> dict:
    base = {
        "id": "1",
        "username": "someone",
        "name": "Someone",
        "created_at": "2019-01-01T00:00:00Z",
        "description": "just a person",
        "public_metrics": {"followers_count": 5000, "following_count": 300, "tweet_count": 900},
        "verified": False,
        "protected": False,
    }
    base.update(kw)
    return base


def test_established_account_is_low_risk():
    p = author_signal.profile(_user(), NOW)
    assert p["tier"] == "low"
    assert p["risk"] == 0
    assert p["age_days"] > 1000


def test_brand_new_thin_account_raises_risk():
    p = author_signal.profile(_user(created_at="2026-12-01T00:00:00Z",
                                    public_metrics={"followers_count": 12,
                                                    "following_count": 900,
                                                    "tweet_count": 3}), NOW)
    assert p["tier"] == "high"  # 三个旗标叠加即达高风险阈值
    assert set(p["flags"]) >= {"new_account", "thin_following", "follow_heavy"}


def test_satire_hint_plus_new_account_is_high_risk():
    p = author_signal.profile(_user(created_at="2026-11-20T00:00:00Z",
                                    description="Satire account. Not real news.",
                                    public_metrics={"followers_count": 40,
                                                    "following_count": 50,
                                                    "tweet_count": 2}), NOW)
    assert p["tier"] == "high"
    assert "satire_hint" in p["flags"]


def test_verified_news_account_gets_bonus():
    p = author_signal.profile(_user(verified=True, description="Reporter at a newspaper",
                                    name="Jane Reporter"), NOW)
    assert p["tier"] == "low"
    assert "verified" in p["flags"] and "news_like" in p["flags"]
    assert p["risk"] == 0  # 不会因为加分掉成负数


def test_missing_fields_degrade_without_crash():
    p = author_signal.profile({"id": "9"}, NOW)
    assert p["author_id"] == "9"
    assert p["tier"] == "low"
    assert p["age_days"] is None


def test_none_user_returns_unknown():
    p = author_signal.profile(None, NOW)
    assert p["tier"] == "unknown"
    assert p["flags"] == []


def test_summarize_and_format_line():
    profiles = [author_signal.profile(_user(), NOW),
                author_signal.profile(_user(id="2", created_at="2026-12-10T00:00:00Z",
                                            public_metrics={"followers_count": 5}), NOW)]
    s = author_signal.summarize(profiles)
    assert s["n"] == 2
    assert s["tiers"]["low"] == 1 and s["tiers"]["medium"] == 1
    line = author_signal.format_line(s)
    assert line.startswith("author profile: 2 candidates")
    assert "new_account" in line


def test_parse_users_ignores_malformed_payload():
    assert author_context.parse_users(None) == {}
    assert author_context.parse_users({"data": "nope"}) == {}
    assert author_context.parse_users({"data": [{"id": "1"}, {"noid": True}, "x"]}) == \
        {"1": {"id": "1"}}


def test_build_path_contains_ids_and_fields():
    path = author_context.build_path(["1", "2"])
    assert "/2/users?ids=1,2" in path
    assert "user.fields=" in path


def test_max_profiles_env(monkeypatch):
    monkeypatch.setenv("AUTHOR_PROFILE_MAX", "7")
    assert author_context.max_profiles_from_env() == 7
    monkeypatch.setenv("AUTHOR_PROFILE_MAX", "garbage")
    assert author_context.max_profiles_from_env() == 10


def test_author_profile_is_off_by_default(monkeypatch):
    """`/2/users` 被 client-not-enrolled 拒绝，默认必须关闭，否则每天白跑一次失败调用。"""
    monkeypatch.delenv("AUTHOR_PROFILE", raising=False)
    assert author_context.enabled() is False
    monkeypatch.setenv("AUTHOR_PROFILE", "1")
    assert author_context.enabled() is True