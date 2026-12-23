"""2026-12-23：起草前的证据预检（EVIDENCE_PRECHECK_MIN）。

实测动因：连续三轮 8-10 条候选全部 NOT ENOUGH EVIDENCE，每条都付检索+起草成本
（单轮 20 分钟）。没有强相关来源时模型必然拒答，应在调 LLM 之前判掉。
"""

from __future__ import annotations

import os
import unittest
from datetime import UTC, datetime
from unittest import mock

from data_models import Post, PostWithContext
from note_writer import research as R
from note_writer import write_note as W


def _post(text="claim about 4.2 billion dollars", suggestion="poster made this up"):
    return PostWithContext(
        post=Post(
            post_id="p1",
            author_id="a1",
            created_at=datetime.now(UTC),
            text=text,
            media=[],
            lang="en",
        ),
        note_request_suggestions=[{"suggestion": suggestion, "suggestion_id": "s1"}],
        suggested_source_links_with_counts=[],
    )


def _fake_research(sources):
    return R.ResearchResult(sources=sources, reason="ok", available=True)


class EvidencePrecheckTest(unittest.TestCase):
    def test_kind_floor_blocks_even_with_meeting_strength(self):
        """种类底线：strength 够但 factcheck/authoritative 全 0 时仍不付 LLM。"""
        strong = R.SourceItem(
            url="https://www.federalreserve.gov/x",
            title="4.2 billion dollars facility announced",
            snippet="",
        )
        fake = _fake_research([strong])
        fake.factcheck_hits, fake.authoritative_hits = 0, 0
        with mock.patch.dict(os.environ, {"EVIDENCE_PRECHECK_MIN": "2",
                                          "EVIDENCE_KIND_FLOOR": "1"}), \
             mock.patch.object(R, "research_urls", return_value=fake), \
             mock.patch.object(W, "get_grok_search_json_response",
                               side_effect=AssertionError("LLM must not be called")):
            res = W.research_post_and_write_note(_post())
        self.assertIn("precheck kind floor", res.refusal or "")

    def test_weak_sources_refuse_without_calling_llm(self):
        weak = R.SourceItem(url="https://example.com/x", title="unrelated page", snippet="")
        with mock.patch.dict(os.environ, {"EVIDENCE_PRECHECK_MIN": "2", "EVIDENCE_KIND_FLOOR": "0"}), \
             mock.patch.object(R, "research_urls", return_value=_fake_research([weak])), \
             mock.patch.object(W, "get_grok_search_json_response",
                               side_effect=AssertionError("LLM must not be called")):
            res = W.research_post_and_write_note(_post())
        self.assertIn("NOT ENOUGH EVIDENCE", res.refusal or "")
        self.assertIn("precheck", res.refusal)

    def test_strong_source_reaches_llm(self):
        strong = R.SourceItem(
            url="https://www.federalreserve.gov/x",
            title="4.2 billion dollars facility announced",
            snippet="",
        )
        with mock.patch.dict(os.environ, {"EVIDENCE_PRECHECK_MIN": "2", "EVIDENCE_KIND_FLOOR": "0"}), \
             mock.patch.object(R, "research_urls", return_value=_fake_research([strong])), \
             mock.patch.object(W, "get_grok_search_json_response",
                               return_value={"decision": W.NOT_ENOUGH_EVIDENCE}):
            res = W.research_post_and_write_note(_post())
        self.assertEqual(res.refusal, W.NOT_ENOUGH_EVIDENCE)

    def test_precheck_can_be_disabled(self):
        weak = R.SourceItem(url="https://example.com/x", title="unrelated", snippet="")
        with mock.patch.dict(os.environ, {"EVIDENCE_PRECHECK_MIN": "0", "EVIDENCE_KIND_FLOOR": "0"}), \
             mock.patch.object(R, "research_urls", return_value=_fake_research([weak])), \
             mock.patch.object(W, "get_grok_search_json_response",
                               return_value={"decision": W.NO_NOTE_NEEDED}):
            res = W.research_post_and_write_note(_post())
        self.assertEqual(res.refusal, W.NO_NOTE_NEEDED)


if __name__ == "__main__":
    unittest.main()
