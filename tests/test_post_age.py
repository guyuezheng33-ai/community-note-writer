"""Post-age guard is opt-in and never touches ranking or gates."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from data_models import PostWithContext
from ops import post_age


def _ctx(age_hours, now):
    created = now - timedelta(hours=age_hours)
    post = SimpleNamespace(created_at=created)
    return SimpleNamespace(post=post)


class PostAgeGuardTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def test_default_env_is_disabled(self):
        self.assertEqual(post_age.max_age_hours_from_env({}), 0.0)
        self.assertEqual(post_age.max_age_hours_from_env({"MAX_POST_AGE_HOURS": "0"}), 0.0)

    def test_invalid_env_degrades_to_disabled(self):
        for raw in ("abc", "", "-3", "nan", "inf"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    post_age.max_age_hours_from_env({"MAX_POST_AGE_HOURS": raw}), 0.0
                )

    def test_enabled_threshold_is_read(self):
        self.assertEqual(
            post_age.max_age_hours_from_env({"MAX_POST_AGE_HOURS": "8"}), 8.0
        )

    def test_disabled_keeps_even_very_old_posts(self):
        posts = [_ctx(1000, self.now), _ctx(0.1, self.now)]
        kept, dropped = post_age.filter_by_age(posts, 0.0, now=self.now)
        self.assertEqual(len(kept), 2)
        self.assertEqual(dropped, 0)

    def test_old_posts_dropped_when_enabled(self):
        posts = [_ctx(9, self.now), _ctx(7, self.now)]
        kept, dropped = post_age.filter_by_age(posts, 8.0, now=self.now)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept[0].post.created_at, posts[1].post.created_at)

    def test_boundary_uses_strict_greater_than(self):
        """Exactly 8h is kept (tips say <8h is the recommendation)."""
        posts = [_ctx(8, self.now)]
        kept, dropped = post_age.filter_by_age(posts, 8.0, now=self.now)
        self.assertEqual((len(kept), dropped), (1, 0))

    def test_missing_timestamp_degrades_to_keep(self):
        weird = SimpleNamespace(post=SimpleNamespace(created_at=None))
        kept, dropped = post_age.filter_by_age([weird], 8.0, now=self.now)
        self.assertEqual(kept, [weird])
        self.assertEqual(dropped, 0)

    def test_naive_timestamp_does_not_crash(self):
        naive = SimpleNamespace(post=SimpleNamespace(
            created_at=datetime(2026, 12, 12, 4, 0)  # naive, 8h before now
        ))
        kept, dropped = post_age.filter_by_age([naive], 8.0, now=self.now)
        self.assertEqual((len(kept), dropped), (1, 0))

    def test_guard_does_not_change_selection_score(self):
        from data_models import Post
        from main import selection_score

        post = PostWithContext(
            post=Post(
                post_id="x", author_id="a",
                created_at=self.now - timedelta(hours=20),
                text="t", media=[],
            ),
            note_request_suggestions=[{"suggestion": "a"}] * 2,
        )
        self.assertEqual(selection_score(post), 2.0)
