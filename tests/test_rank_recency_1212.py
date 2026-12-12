"""选帖排序：主序仍是 note-request 数，同分时新帖优先（2026-12-12）。

背景：官方 tips 指出 note 的评分窗口集中在发帖后 24h 内，越早发布吃到的曝光
越多。原实现 sorted(key=selection_score) 在大量同分帖（多为 1 个请求）之间
没有次序，实测会先处理到较旧的帖。
"""
from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from data_models import Post
from main import _rank_posts, selection_score


class FakeCtx:
    def __init__(self, post, sugg):
        self.post = post
        self.note_request_suggestions = sugg


def _ctx(minutes_ago: int, n_sugg: int):
    post = Post(
        post_id=str(minutes_ago),
        author_id="a",
        text="t",
        created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        media=[],
    )
    return FakeCtx(post, [{"u": i} for i in range(n_sugg)])


class RankRecencyTest(unittest.TestCase):
    def test_same_score_newer_first(self):
        old = _ctx(600, 1)
        new = _ctx(30, 1)
        ordered = _rank_posts([old, new])
        self.assertIs(ordered[0], new)
        self.assertIs(ordered[1], old)

    def test_score_still_dominates_recency(self):
        high_old = _ctx(700, 3)
        low_new = _ctx(5, 1)
        ordered = _rank_posts([low_new, high_old])
        self.assertIs(ordered[0], high_old)
        self.assertGreater(selection_score(high_old), selection_score(low_new))

    def test_missing_created_at_does_not_crash(self):
        # created_at 在 Post 里是必填，这里是防御性分支：外部传入 duck-typed 对象。
        orphan = FakeCtx(SimpleNamespace(created_at=None), [])
        fresh = _ctx(10, 0)
        ordered = _rank_posts([orphan, fresh])
        self.assertIs(ordered[0], fresh)

    def test_reach_beats_recency_within_same_score(self):
        # 同 request 数时，曝光高的帖排前面（有评分才可能 CRH）
        low = _ctx(10, 1)
        low.post.engagement = {"impression_count": 12000}
        high = _ctx(180, 1)
        high.post.engagement = {"impression_count": 1600000}
        ordered = _rank_posts([low, high])
        self.assertIs(ordered[0], high)

    def test_missing_engagement_is_zero_bucket(self):
        a = _ctx(10, 1)
        b = _ctx(600, 1)
        b.post.engagement = {"impression_count": 900000}
        ordered = _rank_posts([a, b])
        self.assertIs(ordered[0], b)


if __name__ == "__main__":
    unittest.main()
