"""req=0 新鲜帖豁免（2026-12-19）。

依据：榜首 105 条 live note（public dataset 还原）写入时帖龄中位 5.6h、39% 在 6h 内，
而 12h 内的候选几乎全是 request=0。12-19 03:09 那一轮有两条已过闸门的 note
（claim +0.156 / +0.612）被旧的「req=0 且非媒体 → 跳过」保护拦掉。

新规则：帖龄 <= ZERO_REQUEST_BYPASS_MAX_AGE_H（默认 12，<=0 关闭）时豁免该保护；
更老的 req=0 帖仍然跳过。不触网、不写真实 data/ops。
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from data_models import Post, PostWithContext


def _post(n_req: int, age_hours: float) -> PostWithContext:
    created = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return PostWithContext(
        post=Post(post_id="p1", author_id="a1", created_at=created, text="t", media=[]),
        note_request_suggestions=[{"suggestion_id": str(i), "suggestion": "s"}
                                  for i in range(n_req)],
    )


class FreshZeroRequestBypassTest(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("ZERO_REQUEST_MEDIA_ONLY",
                                                     "ZERO_REQUEST_BYPASS_MAX_AGE_H")}
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        os.environ.pop("ZERO_REQUEST_BYPASS_MAX_AGE_H", None)
        os.environ.pop("ZERO_REQUEST_MEDIA_ONLY", None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_fresh_zero_request_note_is_allowed(self):
        self.assertIsNone(
            main_mod._zero_request_guard(_post(0, 4.0), SimpleNamespace(is_media_note=False)))

    def test_old_zero_request_note_is_still_blocked(self):
        self.assertEqual(
            main_mod._zero_request_guard(_post(0, 30.0), SimpleNamespace(is_media_note=False)),
            "zero_request_non_media")

    def test_bypass_window_is_configurable(self):
        os.environ["ZERO_REQUEST_BYPASS_MAX_AGE_H"] = "6"
        self.assertEqual(
            main_mod._zero_request_guard(_post(0, 9.0), SimpleNamespace(is_media_note=False)),
            "zero_request_non_media")

    def test_zero_disables_bypass(self):
        os.environ["ZERO_REQUEST_BYPASS_MAX_AGE_H"] = "0"
        self.assertEqual(
            main_mod._zero_request_guard(_post(0, 1.0), SimpleNamespace(is_media_note=False)),
            "zero_request_non_media")


class KeepWhenNoneTest(unittest.TestCase):
    """req=0 兜底默认关闭：没有请求的帖不会被排进 rater 队列，不值得花名额。"""

    def setUp(self):
        self._saved = os.environ.get("ZERO_REQUEST_ALLOW_WHEN_NONE")
        os.environ.pop("ZERO_REQUEST_ALLOW_WHEN_NONE", None)

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("ZERO_REQUEST_ALLOW_WHEN_NONE", None)
        else:
            os.environ["ZERO_REQUEST_ALLOW_WHEN_NONE"] = self._saved

    def test_default_is_off(self):
        self.assertFalse(main_mod._keep_zero_request_when_none())

    def test_env_can_restore_old_behaviour(self):
        os.environ["ZERO_REQUEST_ALLOW_WHEN_NONE"] = "1"
        self.assertTrue(main_mod._keep_zero_request_when_none())


class DeadweightFilterMatchesGuardTest(unittest.TestCase):
    """起草前的死重过滤必须和 guard 同口径，否则豁免永远轮不到。"""

    def setUp(self):
        self._saved = os.environ.get("ZERO_REQUEST_BYPASS_MAX_AGE_H")
        os.environ.pop("ZERO_REQUEST_BYPASS_MAX_AGE_H", None)

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("ZERO_REQUEST_BYPASS_MAX_AGE_H", None)
        else:
            os.environ["ZERO_REQUEST_BYPASS_MAX_AGE_H"] = self._saved

    def test_fresh_zero_request_survives_deadweight_filter(self):
        from ops import post_filters
        posts = [_post(0, 3.0), _post(0, 40.0), _post(2, 3.0)]
        kept, dropped = post_filters.filter_zero_request_deadweight(posts, True)
        self.assertEqual(dropped, 1)
        self.assertEqual(len(kept), 2)

    def test_filter_drops_fresh_when_bypass_off(self):
        from ops import post_filters
        os.environ["ZERO_REQUEST_BYPASS_MAX_AGE_H"] = "0"
        kept, dropped = post_filters.filter_zero_request_deadweight([_post(0, 3.0)], True)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept, [])


if __name__ == "__main__":
    unittest.main()
