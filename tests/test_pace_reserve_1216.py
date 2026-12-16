"""2026-12-16：官方 AoE 周节奏线 + 质量储备（QUALITY_RESERVE）。

锁定：
1. AoE 周界：12-12 00:xx UTC 的提交不计入 W1（官方 W1 从 UTC 12-12 12:00 起）。
2. 节奏线：goal=35+buffer，提前 lookahead 天；周末前 emergency 小时全放开。
3. 储备：claim 达线 → 立刻提交；低于线且领先节奏 → 先储备；落后 → 立刻提交（旧行为）。
   第二版：上限 tight（limit×7 < goal，如 5/24h）时质量优先，只在周末补位窗口放开；
   本周已不可达时一律不交低分 note。
4. 轮末结算：落后时按 claim 从高到低补交；领先时丢弃并标记 attempted。
5. 服务端拒绝（含窗口 403）后不再补交；test-mode / 计分期外 / 开关关闭一律不储备。
6. 观测上限：额度 403 时的窗口计数 < .env 上限 → 按观测值排程；TTL 过期或之后成功则作废。
全部离线：submit_note / 起草 / 闸门全部 mock。
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from note_writer import gate as gate_mod
from ops import pace, quota, week_tally

W1 = week_tally.AOE_W1_START_UTC


def _sub_event(ts: datetime, i: int) -> dict:
    return {"run_id": "r", "stage": "submit", "decision": "submitted", "note_id": f"n{i}",
            "post_id": f"p{i}", "provider": "openweight", "model": "m", "test_mode": False,
            "ts": ts.timestamp()}


def _write_events(path: str, times: list[datetime]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(_sub_event(t, i)) + "\n" for i, t in enumerate(times))


class PaceEnv(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"ELIGIBILITY_BUFFER": "", "PACE_LOOKAHEAD_DAYS": "",
                                                "PACE_EMERGENCY_HOURS": "", "TIGHT_RESCUE_HOURS": ""})
        self.env.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.events = os.path.join(self.tmp.name, "events.jsonl")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class TestAoEPace(PaceEnv):
    def test_pre_noon_utc_dec12_not_in_week1(self):
        before = [datetime(2026, 12, 12, 0, 30, tzinfo=UTC)] * 5
        inside = [W1 + timedelta(hours=1 + i) for i in range(3)]
        _write_events(self.events, before + inside)
        p = pace.snapshot(self.events, now=W1 + timedelta(days=1))
        self.assertEqual((p.week, p.count), (1, 3))

    def test_required_line_and_deficit(self):
        _write_events(self.events, [W1 + timedelta(hours=i) for i in range(10)])
        now = W1 + timedelta(days=2)              # 2 天过去 + 1 天提前 = 3/7
        p = pace.snapshot(self.events, now=now)
        self.assertEqual(p.goal, 38)
        self.assertEqual(p.required(now), 17)     # ceil(38*3/7)=17
        self.assertEqual(p.deficit(0, now), 7)
        self.assertEqual(p.deficit(7, now), 0)

    def test_emergency_window_requires_full_goal(self):
        _write_events(self.events, [W1 + timedelta(hours=i) for i in range(30)])
        now = W1 + timedelta(days=6, hours=1)     # 剩 23h < 36h
        p = pace.snapshot(self.events, now=now)
        self.assertEqual(p.required(now), 38)
        self.assertEqual(p.deficit(0, now), 8)

    def test_outside_scoring_period_is_fail_open(self):
        p = pace.snapshot(self.events, now=W1 - timedelta(hours=1))
        self.assertIsNone(p.week)
        self.assertIsNone(p.required())
        self.assertIsNone(p.deficit(0))

    def test_deleted_notes_excluded_conservatively(self):
        times = [W1 + timedelta(hours=1 + i) for i in range(4)]
        _write_events(self.events, times)
        ledger = os.path.join(self.tmp.name, "outcome_ledger.jsonl")
        snap_ts = (W1 + timedelta(hours=10)).timestamp()
        with open(ledger, "w", encoding="utf-8") as fh:  # n1 已删除，n0/n2/n3 仍在
            fh.write(json.dumps({"ts": snap_ts, "n": 3,
                                 "notes": [{"id": "n0"}, {"id": "n2"}, {"id": "n3"}]}) + "\n")
        p = pace.snapshot(self.events, now=W1 + timedelta(hours=12))
        self.assertEqual(p.count, 3)
        self.assertEqual(p.count_all, 4)                       # 乐观口径同时可见
        self.assertIn("(4 if deleted notes count)", p.line(now=W1 + timedelta(hours=12)))
        self.assertEqual(pace.deleted_in_week(self.events, 1), ["n1"])
        with mock.patch.dict(os.environ, {"PACE_COUNT_DELETED": "true"}):
            self.assertEqual(pace.snapshot(self.events, now=W1 + timedelta(hours=12)).count, 4)

    def test_note_after_snapshot_is_not_treated_as_deleted(self):
        _write_events(self.events, [W1 + timedelta(hours=1), W1 + timedelta(hours=20)])
        ledger = os.path.join(self.tmp.name, "outcome_ledger.jsonl")
        with open(ledger, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": (W1 + timedelta(hours=10)).timestamp(), "n": 1,
                                 "notes": [{"id": "n0"}]}) + "\n")
        self.assertEqual(pace.deleted_in_week(self.events, 1), [])

    def test_unreachable_alert(self):
        _write_events(self.events, [W1 + timedelta(hours=i) for i in range(5)])
        now = W1 + timedelta(days=6, hours=12)    # 剩 12h，还差 30
        p = pace.snapshot(self.events, now=now)
        lines = pace.alert_lines(p, window_limit=10, window_remaining=2, now=now)
        self.assertTrue(lines and lines[0].startswith("ALERT WEEK_UNREACHABLE"), lines)
        self.assertNotIn("Still reachable", lines[0])

    def test_unreachable_alert_mentions_optimistic_count(self):
        _write_events(self.events, [W1 + timedelta(hours=1 + i) for i in range(30)])
        ledger = os.path.join(self.tmp.name, "outcome_ledger.jsonl")
        keep = [{"id": f"n{i}"} for i in range(8, 30)]          # n0..n7 已删：保守 22，乐观 30
        with open(ledger, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": (W1 + timedelta(days=3)).timestamp(), "notes": keep}) + "\n")
        now = W1 + timedelta(days=6, hours=12)                   # 剩 12h，上界 2+5=7
        p = pace.snapshot(self.events, now=now)
        lines = pace.alert_lines(p, window_limit=10, window_remaining=2, now=now)
        self.assertTrue(lines[0].startswith("ALERT WEEK_UNREACHABLE"), lines)
        self.assertIn("Still reachable if deleted notes count (needs 5)", lines[0])


class ReserveFixture(PaceEnv):
    def setUp(self):
        super().setUp()
        self.state = quota.QuotaState()
        self.now = W1 + timedelta(days=2)
        self.ctx = {"run_id": "t", "log_path": self.events, "state": self.state,
                    "lock": threading.Lock(), "candidates": 1, "allow_submit": True,
                    "url_gate_mode": "live", "state_path": os.path.join(self.tmp.name, "s.json"),
                    "persist": False, "reserve_on": True, "reserve_bar": 0.0, "reserve": [],
                    "run_submitted": 0, "run_cap": 0, "now": self.now,
                    "window_limit": 10, "window_remaining0": 10}

    def set_week(self, n: int, limit: int = 10, remaining: int = 10, now=None):
        """本周已交 n 条（均匀摊在周初），写作上限 limit/24h，当前窗口空位 remaining。"""
        if now is not None:
            self.now = now
            self.ctx["now"] = now
        _write_events(self.events, [W1 + timedelta(minutes=5 * i) for i in range(n)])
        # 节奏线用固定时刻计算（ctx["now"]），测试不随墙钟漂移
        self.ctx["pace"] = pace.snapshot(self.events, now=self.now)
        self.ctx["window_limit"] = limit
        self.ctx["window_remaining0"] = remaining

    def run_worker(self, pid: str, claim: float | None, submit_effect=None):
        note = SimpleNamespace(note_text=f"Fact for {pid}. https://www.reuters.com/{pid}", post_id=pid,
                               is_media_note=False, misleading_tags=[])
        g = gate_mod.GateResult(True, "passed", claim_opinion_score=claim, url_valid=True, char_count=40)
        post = SimpleNamespace(post=SimpleNamespace(post_id=pid, engagement=None, text="t"),
                               note_request_suggestions=[{"x": 1}], suggested_source_links_with_counts=[])
        effect = submit_effect if submit_effect is not None else [{"data": {"id": f"note-{pid}"}}]
        with mock.patch.object(main_mod, "_draft_candidates",
                               return_value=([note], SimpleNamespace(context_description="ctx"))), \
             mock.patch.object(main_mod, "_best_gated_candidate", return_value=(note, g)), \
             mock.patch.object(main_mod, "_apply_claim_rewrite", side_effect=lambda n, gg, *a: (n, gg)), \
             mock.patch.object(main_mod, "submit_note", side_effect=effect) as sub, \
             mock.patch.object(main_mod, "_log"), mock.patch("builtins.print"):
            out = main_mod._worker(post, dry_run=False, test_mode=False, ctx=self.ctx)
        return out, sub.call_count

    def flush(self, submit_effect=None):
        effect = submit_effect if submit_effect is not None else \
            [{"data": {"id": f"note-flush-{i}"}} for i in range(10)]
        with mock.patch.object(main_mod, "submit_note", side_effect=effect) as sub, \
             mock.patch.object(main_mod, "_log"), mock.patch("builtins.print"):
            outs = main_mod._flush_reserve(self.ctx, test_mode=False)
        return outs, sub.call_count


class TestReserveDecision(ReserveFixture):
    def test_high_claim_submits_even_when_ahead(self):
        self.set_week(30)                         # 远超节奏线 17
        out, calls = self.run_worker("a", 0.4)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_low_claim_held_when_ahead(self):
        self.set_week(30)
        out, calls = self.run_worker("b", -0.8)
        self.assertEqual((out[0], calls), ("reserved", 0))
        self.assertEqual(len(self.ctx["reserve"]), 1)
        self.assertNotIn("b", self.state.seen)

    def test_unknown_claim_held_when_ahead(self):
        self.set_week(30)
        out, _ = self.run_worker("u", None)
        self.assertEqual(out[0], "reserved")

    def test_low_claim_submits_when_behind(self):
        self.set_week(5)                          # 节奏线 17，落后 12
        out, calls = self.run_worker("c", -1.9)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_switch_off_restores_old_behaviour(self):
        self.set_week(30)
        self.ctx["reserve_on"] = False
        out, calls = self.run_worker("d", -1.0)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_outside_scoring_period_fail_open(self):
        self.ctx["pace"] = SimpleNamespace(week=None, deficit=lambda *a, **k: None)
        out, calls = self.run_worker("e", -1.0)
        self.assertEqual((out[0], calls), ("submitted", 1))


class TestTightLimitRegime(ReserveFixture):
    """负责人指出的缺陷：上限 5 条/24h 时一周最多 35 < 38，第一版永远判"落后"、储备从不生效。"""

    def test_tight_limit_quality_first_mode_holds_low_claim_midweek(self):
        # TIGHT_RESCUE_HOURS=36（质量优先）：第 2 天落后 12 也不交低分 note
        self.set_week(5, limit=5, remaining=5)
        with mock.patch.dict(os.environ, {"TIGHT_RESCUE_HOURS": "36"}):
            out, calls = self.run_worker("t1", -0.5)
        self.assertEqual((out[0], calls), ("reserved", 0))
        self.assertIn("tight limit 5/24h", out[1])

    def test_tight_default_is_volume_first_while_reachable(self):
        # 12-16 起默认数量优先：第 2 天差 30、上界 5+25=30，还够得着 → 低分 note 照交
        self.set_week(5, limit=5, remaining=5)
        out, calls = self.run_worker("t0", -0.5)
        self.assertEqual((out[0], calls), ("submitted", 1))
        self.assertEqual(pace.tight_rescue_hours(), 168.0)

    def test_tight_limit_high_claim_still_submits(self):
        self.set_week(5, limit=5, remaining=5)
        out, calls = self.run_worker("t2", 0.3)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_tight_limit_end_of_week_rescue_when_reachable(self):
        # 剩 30h（<36h），已交 30，差 5；上限 5/24h，现有空位 2 → 上界 2+6=8 ≥ 5 → 放开补位
        self.set_week(30, limit=5, remaining=2, now=W1 + timedelta(days=5, hours=18))
        out, calls = self.run_worker("t3", -0.9)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_tight_limit_end_of_week_lost_stays_quality_first(self):
        # 剩 30h，已交 20，差 15 > 上界 8 → 这周救不回，低分不交
        self.set_week(20, limit=5, remaining=2, now=W1 + timedelta(days=5, hours=18))
        out, calls = self.run_worker("t4", -0.9)
        self.assertEqual((out[0], calls), ("reserved", 0))
        self.assertIn("unreachable", out[1])

    def test_slack_limit_unreachable_week_is_quality_first(self):
        # 上限 10 但只剩 12h、还差 25：上界 0+5=5 < 25 → 不为救不回的周交低分 note
        self.set_week(10, limit=10, remaining=0, now=W1 + timedelta(days=6, hours=12))
        out, _ = self.run_worker("t5", -0.4)
        self.assertEqual(out[0], "reserved")

    def test_slack_limit_behind_releases_as_before(self):
        self.set_week(16, limit=10, remaining=4, now=W1 + timedelta(days=3, hours=20))
        out, calls = self.run_worker("t6", -1.2)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_unreachable_requires_both_counts(self):
        # 扣删稿口径已救不回（差 13 > 上界 8），但删稿若算数只差 7 → 不判死，周末窗口照常补位
        now = W1 + timedelta(days=5, hours=18)          # 剩 30h
        self.set_week(28, limit=5, remaining=2, now=now)
        ledger = os.path.join(self.tmp.name, "outcome_ledger.jsonl")
        keep = [{"id": f"n{i}"} for i in range(6, 28)]  # n0..n5 已删
        with open(ledger, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": (W1 + timedelta(days=1)).timestamp(), "notes": keep}) + "\n")
        self.ctx["pace"] = pace.snapshot(self.events, now=now)
        self.assertEqual((self.ctx["pace"].count, self.ctx["pace"].count_all), (22, 28))
        out, calls = self.run_worker("d1", -0.7)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_tight_rescue_hours_168_releases_whenever_reachable(self):
        # 负责人若选"资格周优先"：TIGHT_RESCUE_HOURS=168 → tight 下只要本周还够得着就放
        self.set_week(5, limit=5, remaining=5)          # 第 2 天，差 30，上界 5+25=30
        with mock.patch.dict(os.environ, {"TIGHT_RESCUE_HOURS": "168"}):
            out, calls = self.run_worker("t7", -0.5)
        self.assertEqual((out[0], calls), ("submitted", 1))

    def test_tight_rescue_hours_168_still_holds_when_unreachable(self):
        self.set_week(5, limit=5, remaining=0)          # 差 30 > 上界 0+25
        with mock.patch.dict(os.environ, {"TIGHT_RESCUE_HOURS": "168"}):
            out, _ = self.run_worker("t8", -0.5)
        self.assertEqual(out[0], "reserved")
        self.assertIn("unreachable", out[1])

    def test_tight_rescue_hours_does_not_change_slack(self):
        self.set_week(30, limit=10, remaining=10)       # slack 且领先：照旧储备
        with mock.patch.dict(os.environ, {"TIGHT_RESCUE_HOURS": "168"}):
            out, _ = self.run_worker("t9", -0.5)
        self.assertEqual(out[0], "reserved")


class TestRecentDecided(unittest.TestCase):
    def test_counts_crnh_among_newest_ten_decided_in_latest_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = os.path.join(tmp, "outcome_ledger.jsonl")
            old = {"ts": 100.0, "notes": [{"id": "5", "status": "crnh"}]}
            # 最新快照：id 越大越新；12 条已定论，最新 10 条（id 21..12）里 CRNH 3 条；
            # id 5 已翻回 pending、id 1/2 是更早的 CRNH（不在最新 10 条里）
            notes = [{"id": str(i), "status": "crh"} for i in range(12, 22)]
            for i in (21, 17, 12):
                notes[i - 12]["status"] = "crnh"
            notes += [{"id": "1", "status": "crnh"}, {"id": "2", "status": "crnh"},
                      {"id": "5", "status": "pending"}, {"id": "30", "status": "pending"}]
            with open(ledger, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(old) + "\n")
                fh.write(json.dumps({"ts": 200.0, "notes": notes}) + "\n")
            self.assertEqual(pace.recent_decided(ledger), (10, 3, 200.0))
            self.assertEqual(pace.recent_decided(ledger, k=5)[:2], (5, 2))

    def test_missing_ledger_is_zero(self):
        self.assertEqual(pace.recent_decided(os.path.join(tempfile.gettempdir(), "nope_ledger.jsonl")),
                         (0, 0, None))


class TestObservedLimit(unittest.TestCase):
    def _times(self, base: float, n: int, step_min: float = 30) -> list[float]:
        return [base + i * step_min * 60 for i in range(n)]

    def test_quota_403_at_count_5_lowers_limit(self):
        base = W1.timestamp()
        times = self._times(base, 5)
        rej_ts = base + 5 * 1800 + 60
        rejections = {"d": [{"ts": datetime.fromtimestamp(rej_ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "kind": "quota", "status": 403}]}
        with mock.patch.dict(os.environ, {"SERVER_WINDOW_LIMIT": "10", "OBSERVED_LIMIT_TTL_HOURS": ""}):
            self.assertEqual(pace.observed_limit(times, rejections, rej_ts + 3600), 5)
            self.assertEqual(pace.effective_limit(times, rejections, rej_ts + 3600), 5)
            # 24h 后观测过期，回到 .env 上限重新试探
            self.assertEqual(pace.effective_limit(times, rejections, rej_ts + 25 * 3600), 10)

    def test_success_above_observed_count_cancels_observation(self):
        base = W1.timestamp()
        rej_ts = base + 5 * 1800 + 60
        times = self._times(base, 5) + [rej_ts + 600]          # 被拒后又在计数 5 时成功
        rejections = {"d": [{"ts": datetime.fromtimestamp(rej_ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "kind": "quota"}]}
        with mock.patch.dict(os.environ, {"SERVER_WINDOW_LIMIT": "10"}):
            self.assertIsNone(pace.observed_limit(times, rejections, rej_ts + 3600))

    def test_non_quota_rejections_ignored(self):
        base = W1.timestamp()
        rejections = {"d": [{"ts": datetime.fromtimestamp(base + 7200, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "kind": "post_saturated"}]}
        self.assertIsNone(pace.observed_limit(self._times(base, 3), rejections, base + 9000))


class TestFlush(ReserveFixture):
    def test_flush_releases_best_first_until_caught_up(self):
        self.set_week(16)                         # 落后 1 条
        self.ctx["reserve_on"] = True
        # 人为放入 3 条储备（模拟领先时攒下的低分 note）
        for pid, claim in (("x", -1.5), ("y", -0.2), ("z", -0.9)):
            note = SimpleNamespace(note_text=f"n {pid} https://apnews.com/{pid}", post_id=pid,
                                   is_media_note=False, misleading_tags=[])
            g = gate_mod.GateResult(True, "passed", claim_opinion_score=claim)
            post = SimpleNamespace(post=SimpleNamespace(post_id=pid, engagement=None, text="t"),
                                   note_request_suggestions=[], suggested_source_links_with_counts=[])
            self.ctx["reserve"].append({"post": post, "note": note, "g": g, "lines": []})
        outs, calls = self.flush()
        self.assertEqual(calls, 1)
        self.assertEqual([o[0] for o in outs], ["submitted"])
        self.assertIn("y", self.state.seen)                    # claim 最高的先放
        self.assertEqual(sorted(self.state.attempted), ["x", "z"])  # 其余丢弃并标记
        self.assertEqual(self.ctx["reserve"], [])

    def test_flush_drops_all_when_ahead(self):
        self.set_week(30)
        note = SimpleNamespace(note_text="n https://apnews.com/q", post_id="q",
                               is_media_note=False, misleading_tags=[])
        post = SimpleNamespace(post=SimpleNamespace(post_id="q", engagement=None, text="t"),
                               note_request_suggestions=[], suggested_source_links_with_counts=[])
        self.ctx["reserve"].append({"post": post, "note": note,
                                    "g": gate_mod.GateResult(True, "passed", claim_opinion_score=-1.0),
                                    "lines": []})
        outs, calls = self.flush()
        self.assertEqual((outs, calls), ([], 0))
        self.assertIn("q", self.state.attempted)

    def test_flush_stops_after_server_halt(self):
        self.set_week(5)
        self.ctx["halt_reason"] = "window full"
        note = SimpleNamespace(note_text="n https://apnews.com/h", post_id="h",
                               is_media_note=False, misleading_tags=[])
        post = SimpleNamespace(post=SimpleNamespace(post_id="h", engagement=None, text="t"),
                               note_request_suggestions=[], suggested_source_links_with_counts=[])
        self.ctx["reserve"].append({"post": post, "note": note,
                                    "g": gate_mod.GateResult(True, "passed", claim_opinion_score=-1.0),
                                    "lines": []})
        outs, calls = self.flush()
        self.assertEqual((outs, calls), ([], 0))
        self.assertNotIn("h", self.state.attempted)   # 不标记：下一轮可重新起草


class TestMainWiring(unittest.TestCase):
    def test_reserve_disabled_in_test_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp, lp = os.path.join(tmp, "state.json"), os.path.join(tmp, "e.jsonl")
            seen_ctx = {}

            def fake_worker(p, dry, tm, ctx):
                seen_ctx.update(ctx)
                return ("skip", "NOT ENOUGH EVIDENCE")

            post = SimpleNamespace(post=SimpleNamespace(post_id="p1", created_at=datetime.now(UTC),
                                                         engagement=None, media=[], text="t", author_id="a"),
                                   note_request_suggestions=[{"x": 1}],
                                   suggested_source_links_with_counts=[])
            with mock.patch.dict(os.environ, {"OPS_STATE_PATH": sp, "OPS_LOG_PATH": lp,
                                              "QUALITY_RESERVE": "true", "MAX_POST_AGE_HOURS": "0"}), \
                 mock.patch.object(main_mod, "get_posts_eligible_for_notes", return_value=[post]), \
                 mock.patch.object(main_mod.post_filters, "apply_all", side_effect=lambda ps: (ps, {}, ps)), \
                 mock.patch.object(main_mod, "_worker", side_effect=fake_worker), \
                 mock.patch("builtins.print"):
                main_mod.main(dry_run=False, test_mode=True, sync_seen=False)
            self.assertIs(seen_ctx.get("reserve_on"), False)


if __name__ == "__main__":
    unittest.main()
