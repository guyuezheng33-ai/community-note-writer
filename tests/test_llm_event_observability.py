"""The llm telemetry event must preserve the diagnostic fields that were
silently dropped: `error` text and source-quality (authority/weak).

Before the fix, a model/parse failure produced decision="error" but the event
carried no error string, so 6 real failures could not be diagnosed. Likewise
44 NOT-ENOUGH-EVIDENCE refusals carried no source_authority, making it
impossible to tell "over-conservative model" from "research returned nothing".

These tests stub the note-writing function and assert the persisted event.
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import main as main_mod
from data_models import NoteResult


class TestLlmEventObservability(TestCase):
    def _run_with(self, result: NoteResult, tmpdir: str):
        """Call _draft_candidates with a stubbed writer; return the llm event."""
        log_path = os.path.join(tmpdir, "events.jsonl")
        ctx = {"run_id": "test-run", "log_path": log_path}
        post = mock.Mock()
        post.post.post_id = "123"
        with mock.patch.object(main_mod, "research_post_and_write_note",
                               return_value=result), \
             mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight"}):
            main_mod._draft_candidates(post, 1, ctx)
        events = [json.loads(line) for line in
                  Path(log_path).read_text(encoding="utf-8").splitlines() if line.strip()]
        return next(e for e in events if e.get("stage") == "llm")

    def test_error_text_is_recorded(self):
        result = NoteResult(error="Extra data: line 1 column 28 (char 27)",
                            source_authority=5, weak_sources_only=False)
        with tempfile.TemporaryDirectory() as d:
            ev = self._run_with(result, d)
        self.assertEqual(ev["decision"], "error")
        self.assertEqual(ev["error"], "Extra data: line 1 column 28 (char 27)")

    def test_source_quality_recorded_on_refusal(self):
        result = NoteResult(refusal="NOT ENOUGH EVIDENCE",
                            source_authority=0, weak_sources_only=True)
        with tempfile.TemporaryDirectory() as d:
            ev = self._run_with(result, d)
        self.assertEqual(ev["decision"], "refusal")
        self.assertEqual(ev["source_authority"], 0)
        self.assertIs(ev["weak_sources_only"], True)

    def test_error_field_absent_on_success(self):
        result = NoteResult(source_authority=3, weak_sources_only=False)
        result.note = mock.Mock(note_text="a note")
        with tempfile.TemporaryDirectory() as d:
            ev = self._run_with(result, d)
        self.assertEqual(ev["decision"], "note")
        self.assertIsNone(ev.get("error"))


if __name__ == "__main__":
    import unittest
    unittest.main()
