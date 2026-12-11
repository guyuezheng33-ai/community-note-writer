"""2026-12-11 真实事故回归：帖级饱和 403 曾被当成 auth，整天停机。

真实响应原文（xurl 输出，post 2131225417067397395）：
  {"detail":"Failed to create a note. The number of AI API notes on this post has
   reached limit.","status":403,"title":"Forbidden","type":"about:blank"}

后果：一条帖写满 → 判定 auth → halt_day → 当天剩余 10 帖全部 skipped，
其中一条 claim_score 0.93 的高分 note 被白白丢掉。计分期里这等于一天报废。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import quota, submit_guard

REAL_SATURATED = ('{\n  "detail":"Failed to create a note. The number of AI API notes '
                  'on this post has reached limit.",\n  "status":403,\n'
                  '  "title":"Forbidden",\n  "type":"about:blank"\n}')
REAL_AUTH_403 = '{"title":"Forbidden","detail":"You are not permitted to perform this action.","status":403}'


class ClassifyTest(unittest.TestCase):
    def test_real_post_saturation_payload_is_not_auth(self):
        rej = submit_guard.classify(REAL_SATURATED)
        self.assertEqual(rej.kind, "post_saturated")
        self.assertEqual(rej.status, 403)

    def test_genuine_permission_403_stays_auth(self):
        self.assertEqual(submit_guard.classify(REAL_AUTH_403).kind, "auth")

    def test_daily_quota_403_still_quota(self):
        detail = '{"title":"Forbidden","detail":"You have exceeded the daily limit of notes","status":403}'
        self.assertEqual(submit_guard.classify(detail).kind, "quota")

    def test_other_post_phrasings(self):
        detail = '{"detail":"This post has reached its limit of AI notes","status":403}'
        self.assertEqual(submit_guard.classify(detail).kind, "post_saturated")


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.state = quota.QuotaState()

    def test_saturation_does_not_halt_and_marks_seen(self):
        rej = submit_guard.classify(REAL_SATURATED)
        d = submit_guard.apply(self.state, "2131225417067397395", rej, cap=20)
        self.assertFalse(d.halted)
        self.assertTrue(d.mark_seen)
        self.assertIn("2131225417067397395", self.state.seen)
        day = quota.utc_day()
        self.assertNotIn(day, self.state.halts)
        self.assertEqual(quota.daily_count(self.state, day), 0)
        self.assertIsNone(d.new_day_cap)

    def test_many_saturations_never_halt(self):
        rej = submit_guard.classify(REAL_SATURATED)
        for i in range(5):
            d = submit_guard.apply(self.state, f"p{i}", rej, cap=20)
            self.assertFalse(d.halted, f"第 {i+1} 条饱和帖不应停机")
        self.assertNotIn(quota.utc_day(), self.state.halts)

    def test_saturation_does_not_break_auth_streak_semantics(self):
        """饱和帖不计数：夹在两次 auth 之间不打乱 auth 的停机判断。"""
        rej = submit_guard.classify(REAL_SATURATED)
        submit_guard.apply(self.state, "p_sat", rej, cap=20)
        auth = submit_guard.classify(REAL_AUTH_403)
        d = submit_guard.apply(self.state, "p_auth", auth, cap=20, now=None)
        self.assertTrue(d.halted, "真正的 403 权限问题仍须当天停机")


if __name__ == "__main__":
    unittest.main()