"""2026-12-14：xurl 空 stdout / 非 JSON / 解码健壮性。

真实事故：Windows GBK locale 下 subprocess text=True 用 locale 解码 xurl 的
UTF-8 输出，遇 0xa2 抛 UnicodeDecodeError → stdout=None → json.loads(None)
TypeError → 整批 0 提交。锁住四件事：
1) subprocess.run 显式 encoding="utf-8", errors="replace"（永不因解码崩溃）；
2) 空/None stdout 转 CalledProcessError(-10)，不静默成功；
3) 非 JSON stdout 转 CalledProcessError(-11)；
4) 既有重试/退避语义对这些新失败同样生效。
"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cnapi import xurl_util


class XurlStdoutGuardTest(unittest.TestCase):
    def test_utf8_encoding_forced(self):
        done = mock.Mock(stdout='{"data": {"ok": 1}}')
        with mock.patch.object(xurl_util.subprocess, "run", return_value=done) as run:
            xurl_util.run_xurl(["xurl", "/2/x"])
        kw = run.call_args.kwargs
        self.assertEqual(kw.get("encoding"), "utf-8")
        self.assertEqual(kw.get("errors"), "replace")

    def test_empty_stdout_becomes_error(self):
        done = mock.Mock(stdout="")
        with (
            mock.patch.object(xurl_util.subprocess, "run", return_value=done),
            self.assertRaises(subprocess.CalledProcessError) as ctx,
        ):
            xurl_util.run_xurl(["xurl", "/2/x"])
        self.assertEqual(ctx.exception.returncode, -10)

    def test_none_stdout_becomes_error(self):
        done = mock.Mock(stdout=None)
        with (
            mock.patch.object(xurl_util.subprocess, "run", return_value=done),
            self.assertRaises(subprocess.CalledProcessError) as ctx,
        ):
            xurl_util.run_xurl(["xurl", "/2/x"])
        self.assertEqual(ctx.exception.returncode, -10)

    def test_non_json_stdout_becomes_error(self):
        done = mock.Mock(stdout="<html>challenge</html>")
        with (
            mock.patch.object(xurl_util.subprocess, "run", return_value=done),
            self.assertRaises(subprocess.CalledProcessError) as ctx,
        ):
            xurl_util.run_xurl(["xurl", "/2/x"])
        self.assertEqual(ctx.exception.returncode, -11)

    def test_empty_stdout_retries_then_raises(self):
        calls = {"n": 0}

        def empty(*a, **kw):
            calls["n"] += 1
            return mock.Mock(stdout="")

        with (
            mock.patch.object(xurl_util.subprocess, "run", side_effect=empty),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            xurl_util.run_xurl(["xurl", "/2/x"], retries=2, backoff=0.0)
        self.assertEqual(calls["n"], 3)

    def test_valid_json_unchanged(self):
        done = mock.Mock(stdout='{"data": [1, 2]}')
        with mock.patch.object(xurl_util.subprocess, "run", return_value=done):
            self.assertEqual(xurl_util.run_xurl(["xurl", "/2/x"]), {"data": [1, 2]})


if __name__ == "__main__":
    unittest.main()
