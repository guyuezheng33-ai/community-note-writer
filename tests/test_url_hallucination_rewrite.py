"""Integration test for the fabricated-URL self-check in write_note.

Discipline: prove the rewrite is actually CALLED on a hallucinated URL and
that its result is adopted ONLY when it uses a verbatim source URL. A rewrite
that still fabricates must NOT be adopted (no gate weakening).
"""
import datetime
import os
import sys
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from data_models import Post, PostWithContext
from note_writer import write_note as wn
from note_writer.research import ResearchResult, SourceItem

GOOD_URL = "https://www.snopes.com/fact-check/iran-alert-real"
BAD_URL = "https://www.aljazeera.com/news/2026-10-24/is-iran-planning-attacks-on-americans-why-is-the-us-on-alert"


def _post():
    return PostWithContext(post=Post(
        post_id="1", author_id="a",
        created_at=datetime.datetime(2026, 12, 1),
        text="Iran alert means the US is under attack", media=[],
    ))


def _research_result():
    return ResearchResult(
        urls=[GOOD_URL], reason="ok", available=True,
        sources=[SourceItem(url=GOOD_URL, title="Snopes", snippet="real alert")],
    )


def _llm_response(note_text):
    return {"decision": "WRITE NOTE", "misleading_tags": ["factual_error"],
            "note_text": note_text}


class TestUrlHallucinationRewrite(TestCase):
    def _run(self, first_text, rewritten_text):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight",
                                          "URL_HALLUCINATION_REWRITE": "true",
                                          # 本文件测的是伪造 URL 的改写链路，
                                          # 证据预检（2026-12-23 新增）在这里只会
                                          # 提前拒答，与本测试目标无关，显式关闭。
                                          "EVIDENCE_PRECHECK_MIN": "0"}), \
             mock.patch("note_writer.research.research_urls", return_value=_research_result()), \
             mock.patch.object(wn, "_get_prompt_for_note_writing", return_value="p"), \
             mock.patch.object(wn, "_signal_context", return_value=("", "")), \
             mock.patch.object(wn, "get_grok_search_json_response",
                        return_value=_llm_response(first_text)), \
             mock.patch("note_writer.llm_util.openweight_rewrite_fabricated_url",
                        return_value=_llm_response(rewritten_text)) as rw:
            result = wn.research_post_and_write_note(_post(), candidate_index=0)
        return result, rw

    def test_hallucinated_url_triggers_rewrite_and_adopts_verbatim(self):
        first = "Not the US itself. According to Al Jazeera, " + BAD_URL
        rewritten = "Not the US itself; it is about staff abroad. " + GOOD_URL
        result, rw = self._run(first, rewritten)
        rw.assert_called_once()
        self.assertEqual(result.note.note_text, rewritten)

    def test_rewrite_still_fabricating_is_rejected_not_submitted(self):
        """2026-12-15 契约变更：重写后仍引用非注入来源 —— 不再"保留原文"，
        而是整条拒答。旧行为会把一条必然拿 Not Helpful 的 note 送到 X。
        可引用白名单 = 注入的检索来源；帖文自带链接与死链都不算。"""
        first = "Not the US itself. " + BAD_URL
        rewritten = "Not the US itself. " + BAD_URL  # still fabricated
        result, rw = self._run(first, rewritten)
        rw.assert_called_once()
        self.assertIsNone(result.note)
        self.assertIn("non-citable", result.error or "")

    def test_verbatim_url_does_not_trigger_rewrite(self):
        first = "Not the US itself; about staff abroad. " + GOOD_URL
        result, rw = self._run(first, "unused")
        rw.assert_not_called()
        self.assertEqual(result.note.note_text, first)

    def test_rewrite_can_be_disabled_but_citable_gate_still_holds(self):
        """关掉"重写"不等于放开提交：不重写，但不可引用的 note 仍被拒。"""
        first = "Not the US itself. " + BAD_URL
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight",
                                          "URL_HALLUCINATION_REWRITE": "false",
                                          "EVIDENCE_PRECHECK_MIN": "0"}), \
             mock.patch("note_writer.research.research_urls", return_value=_research_result()), \
             mock.patch.object(wn, "_get_prompt_for_note_writing", return_value="p"), \
             mock.patch.object(wn, "_signal_context", return_value=("", "")), \
             mock.patch.object(wn, "get_grok_search_json_response",
                        return_value=_llm_response(first)), \
             mock.patch("note_writer.llm_util.openweight_rewrite_fabricated_url") as rw:
            result = wn.research_post_and_write_note(_post(), candidate_index=0)
        rw.assert_not_called()
        self.assertIsNone(result.note)
        self.assertIn("non-citable", result.error or "")

    def test_citable_gate_can_be_disabled_explicitly(self):
        """CITABLE_SOURCES_GATE=false 时退回旧行为（保留原文，交给下游 gate）。
        保留这个开关只为可控回滚，默认必须是开。"""
        first = "Not the US itself. " + BAD_URL
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight",
                                          "URL_HALLUCINATION_REWRITE": "false",
                                          "CITABLE_SOURCES_GATE": "false",
                                          "EVIDENCE_PRECHECK_MIN": "0"}), \
             mock.patch("note_writer.research.research_urls", return_value=_research_result()), \
             mock.patch.object(wn, "_get_prompt_for_note_writing", return_value="p"), \
             mock.patch.object(wn, "_signal_context", return_value=("", "")), \
             mock.patch.object(wn, "get_grok_search_json_response",
                        return_value=_llm_response(first)), \
             mock.patch("note_writer.llm_util.openweight_rewrite_fabricated_url") as rw:
            result = wn.research_post_and_write_note(_post(), candidate_index=0)
        rw.assert_not_called()
        self.assertEqual(result.note.note_text, first)


if __name__ == "__main__":
    import unittest
    unittest.main()
