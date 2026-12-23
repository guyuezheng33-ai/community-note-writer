"""2026-12-23：请求者自带链接（seed_urls）升级为可引用来源。

实测动因：请求者贴出的链接是"这条帖为什么需要 note"的直接依据，精度最高；旧实现
只把它当 unverified 文本喂给模型，既不抓正文也不做 200 预检，模型拿裸链接仍然无据可引。
"""

from __future__ import annotations

import unittest

from note_writer import research as R


class SeedUrlTest(unittest.TestCase):
    def test_seed_url_becomes_source_with_excerpt(self):
        calls = []

        def fake_probe(url):
            calls.append(url)
            return True

        def fake_page(url, terms, limit=220, timeout=8, page_fetch=None):
            return "The bureau said the figure was 2.6% in November 2026."

        old = R.page_excerpt
        R.page_excerpt = fake_page
        try:
            # web_fetch 注入 = 典型测试隔离；seed 走 url_probe 预检，摘要走 fake
            res = R.research_urls(
                "consumer prices rose 6% last month",
                web_fetch=lambda u, t: "",
                url_probe=fake_probe,
                seed_urls=["https://www.bls.gov/news.release/cpi.htm"],
            )
        finally:
            R.page_excerpt = old
        self.assertTrue(calls)
        urls = [s.url for s in res.sources]
        self.assertIn("https://www.bls.gov/news.release/cpi.htm", urls)

    def test_social_and_junk_seeds_are_skipped(self):
        res = R.research_urls(
            "some claim about a number 42",
            web_fetch=lambda u, t: "",
            url_probe=lambda u: True,
            seed_urls=["https://x.com/foo/status/1", "https://iciba.com/word?w=42"],
        )
        self.assertEqual(res.sources, [])

    def test_dead_seed_is_skipped(self):
        res = R.research_urls(
            "claim about 12 percent",
            web_fetch=lambda u, t: "",
            url_probe=lambda u: False,
            seed_urls=["https://example.gov/gone"],
        )
        self.assertEqual(res.sources, [])


if __name__ == "__main__":
    unittest.main()
