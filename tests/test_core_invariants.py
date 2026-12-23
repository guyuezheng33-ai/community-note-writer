"""不变量测试：核心纯函数，固定输入 -> 已知输出。

覆盖三条最核心的判断链：
  1. gate.count_chars / screen_tone  -- 官方 1..280 字符与 HarassmentAbuse 预筛
  2. ops.quota                        -- 65/day 硬上限、跨天重置、幂等
  3. offline.backtest_selector.auc    -- 选贴器有效性判据的统计基元

不依赖网络、不读取 .env、不调用业务入口；只依赖标准库。
"""
import os
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer.gate import count_chars, screen_tone
from offline.backtest_selector import auc
from ops.quota import (
    QuotaState,
    can_submit,
    commit,
    effective_cap,
    merge_seen,
    record,
    release,
    reserve,
    weekly_counts,
)


class GateInvariants(unittest.TestCase):
    def test_count_chars_ignores_urls(self):
        # 2026-12-23 API 原文：urls count as a single character，所以每条 URL 记 1。
        self.assertEqual(count_chars("x https://example.com"), 2)
        self.assertEqual(count_chars("x http://a.b/c?d=1"), 2)
        self.assertEqual(count_chars("a" * 280), 280)
        self.assertEqual(count_chars("a" * 281), 281)
        # 边界：279 字 + 1 条 URL = 280 通过；280 字 + 1 条 URL = 281 必须被拦。
        self.assertEqual(count_chars("a" * 279 + " https://example.com"), 280)
        self.assertEqual(count_chars("a" * 280 + " https://example.com"), 281)

    def test_screen_tone_known_values(self):
        # 明确辱骂必须拦截；弱信号只警告、不拦（避免误杀 CRH 机会）。
        blocked = screen_tone("You are an idiot.")
        self.assertFalse(blocked.ok)
        self.assertIn("abusive language", blocked.reason)

        warned = screen_tone("WOW!!! @someone")
        self.assertTrue(warned.ok)
        self.assertIn("contains @mention", warned.warnings)
        self.assertIn("excessive exclamation marks", warned.warnings)


class QuotaInvariants(unittest.TestCase):
    def test_daily_cap_duplicate_and_cross_day(self):
        d1 = datetime(2026, 1, 1, tzinfo=UTC)
        d2 = datetime(2026, 1, 2, tzinfo=UTC)
        state = QuotaState()
        self.assertEqual(can_submit(state, "p1", d1, cap=2), (True, "ok"))
        record(state, "p1", d1)
        self.assertEqual(can_submit(state, "p1", d1, cap=2), (False, "duplicate_post"))
        self.assertEqual(can_submit(state, "p2", d1, cap=2), (True, "ok"))
        record(state, "p2", d1)
        self.assertEqual(can_submit(state, "p3", d1, cap=2), (False, "daily_cap_reached:2/2"))
        # 新的一天重置计数，但 seen 仍然去重。
        self.assertEqual(can_submit(state, "p3", d2, cap=2), (True, "ok"))
        self.assertEqual(can_submit(state, "p1", d2, cap=2), (False, "duplicate_post"))

    def test_hard_cap_and_reservation_lifecycle(self):
        self.assertEqual(effective_cap(999), 65)
        self.assertEqual(effective_cap(10), 10)
        state = QuotaState()
        self.assertEqual(reserve(state, "p1", cap=1), (True, "ok"))
        self.assertEqual(reserve(state, "p1", cap=1), (False, "already_in_flight"))
        release(state, "p1")
        self.assertEqual(reserve(state, "p1", cap=1), (True, "ok"))
        commit(state, "p1")
        self.assertEqual(state.seen, ["p1"])
        self.assertEqual(state.reserved, [])


class StatInvariants(unittest.TestCase):
    def test_auc_known_values(self):
        self.assertAlmostEqual(auc([(0.1, 0), (0.2, 1), (0.3, 0), (0.4, 1)]), 0.75)
        self.assertAlmostEqual(auc([(0.5, 0), (0.5, 1)]), 0.5)
        self.assertIsNone(auc([(0.1, 0), (0.2, 0)]))


class ReportInvariants(unittest.TestCase):
    def test_render_report_deterministic_and_honest(self):
        from collections import Counter

        from report.render import render_report_html, render_run_report
        stats = {"events": 3, "input_tokens": 10, "output_tokens": 5,
                 "mean_latency_ms": None, "unit_prices_configured": False,
                 "estimated_cost_usd": None}
        meta = {"run_id": "r", "fetched_utc": "t", "log_path": "p"}
        a = render_run_report(stats, Counter({"gated": 2}), meta)
        b = render_run_report(stats, Counter({"gated": 2}), meta)
        self.assertEqual(a, b)
        self.assertIn("- gated: 2", a)
        self.assertIn("NOT QUOTED", a)
        self.assertNotIn("$", a)
        self.assertIn("&lt;", render_report_html("<x>"))

    def test_render_snapshots_fingerprint(self):
        from report.render import render_snapshots
        s = {"file": "notes.zip", "sha256": "abc123", "size_bytes": 42}
        block = render_snapshots([s])
        self.assertIn("abc123", block)
        self.assertIn("notes.zip", block)
        self.assertIn("none recorded", render_snapshots([]))


class OpsInvariants(unittest.TestCase):
    def test_merge_seen_dedups_and_ignores_blank(self):
        state = QuotaState()
        self.assertEqual(merge_seen(state, ["p1", "p2", "p1", "", "p3"]), 3)
        self.assertEqual(state.seen, ["p1", "p2", "p3"])
        self.assertEqual(merge_seen(state, ["p1", "p2"]), 0)

    def test_weekly_counts_iso_weeks(self):
        state = QuotaState(days={"2026-01-01": ["a", "b"], "2026-01-02": ["c"],
                                 "2026-01-08": ["d"]})
        w = weekly_counts(state)
        self.assertEqual(w["2026-W01"], 3)
        self.assertEqual(w["2026-W02"], 1)

    def test_usd_cost_never_invents_price(self):
        from ops import telemetry
        keys = ("NOTE_USD_PER_1K_INPUT", "NOTE_USD_PER_1K_OUTPUT")
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            self.assertIsNone(telemetry.usd_cost(100, 50))
            os.environ["NOTE_USD_PER_1K_INPUT"] = "1"
            self.assertIsNone(telemetry.usd_cost(100, 50))  # one price only
            os.environ["NOTE_USD_PER_1K_OUTPUT"] = "2"
            self.assertEqual(telemetry.usd_cost(1000, 1000), 3.0)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class CliInvariants(unittest.TestCase):
    def test_dispatch_forwards_verbatim(self):
        import cli
        calls = []
        rc = cli.dispatch(["run", "--num-posts", "8", "--dry-run"],
                          runner=lambda cmd: calls.append(cmd) or 0)
        self.assertEqual(rc, 0)
        self.assertTrue(calls[0][1].endswith("main.py"))
        self.assertEqual(calls[0][2:], ["--num-posts", "8", "--dry-run"])

    def test_digest_snapshot_deterministic(self):
        import hashlib
        import os
        import tempfile

        from offline.ingest import digest_snapshot
        with tempfile.TemporaryDirectory() as d:
            fp = os.path.join(d, "f.zip")
            with open(fp, "wb") as fh:
                fh.write(b"abc")
            s = digest_snapshot(fp)
            self.assertEqual(s["sha256"], hashlib.sha256(b"abc").hexdigest())
            self.assertEqual(s["size_bytes"], 3)
            self.assertEqual(s, digest_snapshot(fp))


class TableExportInvariants(unittest.TestCase):
    def test_export_tables_rows_match_source_and_deterministic(self):
        import csv
        import tempfile
        from pathlib import Path

        from offline.export_tables import export_tables
        signals = {
            "S1_domain_whitelist": {"b.com": {"n": 10, "crh": 3, "smoothed_rate": 0.3},
                                    "a.com": {"n": 100, "crh": 40, "smoothed_rate": 0.4}},
            "S2_topic_priors": {"x": {"crh": 1, "total": 5, "rate": 0.2}},
        }
        ratings = {"S5_rating_calibration": {
            "helpful_rate": {"n": 10, "mean": 0.6, "p25": 0.4, "median": 0.6, "p75": 0.8}}}
        with tempfile.TemporaryDirectory() as d:
            p = export_tables(signals, ratings, d)
            def body(path):
                with open(path, encoding="utf-8", newline="") as fh:
                    r = csv.reader(fh); next(r); return list(r)
            self.assertEqual(len(body(p["domain_whitelist"])), 2)
            self.assertEqual(len(body(p["topic_priors"])), 1)
            self.assertEqual(len(body(p["rating_calibration"])), 1)
            self.assertEqual(body(p["domain_whitelist"])[0],
                             ["a.com", "100", "40", "0.4"])
            # 确定性：同输入再次导出逐字节一致
            q = export_tables(signals, ratings, Path(d) / "again")
            for k in p:
                self.assertEqual(Path(p[k]).read_bytes(), Path(q[k]).read_bytes())

    def test_export_rejects_missing_fields(self):
        from offline.export_tables import domain_rows
        with self.assertRaises(ValueError):
            domain_rows({"S1_domain_whitelist": {"x.com": {"n": 1, "crh": 0}}})

    def test_historical_baselines_real_evidence_shape(self):
        import json

        from offline.historical_baselines import OUT, _percentile
        d = json.loads(OUT.read_text(encoding="utf-8"))
        # 四组对照都在，且样本量自洽、边界声明保留
        self.assertEqual(d["time_to_crh_days"]["n"], d["scale"]["m_crh_notes"])
        self.assertEqual(d["scale"]["m_notes"],
                         d["media_crh_rate"]["1"]["n"] + d["media_crh_rate"]["0"]["n"])
        self.assertLessEqual(d["time_to_crh_days"]["p10"],
                             d["time_to_crh_days"]["median"])
        self.assertLessEqual(d["time_to_crh_days"]["median"],
                             d["time_to_crh_days"]["p90"])
        self.assertGreater(d["weekly_crh"]["mean"], 100)
        self.assertIn("不声称", d["boundary"])
        # 纯函数边界，空数据不编造
        self.assertIsNone(_percentile([], 0.5))

    def test_note_intercept_real_evidence_shape(self):
        import json

        from offline.note_intercept import OUT, intercept, rating_weight
        # 两代评分格式兼容，冲突评分不编造
        self.assertEqual(rating_weight({"helpfulnessLevel": "HELPFUL"}), 1.0)
        self.assertEqual(rating_weight({"helpfulnessLevel": "SOMEWHAT_HELPFUL"}), 0.5)
        self.assertEqual(rating_weight({"helpful": "1", "notHelpful": "0"}), 1.0)
        self.assertIsNone(rating_weight({"helpful": "1", "notHelpful": "1"}))
        self.assertIsNone(rating_weight({}))
        self.assertGreater(intercept(10, 10), 0)
        self.assertLess(intercept(0, 10), 0)
        # 真实证据：时间切分三段样本量自洽、边界声明保留
        d = json.loads(OUT.read_text(encoding="utf-8"))
        self.assertGreater(d["ratings_rows"], 200_000_000)
        self.assertGreater(d["notes_with_signal"], 100_000)
        for k in ("train", "holdout", "preferred"):
            self.assertGreater(d[k]["n"], 0)
            self.assertLessEqual(d[k]["ci"][0], d[k]["median"])
            self.assertLessEqual(d[k]["median"], d[k]["ci"][1])
        self.assertIn("非本产品计分期实测", d["boundary_note"])


if __name__ == "__main__":
    unittest.main()
