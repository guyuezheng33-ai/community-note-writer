"""2026-12-12：xurl 子进程硬超时。

真实事故：dry-run 在 research 的 X 搜索兜底里卡死 25 分钟，事件日志零输出。
根因是 subprocess.run 没有 timeout。这里锁住三件事：
1) 默认 45s，可用 XURL_TIMEOUT_SEC 覆盖，非法值回落默认；
2) 超时被转成 CalledProcessError（既有重试/退避与报错语义不变）；
3) 超时不会静默返回空 dict。
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cnapi import xurl_util


class XurlTimeoutTest(unittest.TestCase):
    def test_default_timeout(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XURL_TIMEOUT_SEC", None)
            self.assertEqual(xurl_util._xurl_timeout(), 45.0)

    def test_env_override_and_floor(self):
        with mock.patch.dict(os.environ, {"XURL_TIMEOUT_SEC": "90"}):
            self.assertEqual(xurl_util._xurl_timeout(), 90.0)
        with mock.patch.dict(os.environ, {"XURL_TIMEOUT_SEC": "abc"}):
            self.assertEqual(xurl_util._xurl_timeout(), 45.0)
        with mock.patch.dict(os.environ, {"XURL_TIMEOUT_SEC": "1"}):
            self.assertEqual(xurl_util._xurl_timeout(), 5.0)

    def test_timeout_becomes_called_process_error(self):
        with (
            mock.patch.object(xurl_util.subprocess, "run",
                              side_effect=subprocess.TimeoutExpired("xurl", 45)),
            self.assertRaises(subprocess.CalledProcessError) as ctx,
        ):
            xurl_util.run_xurl(["xurl", "/2/users/me"])
        self.assertEqual(ctx.exception.returncode, -9)
        self.assertIn("超时", str(ctx.exception.stderr))

    def test_timeout_retries_then_raises(self):
        calls = {"n": 0}

        def boom(*a, **kw):
            calls["n"] += 1
            raise subprocess.TimeoutExpired("xurl", 45)

        with (
            mock.patch.object(xurl_util.subprocess, "run", side_effect=boom),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            xurl_util.run_xurl(["xurl", "/2/x"], retries=2, backoff=0.0)
        self.assertEqual(calls["n"], 3)

    def test_success_path_unchanged(self):
        done = mock.Mock(stdout='{"data": {"ok": 1}}')
        with mock.patch.object(xurl_util.subprocess, "run", return_value=done) as run:
            out = xurl_util.run_xurl(["xurl", "/2/x"])
        self.assertEqual(out, {"data": {"ok": 1}})
        self.assertIn("timeout", run.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()