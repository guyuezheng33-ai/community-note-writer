"""Stage A sheet must reflect the real audit log and must call xurl correctly."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "offline"))

import make_review_sheet as mrs


def _ev(stage, pid, cand=0, claim=None, decision=None, note=""):
    if decision is None:
        decision = "note" if stage == "llm" else "passed"
    return {
        "stage": stage, "post_id": pid, "candidate": cand, "run_id": "r1",
        "claim_score": claim, "decision": decision, "note_text": note,
        "char_count": len(note), "url_detail": [], "reason": "", "ts": "2026-11-26T00:00:00Z",
    }


class TestBestPerPost(unittest.TestCase):
    def test_keeps_highest_scoring_passed_draft(self):
        events = [
            _ev("llm", "p1", 0, note="low draft"),
            _ev("llm", "p1", 1, note="high draft"),
            _ev("gate", "p1", 0, claim=0.10, decision="passed"),
            _ev("gate", "p1", 1, claim=0.52, decision="passed"),
        ]
        rows = mrs.best_per_post(events)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["claim"], 0.52)
        self.assertEqual(rows[0]["note"], "high draft")

    def test_a_passed_draft_beats_a_gated_one_with_higher_score(self):
        events = [
            _ev("llm", "p2", 0, note="gated but scored high"),
            _ev("llm", "p2", 1, note="passed"),
            _ev("gate", "p2", 0, claim=0.90, decision="gated"),
            _ev("gate", "p2", 1, claim=0.40, decision="passed"),
        ]
        rows = mrs.best_per_post(events)
        self.assertEqual(rows[0]["decision"], "passed")
        self.assertEqual(rows[0]["note"], "passed")

    def test_missing_claim_sorts_last(self):
        events = [
            _ev("llm", "p3", 0, note="a"),
            _ev("llm", "p3", 1, note="b"),
            _ev("gate", "p3", 0, claim=None),
            _ev("gate", "p3", 1, claim=-0.10),
        ]
        rows = mrs.best_per_post(events)
        self.assertAlmostEqual(rows[0]["claim"], -0.10)

    def test_pairing_survives_a_no_note_reply(self):
        """cand0 answered NO NOTE NEEDED, so gate.candidate=0 must map to the
        *first note produced*, i.e. cand1's text - not to call index 0."""
        events = [
            _ev("llm", "p4", 0, decision="no_note", note=""),
            _ev("llm", "p4", 1, decision="note", note="the real note"),
            _ev("gate", "p4", 0, claim=0.31, decision="passed"),
        ]
        rows = mrs.best_per_post(events)
        self.assertEqual(rows[0]["note"], "the real note")


class TestFetchCall(unittest.TestCase):
    def test_fetch_passes_xurl_as_command_name(self):
        """Regression: calling run_xurl([url]) silently fails because the first
        element is treated as the executable."""
        calls = []

        class FakeXurl:
            def __call__(self, cmd, *a, **k):
                calls.append(cmd)
                return {"data": [{"id": "p1", "text": "hello"}]}

        import cnapi.xurl_util as xu

        original = xu.run_xurl
        xu.run_xurl = FakeXurl()
        try:
            got = mrs.fetch_posts(["p1"])
        finally:
            xu.run_xurl = original
        self.assertEqual(got["p1"]["text"], "hello")
        self.assertEqual(calls[0][0], "xurl")
        self.assertIn("ids=p1", calls[0][1])


if __name__ == "__main__":
    unittest.main()
