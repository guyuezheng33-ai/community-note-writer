"""§4 幂等：同一 post 不重复提交，跨进程、跨天都成立。"""
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from note_writer import gate as gate_mod
from ops import quota


class TestCrossProcessCrossDay(unittest.TestCase):
    def test_seen_survives_reload_on_another_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "state.json")
            a = quota.QuotaState()
            ok, _ = quota.reserve(a, "post-1", now=datetime(2026, 12, 12, 10, tzinfo=UTC))
            self.assertTrue(ok)
            quota.commit(a, "post-1", now=datetime(2026, 12, 12, 10, tzinfo=UTC))
            quota.save(a, p)
            b = quota.load(p)  # 新进程
            quota.prune(b, today="2027-02-05")
            ok2, why = quota.reserve(b, "post-1", now=datetime(2027, 1, 20, tzinfo=UTC))
        self.assertFalse(ok2)
        self.assertEqual(why, "duplicate_post")

    def test_reserved_slots_count_toward_cap(self):
        st = quota.QuotaState()
        self.assertTrue(quota.reserve(st, "a", cap=1)[0])
        ok, why = quota.reserve(st, "b", cap=1)
        self.assertFalse(ok)
        self.assertTrue(why.startswith("daily_cap_reached"))

    def test_worker_persists_seen_immediately_after_submit(self):
        """进程在提交后崩溃也不会丢 seen：每次成功即落盘。"""
        with tempfile.TemporaryDirectory() as tmp:
            sp = os.path.join(tmp, "state.json")
            st = quota.QuotaState()
            ctx = {"run_id": "t", "log_path": os.path.join(tmp, "e.jsonl"), "state": st,
                   "lock": threading.Lock(), "candidates": 1, "allow_submit": True,
                   "state_path": sp, "persist": True}
            note = SimpleNamespace(note_text="x", post_id="p9")
            with mock.patch.object(main_mod, "_draft_candidates", return_value=([note], None)), \
                 mock.patch.object(main_mod, "_best_gated_candidate",
                                   return_value=(note, gate_mod.GateResult(True, "passed"))), \
                 mock.patch.object(main_mod, "submit_note", return_value={"data": {"id": "n9"}}), \
                 mock.patch.object(main_mod, "_log"):
                out = main_mod._worker(SimpleNamespace(post=SimpleNamespace(post_id="p9", engagement=None)),
                                       dry_run=False, test_mode=True, ctx=ctx)
            self.assertEqual(out[0], "submitted")
            on_disk = quota.load(sp)
            self.assertIn("p9", on_disk.seen)
            self.assertIn("p9", on_disk.test_days[quota.utc_day()])


class TestRunLock(unittest.TestCase):
    def test_second_process_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = os.path.join(tmp, "state.json")
            ok1, _ = quota.acquire_run_lock(sp)
            ok2, why = quota.acquire_run_lock(sp)
            self.assertTrue(ok1)
            self.assertFalse(ok2)
            self.assertIn("another run", why)
            quota.release_run_lock(sp)
            self.assertTrue(quota.acquire_run_lock(sp)[0])
            quota.release_run_lock(sp)

    def test_stale_lock_is_taken_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = os.path.join(tmp, "state.json")
            quota.acquire_run_lock(sp)
            old = time.time() - 7 * 3600
            os.utime(sp + ".lock", (old, old))
            self.assertTrue(quota.acquire_run_lock(sp)[0])
            quota.release_run_lock(sp)

    def test_main_refuses_when_locked(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = os.path.join(tmp, "state.json")
            quota.acquire_run_lock(sp)
            with mock.patch.dict(os.environ, {"OPS_STATE_PATH": sp, "OPS_LOG_PATH": os.path.join(tmp, "e.jsonl")}), \
                 mock.patch.object(main_mod, "get_posts_eligible_for_notes") as fetch, \
                 mock.patch("builtins.print") as pr:
                main_mod.main(num_posts=1, dry_run=False, test_mode=True, sync_seen=False)
            fetch.assert_not_called()
            printed = " ".join(str(a) for c in pr.call_args_list for a in c.args)
            self.assertIn("ALERT RUN_LOCKED", printed)
            quota.release_run_lock(sp)


if __name__ == "__main__":
    unittest.main()
