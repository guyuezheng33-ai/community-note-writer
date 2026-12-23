"""2026-12-23：attempted 由"永久拉黑"改为带 TTL 的软黑名单。

实测动因：同一时段只有一个 400 帖的 feed，几轮拒答之后好帖被永久烧掉
（11:00 那轮 400 帖只剩 2 条候选）。检索通道刚改过，旧帖应有第二次机会。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from ops import quota


class AttemptedTtlTest(unittest.TestCase):
    def test_recent_attempt_blocks(self):
        st = quota.QuotaState()
        quota.mark_attempted(st, "p1")
        self.assertIn("p1", quota.attempted_active(st, ttl_hours=12))

    def test_old_attempt_expires(self):
        st = quota.QuotaState()
        quota.mark_attempted(st, "p1")
        st.attempted_at["p1"] = (datetime.now(UTC) - timedelta(hours=13)).isoformat()
        self.assertNotIn("p1", quota.attempted_active(st, ttl_hours=12))

    def test_legacy_entry_without_timestamp_is_expired(self):
        st = quota.QuotaState()
        st.attempted.append("legacy")
        self.assertNotIn("legacy", quota.attempted_active(st, ttl_hours=12))

    def test_ttl_zero_keeps_permanent_behaviour(self):
        st = quota.QuotaState()
        quota.mark_attempted(st, "p1")
        self.assertIn("p1", quota.attempted_active(st, ttl_hours=0))

    def test_re_attempt_refreshes_timestamp(self):
        st = quota.QuotaState()
        quota.mark_attempted(st, "p1")
        st.attempted_at["p1"] = (datetime.now(UTC) - timedelta(hours=20)).isoformat()
        quota.mark_attempted(st, "p1")
        self.assertIn("p1", quota.attempted_active(st, ttl_hours=12))

    def test_seen_ids_never_become_attempted(self):
        st = quota.QuotaState(seen=["p1"])
        self.assertFalse(quota.mark_attempted(st, "p1"))
        self.assertEqual(st.attempted, [])

    def test_roundtrip_persists_timestamps(self):
        st = quota.QuotaState()
        quota.mark_attempted(st, "p1")
        again = quota.QuotaState.from_dict(st.to_dict())
        self.assertIn("p1", quota.attempted_active(again, ttl_hours=12))


if __name__ == "__main__":
    unittest.main()
