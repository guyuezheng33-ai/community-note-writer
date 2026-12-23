"""2026-12-23：请求理由并入检索 query + 可检验性加权。

实测动因：真实 feed 里 request suggestion 直接写明争议事实（"Poster claims
police solicited sex in video. No such thing occurred in video"），而帖文本体
只有梗/吐槽，仅用帖文构造 query 时检索回来的全是无关页 → gate 判
NOT ENOUGH EVIDENCE。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from note_writer import research as R


def _res(seed_text, request_context=""):
    calls = []

    def fake_search(query, web_fetch=None, claim=None):
        calls.append(query)
        low = query.lower()
        if "mayor" in low:
            return []  # 合并请求理由后的 query 搜空，逼出回退路径
        if "police" in low:
            return [R.SourceItem(url="https://apnews.com/article/x", snippet="Police said no such video.")]
        if "avalanche" in low:
            return [R.SourceItem(url="https://www.nhl.com/news/x", snippet="Avalanche star traded.")]
        return []

    old = R.web_search_sources
    R.web_search_sources = fake_search
    try:
        res = R.research_urls(
            seed_text,
            web_fetch=lambda u, t: "",
            url_probe=lambda u: True,  # 测试里不做真实 200 预检
            request_context=request_context,
        )
    finally:
        R.web_search_sources = old
    return res, calls


class RequestContextQueryTest(unittest.TestCase):
    def test_request_context_enters_query(self):
        res, calls = _res(
            "lmfao look at this",
            request_context="Poster claims police solicited sex in video. No such thing occurred",
        )
        self.assertTrue(calls)
        self.assertIn("police", calls[0].lower())
        self.assertEqual(len(res.sources), 1)

    def test_fallback_to_post_text_when_context_query_finds_nothing(self):
        res, calls = _res(
            "Colorado Avalanche star traded",
            request_context="mayor resigned yesterday, fabricated screenshot",
        )
        # 主 query（合并文本）搜空 → 回退纯帖文 query 再搜，并在 reason 里留痕
        self.assertIn("fallback_post_text_query", res.reason)

    def test_no_request_context_keeps_old_behaviour(self):
        res, calls = _res("some random claim about 42 percent")
        self.assertEqual(res.sources, [])
        self.assertNotIn("fallback_post_text_query", res.reason)


class ClaimCheckabilityTest(unittest.TestCase):
    def _post(self, suggestion):
        return SimpleNamespace(
            post=SimpleNamespace(text="look at this video"),
            note_request_suggestions=[{"suggestion": suggestion, "suggestion_id": "1"}],
        )

    def test_request_wording_outranks_bare_number(self):
        from main import _claim_checkability

        strong = self._post("Poster claims police solicited sex in video. No such thing occurred")
        weak = self._post("ok")
        self.assertGreater(_claim_checkability(strong), _claim_checkability(weak))

    def test_ids_do_not_leak_into_cues(self):
        from main import _claim_checkability

        p = SimpleNamespace(
            post=SimpleNamespace(text="nice"),
            note_request_suggestions=[{"suggestion": "", "suggestion_id": "false123"}],
        )
        self.assertEqual(_claim_checkability(p), 0)


if __name__ == "__main__":
    unittest.main()
