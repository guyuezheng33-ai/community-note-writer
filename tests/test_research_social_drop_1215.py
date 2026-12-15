"""社媒来源硬剔除（2026-12-15）。

背景：本季唯一一条被判 Not Helpful 的 note 用了
"According to TikTok ... According to Instagram"，两个来源都是 UGC 平台。
原先 source_rank 只把社媒排到末位、并不剔除，模型照样抄进 note。
这里锁住新契约：社媒 URL 必须从来源集合里移除，而不是仅仅排在后面。
"""
import unittest

from note_writer import research
from note_writer.research import SourceItem, drop_social_sources, source_quality_counts


class DropSocialSourcesTest(unittest.TestCase):
    def test_drops_major_ugc_hosts(self):
        srcs = [
            SourceItem(url="https://www.tiktok.com/@x/video/1"),
            SourceItem(url="https://www.instagram.com/reel/abc/"),
            SourceItem(url="https://www.youtube.com/watch?v=abc"),
            SourceItem(url="https://youtu.be/abc"),
            SourceItem(url="https://x.com/someone/status/1"),
            SourceItem(url="https://twitter.com/someone/status/1"),
            SourceItem(url="https://www.facebook.com/post/1"),
            SourceItem(url="https://www.reddit.com/r/x/comments/1"),
        ]
        self.assertEqual(drop_social_sources(srcs), [])

    def test_keeps_news_and_factcheck(self):
        srcs = [
            SourceItem(url="https://www.bbc.com/news/x"),
            SourceItem(url="https://www.reuters.com/fact-check/y"),
            SourceItem(url="https://www.snopes.com/fact-check/z/"),
        ]
        self.assertEqual(len(drop_social_sources(srcs)), 3)

    def test_mixed_keeps_only_non_social(self):
        srcs = [
            SourceItem(url="https://www.tiktok.com/@x/video/1"),
            SourceItem(url="https://apnews.com/article/fact-check/q"),
        ]
        kept = drop_social_sources(srcs)
        self.assertEqual([s.url for s in kept], ["https://apnews.com/article/fact-check/q"])

    def test_lookalike_domain_not_dropped(self):
        # notfacebook.com / myyoutube.co 这类不该被误伤（必须整段主机名匹配）
        srcs = [
            SourceItem(url="https://notfacebook.com/x"),
            SourceItem(url="https://myyoutube.co/y"),
        ]
        self.assertEqual(len(drop_social_sources(srcs)), 2)

    def test_uppercase_host_and_subdomain(self):
        srcs = [SourceItem(url="https://WWW.TikTok.com/@x/1")]
        self.assertEqual(drop_social_sources(srcs), [])

    def test_empty_url_does_not_crash(self):
        srcs = [SourceItem(url=""), SourceItem(url="https://bbc.com/news/x")]
        kept = drop_social_sources(srcs)
        self.assertEqual([s.url for s in kept], ["https://bbc.com/news/x"])

    def test_dropping_all_leaves_no_sources(self):
        # 剔除后无来源 -> 走 "no external urls" 路径，模型拿不到来源只能拒答
        srcs = [SourceItem(url="https://www.tiktok.com/@x/video/1")]
        kept = drop_social_sources(srcs)
        self.assertEqual(kept, [])
        _fc, _auth, weak_only = source_quality_counts(kept)
        # 空集合时 weak_only 为 False（语义是"有来源但都弱"），拒答由 urls 为空触发
        self.assertFalse(weak_only)

    def test_social_hosts_covers_instagram_reel_case(self):
        # 直接复现 2026-12-15 那条被删 note 的引用组合
        srcs = [
            SourceItem(url="https://www.tiktok.com/@investedhq/video/7718954549414776095"),
            SourceItem(url="https://www.instagram.com/reel/Dg5Pg_eRsUn/"),
        ]
        self.assertEqual(drop_social_sources(srcs), [])
        # 且常量为模块级，供其他模块复用
        self.assertIn("tiktok.com", research._SOCIAL_HOSTS)


if __name__ == "__main__":
    unittest.main()
