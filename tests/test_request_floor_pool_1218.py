"""note-request 软门槛 + 保底池（2026-12-18）。

依据：官方 feed 100 条直测 req 分布 0=20 / 1=33 / 2=20 / 3=13 / 4=7 / 5=3 /
6=3 / 22=1，req>=2 占 47%；新鲜池口径单条 CRH 先验 req 0/1 = 6.55%，req 2 =
9.66%，req 3 = 10.55%。门槛设 2，但池子 < REQUEST_POOL_MIN 时逐级放宽，
避免 12-14 那种「硬门槛把候选从 42 砍到 11」式的断供。
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ops import post_filters


def _post(n_req):
    return SimpleNamespace(note_request_suggestions=[{"suggestion": "s"}] * n_req)


class RequestFloorPoolTest(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.pop(k, None) for k in ("MIN_NOTE_REQUESTS", "REQUEST_POOL_MIN")}

    def tearDown(self):
        for k, v in self._saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_defaults(self):
        self.assertEqual(post_filters.request_floor(), 2)
        self.assertEqual(post_filters.request_pool_min(), 10)

    def test_no_relax_when_pool_is_full_enough(self):
        posts = [_post(2), _post(3), _post(5)] + [_post(2)] * 7
        kept, used = post_filters.relax_request_floor(posts)
        self.assertEqual(used, 2)
        self.assertEqual(len(kept), 10)

    def test_relax_to_one_when_two_is_too_thin(self):
        posts = [_post(2)] + [_post(1)] * 12
        kept, used = post_filters.relax_request_floor(posts)
        self.assertEqual(used, 1)
        self.assertEqual(len(kept), 13)

    def test_relax_to_zero_when_nothing_else(self):
        # 只有 1 条 req>=2、其余全是 req=0：放宽到 1 也不够，最后落到 0 级。
        posts = [_post(2)] + [_post(0)] * 4
        kept, used = post_filters.relax_request_floor(posts)
        self.assertEqual(used, 0)
        self.assertEqual(len(kept), 5)

    def test_floor_zero_is_noop(self):
        posts = [_post(0), _post(1)]
        kept, used = post_filters.relax_request_floor(posts, floor=0)
        self.assertEqual((used, len(kept)), (0, 2))


if __name__ == "__main__":
    unittest.main()
