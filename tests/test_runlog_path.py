"""run.log must land in one fixed place regardless of the working directory."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))


class TestRunlogPath(unittest.TestCase):
    def test_default_path_is_absolute_and_under_project_data(self):
        from ops import runlog

        path = Path(runlog.DEFAULT_LOG_PATH)
        self.assertTrue(path.is_absolute(), "run.log path must be absolute")
        self.assertEqual(path.parent, ROOT / "data" / "ops")
        self.assertEqual(path.name, "run.log")

    def test_path_stable_from_src_directory(self):
        """Launching from src/ (the documented way to run offline.verify_ingest)
        must not create a second data/ops tree under src/."""
        code = "from ops.runlog import DEFAULT_LOG_PATH; print(DEFAULT_LOG_PATH)"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        # 两端都固定 UTF-8：否则 RUNBOOK 要求的 PYTHONIOENCODING=utf-8 与中文 Windows
        # 的 GBK 默认解码冲突，非 ASCII 路径会被解成乱码（2026-12-05 实测）。
        env["PYTHONIOENCODING"] = "utf-8"
        out = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(SRC),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
        ).stdout.strip()
        self.assertEqual(Path(out), ROOT / "data" / "ops" / "run.log")
        self.assertFalse((SRC / "data").exists(), "no stray src/data directory should exist")


if __name__ == "__main__":
    unittest.main()
