"""选帖排序：曝光增速 > 绝对曝光 > 新鲜度 > note-request 数（2026-12-14 二改）。

背景演进：
  - 2026-12-12：官方 tips 指出评分窗口集中在发帖后 24h 内，原 sorted(score) 在大量
    同分帖之间没有次序，会先处理到较旧的帖，故引入新鲜度作次级键。
  - 2026-12-14 一改：40 条真实 feed 实测显示 note_request 数与"是否值得写 note"无关，
    按 n_sugg 降序会先撞进写不出 note 的娱乐八卦帖，故降为 tie-break。
  - 2026-12-14 二改：官方 bridges 规则要求每条 note 至少 10 个两极评分者同意，
    而我们 20 条 live note 有 19 条过 3 天仍 pending——绝对曝光高但已定型的帖，
    新 note 挂上去很难再被看到。改为按"曝光/小时"（增速）排序；带媒体不再优先，
    因为 AI Writer 需 100+ Writing Impact 才有媒体 note 资格，我们是 0。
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

    def test_request_bucket_beats_recency(self):
        # 2026-12-14 三改：request>=2 的帖先处理。calibration 显示 request 0 与 1
        # 的 CRH 先验都是约 10%，而 2 条 19.7%、3 条 24.4%，所以 >=2 值得排在
        # 更年轻的 0/1 帖前面。
        high_old = _ctx(700, 3)
        low_new = _ctx(5, 1)
        ordered = _rank_posts([low_new, high_old])
        self.assertIs(ordered[0], high_old)
        self.assertGreater(selection_score(high_old), selection_score(low_new))

    def test_score_still_breaks_ties(self):
        # request 数仍作最后 tie-break：媒体/曝光/新鲜度全同时，sugg 多的优先
        base = _ctx(60, 1)
        more = _ctx(60, 4)
        more.post.post_id = "more"
        base.post.post_id = "base"
        ordered = _rank_posts([base, more])
        self.assertIs(ordered[0], more)

    def test_request_bucket_dominates_reach(self):
        # 2026-12-14 四改契约：request>=2 的帖先处理，即使曝光低一个数量级。
        # 依据：calibration 里 request 2 条的先验 19.7%、4 条 30.4%，而 0/1 只有约 10%。
        rich_request_small = _ctx(60, 3)
        rich_request_small.post.engagement = {"impression_count": 100000}
        huge_reach_no_request = _ctx(60, 0)
        huge_reach_no_request.post.engagement = {"impression_count": 10000000}
        ordered = _rank_posts([huge_reach_no_request, rich_request_small])
        self.assertIs(ordered[0], rich_request_small)

    def test_reach_outranks_velocity(self):
        # 2026-12-14 四改核心契约：绝对曝光压过增速。
        # 依据：全库 85% 的 note 从不被判定，判定率取决于有多少人真正看到；
        # 老帖增速低但曝光高，仍会持续被评分者看到。
        old_but_huge = _ctx(1800, 1)   # 30h，增速低
        old_but_huge.post.engagement = {"impression_count": 5000000}
        fresh_but_small = _ctx(120, 1)  # 2h，增速高
        fresh_but_small.post.engagement = {"impression_count": 200000}
        ordered = _rank_posts([fresh_but_small, old_but_huge])
        self.assertIs(ordered[0], old_but_huge)

    def test_media_no_longer_wins(self):
        # 2026-12-14 二改：带媒体不再优先（我们无媒体 note 资格）。
        old_low = _with_photo(_ctx(700, 0))
        new_high = _ctx(5, 5)
        new_high.post.engagement = {"impression_count": 5000000}
        ordered = _rank_posts([new_high, old_low])
        self.assertIs(ordered[0], new_high)

    def test_same_reach_younger_post_wins(self):
        # 绝对曝光相同，但年轻帖的增速更高 → 它还在传播，应排前面
        older = _ctx(720, 0)   # 12h
        younger = _ctx(120, 0)  # 2h
        for p in (older, younger):
            p.post.engagement = {"impression_count": 1000000}
        ordered = _rank_posts([older, younger])
        self.assertIs(ordered[0], younger)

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
