"""官方额度闸测试（2026-12-23）。

规则：官方 /2/notes/quota 为准，本地 rolling_window 只兜底；拿不到官方值时
一律 fail-open（不能因为 token 失效就把整轮停掉）。
"""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod  # noqa: E402


def _ctx(log_path=None):
    return {"state": None, "lock": threading.Lock(), "run_id": "t", "log_path": log_path}


def test_reason_none_when_quota_available():
    assert main_mod._official_quota_reason({"remaining_quota": 3, "can_write_notes": True}) is None
    assert main_mod._official_quota_reason(None) is None
    assert main_mod._official_quota_reason({}) is None


def test_reason_zero_and_cannot_write():
    assert main_mod._official_quota_reason({"remaining_quota": 0}) == "official_quota_exhausted:0"
    assert main_mod._official_quota_reason(
        {"remaining_quota": 5, "can_write_notes": False}) == "official_quota:can_write_notes=false"


def test_official_quota_cached_per_run(monkeypatch, tmp_path):
    monkeypatch.setenv("OFFICIAL_QUOTA_GATE", "true")
    calls = {"n": 0}

    def fake_get_quota():
        calls["n"] += 1
        return {"remaining_quota": 2, "daily_writing_limit": 5}

    monkeypatch.setattr(main_mod.oauth2, "get_quota", fake_get_quota)
    ctx = _ctx(str(tmp_path / "events.jsonl"))
    assert main_mod._official_quota(ctx)["remaining_quota"] == 2
    assert main_mod._official_quota(ctx)["remaining_quota"] == 2
    assert calls["n"] == 1  # 第二次命中缓存


def test_official_quota_fail_open_on_api_error(monkeypatch):
    monkeypatch.setenv("OFFICIAL_QUOTA_GATE", "true")
    monkeypatch.setattr(main_mod.oauth2, "get_quota", lambda: None)
    ctx = _ctx()
    assert main_mod._official_quota(ctx) is None
    assert main_mod._official_quota_reason(main_mod._official_quota(ctx)) is None


def test_official_quota_disabled_by_env(monkeypatch):
    monkeypatch.setenv("OFFICIAL_QUOTA_GATE", "false")
    called = {"n": 0}
    monkeypatch.setattr(main_mod.oauth2, "get_quota",
                        lambda: called.__setitem__("n", called["n"] + 1) or {"remaining_quota": 0})
    assert main_mod._official_quota(_ctx()) is None
    assert called["n"] == 0
