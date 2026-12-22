"""Harnyx Research API 客户端测试（2026-12-23）。全离线，网络函数 monkeypatch。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import harnyx  # noqa: E402


def test_available_requires_key(monkeypatch):
    monkeypatch.delenv("HARNYX_API_KEY", raising=False)
    assert harnyx.available() is False
    monkeypatch.setenv("HARNYX_API_KEY", "k")
    assert harnyx.available() is True


def test_research_without_key_fails_soft(monkeypatch):
    monkeypatch.delenv("HARNYX_API_KEY", raising=False)
    assert harnyx.research("q") is None
    assert "HARNYX_API_KEY" in (harnyx.LAST_ERROR or "")


def test_citation_sources_trims_and_skips_empty():
    result = {"task_id": "t1", "citations": [
        {"url": "https://a.gov/x", "title": "A", "excerpts": ["  snippet  "]},
        {"url": "", "title": "no url"},
        {"url": "https://b.org/y", "title": "B", "excerpts": []},
    ]}
    items = harnyx.citation_sources(result)
    assert [i["url"] for i in items] == ["https://a.gov/x", "https://b.org/y"]
    assert items[0]["snippet"] == "snippet"
    assert items[0]["engine"] == "harnyx"
    assert items[0]["task_id"] == "t1"


def test_citation_sources_empty_on_none():
    assert harnyx.citation_sources(None) == []


def test_research_completed_task_and_usage_log(tmp_path, monkeypatch):
    log = tmp_path / "harnyx.jsonl"
    monkeypatch.setenv("HARNYX_API_KEY", "k")
    monkeypatch.setenv("HARNYX_LOG", str(log))
    monkeypatch.setenv("HARNYX_POLL_SEC", "0.01")
    calls = {"n": 0}

    def fake_call(method, path, payload=None, headers=None):
        calls["n"] += 1
        if method == "POST":
            assert payload["artifact_id"] == harnyx.artifact_id()
            return {"id": "task-1", "status": "queued"}
        if calls["n"] == 2:
            return {"id": "task-1", "status": "in_progress"}
        return {"id": "task-1", "status": "completed", "output": "answer",
                "citations": [{"url": "https://e.gov/z", "title": "E"}],
                "credits_charged": 1.25}

    monkeypatch.setattr(harnyx, "_json_call", fake_call)
    res = harnyx.research("query")
    assert res["output"] == "answer"
    assert res["task_id"] == "task-1"
    assert res["credits_charged"] == 1.25
    record = json.loads(log.read_text(encoding="utf-8").strip())
    assert record["status"] == "completed"
    assert record["citations"] == 1


def test_research_failed_task_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNYX_API_KEY", "k")
    monkeypatch.setenv("HARNYX_LOG", str(tmp_path / "h.jsonl"))
    monkeypatch.setenv("HARNYX_POLL_SEC", "0.01")

    def fake_call(method, path, payload=None, headers=None):
        if method == "POST":
            return {"id": "task-2", "status": "queued"}
        return {"id": "task-2", "status": "failed",
                "error": {"code": "bad_input", "message": "nope"}}

    monkeypatch.setattr(harnyx, "_json_call", fake_call)
    assert harnyx.research("q") is None
    assert "bad_input" in (harnyx.LAST_ERROR or "")
