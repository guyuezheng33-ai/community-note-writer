"""Tests for the read-only 12/12 preflight checker.

These tests pin the discipline the checker claims:
  1. a bad config (wrong provider/model/test_mode) is REJECTED with FAIL, i.e. the
     checker is not a rubber stamp;
  2. the checker is READ-ONLY — running it does not modify .env or any state file.
"""
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "src" / "offline" / "preflight_dec12.py"


def _run(env_overrides: dict) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(env_overrides)
    # 两端固定 UTF-8，避免与中文 Windows 的 GBK 默认解码冲突（PYTHONIOENCODING 是否设置都能过）。
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        check=False, cwd=ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=120,
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


class TestPreflightRejectsBadConfig(TestCase):
    def test_wrong_test_mode_is_failed(self):
        # Qualifying round must stay TEST_MODE=true; flipping early is a FAIL.
        r = _run({"TEST_MODE": "false"})
        assert r.returncode == 1, r.stdout
        assert "[FAIL] 资格轮 TEST_MODE=true" in r.stdout

    def test_wrong_model_is_failed(self):
        r = _run({"OPENWEIGHT_MODEL": "qwen3.8-72b"})
        assert r.returncode == 1, r.stdout
        assert "[FAIL] 模型=qwen3.8-27b" in r.stdout

    def test_wrong_provider_is_failed(self):
        r = _run({"LLM_PROVIDER": "xai"})
        assert r.returncode == 1, r.stdout
        assert "[FAIL] provider=openweight" in r.stdout

    def test_low_cap_is_failed(self):
        r = _run({"DAILY_NOTE_CAP": "10"})
        assert r.returncode == 1, r.stdout
        assert "[FAIL] DAILY_NOTE_CAP>=15" in r.stdout


def _run_live(env_overrides: dict, route: str = "A") -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(env_overrides)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--phase", "live", "--route", route],
        check=False, cwd=ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=120,
    )


class TestPreflightLivePhase(TestCase):
    def test_live_phase_rejects_test_mode_true(self):
        r = _run_live({"TEST_MODE": "true", "LLM_PROVIDER": "openweight"})
        assert r.returncode == 1, r.stdout
        assert "[FAIL] live 期 TEST_MODE=false" in r.stdout

    def test_live_phase_accepts_test_mode_false(self):
        r = _run_live({"TEST_MODE": "false", "LLM_PROVIDER": "openweight"})
        assert "[PASS] live 期 TEST_MODE=false" in r.stdout, r.stdout
        assert "[PASS] 路线 A 对应 LLM_PROVIDER=openweight" in r.stdout, r.stdout

    def test_route_mismatch_is_failed(self):
        r = _run_live({"TEST_MODE": "false", "LLM_PROVIDER": "openweight"}, route="B")
        assert r.returncode == 1, r.stdout
        assert "[FAIL] 路线 B 对应 LLM_PROVIDER=xai" in r.stdout

    def test_live_phase_is_read_only(self):
        targets = [ROOT / ".env", ROOT / "data" / "ops" / "state.json"]
        before = {p: _sha(p) for p in targets}
        _run_live({"TEST_MODE": "false"})
        assert before == {p: _sha(p) for p in targets}


class TestPreflightIsReadOnly(TestCase):
    def test_running_checker_does_not_modify_env_or_state(self):
        targets = [ROOT / ".env", ROOT / "data" / "ops" / "state.json",
                   ROOT / "data" / "tables" / "selector_current.json"]
        before = {p: _sha(p) for p in targets}
        r = _run({})
        after = {p: _sha(p) for p in targets}
        # 2026-12-11 切 live 后，admission 预检按设计会 FAIL（资格轮要求
        # TEST_MODE=true，live 期正确口径是 false）。这里校验的是"只读"这条纪律，
        # 不是资格轮结论，所以接受 0/1，但要求预检完整跑完（有汇总行），
        # 崩溃或异常退出仍会失败。
        assert r.returncode in (0, 1), r.stdout
        assert "=== 汇总：" in r.stdout, r.stdout
        assert before == after, "preflight must not write any config/state file"
