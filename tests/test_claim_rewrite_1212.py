"""任务#9：evaluate 分低于软目标时的定向重写（2026-12-12）。

只验证「采用/保留」决策逻辑与开关，不打真实 API。重写只有仍通过 gate 且分更高
才采用；任何失败都保留原文。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import main as main_mod
from note_writer.gate import GateResult


class FakeNote:
    def __init__(self, text):
        self.note_text = text

    def model_copy(self, update):
        return FakeNote(update.get("note_text", self.note_text))


def _g(passed, score):
    return GateResult(passed, "passed" if passed else "gated", claim_opinion_score=score)


class ApplyClaimRewriteTest(unittest.TestCase):
    def setUp(self):
        self.ctx = {"url_gate_mode": "live", "run_id": "r", "log_path": os.devnull}
        self._env = mock.patch.dict(os.environ, {"MIN_CLAIM_SCORE": "-1.0"})
        self._env.start()
        self._log = mock.patch.object(main_mod, "_log")
        self._log.start()

    def tearDown(self):
        self._env.stop()
        self._log.stop()

    def test_above_target_no_rewrite(self):
        note, g = FakeNote("a"), _g(True, 0.5)
        with mock.patch("note_writer.write_note.rewrite_for_claim") as rw:
            n2, g2 = main_mod._apply_claim_rewrite(note, g, "p", self.ctx, "desc")
        rw.assert_not_called()
        self.assertIs(n2, note)
        self.assertIs(g2, g)

    def test_below_target_adopted_when_higher(self):
        note, g = FakeNote("old"), _g(True, -1.2)
        with mock.patch("note_writer.write_note.rewrite_for_claim", return_value="new"), \
             mock.patch.object(main_mod, "gate", return_value=_g(True, 0.3)):
            n2, g2 = main_mod._apply_claim_rewrite(note, g, "p", self.ctx, "desc")
        self.assertEqual(n2.note_text, "new")
        self.assertEqual(g2.claim_opinion_score, 0.3)

    def test_below_target_kept_when_lower(self):
        note, g = FakeNote("old"), _g(True, -1.2)
        with mock.patch("note_writer.write_note.rewrite_for_claim", return_value="new"), \
             mock.patch.object(main_mod, "gate", return_value=_g(True, -1.4)):
            n2, g2 = main_mod._apply_claim_rewrite(note, g, "p", self.ctx, "desc")
        self.assertIs(n2, note)
        self.assertEqual(g2.claim_opinion_score, -1.2)

    def test_rewrite_none_keeps_original(self):
        note, g = FakeNote("old"), _g(True, -1.2)
        with mock.patch("note_writer.write_note.rewrite_for_claim", return_value=None):
            n2, _ = main_mod._apply_claim_rewrite(note, g, "p", self.ctx, "desc")
        self.assertIs(n2, note)

    def test_rewrite_gated_keeps_original(self):
        note, g = FakeNote("old"), _g(True, -1.2)
        with mock.patch("note_writer.write_note.rewrite_for_claim", return_value="new"), \
             mock.patch.object(main_mod, "gate", return_value=_g(False, 0.9)):
            n2, _ = main_mod._apply_claim_rewrite(note, g, "p", self.ctx, "desc")
        self.assertIs(n2, note)


class RewriteForClaimSwitchTest(unittest.TestCase):
    def test_disabled_by_env(self):
        from note_writer import write_note
        with mock.patch.dict(os.environ, {"CLAIM_REWRITE": "false"}), \
             mock.patch.object(write_note.llm_provider, "current") as cur:
            cur.return_value = mock.Mock(self_check_rewrites=True)
            self.assertIsNone(write_note.rewrite_for_claim("desc", "old", -1.2, -1.0))

    def test_no_self_check_provider(self):
        from note_writer import write_note
        with mock.patch.object(write_note.llm_provider, "current") as cur:
            cur.return_value = mock.Mock(self_check_rewrites=False)
            self.assertIsNone(write_note.rewrite_for_claim("desc", "old", -1.2, -1.0))


if __name__ == "__main__":
    unittest.main()