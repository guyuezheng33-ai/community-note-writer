"""Engagement counts are observation-only telemetry.

They must never influence note selection, gating, thresholds or the
ClaimOpinion bucket. These tests lock that boundary with concrete
counterexamples, including the real API field name (`retweet_count`,
not the documented `repost_count`).
"""
import sys
from pathlib import Path
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cnapi.get_api_eligible_posts import (
    _parse_individual_post,
    _parse_posts_eligible_response,
)
from data_models import Post


def _item(**overrides):
    base = {
        "id": "100",
        "author_id": "author-1",
        "created_at": "2026-12-02T00:00:00Z",
        "text": "A post with a factual claim.",
    }
    base.update(overrides)
    return base


class EngagementObservationTests(TestCase):
    def test_missing_metrics_degrades_to_none(self):
        """Old feeds without public_metrics parse exactly as before."""
        post = _parse_individual_post(_item(), {})
        self.assertIsNone(post.engagement)
        self.assertEqual(post.text, "A post with a factual claim.")

    def test_real_field_names_are_preserved_verbatim(self):
        """Live endpoint returns retweet_count; do not rename to repost_count."""
        metrics = {
            "bookmark_count": 5,
            "impression_count": 683325,
            "like_count": 2393,
            "quote_count": 26,
            "reply_count": 212,
            "retweet_count": 427,
        }
        post = _parse_individual_post(_item(public_metrics=metrics), {})
        self.assertEqual(post.engagement, metrics)
        self.assertIn("retweet_count", post.engagement)
        self.assertNotIn("repost_count", post.engagement)

    def test_malformed_metrics_degrade_to_none(self):
        """Strings/bools/nested junk must not become engagement telemetry."""
        post = _parse_individual_post(_item(public_metrics={
            "like_count": "2393", "reply_count": True, "nested": {"x": 1},
        }), {})
        self.assertIsNone(post.engagement)

    def test_partial_metrics_keep_only_valid_integers(self):
        post = _parse_individual_post(_item(public_metrics={
            "like_count": 12, "bad": "no", "impression_count": 900,
        }), {})
        self.assertEqual(post.engagement,
                         {"like_count": 12, "impression_count": 900})

    def test_engagement_is_not_a_selection_input(self):
        """Selection score must be identical with and without engagement."""
        from data_models import PostWithContext
        from main import selection_score

        def make(engagement):
            post = Post(
                post_id="100", author_id="a",
                created_at="2026-12-02T00:00:00Z", text="t", media=[],
                engagement=engagement,
            )
            return PostWithContext(
                post=post,
                note_request_suggestions=[{"suggestion": "x"}] * 3,
            )

        high = make({"like_count": 999999, "impression_count": 10**9})
        low = make({"like_count": 0, "impression_count": 0})
        none = make(None)
        self.assertEqual(selection_score(high), 3.0)
        self.assertEqual(selection_score(high), selection_score(low))
        self.assertEqual(selection_score(high), selection_score(none))

    def test_parse_response_with_and_without_metrics_same_post_fields(self):
        resp = {"data": [
            _item(id="1", public_metrics={"like_count": 10}),
            _item(id="2"),
        ]}
        parsed = _parse_posts_eligible_response(resp)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].post.engagement, {"like_count": 10})
        self.assertIsNone(parsed[1].post.engagement)
        self.assertEqual(parsed[0].post.post_id, "1")
        self.assertEqual(parsed[1].post.post_id, "2")

    def test_post_default_keeps_other_constructors_valid(self):
        p = Post(post_id="x", author_id="a",
                 created_at="2026-01-01T00:00:00Z", text="t", media=[])
        self.assertIsNone(p.engagement)
