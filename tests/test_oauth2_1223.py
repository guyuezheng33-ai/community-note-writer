"""OAuth2 客户端单元测试（2026-12-23）。

覆盖：token 过期判定、refresh 落盘、官方额度解析、evaluate 传参形状。
全部离线：网络函数一律 monkeypatch，不联网。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cnapi import oauth2  # noqa: E402


def test_is_expired_uses_margin_and_missing_stamps():
    now = 1000.0
    assert oauth2.is_expired({"_obtained_at": now - 60, "expires_in": 7200}, now) is False
    # 落在 refresh 余量内 => 视为过期，提前刷新
    assert oauth2.is_expired({"_obtained_at": now - 7100, "expires_in": 7200}, now) is True
    assert oauth2.is_expired({}, now) is True
    assert oauth2.is_expired({"_obtained_at": 0, "expires_in": 7200}, now) is True


def test_refresh_rotates_tokens_and_persists(tmp_path, monkeypatch):
    path = tmp_path / "tok.json"
    token = {"access_token": "old", "refresh_token": "r1", "expires_in": 7200,
             "_obtained_at": 0, "client_id": "cid", "client_secret": "sec"}
    path.write_text(json.dumps(token), encoding="utf-8")

    seen = {}

    def fake_post(url, fields, basic=None):
        seen.update(fields)
        assert fields["grant_type"] == "refresh_token"
        return {"access_token": "new", "refresh_token": "r2", "expires_in": 7200,
                "scope": "tweet.read tweet.write"}

    monkeypatch.setattr(oauth2, "_post_form", fake_post)
    fresh = oauth2.access_token(now=500.0, path=str(path))
    assert fresh == "new"
    assert seen["refresh_token"] == "r1"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["access_token"] == "new"
    assert saved["refresh_token"] == "r2"
    assert saved["_obtained_at"] == 500


def test_access_token_returns_none_without_file(tmp_path):
    assert oauth2.access_token(path=str(tmp_path / "missing.json")) is None
    assert "no token file" in (oauth2.LAST_ERROR or "")


def test_get_quota_and_remaining_quota(monkeypatch):
    monkeypatch.setattr(oauth2, "_request", lambda *a, **k: {"data": {
        "can_write_notes": True, "daily_writing_limit": 5,
        "notes_written_in_past_24_hours": 3, "remaining_quota": 2}})
    quota = oauth2.get_quota()
    assert quota["daily_writing_limit"] == 5
    assert oauth2.remaining_quota() == 2


def test_remaining_quota_zero_when_cannot_write(monkeypatch):
    monkeypatch.setattr(oauth2, "_request", lambda *a, **k: {"data": {
        "can_write_notes": False, "remaining_quota": 7}})
    assert oauth2.remaining_quota() == 0


def test_remaining_quota_none_on_api_failure(monkeypatch):
    monkeypatch.setattr(oauth2, "_request", lambda *a, **k: None)
    assert oauth2.remaining_quota() is None


def test_evaluate_note_payload_is_post_id_and_note_text(monkeypatch):
    captured = {}

    def fake_request(method, path, payload=None, token=None):
        captured.update({"method": method, "path": path, "payload": payload})
        return {"data": {"claim_opinion_score": -0.588}}

    monkeypatch.setattr(oauth2, "_request", fake_request)
    score = oauth2.evaluate_note("123", "some note")
    assert score == -0.588
    assert captured["path"] == "/2/notes/evaluate"
    assert captured["payload"] == {"post_id": "123", "note_text": "some note"}


def test_evaluate_note_none_without_score(monkeypatch):
    monkeypatch.setattr(oauth2, "_request", lambda *a, **k: {"data": {}})
    assert oauth2.evaluate_note("1", "t") is None
    assert "claim_opinion_score" in (oauth2.LAST_ERROR or "")
