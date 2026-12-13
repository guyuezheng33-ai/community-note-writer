"""改造三：服务端拒绝不会被记成成功；记账、当日降速、连续 N 次停机。

全部离线：submit_note / _draft_candidates / _best_gated_candidate 用 mock，不调 xurl。
"""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from note_writer import gate as gate_mod
from ops import quota, submit_guard

RATE_429 = '{"title":"Too Many Requests","detail":"Too Many Requests","type":"about:blank","status":429}'
QUOTA_429 = '{"title":"Too Many Requests","detail":"You have exceeded the daily limit of notes","status":429}'
AUTH_401 = '{"title":"Unauthorized","detail":"Unauthorized","status":401}'
FORBID_403 = '{"title":"Forbidden","detail":"You are not permitted to perform this action.","status":403}'
DUP_409 = '{"title":"Conflict","detail":"This user already has a note on this post","status":409}'


def _cpe(stdout: str):
    return subprocess.CalledProcessError(1, ["xurl"], output=stdout, stderr="")


class TestClassify(unittest.TestCase):
    def test_kinds(self):
        cases = {
            RATE_429: ("rate_limited", 429), QUOTA_429: ("quota", 429), AUTH_401: ("auth", 401),
            FORBID_403: ("auth", 403), DUP_409: ("duplicate", 409),
            '{"status":400,"detail":"invalid text"}': ("client", 400),
            "HTTP/1.1 503 Service Unavailable": ("server", 503),
            "connection reset by peer": ("unknown", None),
            "rate limit exceeded, slow down": ("rate_limited", 429),
            '{"title":"UsageCapExceeded","status":429}': ("quota", 429),
        }
        for text, want in cases.items():
            r = submit_guard.classify(text)
            self.assertEqual((r.kind, r.status), want, text)

    def test_missing_note_id_is_rejection_not_success(self):
        with self.assertRaises(submit_guard.SubmitRejected) as cm:
            submit_guard.note_id_or_raise({"errors": [{"message": "Too Many Requests", "status": 429}]})
        self.assertEqual(submit_guard.classify(cm.exception.detail).status, 429)
        self.assertEqual(submit_guard.note_id_or_raise({"data": {"id": "123"}}), "123")


class WorkerFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = quota.QuotaState()
        self.sleeps: list[float] = []
        self.env = mock.patch.dict(os.environ, {"DAILY_NOTE_CAP": "15",
                                                "SUBMIT_MAX_CONSECUTIVE_REJECTIONS": "3",
                                                "SUBMIT_COOLDOWN_SECONDS": "60"})
        self.env.start()
        self.ctx = {"run_id": "t", "log_path": os.path.join(self.tmp.name, "e.jsonl"),
                    "state": self.state, "lock": threading.Lock(), "candidates": 1,
                    "allow_submit": True, "url_gate_mode": "admission",
                    "state_path": os.path.join(self.tmp.name, "state.json"), "persist": True,
                    "sleep": self.sleeps.append}

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_worker(self, post_id: str, submit_effect):
        note = SimpleNamespace(note_text="x https://a.example", post_id=post_id,
                               is_media_note=False)
        draft = mock.Mock(return_value=([note], None))
        # 这条帖带 1 个 note request：本文件测的是「提交/拒绝怎么记账」，
        # 不该被 0-request 子弹保护（_zero_request_guard）提前拦掉。
        post_ctx = SimpleNamespace(
            post=SimpleNamespace(post_id=post_id, engagement=None),
            note_request_suggestions=[{"suggestion_id": "s1", "suggestion": "needs context"}])
        with mock.patch.object(main_mod, "_draft_candidates", draft), \
             mock.patch.object(main_mod, "_best_gated_candidate",
                               return_value=(note, gate_mod.GateResult(True, "passed", claim_opinion_score=0.1))), \
             mock.patch.object(main_mod, "submit_note", side_effect=submit_effect), \
             mock.patch.object(main_mod, "_log"):
            out = main_mod._worker(post_ctx, dry_run=False, test_mode=False, ctx=self.ctx)
        return out, draft.call_count


class TestRejectionAccounting(WorkerFixture):
    def test_429_is_not_counted_as_submission(self):
        out, _ = self.run_worker("p1", _cpe(RATE_429))
        day = quota.utc_day()
        self.assertEqual(out, ("rejected", "rate_limited:429"))
        self.assertNotIn("p1", self.state.seen)
        self.assertEqual(quota.daily_count(self.state, day), 0)
        rej = self.state.rejections[day][0]
        self.assertEqual((rej["post_id"], rej["status"], rej["kind"]), ("p1", 429, "rate_limited"))
        self.assertRegex(rej["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        # 当日降速：剩余 15 -> 7，并冷却 60s
        self.assertEqual(self.state.day_caps[day], 7)
        self.assertEqual(self.sleeps, [60.0])
        # 已落盘
        self.assertEqual(quota.load(self.ctx["state_path"]).rejections[day][0]["status"], 429)

    def test_exit0_error_body_is_rejection(self):
        out, _ = self.run_worker("p1", [{"errors": [{"message": "Forbidden", "status": 403}]}])
        self.assertEqual(out[0], "rejected")
        self.assertNotIn("p1", self.state.seen)

    def test_quota_rejection_tightens_cap_and_blocks_before_drafting(self):
        self.run_worker("ok1", [{"data": {"id": "n1"}}])
        out, _ = self.run_worker("p2", _cpe(QUOTA_429))
        self.assertEqual(out, ("rejected", "quota:429"))
        day = quota.utc_day()
        self.assertEqual(quota.today_cap(self.state, day), 1)
        out3, drafts = self.run_worker("p3", [{"data": {"id": "n3"}}])
        self.assertEqual(out3[0], "blocked")
        self.assertIn("server_cap_reached", out3[1])
        self.assertEqual(drafts, 0, "must not spend LLM calls after the server said the quota is used")

    def test_consecutive_rejections_halt_the_day(self):
        for pid in ("a", "b"):
            self.assertEqual(self.run_worker(pid, _cpe('{"status":500}'))[0][0], "rejected")
        self.assertNotIn("halt_reason", self.ctx)
        out, _ = self.run_worker("c", _cpe('{"status":500}'))
        self.assertEqual(out[0], "rejected")
        self.assertIn("HALT rejections: 3 consecutive", self.ctx["halt_reason"])
        out4, drafts = self.run_worker("d", [{"data": {"id": "n4"}}])
        self.assertEqual(out4[0], "halted")
        self.assertEqual(drafts, 0)
        self.assertIn(quota.utc_day(), quota.load(self.ctx["state_path"]).halts)

    def test_auth_halts_immediately(self):
        self.run_worker("a", _cpe(AUTH_401))
        self.assertIn("HALT auth", self.ctx["halt_reason"])

    def test_success_resets_streak(self):
        self.run_worker("a", _cpe('{"status":500}'))
        self.run_worker("b", _cpe('{"status":500}'))
        self.run_worker("ok", [{"data": {"id": "n"}}])
        self.run_worker("c", _cpe('{"status":500}'))
        self.assertEqual(self.state.reject_streak[quota.utc_day()], 1)
        self.assertNotIn("halt_reason", self.ctx)

    def test_duplicate_marks_seen_and_does_not_count(self):
        out, _ = self.run_worker("dup", _cpe(DUP_409))
        self.assertEqual(out[0], "rejected")
        self.assertIn("dup", self.state.seen)
        self.assertEqual(self.state.reject_streak.get(quota.utc_day(), 0), 0)


class TestHaltedDaySkipsEverything(unittest.TestCase):
    def test_main_does_not_fetch_on_halted_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp, lp = os.path.join(tmp, "state.json"), os.path.join(tmp, "e.jsonl")
            st = quota.QuotaState()
            quota.halt_day(st, quota.utc_day(), "HALT auth: test", "auth", 401)
            quota.save(st, sp)
            with mock.patch.dict(os.environ, {"OPS_STATE_PATH": sp, "OPS_LOG_PATH": lp}), \
                 mock.patch.object(main_mod, "get_posts_eligible_for_notes") as fetch, \
                 mock.patch("builtins.print"):
                main_mod.main(num_posts=1, dry_run=False, test_mode=True, sync_seen=False)
            fetch.assert_not_called()
            self.assertFalse(os.path.exists(sp + ".lock"), "run lock must be released")

    def test_resume_flag_clears_halt(self):
        st = quota.QuotaState()
        day = "2026-12-20"
        quota.halt_day(st, day, "x", "server", 500, now=datetime(2026, 12, 20, tzinfo=UTC))
        st.reject_streak[day] = 3
        self.assertIsNotNone(quota.clear_halt(st, day))
        self.assertEqual(st.reject_streak[day], 0)
        self.assertTrue(quota.can_submit(st, "p", now=datetime(2026, 12, 20, 5, tzinfo=UTC))[0])


class TestStateRoundTrip(unittest.TestCase):
    def test_new_fields_persist(self):
        st = quota.QuotaState()
        quota.record_rejection(st, "p", 429, "rate_limited", "x")
        quota.tighten_day_cap(st, quota.utc_day(), 4)
        quota.tighten_day_cap(st, quota.utc_day(), 9)  # 只收紧不放大
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.json")
            quota.save(st, p)
            back = quota.load(p)
        self.assertEqual(back.day_caps[quota.utc_day()], 4)
        self.assertEqual(back.rejections[quota.utc_day()][0]["kind"], "rate_limited")

    def test_old_state_file_still_loads(self):
        back = quota.QuotaState.from_dict({"days": {"2026-12-04": ["a"]}, "seen": ["a"]})
        self.assertEqual((back.day_caps, back.halts, back.test_days), ({}, {}, {}))


if __name__ == "__main__":
    unittest.main()
