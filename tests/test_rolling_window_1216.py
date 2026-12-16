"""服务端额度 = 滚动 24h 窗口 10 条（2026-12-16 实测），不是 UTC 日历日。

三条证据（data/ops/events.jsonl，30 条 live 提交）：
- 三次 quota 类 403 发生时，前 24h 提交数都恰好是 10；
- 前 24h 计数 0..9 各成功 3 次，计数 >=10 时成功 0 次；
- 12-16 被拒时按 UTC 日历日当天只有 3 条（< 公式下限 5），日历日模型无法解释。

被修掉的 bug：每次 quota 403 都把 day_caps[当天] 收紧为"当时已成功条数"，
于是一开轮打满窗口 → 吃 403 → 当天剩余时间被整段锁死（12-16 只发 3 条，
WEEK 1 被误报 UNREACHABLE）。全部离线，不调 X。
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import eligibility, quota, rolling_window, submit_guard

DAY = "2026-12-16"
NOW = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
NOW_TS = NOW.timestamp()
HOUR = 3600.0
# 与真实 403 报文同构（submit_guard._STATUS_PATTERNS 从 "status":403 取码，
# _QUOTA_WORDS 命中 "daily limit"）。
QUOTA_403 = ('{"title":"Forbidden","detail":"You\'ve reached your daily limit '
             'for writing notes.","status":403}')


def _write_events(rows: list[dict]) -> str:
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    return path


class TestLoadSubmitTimes(unittest.TestCase):
    def test_only_live_submitted_events_count(self):
        path = _write_events([
            {"ts": NOW_TS - 1, "decision": "submitted"},
            {"ts": NOW_TS - 2, "decision": "submitted", "test_mode": True},
            {"ts": NOW_TS - 3, "decision": "rejected"},
            {"ts": NOW_TS - 4, "decision": "dry_run"},
            {"ts": NOW_TS - 5, "decision": "submitted"},
        ])
        try:
            times = rolling_window.load_submit_times(path)
        finally:
            os.unlink(path)
        self.assertEqual(times, [NOW_TS - 5, NOW_TS - 1])

    def test_missing_file_is_not_fatal(self):
        self.assertEqual(rolling_window.load_submit_times("no/such/file.jsonl"), [])

    def test_corrupt_line_skipped(self):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json\n")
            f.write(json.dumps({"ts": NOW_TS - 1, "decision": "submitted"}) + "\n")
        try:
            times = rolling_window.load_submit_times(path)
        finally:
            os.unlink(path)
        self.assertEqual(times, [NOW_TS - 1])


class TestWindowMath(unittest.TestCase):
    def setUp(self):
        self._old = {k: os.environ.get(k) for k in ("WINDOW_QUOTA", "SERVER_WINDOW_LIMIT",
                                                    "WINDOW_SAFETY")}
        os.environ["SERVER_WINDOW_LIMIT"] = "10"
        os.environ["WINDOW_SAFETY"] = "0"

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_count_is_rolling_not_calendar(self):
        # 今天只发了 3 条，但 24h 窗口内还有昨天 7 条 → 窗口已满 10。
        times = [NOW_TS - 20 * HOUR - i for i in range(7)] + [NOW_TS - i for i in range(3)]
        self.assertEqual(rolling_window.count_in_window(times, NOW_TS), 10)
        self.assertEqual(rolling_window.remaining(times, NOW_TS), 0)

    def test_slot_frees_as_old_posts_age_out(self):
        # 10 条在窗口内 → 0 剩余；最早一条滑出后立刻有 1 个名额。
        times = [NOW_TS - (23 * HOUR - i * 60) for i in range(10)]
        self.assertEqual(rolling_window.remaining(times, NOW_TS), 0)
        nxt = rolling_window.next_slot_at(times, NOW_TS)
        self.assertAlmostEqual(nxt, times[0] + 24 * HOUR, delta=1)
        later = times[0] + 24 * HOUR + 1
        self.assertEqual(rolling_window.remaining(times, later), 1)

    def test_safety_margin(self):
        os.environ["WINDOW_SAFETY"] = "2"
        times = [NOW_TS - i for i in range(9)]
        self.assertEqual(rolling_window.remaining(times, NOW_TS), 0)

    def test_next_slot_is_now_when_room(self):
        times = [NOW_TS - i for i in range(3)]
        self.assertEqual(rolling_window.next_slot_at(times, NOW_TS), NOW_TS)

    def test_enabled_flag_defaults_on(self):
        os.environ.pop("WINDOW_QUOTA", None)
        self.assertTrue(rolling_window.enabled())
        os.environ["WINDOW_QUOTA"] = "0"
        self.assertFalse(rolling_window.enabled())
        os.environ["WINDOW_QUOTA"] = "1"
        self.assertTrue(rolling_window.enabled())


class TestDayCapNotEnforcedInWindowMode(unittest.TestCase):
    def _state(self):
        # 12-16 的真实残留：发了 3 条就被 403 把当天上限钉在 3。
        st = quota.QuotaState(day_caps={DAY: 3})
        st.days[DAY] = ["p1", "p2", "p3"]
        st.seen = ["p1", "p2", "p3"]
        return st

    def test_calendar_mode_still_blocks(self):
        ok, why = quota.can_submit(self._state(), "p4", now=NOW)
        self.assertFalse(ok)
        self.assertTrue(why.startswith("server_cap_reached"), why)

    def test_window_mode_ignores_stale_day_cap(self):
        ok, why = quota.can_submit(self._state(), "p4", now=NOW, ignore_day_cap=True)
        self.assertTrue(ok, why)

    def test_reserve_honours_flag(self):
        st = self._state()
        self.assertFalse(quota.reserve(st, "p4", now=NOW)[0])
        self.assertTrue(quota.reserve(st, "p4", now=NOW, ignore_day_cap=True)[0])
        self.assertIn("p4", st.reserved)

    def test_today_cap_ignore_flag(self):
        st = self._state()
        self.assertEqual(quota.today_cap(st, DAY, cap=65), 3)
        self.assertEqual(quota.today_cap(st, DAY, cap=65, ignore_day_cap=True), 65)


class TestSubmitGuardQuotaInWindowMode(unittest.TestCase):
    def test_quota_403_does_not_lock_whole_day(self):
        st = quota.QuotaState(day_caps={})
        st.days[DAY] = ["p1", "p2", "p3"]
        rej = submit_guard.classify(QUOTA_403)
        self.assertEqual(rej.kind, "quota")
        d = submit_guard.apply(st, "p4", rej, now=NOW, window_mode=True)
        self.assertTrue(d.halted)                  # 本轮停
        self.assertIsNone(d.new_day_cap)           # 但不收紧日历日上限
        self.assertNotIn(DAY, st.day_caps)         # 不写 day_caps
        self.assertNotIn(DAY, st.halts)            # 不落当天 halt，下午还能跑
        self.assertIn("ROLLING 24h", d.halt_reason)

    def test_calendar_mode_keeps_old_lock_behaviour(self):
        st = quota.QuotaState(day_caps={})
        st.days[DAY] = ["p1", "p2", "p3"]
        rej = submit_guard.classify(QUOTA_403)
        d = submit_guard.apply(st, "p4", rej, now=NOW, window_mode=False)
        # 旧行为：把当天上限钉死在已成功数 3（不再是「发了就停」，是整日锁死）。
        self.assertEqual(st.day_caps.get(DAY), 3)
        self.assertEqual(d.new_day_cap, 3)
        self.assertFalse(d.halted)


class TestEligibilityLineUsesWindowLimit(unittest.TestCase):
    def setUp(self):
        self._old = {k: os.environ.get(k) for k in ("WINDOW_QUOTA", "SERVER_WINDOW_LIMIT")}

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_no_capped_21_in_window_mode(self):
        os.environ["WINDOW_QUOTA"] = "1"
        st = quota.QuotaState(day_caps={DAY: 3})
        st.days[DAY] = ["a", "b", "c"]
        line = eligibility.format_line(st, now=NOW)
        self.assertNotIn("CAPPED(21/week", line)
        self.assertIn("pace=", line)

    def test_calendar_mode_still_reports_capped(self):
        os.environ["WINDOW_QUOTA"] = "0"
        st = quota.QuotaState(day_caps={DAY: 3})
        st.days[DAY] = ["a", "b", "c"]
        line = eligibility.format_line(st, now=NOW)
        self.assertIn("CAPPED(21/week", line)


if __name__ == "__main__":
    unittest.main()
