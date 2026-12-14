"""main() 端到端烟测（全部 mock，不联网）：RUN SUMMARY 打印守护行、拒绝摘要、Done。"""
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from data_models import Post, PostWithContext
from note_writer import gate as gate_mod
from ops import quota


def _post(pid: str, n_sugg: int) -> PostWithContext:
    return PostWithContext(
        post=Post(post_id=pid, author_id="a", created_at=datetime.now(UTC), text="t", media=[]),
        note_request_suggestions=[{"suggestion": "x"}] * n_sugg)


class TestMainSummary(unittest.TestCase):
    def test_full_run_prints_guard_and_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp, lp = os.path.join(tmp, "state.json"), os.path.join(tmp, "e.jsonl")
            note = mock.Mock(note_text="X is not Y; it is Z. https://www.reuters.com/a", post_id="p1",
                             is_media_note=False)
            submits = [{"data": {"id": "n1"}},
                       main_mod.subprocess.CalledProcessError(
                           1, ["xurl"], output='{"title":"Too Many Requests","status":429}', stderr="")]
            env = {"OPS_STATE_PATH": sp, "OPS_LOG_PATH": lp, "DAILY_NOTE_CAP": "15",
                   "SUBMIT_COOLDOWN_SECONDS": "0", "MAX_POST_AGE_HOURS": "0", "EXPECTED_YIELD": "0.5"}
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(main_mod, "get_posts_eligible_for_notes",
                                   return_value=[_post("p1", 3), _post("p2", 2)]), \
                 mock.patch.object(main_mod, "_draft_candidates", return_value=([note], None)), \
                 mock.patch.object(main_mod, "_best_gated_candidate",
                                   return_value=(note, gate_mod.GateResult(True, "passed", claim_opinion_score=0.2))), \
                 mock.patch.object(main_mod, "submit_note", side_effect=submits), \
                 mock.patch("builtins.print") as pr:
                main_mod.main(dry_run=False, test_mode=False, sync_seen=False)
            out = "\n".join(" ".join(str(a) for a in c.args) for c in pr.call_args_list)
            st = quota.load(sp)
        self.assertIn("Model route: route=", out)
        self.assertIn("=== RUN SUMMARY ===", out)
        self.assertIn("submitted: 1", out)
        self.assertIn("rejected: 1", out)
        self.assertIn("server rejections: rate_limited=1", out)
        self.assertIn("WEEK", out)
        self.assertTrue(out.rstrip().endswith("Done."), out[-300:])
        self.assertEqual(len(st.seen), 1)
        self.assertEqual(len(st.rejections[quota.utc_day()]), 1)


if __name__ == "__main__":
    unittest.main()
