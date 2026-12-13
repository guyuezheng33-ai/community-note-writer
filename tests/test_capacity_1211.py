"""2026-12-11 产能校准：覆盖度 Top-K 与 LLM 单次超时上限。

背景（当天真实 live 首批）：7 帖只产出 1 条 note，旧逻辑把 K 直接设成剩余配额，
等于假设一帖产一条，cap=20 的一天只跑 20 帖就收工。这里锁住新逻辑的边界，
确保默认值（未设 env）与旧行为逐字一致。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from note_writer import llm_util


class CoverageKTest(unittest.TestCase):
    def test_default_is_identity(self):
        """未设 EXPECTED_POST_HIT_RATE 时，K 必须等于剩余配额（旧行为）。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EXPECTED_POST_HIT_RATE", None)
            self.assertEqual(main_mod.coverage_k(20, available=100), 20)
            self.assertEqual(main_mod.coverage_k(1, available=100), 1)

    def test_hit_rate_expands_candidates(self):
        # 2026-12-13：单页 max_results 仍 ≤100（超出 400），但分页后总量上限是
        # FEED_TOTAL_MAX=300；K 只决定处理多少帖，单页切分在取帖函数内部完成。
        with mock.patch.dict(os.environ, {"EXPECTED_POST_HIT_RATE": "0.15"}):
            self.assertEqual(main_mod.coverage_k(20, available=1000), 134)
            self.assertEqual(main_mod.coverage_k(10, available=1000), 67)

    def test_bounded_by_available_and_ceiling(self):
        with mock.patch.dict(os.environ, {"EXPECTED_POST_HIT_RATE": "0.1",
                                          "MAX_FEED_POSTS": "120"}):
            # MAX_FEED_POSTS 是总取帖上限，不得超过 FEED_TOTAL_MAX
            self.assertEqual(main_mod.coverage_k(20, available=1000), 120)
            self.assertEqual(main_mod.coverage_k(20, available=40), 40)

    def test_no_quota_no_work(self):
        with mock.patch.dict(os.environ, {"EXPECTED_POST_HIT_RATE": "0.15"}):
            self.assertEqual(main_mod.coverage_k(0, available=999), 0)

    def test_hit_rate_floor_prevents_runaway(self):
        """>1 或极小值都要夹紧，且最终仍受总取帖上限约束。"""
        with mock.patch.dict(os.environ, {"EXPECTED_POST_HIT_RATE": "0.01"}):
            self.assertEqual(main_mod.coverage_k(20, available=5000), 300)
        with mock.patch.dict(os.environ, {"EXPECTED_POST_HIT_RATE": "3"}):
            self.assertEqual(main_mod.coverage_k(20, available=5000), 20)

    def test_feed_target_clamped_to_api_max(self):
        """feed_target 不得越过 FEED_TOTAL_MAX；单页 100 由取帖函数内部切分。"""
        with mock.patch.dict(os.environ, {"EXPECTED_YIELD": "0.15",
                                          "MAX_FEED_POSTS": "500"}):
            self.assertEqual(main_mod.feed_target(20, 0.15), 134)
        with mock.patch.dict(os.environ, {"EXPECTED_YIELD": "0.5"}):
            self.assertEqual(main_mod.feed_target(20, 0.5), 40)


class LlmTimeoutTest(unittest.TestCase):
    def test_default_is_120(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LLM_TIMEOUT_SEC", None)
            self.assertEqual(llm_util._llm_timeout(), 120)

    def test_env_override_and_garbage(self):
        with mock.patch.dict(os.environ, {"LLM_TIMEOUT_SEC": "300"}):
            self.assertEqual(llm_util._llm_timeout(), 300)
        with mock.patch.dict(os.environ, {"LLM_TIMEOUT_SEC": "abc"}):
            self.assertEqual(llm_util._llm_timeout(), 120)
        with mock.patch.dict(os.environ, {"LLM_TIMEOUT_SEC": "1"}):
            self.assertEqual(llm_util._llm_timeout(), 10)


if __name__ == "__main__":
    unittest.main()