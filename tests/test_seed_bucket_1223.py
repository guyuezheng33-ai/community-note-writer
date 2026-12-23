"""请求者自带可抓正文来源的帖应排在前面（只改排序，不放宽 gate）。"""
import datetime
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from data_models import Post, PostWithContext  # noqa: E402
from main import _rank_posts  # noqa: E402


def _p(pid, links=None, views=0, suggestions=None, created=None):
    p = PostWithContext(post=Post(
        post_id=pid, author_id="a",
        created_at=created or datetime.datetime(2026, 12, 20),
        text="Some claim here", media=[],
        engagement={"impression_count": views},
    ))
    p.suggested_source_links_with_counts = links or []
    p.note_request_suggestions = suggestions or []
    return p


class TestSeedBucket(TestCase):
    def test_news_link_outranks_higher_views_without_link(self):
        with_link = _p("1", [{"url": "https://www.reuters.com/x", "count": 2}], views=1000)
        no_link = _p("2", [], views=5_000_000)
        ranked = _rank_posts([no_link, with_link])
        self.assertEqual(ranked[0].post.post_id, "1")

    def test_social_only_link_does_not_count(self):
        social = _p("1", [{"url": "https://x.com/a/status/1"}], views=1000)
        no_link = _p("2", [], views=5_000_000)
        ranked = _rank_posts([social, no_link])
        self.assertEqual(ranked[0].post.post_id, "2")

    def test_bare_string_links_are_accepted(self):
        p = _p("1", ["https://apnews.com/article/x"])
        self.assertEqual(_rank_posts([p])[0].post.post_id, "1")
