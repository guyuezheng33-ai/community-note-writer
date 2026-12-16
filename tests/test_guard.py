"""§4 每日守护：断线报警（带原因分类）、周进度表、计分期 test-mode 报警。"""
import os
import sys
import unittest
from datetime import UTC, date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import eligibility, guard, quota


def ts(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=9, tzinfo=UTC).timestamp()


def sub(day, decision, reason=None):
    return {"stage": "submit", "decision": decision, "reason": reason, "ts": ts(day), "post_id": "p"}


def run(day, decision, **kw):
    return {"stage": "run", "decision": decision, "ts": ts(day), "post_id": "-", **kw}


class TestZeroSubmitAlert(unittest.TestCase):
    def setUp(self):
        self.st = quota.QuotaState(days={"2026-12-12": ["a", "b"]})

    def test_alert_after_two_days_with_causes(self):
        events = [run("2026-12-13", "empty_feed", posts_fetched=0),
                  sub("2026-12-14", "gated", "URL check failed"), sub("2026-12-14", "gated", "grounding gate")]
        lines = guard.alert_lines(self.st, events, today=date(2026, 12, 14), test_mode=False)
        alert = [x for x in lines if x.startswith("ALERT ZERO_SUBMIT")]
        self.assertEqual(len(alert), 1)
        self.assertIn("2 consecutive day(s)", alert[0])
        self.assertIn("FEED_EMPTY=1", alert[0])
        self.assertIn("ALL_GATED=1", alert[0])

    def test_no_alert_after_one_day(self):
        lines = guard.alert_lines(self.st, [], today=date(2026, 12, 13), test_mode=False)
        self.assertFalse([x for x in lines if x.startswith("ALERT ZERO_SUBMIT")])

    def test_not_run_and_refused_and_error_causes(self):
        events = [sub("2026-12-14", "skip", "NOT ENOUGH EVIDENCE"), sub("2026-12-14", "skip", "NO NOTE NEEDED"),
                  sub("2026-12-15", "skip", "Error making request: 400"),
                  sub("2026-12-16", "rejected", "429")]
        lines = guard.alert_lines(self.st, events, today=date(2026, 12, 16), test_mode=False)
        a = next(x for x in lines if x.startswith("ALERT ZERO_SUBMIT"))
        for cause in ("NOT_RUN=1", "ALL_REFUSED=1", "LLM_ERROR=1", "SUBMIT_REJECTED=1"):
            self.assertIn(cause, a)

    def test_test_mode_submissions_do_not_count_in_scoring_period(self):
        st = quota.QuotaState(days={"2026-12-13": ["a"], "2026-12-14": ["b"]},
                              test_days={"2026-12-13": ["a"], "2026-12-14": ["b"]})
        events = [sub("2026-12-13", "submitted"), sub("2026-12-14", "submitted")]
        lines = guard.alert_lines(st, events, today=date(2026, 12, 14), test_mode=True)
        self.assertTrue(any(x.startswith("ALERT TEST_MODE_IN_SCORING_PERIOD") for x in lines))
        a = next(x for x in lines if x.startswith("ALERT ZERO_SUBMIT"))
        self.assertIn("TEST_MODE_ONLY=2", a)

    def test_feed_pause_risk(self):
        st = quota.QuotaState(days={"2026-12-01": ["a"]})
        lines = guard.alert_lines(st, [], today=date(2026, 12, 10), test_mode=True)
        a = next(x for x in lines if x.startswith("ALERT FEED_PAUSE_RISK"))
        self.assertIn("9 consecutive", a)
        self.assertIn("5 day(s) left", a)

    def test_halted_today_alert(self):
        st = quota.QuotaState()
        quota.halt_day(st, "2026-12-14", "HALT auth: x", "auth", 401)
        lines = guard.alert_lines(st, [], today=date(2026, 12, 14), test_mode=False)
        self.assertTrue(lines[0].startswith("ALERT HALTED_TODAY: HALT auth"))


class TestWeekLines(unittest.TestCase):
    def test_current_week_math(self):
        # week 1 = 12-12..12-18；今天 12-15（含今天还剩 4 天），已交 40 条 live。
        # 2026-12-11 起周线由 100 改为 35（官方邮件 + 官网一致），故 gap = 35-40 < 0，
        # 本周已达标，need 按 0 显示。
        st = quota.QuotaState(days={"2026-12-12": ["x"] * 15, "2026-12-13": ["y"] * 15,
                                    "2026-12-14": ["z"] * 10})
        line = guard.week_lines(st, today=date(2026, 12, 15), cap=15)[0]
        self.assertEqual(line.split(" · ")[:4],
                         ["WEEK 1/8", "40/35", "gap 0", "4 day(s) left incl. today"])

    def test_unreachable_flag(self):
        # 12-12 只交 2 条，今天 12-17（还剩 2 天），目标 35 → 还差 33，每天需 17 条，
        # 而 cap=15 < 17，故标记 UNREACHABLE。
        # 2026-12-16：窗口模式下 limit 取滚动窗口上限（默认 10），要验日历日语义必须显式关闭。
        os.environ["WINDOW_QUOTA"] = "0"
        self.addCleanup(lambda: os.environ.pop("WINDOW_QUOTA", None))
        st = quota.QuotaState(days={"2026-12-12": ["x"] * 2})
        line = guard.week_lines(st, today=date(2026, 12, 17), cap=15)[0]
        self.assertIn("need 17/day", line)
        self.assertIn("UNREACHABLE at today's cap 15", line)

    def test_test_days_excluded_from_week(self):
        st = quota.QuotaState(days={"2026-12-12": ["x"] * 15}, test_days={"2026-12-12": ["x"] * 15})
        self.assertEqual(eligibility.weekly_progress(st, date(2026, 12, 12))[0]["count"], 0)

    def test_pre_scoring_line(self):
        line = guard.week_lines(quota.QuotaState(), today=date(2026, 12, 5))[0]
        self.assertIn("scoring starts 2026-12-12 (7 day(s) left)", line)


if __name__ == "__main__":
    unittest.main()
