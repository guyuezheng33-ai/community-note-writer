"""2026-12-12 计分期选帖过滤器：语言 / note request / 曝光。

锁住三条过滤的边界，特别是不误杀（lang 或 metrics 缺失时必须保留），
以及在「一条请求帖都没有」时能把语言+曝光通过的名单交回主流程兜底。
"""
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from data_models import Post, PostWithContext
from ops import post_filters


def _post(pid="1", lang="en", impressions=100_000, n_sugg=1):
    p = PostWithContext(
        post=Post(
            post_id=pid,
            author_id="a",
            created_at=datetime(2026, 12, 12, 0, 0),
            text="t",
            media=[],
            engagement={"impression_count": impressions} if impressions is not None else None,
            lang=lang,
        )
    )
    p.note_request_suggestions = [{"suggestion_id": str(i), "suggestion": "x"} for i in range(n_sugg)]
    return p


class LangFilterTest(unittest.TestCase):
    def test_en_allowlist_allows_only_english(self):
        # 2026-12-19 起 .env 是 ALLOWED_LANGS=*（复刻榜首多语言口径），所以这里显式钉住 en。
        with mock.patch.dict(os.environ, {"ALLOWED_LANGS": "en"}):
            posts = [_post("1", "en"), _post("2", "ja"), _post("3", "de")]
            kept, dropped = post_filters.filter_langs(posts)
        self.assertEqual([p.post.post_id for p in kept], ["1"])
        self.assertEqual(dropped, 2)

    def test_missing_lang_is_kept(self):
        """字段缺失不能当外语杀掉（API 少给字段时会清空整批）。"""
        with mock.patch.dict(os.environ, {"ALLOWED_LANGS": "en"}):
            posts = [_post("1", None), _post("2", "ja")]
            kept, dropped = post_filters.filter_langs(posts)
        self.assertEqual([p.post.post_id for p in kept], ["1"])
        self.assertEqual(dropped, 1)

    def test_env_can_disable(self):
        with mock.patch.dict(os.environ, {"ALLOWED_LANGS": ""}):
            posts = [_post("1", "ja")]
            kept, dropped = post_filters.filter_langs(posts)
            self.assertEqual(len(kept), 1)
            self.assertEqual(dropped, 0)

    def test_env_multi(self):
        with mock.patch.dict(os.environ, {"ALLOWED_LANGS": "en,es"}):
            posts = [_post("1", "es"), _post("2", "ja")]
            kept, _ = post_filters.filter_langs(posts)
            self.assertEqual([p.post.post_id for p in kept], ["1"])


class NoteRequestFilterTest(unittest.TestCase):
    def test_floor_two_keeps_only_requested(self):
        # 门槛由环境变量决定（12-14 起 .env 默认 0），这里显式钉住 floor=2 的语义，
        # 不依赖 .env 里当前写的是什么。
        posts = [_post("1", n_sugg=2), _post("2", n_sugg=0)]
        kept, dropped = post_filters.filter_note_requests(posts, floor=2)
        self.assertEqual([p.post.post_id for p in kept], ["1"])
        self.assertEqual(dropped, 1)

    def test_env_zero_disables(self):
        with mock.patch.dict(os.environ, {"MIN_NOTE_REQUESTS": "0"}):
            posts = [_post("1", n_sugg=0)]
            kept, dropped = post_filters.filter_note_requests(posts)
            self.assertEqual(len(kept), 1)
            self.assertEqual(dropped, 0)


class ReachFilterTest(unittest.TestCase):
    def test_default_off(self):
        # 显式清掉可能由 .env 载入的全局值，测的是"未设置时不过滤"
        with mock.patch.dict(os.environ, {"MIN_IMPRESSIONS": "0", "MIN_IMPRESSIONS_PER_HOUR": "0"}):
            posts = [_post("1", impressions=10)]
            kept, dropped = post_filters.filter_reach(posts)
            self.assertEqual(len(kept), 1)
            self.assertEqual(dropped, 0)

    def test_floor_drops_low_reach_but_keeps_missing(self):
        with mock.patch.dict(os.environ, {"MIN_IMPRESSIONS": "5000", "MIN_IMPRESSIONS_PER_HOUR": "0"}):
            posts = [_post("1", impressions=3000), _post("2", impressions=9000),
                     _post("3", impressions=None)]
            kept, dropped = post_filters.filter_reach(posts)
            self.assertEqual([p.post.post_id for p in kept], ["2", "3"])
            self.assertEqual(dropped, 1)


class ApplyAllTest(unittest.TestCase):
    def test_returns_pre_request_list_for_fallback(self):
        """全是 0-request 帖时，主流程要拿到语言+曝光通过的名单兜底。"""
        posts = [_post("1", n_sugg=0, lang="en"), _post("2", n_sugg=0, lang="ja")]
        with mock.patch.dict(os.environ, {"MIN_NOTE_REQUESTS": "2", "MIN_IMPRESSIONS": "0",
                                          "MIN_IMPRESSIONS_PER_HOUR": "0",
                                          "ALLOWED_LANGS": "en"}):
            kept, stats, pre_request = post_filters.apply_all(posts)
        self.assertEqual(kept, [])
        self.assertEqual([p.post.post_id for p in pre_request], ["1"])
        self.assertEqual(stats["lang"], 1)
        self.assertEqual(stats["no_request"], 1)

    def test_normal_path(self):
        # 12-12 起门槛是 2：request=1 与 request=0 的 CRH 先验几乎相同（9.7% vs 10.1%），
        # 只有 >=2 才抬到 19.7%。
        posts = [_post("1", n_sugg=2), _post("2", n_sugg=1), _post("3", n_sugg=0)]
        with mock.patch.dict(os.environ, {"MIN_NOTE_REQUESTS": "2", "MIN_IMPRESSIONS": "0", "MIN_IMPRESSIONS_PER_HOUR": "0"}):
            kept, stats, _ = post_filters.apply_all(posts)
        self.assertEqual([p.post.post_id for p in kept], ["1"])
        self.assertEqual(stats["no_request"], 2)


if __name__ == "__main__":
    unittest.main()