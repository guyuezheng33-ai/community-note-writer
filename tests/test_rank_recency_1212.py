"""选帖排序：媒体 > 曝光档 > 新鲜度 > note-request 数（2026-12-14 改）。

背景演进：
  - 2026-12-12：官方 tips 指出评分窗口集中在发帖后 24h 内，原 sorted(score) 在大量
    同分帖之间没有次序，会先处理到较旧的帖，故引入新鲜度作次级键。
  - 2026-12-14：40 条真实 feed 实测显示 note_request 数与"是否值得写 note"无关
    （n_sugg=0 的帖有 8 条可写，n_sugg 高的反而全是娱乐八卦），按 n_sugg 降序会先
    撞进写不出 note 的帖。故 media 仍第一、曝光升为第二、新鲜度第三，
    request 数降为最后的 tie-break。
"""
from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from data_models import Media, Post
from main import _rank_posts, selection_score


class FakeCtx:
    def __init__(self, post, sugg):
        self.post = post
        self.note_request_suggestions = sugg


def _ctx(minutes_ago: int, n_sugg: int, media=None):
    post = Post(
        post_id=f"{minutes_ago}-{n_sugg}",
        author_id="a",
        text="t",
        created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        media=media if media is not None else [],
    )
    return FakeCtx(post, [{"u": i} for i in range(n_sugg)])


def _with_photo(ctx):
    """把帖标成带媒体（Media 是 pydantic 模型，需给齐必填字段）。"""
    ctx.post.media = [Media(media_key="k", media_type="photo")]
    return ctx


class RankRecencyTest(unittest.TestCase):
    def test_same_score_newer_first(self):
        old = _ctx(600, 1)
        new = _ctx(30, 1)
        ordered = _rank_posts([old, new])
        self.assertIs(ordered[0], new)
        self.assertIs(ordered[1], old)

    def test_recency_beats_score(self):
        # 2026-12-14 新契约：新鲜度压过 request 数（评分窗口只有 24h）
        high_old = _ctx(700, 3)
        low_new = _ctx(5, 1)
        ordered = _rank_posts([low_new, high_old])
        self.assertIs(ordered[0], low_new)
        self.assertGreater(selection_score(high_old), selection_score(low_new))

    def test_score_still_breaks_ties(self):
        # request 数仍作最后 tie-break：媒体/曝光/新鲜度全同时，sugg 多的优先
        base = _ctx(60, 1)
        more = _ctx(60, 4)
        more.post.post_id = "more"
        base.post.post_id = "base"
        ordered = _rank_posts([base, more])
        self.assertIs(ordered[0], more)

    def test_media_outranks_everything(self):
        old_low = _with_photo(_ctx(700, 0))
        new_high = _ctx(5, 5)
        new_high.post.engagement = {"impression_count": 5000000}
        ordered = _rank_posts([new_high, old_low])
        self.assertIs(ordered[0], old_low)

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
