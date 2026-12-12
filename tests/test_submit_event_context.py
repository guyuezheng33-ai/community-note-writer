"""提交事件必须带上 `post_text` / `note_text`（离线 Grok 复盘要用的配对）。

只测"日志里有没有、截断对不对"，不触网、不写真实 data/ops。
"""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from note_writer import gate as gate_mod
from ops import quota


def _run(tmp: str, post_text: str, note_text: str):
    ctx = {"run_id": "t", "log_path": os.path.join(tmp, "e.jsonl"),
           "state": quota.QuotaState(), "lock": threading.Lock(),
           "candidates": 1, "allow_submit": True}
    note = SimpleNamespace(note_text=note_text, post_id="p1")
    post = SimpleNamespace(post=SimpleNamespace(post_id="p1", text=post_text,
                                                engagement=None))
    calls = []

    def recorder(_ctx, stage, post_id, **fields):
        calls.append((stage, post_id, fields))

    with mock.patch.object(main_mod, "_draft_candidates", return_value=([note], None)), \
         mock.patch.object(main_mod, "_best_gated_candidate",
                           return_value=(note, gate_mod.GateResult(True, "passed"))), \
         mock.patch.object(main_mod, "submit_note", return_value={"data": {"id": "n1"}}), \
         mock.patch.object(main_mod, "_log", side_effect=recorder), \
         mock.patch.object(main_mod, "_persist_state"):
        outcome = main_mod._worker(post, dry_run=False, test_mode=True, ctx=ctx)
    return outcome, calls


class TestSubmitEventContext(unittest.TestCase):
    def test_submitted_event_carries_truncated_post_and_note_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcome, calls = _run(tmp, "P" * 600, "N" * 600)
        self.assertEqual(outcome[0], "submitted")
        submitted = [c for c in calls if c[2].get("decision") == "submitted"]
        self.assertEqual(len(submitted), 1)
        fields = submitted[0][2]
        self.assertEqual(fields["post_text"], "P" * 500)
        self.assertEqual(fields["note_text"], "N" * 500)

    def test_missing_post_text_does_not_break_submission(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcome, calls = _run(tmp, None, "note body")
        self.assertEqual(outcome[0], "submitted")
        fields = next(c for c in calls if c[2].get("decision") == "submitted")[2]
        self.assertEqual(fields["post_text"], "")
        self.assertEqual(fields["note_text"], "note body")

    def test_other_events_do_not_carry_text(self):
        """只有 submitted 事件带文本，避免日志里到处都是正文。"""
        with tempfile.TemporaryDirectory() as tmp:
            _, calls = _run(tmp, "P", "N")
        for _stage, _pid, fields in calls:
            if fields.get("decision") != "submitted":
                self.assertNotIn("post_text", fields)
                self.assertNotIn("note_text", fields)