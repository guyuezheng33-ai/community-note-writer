"""选帖主键五改（2026-12-15）：期望 CRH 按帖子拥挤度取单峰，而非 req 越大越好。

数据（cn.db 全量 2,775,047 条 MISINFORMED note，按所在帖最终 note 数分组，
组内所有 note 的平均 CRH 率）：
  k=1 8.85% | k=2 13.01% | k=3 13.66% | k=4 12.82% | k=5 11.16% | k=6 8.85%
  k=7 7.32% | k=8 5.95% | k=9 5.76% | k=10 4.74% | k=12 3.27%
控制位置后依然成立（只看 rk=1）：帖内 1 条 8.85%、2 条 12.47%、3-4 条 11.91%、
5-8 条 7.23%、9+ 条 2.77%。

旧逻辑把 req 降序当主键，把 req 9/12 的帖排最前；2026-12-15 17:05 实测这两条
正是返回 403 post_saturated 的帖。
"""
from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from data_models import Post
from main import _expected_crh_bucket, _rank_posts


class FakeCtx:
    def __init__(self, post, sugg):
        self.post = post
        self.note_request_suggestions = sugg


def _ctx(n_sugg: int, minutes_ago: int = 120, impressions: int | None = None):
    post = Post(
        post_id=f"{n_sugg}-{minutes_ago}",
        author_id="a",
        text="t",
        created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        media=[],
    )
    if impressions is not None:
        post.engagement = {"impression_count": impressions}
    return FakeCtx(post, [{"u": i} for i in range(n_sugg)])


class ExpectedCrhBucketTest(unittest.TestCase):
    def test_peak_at_three_requests(self):
        vals = {n: _expected_crh_bucket(_ctx(n)) for n in range(13)}
        self.assertEqual(max(vals, key=vals.get), 3)

    def test_crowded_post_ranks_below_thin_one(self):
        # req 9/12 实测 403 写满，期望远低于 req 3
        self.assertLess(_expected_crh_bucket(_ctx(9)), _expected_crh_bucket(_ctx(3)))
        self.assertLess(_expected_crh_bucket(_ctx(12)), _expected_crh_bucket(_ctx(3)))

    def test_zero_and_one_are_equal(self):
        # req 0 与 1 都按"我们是唯一那条 note"处理
        self.assertEqual(_expected_crh_bucket(_ctx(0)), _expected_crh_bucket(_ctx(1)))

    def test_very_crowded_is_worst_band(self):
        self.assertLess(_expected_crh_bucket(_ctx(12)), _expected_crh_bucket(_ctx(6)))

    def test_monotone_up_to_peak(self):
        vals = [_expected_crh_bucket(_ctx(n)) for n in (1, 2, 3)]
        self.assertEqual(vals, sorted(vals))

    def test_crowded_last_in_ranking(self):
        crowded = _ctx(12, 60, 5_000_000)
        moderate = _ctx(3, 600, 200_000)
        ordered = _rank_posts([crowded, moderate])
        self.assertIs(ordered[0], moderate)

    def test_reach_still_breaks_ties_within_band(self):
        low = _ctx(3, 120, 120_000)
        high = _ctx(3, 120, 2_000_000)
        ordered = _rank_posts([low, high])
        self.assertIs(ordered[0], high)

    def test_missing_created_at_does_not_crash(self):
        orphan = FakeCtx(SimpleNamespace(created_at=None), [1])
        fresh = _ctx(1, 10)
        ordered = _rank_posts([orphan, fresh])
        self.assertTrue(ordered)


if __name__ == "__main__":
    unittest.main()
