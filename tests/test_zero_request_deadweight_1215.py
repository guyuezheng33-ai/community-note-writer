"""req=0 死重前移（2026-12-15）。

背景：`main._zero_request_guard` 在 live 期会拦掉"req=0 且非媒体 note"的提交，
但拦截点在起草之后 —— 每条这样的帖仍要付检索 + 起草 + evaluate + URL 探测。
12-15 的 400 帖队列里 req=0 占前 30 的约 1/3，等于每轮白烧三分之一预算。
本过滤器把放弃点前移到起草之前，结果等价、只省成本。
触发条件三条同时成立才生效：非 test_mode、ZERO_REQUEST_MEDIA_ONLY 为真、
MEDIA_NOTES 为假。
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from ops import post_filters


class FakeCtx:
    def __init__(self, n):
        self.note_request_suggestions = [{"u": i} for i in range(n)]


class ZeroRequestDeadweightTest(unittest.TestCase):
    def test_enabled_only_when_guard_would_drop(self):
        env = {"TEST_MODE": "false", "ZERO_REQUEST_MEDIA_ONLY": "true", "MEDIA_NOTES": "false"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertTrue(post_filters.zero_request_is_deadweight())

    def test_disabled_in_test_mode(self):
        env = {"TEST_MODE": "true", "ZERO_REQUEST_MEDIA_ONLY": "true", "MEDIA_NOTES": "false"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertFalse(post_filters.zero_request_is_deadweight())

    def test_disabled_when_media_notes_open(self):
        env = {"TEST_MODE": "false", "ZERO_REQUEST_MEDIA_ONLY": "true", "MEDIA_NOTES": "true"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertFalse(post_filters.zero_request_is_deadweight())

    def test_disabled_when_guard_off(self):
        env = {"TEST_MODE": "false", "ZERO_REQUEST_MEDIA_ONLY": "false", "MEDIA_NOTES": "false"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertFalse(post_filters.zero_request_is_deadweight())

    def test_filter_drops_only_zero_request(self):
        posts = [FakeCtx(0), FakeCtx(1), FakeCtx(3), FakeCtx(0)]
        kept, dropped = post_filters.filter_zero_request_deadweight(posts, True)
        self.assertEqual(dropped, 2)
        self.assertEqual([len(p.note_request_suggestions) for p in kept], [1, 3])

    def test_filter_noop_when_disabled(self):
        posts = [FakeCtx(0), FakeCtx(2)]
        kept, dropped = post_filters.filter_zero_request_deadweight(posts, False)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(kept), 2)


if __name__ == "__main__":
    unittest.main()
