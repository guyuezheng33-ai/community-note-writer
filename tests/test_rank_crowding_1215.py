"""选帖主键：期望 CRH 按帖子拥挤度取单峰，而非 req 越大越好。

2026-12-15 首版口径（cn.db 全量，全时龄混合）：
  k=1 8.85% | k=2 13.01% | k=3 13.66% | k=4 12.82% | k=5 11.16% | k=6 8.85%
  k=7 7.32% | k=8 5.95%

2026-12-16 重算（只取「写入时帖龄 <=8h」的 note，即加 AGE 闸后的实际池子）：
  k=1 6.55%(10,649) | k=2 9.66%(5,196) | k=3 10.31%(2,212) | k=4 12.29%(659)
  k>=5 10.47%(716)
  同一分层在 24-48h 老帖上只有 4.94/5.25/2.96/3.10% —— 老帖的"肥"是假的，
  混表会把老帖排到新帖前面。k=3/4 样本 CI 交叉，故取池化值附近，峰值落在 3~4。

2026-12-15 17:05 实测：req 9/12 的帖返回 403 post_saturated（已被写满）。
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
    def test_peak_in_three_or_four(self):
        # 2026-12-16 口径：k=3/4 的 CI 交叉，峰值允许落在 3 或 4
        vals = {n: _expected_crh_bucket(_ctx(n)) for n in range(13)}
        self.assertIn(max(vals, key=vals.get), (3, 4))

    def test_lone_note_clearly_worse_than_two(self):
        # 新鲜池里 k=1 只有 6.55%，k=2 有 9.66%：这是本口径与旧表最大的差别
        self.assertGreater(
            _expected_crh_bucket(_ctx(2)), _expected_crh_bucket(_ctx(1)) + 20
        )

    def test_crowded_post_ranks_below_thin_one(self):
        # req 9/12 实测 403 写满，期望远低于 req 3-4 的峰值
        self.assertLess(_expected_crh_bucket(_ctx(9)), _expected_crh_bucket(_ctx(4)))
        self.assertLess(_expected_crh_bucket(_ctx(12)), _expected_crh_bucket(_ctx(4)))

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
