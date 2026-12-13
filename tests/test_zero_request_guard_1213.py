"""0 note request 帖的子弹保护：只放行媒体 note。

依据：没有 note request 的帖几乎不会进 rater 队列，普通 note 在上面拿不到
评级（=永远 pending）。媒体 note 例外——它挂到所有含该媒体的帖上，不依赖
本帖 request（2026 年媒体 note CRH 16.45% vs 普通 10.31%）。

不触网、不写真实 data/ops。
"""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from data_models import Post, PostWithContext


def _post(n_req: int) -> PostWithContext:
    return PostWithContext(
        post=Post(post_id="p1", author_id="a1", created_at=datetime(2026, 12, 13),
                  text="t", media=[]),
        note_request_suggestions=[{"suggestion_id": str(i), "suggestion": "s"}
                                  for i in range(n_req)],
    )


class TestZeroRequestGuard(unittest.TestCase):
    def test_zero_request_plain_note_is_blocked(self):
        reason = main_mod._zero_request_guard(
            _post(0), SimpleNamespace(is_media_note=False))
        self.assertEqual(reason, "zero_request_non_media")

    def test_zero_request_media_note_is_allowed(self):
        reason = main_mod._zero_request_guard(
            _post(0), SimpleNamespace(is_media_note=True))
        self.assertIsNone(reason)

    def test_requested_post_plain_note_is_allowed(self):
        reason = main_mod._zero_request_guard(
            _post(2), SimpleNamespace(is_media_note=False))
        self.assertIsNone(reason)

    def test_missing_flag_defaults_to_plain(self):
        """老调用方没有 is_media_note 属性时按普通 note 处理（保守）。"""
        reason = main_mod._zero_request_guard(_post(0), SimpleNamespace())
        self.assertEqual(reason, "zero_request_non_media")


if __name__ == "__main__":
    unittest.main()
