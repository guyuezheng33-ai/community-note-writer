"""纯观点帖硬门槛（CLAIM_SUBSTANCE_FLOOR）：剔掉零可检性帖，断供时自动放宽。"""
import datetime
import os
import sys
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from data_models import Post, PostWithContext  # noqa: E402
from main import _apply_claim_floor, _claim_checkability, _claim_substance  # noqa: E402


def _p(pid, suggestion=None, text="Some claim here", views=100000):
    p = PostWithContext(post=Post(
        post_id=pid, author_id="a",
        created_at=datetime.datetime(2026, 12, 22),
        text=text, media=[],
        engagement={"impression_count": views},
    ))
    p.note_request_suggestions = [{"suggestion_id": "s", "suggestion": suggestion}] if suggestion else []
    return p


class TestClaimFloor(TestCase):
    def test_opinion_only_post_is_dropped_and_factual_one_kept(self):
        opinion = _p("1", suggestion="I just don't like this guy")
        factual = _p("2", suggestion="Poster claims the video is from 2023 but it is recycled")
        pool = [opinion, factual] + [_p(str(i), suggestion="This claim is false") for i in range(3, 50)]
        with mock.patch.dict(os.environ, {"CLAIM_SUBSTANCE_FLOOR": "1", "CLAIM_POOL_MIN": "3"}):
            kept, dropped, kept_n = _apply_claim_floor(pool)
        ids = [p.post.post_id for p in kept]
        self.assertNotIn("1", ids)
        self.assertIn("2", ids)
        self.assertEqual(dropped, 1)

    def test_supply_guard_relaxes_when_pool_would_be_starved(self):
        pool = [_p("1", suggestion="not my vibe"), _p("2", suggestion="they are all liars")]
        with mock.patch.dict(os.environ, {"CLAIM_SUBSTANCE_FLOOR": "1", "CLAIM_POOL_MIN": "40"}):
            kept, dropped, kept_n = _apply_claim_floor(pool)
        self.assertEqual(len(kept), 2)
        self.assertEqual(dropped, 0)

    def test_floor_zero_disables_filter(self):
        pool = [_p("1", suggestion="not my vibe")]
        with mock.patch.dict(os.environ, {"CLAIM_SUBSTANCE_FLOOR": "0"}):
            kept, dropped, kept_n = _apply_claim_floor(pool)
        self.assertEqual([p.post.post_id for p in kept], ["1"])
        self.assertEqual(dropped, 0)

    def test_numeric_claim_counts_as_checkable(self):
        # 正文带「40%」也是可对照口径，不该被当成纯观点
        p = _p("1", suggestion="", text="Inflation is 40% this year")
        self.assertTrue(_claim_substance(p))
        self.assertGreaterEqual(_claim_checkability(p), 1)

    def test_long_but_opinion_request_does_not_pass_hard_gate(self):
        # 排序分给「写了 ≥20 字」加分，但硬门槛不认：长文吐槽不是事实争议
        p = _p("1", suggestion="I do not like this guy, he is just annoying and rude to everyone")
        self.assertGreaterEqual(_claim_checkability(p), 1)
        self.assertFalse(_claim_substance(p))
