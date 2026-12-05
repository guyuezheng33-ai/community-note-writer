"""真实批次 2026-12-05_g 发现：候选返回 keys=['id','input','name','type']
的 tool-call wrapper，被判为 "missing decision" 但原始结构未落盘，无法判断
里面是否藏了有效 note。本测试只锁定可观测性增强：error 文本带上截断 shape，
且决策仍是 error（绝不因为带诊断信息就误判成 note/refusal 或通过 gate）。
"""
import datetime
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from data_models import Post, PostWithContext
from note_writer import write_note as wn


class TestMissingDecisionDiagnostic(unittest.TestCase):
    def _post(self):
        return PostWithContext(
            post=Post(
                post_id="2128872434875224297", author_id="1",
                created_at=datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC),
                text="some text", media=[],
            ),
        )

    def _write(self, response):
        post = self._post()
        spec = SimpleNamespace(external_research=False, name="openweight")
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight"}), \
             mock.patch.object(wn.llm_provider, "current", return_value=spec), \
             mock.patch.object(wn, "get_grok_search_json_response", return_value=response):
            return wn.research_post_and_write_note(post, candidate_index=2)

    def test_wrapper_shape_is_recorded_in_error(self):
        wrapper = {"id": "call_1", "input": {"decision": "WRITE NOTE"},
                   "name": "note", "type": "function_call"}
        result = self._write(wrapper)
        self.assertIsNone(result.note)
        self.assertIsNone(result.refusal)
        self.assertIsNotNone(result.error)
        self.assertIn("missing 'decision'", result.error)
        self.assertIn("shape=", result.error)
        self.assertIn("call_1", result.error)

    def test_diagnostic_does_not_change_decision(self):
        result = self._write({"foo": "bar"})
        self.assertIsNone(result.note)
        self.assertIsNone(result.refusal)
        self.assertIn("missing 'decision'", result.error)

    def test_shape_truncated_to_bounded_length(self):
        result = self._write({"id": "x" * 1000})
        self.assertLessEqual(len(result.error), 450)


if __name__ == "__main__":
    unittest.main()
