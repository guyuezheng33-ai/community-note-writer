"""事实接地闸门的固定输入 -> 已知输出测试。

只测纯逻辑，不发网络请求：grounding 在 URL 校验之前执行，失败即早退，
所以下面这条 gate 集成测试不会触发 HTTP。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer.gate import gate
from note_writer.grounding import check_note_grounding

POST = "The city reported 1,200 new units in 2024, up from 800 in 2023."


class GroundingInvariants(unittest.TestCase):
    def test_number_traceable_to_post_is_ok(self):
        r = check_note_grounding("Official figures show 1,200 units in 2024. https://x.com/a", POST)
        self.assertTrue(r.ok)
        self.assertEqual(r.unsupported, [])

    def test_thousands_separator_normalised(self):
        r = check_note_grounding("The count was 1200 in 2024. https://x.com/a", POST)
        self.assertTrue(r.ok, r.reason)

    def test_invented_number_without_attribution_blocks(self):
        r = check_note_grounding("Rents rose 37% under the same policy. https://x.com/a", POST)
        self.assertFalse(r.ok)
        self.assertIn("37%", r.reason)

    def test_invented_number_with_attribution_is_tolerated(self):
        r = check_note_grounding(
            "According to the housing authority, rents rose 37%. https://x.com/a", POST)
        self.assertTrue(r.ok)
        self.assertEqual(r.unsupported, ["37%"])

    def test_no_context_fail_closed(self):
        # 2026-11-28 起 fail-closed：无上下文即拒，不再向后兼容放行。
        r = check_note_grounding("Any 99% claim here. https://x.com/a", None)
        self.assertFalse(r.ok)
        self.assertIn("fail-closed", r.reason)
        r2 = check_note_grounding("No numbers at all. https://x.com/a", "")
        self.assertFalse(r2.ok)

    def test_unit_mismatch_is_tolerated_not_blocked(self):
        r = check_note_grounding("The figure is 1200. https://x.com/a", "About 1.2k units.")
        self.assertTrue(r.ok)

    def test_year_and_small_int_are_soft_not_blocking(self):
        # 真实 dry-run 误杀案例：note 写 "25 ... 2026"，原帖只有 1,200/800。
        r = check_note_grounding(
            "Only 25 of the units were finished by 2026. https://x.com/a", POST)
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.unsupported, [])
        self.assertEqual(sorted(r.soft_unsupported), ["2026", "25"])

    def test_large_count_without_source_blocks(self):
        r = check_note_grounding("Officials counted 45,000 units. https://x.com/a", POST)
        self.assertFalse(r.ok)
        self.assertIn("45,000", r.reason)

    def test_gate_blocks_before_network(self):
        # 短于 280 字符、含 URL、数字无支撑且无归因 -> grounding 早退，不会发起 HTTP。
        res = gate("Rents rose 37%. https://x.com/a", "p1", min_claim_score=-1.5, context_text=POST)
        self.assertFalse(res.passed)
        self.assertIn("grounding gate", res.reason)
        self.assertIs(res.grounding_ok, False)
        self.assertIsNone(res.url_valid)


if __name__ == "__main__":
    unittest.main()
