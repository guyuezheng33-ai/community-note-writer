"""改造二：跨天累积表、按域/话题统计、倾斜规则、停手条件。离线夹具，不联网。"""
import csv
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import domain_prior as dprior
from ops import crh_loop, quota


def ts(day: str, hour: int = 10) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, tzinfo=UTC).timestamp()


def ev(day, decision, post, **kw):
    base = {"run_id": "r", "stage": "submit", "post_id": post, "provider": "openweight",
            "model": "qwen3.8-27b", "decision": decision, "ts": ts(day)}
    base.update(kw)
    return base


def receipt(nid, text, bucket=None, status=None, tags=("factual_error",)):
    n = {"id": nid, "info": {"text": text, "misleading_tags": list(tags)}}
    if bucket:
        n["test_result"] = {"evaluation_outcome": [
            {"evaluator_type": "UrlValidity", "evaluator_score_bucket": "HIGH"},
            {"evaluator_type": "ClaimOpinion", "evaluator_score_bucket": bucket}]}
    if status:
        n["status"] = status
    return n


class LoopFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.events_path = os.path.join(d, "events.jsonl")
        self.state_path = os.path.join(d, "state.json")
        self.receipts_path = os.path.join(d, "receipts.json")
        self.out_dir = os.path.join(d, "crh_loop")
        self.tilt_path = os.path.join(d, "domain_tilt.json")
        events, receipts = [], []
        # 三天，每天 bad.example 2 条 note 都是 MEDIUM/LOW；good.org 每天 1 条 HIGH
        for i, day in enumerate(("2026-12-12", "2026-12-13", "2026-12-14")):
            for j, (dom, bucket) in enumerate((("bad.example", "MEDIUM"), ("bad.example", "LOW"),
                                               ("good.org", "HIGH"))):
                nid = f"{i}{j}"
                events.append(ev(day, "submitted", f"p{nid}", note_id=nid, test_mode=False))
                receipts.append(receipt(nid, f"Fact. https://www.{dom}/a{nid}", bucket))
            events.append(ev(day, "skip", f"r{i}", reason="NOT ENOUGH EVIDENCE"))
            events.append(ev(day, "skip", f"e{i}", reason="Error making request: 400 ..."))
            events.append(ev(day, "gated", f"g{i}", reason="URL check failed"))
        events.append(ev("2026-12-14", "rejected", "x1", status_code=429, kind="rate_limited"))
        receipts[0]["status"] = "currently_rated_helpful"
        receipts[1]["status"] = "CURRENTLY_RATED_NOT_HELPFUL"
        receipts[2]["status"] = "needs_more_ratings"
        with open(self.events_path, "w", encoding="utf-8") as fh:
            fh.writelines(json.dumps(e) + "\n" for e in events)
        with open(self.receipts_path, "w", encoding="utf-8") as fh:
            json.dump(receipts, fh)
        quota.save(quota.QuotaState(), self.state_path)
        self.env = mock.patch.dict(os.environ, {k: "" for k in (
            "TILT_DAYS", "TILT_HIGH_THRESHOLD", "TILT_MIN_NOTES", "TILT_MIN_CRNH",
            "STOP_CRNH_FLOOR", "STOP_LOW_SHARE", "STOP_LOW_MIN_EVALUATED")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        dprior.reset_caches()
        self.tmp.cleanup()

    def run_loop(self, today="2026-12-14"):
        return crh_loop.run(self.events_path, self.state_path, [self.receipts_path],
                            self.out_dir, self.tilt_path, today=today)


class TestDailyTable(LoopFixture):
    def test_columns_and_counts(self):
        self.run_loop()
        with open(os.path.join(self.out_dir, "daily.csv"), encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(list(rows[0].keys())[:10], ["date", "submitted", "refused", "gated_no_candidate",
                                                     "error", "high", "medium", "low", "crh", "crnh"])
        r = {x["date"]: x for x in rows}["2026-12-12"]
        self.assertEqual((r["submitted"], r["refused"], r["gated_no_candidate"], r["error"]), ("3", "1", "1", "1"))
        self.assertEqual((r["high"], r["medium"], r["low"]), ("1", "1", "1"))
        self.assertEqual((r["crh"], r["crnh"], r["status_pending"]), ("1", "1", "1"))
        self.assertEqual(r["mode"], "live")
        self.assertEqual({x["date"]: x for x in rows}["2026-12-14"]["rejected"], "1")

    def test_crh_only_from_receipts(self):
        """没有回执就没有 crh/crnh：只给 events 时两列全 0。"""
        s = crh_loop.run(self.events_path, self.state_path, [], self.out_dir, self.tilt_path)
        self.assertEqual((s["totals"]["crh"], s["totals"]["crnh"], s["totals"]["high"]), (0, 0, 0))

    def test_snowflake_fallback_day(self):
        # 2026-12-12T00:00:00Z 的 snowflake
        ms = int(datetime(2026, 12, 12, tzinfo=UTC).timestamp() * 1000)
        nid = str((ms - 1288834974657) << 22)
        self.assertEqual(crh_loop.snowflake_day(nid), "2026-12-12")


class TestGroupsAndTilt(LoopFixture):
    def test_by_domain_high_rate(self):
        self.run_loop()
        with open(os.path.join(self.out_dir, "by_domain.csv"), encoding="utf-8") as fh:
            rows = {r["key"]: r for r in csv.DictReader(fh)}
        self.assertEqual(rows["bad.example"]["high_rate"], "0.0")
        self.assertEqual(rows["good.org"]["high_rate"], "1.0")
        self.assertTrue(os.path.isfile(os.path.join(self.out_dir, "by_topic.csv")))

    def test_rule_a_downweights_after_n_days(self):
        s = self.run_loop()
        self.assertEqual(s["downweighted_domains"], ["bad.example"])
        with mock.patch.dict(os.environ, {"DOMAIN_TILT_PATH": self.tilt_path}):
            self.assertIn("bad.example", dprior.load_tilted_domains())

    def test_rule_a_needs_n_days(self):
        with mock.patch.dict(os.environ, {"TILT_DAYS": "4"}):
            s = self.run_loop()
        self.assertEqual(s["downweighted_domains"], [])

    def test_rule_b_crnh_only(self):
        rec = [receipt("900", "x https://crnh.example/a", None, "CURRENTLY_RATED_NOT_HELPFUL"),
               receipt("901", "x https://crnh.example/b", None, "CURRENTLY_RATED_NOT_HELPFUL")]
        with open(self.receipts_path, "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        s = self.run_loop()
        self.assertEqual(s["downweighted_domains"], ["crnh.example"])


class TestStopConditions(LoopFixture):
    def test_low_share_stop(self):
        with mock.patch.dict(os.environ, {"STOP_LOW_MIN_EVALUATED": "9"}):
            s = self.run_loop()
        self.assertTrue(any(x.startswith("STOP 3") for x in s["stop"]), s["stop"])

    def test_rejected_today_stop(self):
        st = quota.QuotaState()
        for i in range(3):
            quota.record_rejection(st, f"p{i}", 429, "rate_limited", now=datetime(2026, 12, 14, tzinfo=UTC))
        quota.save(st, self.state_path)
        s = self.run_loop(today="2026-12-14")
        self.assertTrue(any(x.startswith("STOP 1") for x in s["stop"]))

    def test_crnh_stop(self):
        rec = [receipt(str(i), "x https://a.example/", None, "CURRENTLY_RATED_NOT_HELPFUL") for i in range(3)]
        with open(self.receipts_path, "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        s = self.run_loop()
        self.assertTrue(any(x.startswith("STOP 2") for x in s["stop"]))


if __name__ == "__main__":
    unittest.main()
