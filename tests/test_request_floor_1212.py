"""MIN_NOTE_REQUESTS 默认 2 与逐级放宽的行为（2026-12-12）。

依据：`expected_crh_calibration.json` 的 CRH 先验按 request 数分桶为
0 条 10.1%、1 条 9.7%、2 条 19.7%、3 条 24.4%、4 条 30.4%。request=1 并不比
request=0 好，只有 >=2 才是信号；但仍要比「一条都没有」时保留逐级放宽，
避免整轮空转。
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ops import post_filters


def _post(n_req):
    return SimpleNamespace(note_request_suggestions=[{"suggestion": "s"}] * n_req)


class RequestFloorTest(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.pop("MIN_NOTE_REQUESTS", None)

    def tearDown(self):
        os.environ.pop("MIN_NOTE_REQUESTS", None)
        if self._saved is not None:
            os.environ["MIN_NOTE_REQUESTS"] = self._saved

    def test_default_floor_is_zero_no_filtering(self):
        # 2026-12-14：默认从 2 回退到 0。硬门槛把带 request 的老帖整片砍掉
        # （候选 42 -> 11），而 request 0 与 1 的 CRH 先验几乎相同（10.1% vs 9.7%），
        # 所以 request 数只作排序信号，不再默认过滤。
        posts = [_post(0), _post(1), _post(2)]
        kept, dropped = post_filters.filter_note_requests(posts)
        self.assertEqual(len(kept), 3)
        self.assertEqual(dropped, 0)

    def test_explicit_floor_overrides_env(self):
        os.environ["MIN_NOTE_REQUESTS"] = "2"
        posts = [_post(1), _post(2)]
        kept, _ = post_filters.filter_note_requests(posts, floor=1)
        self.assertEqual(len(kept), 2)

    def test_floor_zero_keeps_everything(self):
        posts = [_post(0), _post(3)]
        kept, dropped = post_filters.filter_note_requests(posts, floor=0)
        self.assertEqual((len(kept), dropped), (2, 0))


if __name__ == "__main__":
    unittest.main()