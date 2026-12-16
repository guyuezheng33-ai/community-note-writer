"""曝光门槛双口径（2026-12-16）：绝对曝光 或 曝光速度 任一达标即保留。

背景：只留 MIN_IMPRESSIONS=300000 时，实时 feed 400 条里帖龄 <=12h 只有 24 条
过关，且大半是 10-12h 的旧帖。而 28,896 条 12 月 note 的实测是：写入时帖龄
3-6h 的单条 CRH 率 8.64%，24-48h 只有 4.55%。绝对门槛把这批高命中新帖
（3h 的爆款绝对曝光只有 10 万量级）系统性挡在门外，所以加一条速度口径。

两条语义约束：
  1) 指标缺失不惩罚——API 少给一个字段不能清空整批；
  2) 两个门槛都关（<=0）时行为与旧版完全一致。
"""

from __future__ import annotations

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from data_models import Post
from ops import post_filters


def _post(pid: str, hours_ago: float, impressions: int | None):
    post = Post(
        post_id=pid,
        author_id="a",
        text="t",
        created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        media=[],
    )
    if impressions is not None:
        post.engagement = {"impression_count": impressions}
    return type("Ctx", (), {"post": post})()


ENV = {"MIN_IMPRESSIONS": "300000", "MIN_IMPRESSIONS_PER_HOUR": "30000"}


class ReachVelocityTest(unittest.TestCase):
    def test_fresh_fast_post_passes_on_velocity(self):
        # 3h / 120k = 40k per hour：绝对曝光不够，速度够
        posts = [_post("1", 3, 120_000)]
        with mock.patch.dict(os.environ, ENV):
            kept, dropped = post_filters.filter_reach(posts)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, 0)

    def test_slow_post_still_dropped(self):
        # 10h / 100k = 10k per hour：两条都不够
        posts = [_post("1", 10, 100_000)]
        with mock.patch.dict(os.environ, ENV):
            kept, dropped = post_filters.filter_reach(posts)
        self.assertEqual(kept, [])
        self.assertEqual(dropped, 1)

    def test_absolute_reach_still_passes_slow_post(self):
        # 30h / 5M：速度只有 166k/h 也过（绝对口径）
        posts = [_post("1", 30, 5_000_000)]
        with mock.patch.dict(os.environ, ENV):
            kept, _ = post_filters.filter_reach(posts)
        self.assertEqual(len(kept), 1)

    def test_missing_impressions_not_punished(self):
        posts = [_post("1", 10, None)]
        with mock.patch.dict(os.environ, ENV):
            kept, _ = post_filters.filter_reach(posts)
        self.assertEqual(len(kept), 1)

    def test_missing_created_at_not_punished_under_velocity_floor(self):
        ctx = _post("1", 10, 100_000)
        ctx.post.created_at = None
        with mock.patch.dict(os.environ, ENV):
            kept, _ = post_filters.filter_reach([ctx])
        self.assertEqual(len(kept), 1)

    def test_both_floors_off_keeps_everything(self):
        posts = [_post("1", 10, 1_000), _post("2", 10, None)]
        with mock.patch.dict(
            os.environ, {"MIN_IMPRESSIONS": "0", "MIN_IMPRESSIONS_PER_HOUR": "0"}
        ):
            kept, dropped = post_filters.filter_reach(posts)
        self.assertEqual(len(kept), 2)
        self.assertEqual(dropped, 0)


if __name__ == "__main__":
    unittest.main()
