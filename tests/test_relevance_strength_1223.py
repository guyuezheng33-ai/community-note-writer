"""2026-12-23：来源相关性从"任意词命中"升级为"稀有词重叠计数"。

实测动因：同一帖来源块里出现"Lavrov 假照片""Costco 卖女用安全套"这类同域名
但完全无关的核查页，模型据此只能拒答。
"""

from __future__ import annotations

import unittest

from note_writer import research as R


class RareTokenTest(unittest.TestCase):
    def test_short_generic_words_are_ignored(self):
        toks = R.rare_tokens("video fact fake check of the")
        self.assertEqual(toks, [])

    def test_numbers_and_long_words_kept(self):
        toks = R.rare_tokens("Musk promised $308 and 4.2 billion for child")
        self.assertIn("promised", toks)
        self.assertTrue(any("308" in t for t in toks))

    def test_strength_counts_overlap(self):
        s = R.SourceItem(url="https://leadstories.com/hoax-alert/2026/12/fact-check-lavrov-photo",
                         title="Fake photo shows Sergey Lavrov taking cash",
                         snippet="")
        self.assertEqual(R.relevance_strength(s, "Cop solicited sex in video, no such thing occurred"), 0)
        s2 = R.SourceItem(url="https://leadstories.com/hoax-alert/2026/12/musk-308-child",
                          title="Musk $308 payment for child", snippet="")
        self.assertGreaterEqual(R.relevance_strength(s2, "Elon Musk's $308 handout for child"), 2)


class MainFilterTest(unittest.TestCase):
    def test_irrelevant_factcheck_pages_are_dropped(self):
        irrelevant = [
            R.SourceItem(url="https://leadstories.com/hoax-alert/2026/12/fact-check-lavrov-photo",
                         title="Fake photo shows Sergey Lavrov taking cash"),
            R.SourceItem(url="https://leadstories.com/hoax-alert/2026/12/fact-check-costco",
                         title="Costco is not selling female condoms"),
        ]
        relevant = R.SourceItem(url="https://www.nhl.com/news/makar-trade-calgary-flames",
                                title="Cale Makar traded to Calgary Flames", snippet="")

        def fake_search(query, web_fetch=None, claim=None):
            return [relevant] if "makar" in query.lower() else irrelevant

        old = R.web_search_sources
        R.web_search_sources = fake_search
        try:
            res = R.research_urls("Cale Makar traded to Calgary Flames", web_fetch=lambda u, t: "",
                                  url_probe=lambda u: True)
        finally:
            R.web_search_sources = old
        # 只有真正讲同一件事的那条留下
        self.assertIn("nhl.com", (res.sources[0].url if res.sources else ""))
        self.assertLessEqual(len(res.sources), 1)


if __name__ == "__main__":
    unittest.main()
