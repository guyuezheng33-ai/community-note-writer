"""src/ops/daily_digest.py：只读日报的计数口径（离线，临时目录，不碰生产文件）。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import daily_digest, quota

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _ev(hours_ago: float, stage: str, decision: str, **kw) -> dict:
    return {"run_id": kw.pop("run_id", "r1"), "ts": (NOW - timedelta(hours=hours_ago)).timestamp(),
            "stage": stage, "decision": decision, "post_id": kw.pop("post_id", "p"),
            "provider": "openweight", "model": "m", **kw}


class TestDailyDigest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.events = os.path.join(d, "events.jsonl")
        self.state = os.path.join(d, "state.json")
        ledger = os.path.join(d, "outcome_ledger.jsonl")
        rows = [
            _ev(1, "submit", "submitted", note_id="n1", test_mode=False),
            _ev(2, "submit", "submitted", note_id="n2", test_mode=False, run_id="r2"),
            _ev(2, "submit", "gated", reason="claim_floor (score -2.7 < -2.5)"),
            _ev(2, "submit", "gated", reason="claim_opinion -3.836 < hard floor -2.5"),
            _ev(2, "submit", "gated", reason="claim_opinion -2.686 < hard floor -2.5"),
            _ev(3, "submit", "skip", reason="NOT ENOUGH EVIDENCE: no source"),
            _ev(3, "submit", "skip", reason="Not enough evidence"),
            _ev(4, "submit", "skip", reason="zero_request_non_media"),
            _ev(5, "submit", "rejected", kind="quota", status_code=403),
            _ev(5, "run", "complete"),
            _ev(30, "submit", "submitted", note_id="old", test_mode=False),   # 窗口外
        ]
        with open(self.events, "w", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
            fh.write("not json\n")
        quota.save(quota.QuotaState(), self.state)
        with open(ledger, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": NOW.timestamp() - 7200, "notes": [
                {"id": "11", "status": "pending"}, {"id": "12", "status": "pending"},
                {"id": "13", "status": "pending"}]}) + "\n")
            fh.write(json.dumps({"ts": NOW.timestamp() - 600, "notes": [
                {"id": "11", "status": "crnh"}, {"id": "12", "status": "pending"},
                {"id": "n1", "status": "pending"}, {"id": "n2", "status": "pending"}]}) + "\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_counts_and_lines(self):
        before = {p: os.path.getmtime(p) for p in (self.events, self.state)}
        d = daily_digest.digest(self.events, self.state, hours=12, now=NOW)
        self.assertEqual(d["runs"], 2)
        self.assertEqual(d["submit"]["submitted"], 2)
        self.assertEqual(d["submit"]["gated"], 3)
        self.assertEqual(d["submit"]["skip"], 3)
        self.assertEqual(d["rejected_kinds"], {"quota": 1})
        self.assertEqual(d["gated_reasons"], {"claim_opinion # < hard floor #": 2, "claim_floor": 1})
        self.assertEqual(d["skip_reasons"], {"NOT ENOUGH EVIDENCE": 2, "zero_request_non_media": 1})
        self.assertEqual(d["run_decisions"]["complete"], 1)
        led = d["ledger"]
        self.assertEqual((led["live"], led["crh"], led["crnh"], led["pending"]), (4, 0, 1, 3))
        self.assertEqual(led["vanished"], ["13"])
        text = "\n".join(daily_digest.format_lines(d))
        self.assertIn("vanished since tracking began 1 (13)", text)
        # W1：12-19 06:00 UTC 那条不在最新快照里 → 扣删稿后 0；W2 两条都在
        self.assertIn("weeks: W1 1/35 (0 excl. deleted) short · W2 2/35 (2 excl. deleted) current", text)
        self.assertIn("newest 1 decided notes: CRNH 1", text)
        self.assertTrue(text.startswith("DIGEST last 12h"))
        self.assertEqual(before, {p: os.path.getmtime(p) for p in (self.events, self.state)})

    def test_missing_files_do_not_crash(self):
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        d = daily_digest.digest(os.path.join(empty, "none.jsonl"), self.state, hours=12, now=NOW)
        self.assertEqual(d["runs"], 0)
        self.assertIsNone(d["ledger"]["live"])
        self.assertIn("vanished since tracking began n/a", "\n".join(daily_digest.format_lines(d)))


if __name__ == "__main__":
    unittest.main()
