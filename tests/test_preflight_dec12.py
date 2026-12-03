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
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        check=False, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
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


class TestPreflightIsReadOnly(TestCase):
    def test_running_checker_does_not_modify_env_or_state(self):
        targets = [ROOT / ".env", ROOT / "data" / "ops" / "state.json",
                   ROOT / "data" / "tables" / "selector_current.json"]
        before = {p: _sha(p) for p in targets}
        r = _run({})
        after = {p: _sha(p) for p in targets}
        assert r.returncode == 0, r.stdout
        assert before == after, "preflight must not write any config/state file"
