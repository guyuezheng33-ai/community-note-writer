"""xurl 取帖瞬时失败重试：TDD 反例 + 幂等边界。

真实失败：2026-12-04 refusal_texts.txt 里一次
`subprocess.CalledProcessError: xurl ... posts_eligible_for_notes ... exit 1`
直接把整批取帖打崩，没有任何重试。取帖是幂等 GET，可安全重试；
submit/withdraw 是写操作，绝不启用重试（避免重复提交）。

本测试锁定：
1. 默认 retries=0 行为完全不变（其他调用点不受影响）；
2. 前 N 次瞬时失败后成功 → 返回正常 JSON；
3. 全部失败 → 抛出最后一次异常，调用次数 = 1+retries；
4. 只有显式 retries>0 才重试；
5. 退避可注入、不真实 sleep。
"""
import subprocess
import unittest
from unittest import mock

from cnapi import xurl_util


def _cpe(msg="boom"):
    return subprocess.CalledProcessError(1, ["xurl"], stderr=msg)


class TestXurlRetry(unittest.TestCase):
    def test_default_behavior_unchanged(self):
        """不传 retries 时仍是单次调用，行为完全不变。"""
        with mock.patch.object(xurl_util.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout='{"data": []}', stderr="")
            out = xurl_util.run_xurl(["xurl", "/2/x"])
        self.assertEqual(out, {"data": []})
        self.assertEqual(run.call_count, 1)

    def test_retry_then_success(self):
        """前两次瞬时失败、第三次成功 → 返回 JSON。"""
        with mock.patch.object(xurl_util.subprocess, "run") as run, \
             mock.patch.object(xurl_util.time, "sleep") as sleep:
            run.side_effect = [_cpe("transient1"), _cpe("transient2"),
                               mock.Mock(stdout='{"data": [1]}', stderr="")]
            out = xurl_util.run_xurl(["xurl", "/2/x"], retries=2, backoff=0.01)
        self.assertEqual(out, {"data": [1]})
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_all_fail_raises_last(self):
        """全部失败 → 抛最后一次异常，调用次数 = 1+retries，不吞错。"""
        with mock.patch.object(xurl_util.subprocess, "run") as run, \
             mock.patch.object(xurl_util.time, "sleep"):
            run.side_effect = [_cpe(f"fail{i}") for i in range(3)]
            with self.assertRaises(subprocess.CalledProcessError):
                xurl_util.run_xurl(["xurl", "/2/x"], retries=2, backoff=0.01)
        self.assertEqual(run.call_count, 3)

    def test_verbose_reports_all_failures(self):
        """verbose 模式下每次失败都打印 stderr，失败原因不丢。"""
        with mock.patch.object(xurl_util.subprocess, "run") as run, \
             mock.patch.object(xurl_util.time, "sleep"), \
             mock.patch("builtins.print") as pr:
            run.side_effect = [_cpe("RATE_LIMIT"),
                               mock.Mock(stdout='{"ok": 1}', stderr="")]
            xurl_util.run_xurl(["xurl", "/2/x"], retries=1,
                               verbose_if_failed=True, backoff=0.01)
        printed = " ".join(str(c) for call in pr.call_args_list for c in call.args)
        self.assertIn("RATE_LIMIT", printed)


if __name__ == "__main__":
    unittest.main()
