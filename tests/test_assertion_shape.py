"""assertion 形态闸门（doubt-only）的固定输入 -> 已知输出测试。

背景：2026-12-17 逐条复核 8 条 pending note，其中 1 条只写到「来源未证实」，
没有任何实际事实——这类 note 即使事实无误也无内容可判 helpful。闸门只拦
「命中疑词且全篇无事实锚点」的形态，已证伪并给出实际事实的 note 必须放行。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer.grounding import check_doubt_only

POST = "Footage shows the pastor telling the crowd to storm the building."
CTX = "Post ID: 1\nPost text:\n" + POST + "\nSources:\nhttps://example.com/news"


class DoubtOnlyInvariants(unittest.TestCase):
    def test_doubt_without_fact_is_blocked(self):
        note = ("A church statement says the video could not be verified and the pastor "
                "has not confirmed it. https://example.com/news")
        ok, reason = check_doubt_only(note)
        self.assertFalse(ok)
        self.assertIn("doubt-only", reason)

    def test_doubt_with_year_anchor_passes(self):
        note = ("The video remains unverified; the same sermon was posted in 2019 by "
                "another church. https://example.com/news")
        self.assertTrue(check_doubt_only(note)[0])

    def test_doubt_with_quoted_sentence_passes(self):
        note = ('Officials said "we have no evidence of a crime" but the department later '
                'charged two men. https://example.com/news')
        self.assertTrue(check_doubt_only(note)[0])

    def test_plain_correction_unaffected(self):
        note = ("According to the police report, the fire started in a kitchen and no one "
                "was injured. https://example.com/news")
        self.assertTrue(check_doubt_only(note)[0])

    def test_url_in_note_does_not_mask_doubt(self):
        note = "It remains unclear whether the claim is true. https://example.com/2024/report"
        self.assertFalse(check_doubt_only(note)[0])

    def test_empty_note_passes_shape_check(self):
        # 空文本由字符数闸门处理，本闸门不重复拦截。
        self.assertTrue(check_doubt_only("")[0])


class GateIntegration(unittest.TestCase):
    def test_gate_rejects_doubt_only_before_network(self):
        from unittest.mock import patch

        from note_writer.gate import gate

        note = ("The claim remains unverified and could not be confirmed by any outlet. "
                "https://example.com/news")
        with patch("note_writer.gate.evaluate_claim_opinion", return_value=None):
            r = gate(note, "1", context_text=CTX)
        self.assertFalse(r.passed)
        self.assertIn("assertion gate", r.reason)


if __name__ == "__main__":
    unittest.main()
