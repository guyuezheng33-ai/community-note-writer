"""2026-12-23：候选排序加入"主张可检验性"次级键（紧跟在期望 CRH 之后）。

实测动因：放宽曝光门槛后候选有了，但 3 条起草里 2 条 NO NOTE NEEDED、
1 条 NOT ENOUGH EVIDENCE —— 选的帖没有可核验的事实主张。
本测试只锁排序偏好，不涉及任何 gate 判据。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from data_models import Post
from main import _claim_checkability, _rank_posts


def _ctx(text: str, sugg_text: str = "", impressions: int = 200000, minutes_ago: int = 30):
    post = Post(
        post_id=str(abs(hash((text, sugg_text))) % 10**12),
        author_id="a",
        text=text,
        created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        media=[],
    )
    post.engagement = {"impression_count": impressions}
    return SimpleNamespace(post=post, note_request_suggestions=[{"suggestion": sugg_text}] if sugg_text else [])


class ClaimCheckabilityTest(unittest.TestCase):
    def test_cue_word_in_request_scores(self):
        self.assertGreater(
            _claim_checkability(_ctx("The bill costs 4 trillion", "this number is false")),
            _claim_checkability(_ctx("The bill costs 4 trillion")),
        )

    def test_numeric_claim_scores_without_cue(self):
        self.assertEqual(_claim_checkability(_ctx("Inflation hit 9.1% in June 2022")), 1)

    def test_pure_opinion_scores_zero(self):
        self.assertEqual(_claim_checkability(_ctx("honestly this vibe is unmatched")), 0)

    def test_checkable_post_ranks_above_opinion_at_same_crowding(self):
        checkable = _ctx("Inflation hit 9.1% in June 2022", "misleading stat")
        opinion = _ctx("honestly this vibe is unmatched", "i disagree")
        ranked = _rank_posts([opinion, checkable])
        self.assertEqual(ranked[0].post.post_id, checkable.post.post_id)


if __name__ == "__main__":
    unittest.main()
