"""2026-12-23 18:0x 实测 bug 的回归测试：非拉丁帖的 query 抽取 + wikifacts 后端。"""
import json
import unittest

from note_writer import research


class TestNonLatinQuery(unittest.TestCase):
    def test_persian_post_gets_phrase_not_url_fragments(self):
        text = ("فیلم، برخاستن هواپیما از ناو هواپیمابر ایرانی را نشان می‌دهد. "
                "https://t.co/i5qbcxqRmd")
        qs = research.build_queries(text)
        self.assertTrue(qs, "波斯文帖必须能产出 query")
        self.assertNotIn("https", qs)
        self.assertNotIn("i5qbcxqrmd", qs)
        self.assertTrue(any("\u0600" <= c <= "\u06ff" for c in qs[0]))

    def test_japanese_post_gets_cjk_phrase(self):
        text = "2025年M-1のたくろうの1本目「リングアナ」は、本当に秀逸なネタだったな。"
        qs = research.build_queries(text)
        self.assertTrue(qs)
        self.assertTrue(any("\u4e00" <= c <= "\u9fff" for c in qs[0]))

    def test_english_post_ignores_url_tokens(self):
        text = "Trump tariffs on Canada are destroying the auto industry https://t.co/abc123"
        qs = research.build_queries(text)
        self.assertEqual(qs, ["auto", "canada"])

    def test_url_only_post_returns_empty(self):
        self.assertEqual(research.build_queries("https://t.co/i5qbcxqRmd"), [])


class TestWikifactsBackend(unittest.TestCase):
    def test_registered(self):
        self.assertIn("wikifacts", research._BACKEND_FETCH)
        self.assertIn("wikifacts", research._BACKEND_PARSE)
        self.assertIn("wikifacts", research._BACKEND_HEALTH)

    def test_extract_fills_intro_text(self):
        calls = []

        def fake_wf(url, params, headers, timeout):
            calls.append(params)
            if params.get("list") == "search":
                return json.dumps({"query": {"search": [
                    {"title": "IRIS Makran", "snippet": "forward base ship"}]}})
            return json.dumps({"query": {"pages": {"1": {
                "title": "IRIS Makran",
                "extract": "IRIS Makran was the lead forward base ship of Iran's navy.",
            }}}})

        page = research._fetch_wikifacts("Iran Makran", fake_wf, 10)
        items = research._BACKEND_PARSE["wikifacts"](page)
        self.assertTrue(items, "抽取到正文时必须有来源")
        self.assertGreater(len(items[0].snippet), 20)
        self.assertEqual(len(calls), 2, "应当先 search 再取 extracts")

    def test_health_reports_empty_results(self):
        self.assertEqual(research._BACKEND_HEALTH["wikifacts"](
            json.dumps({"query": {"search": []}})), "empty_results")


if __name__ == "__main__":
    unittest.main()
