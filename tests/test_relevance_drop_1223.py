"""2026-12-23 21:1x：零相关来源整表剪枝的回归测试。"""
import unittest

from note_writer import research
from note_writer.research import SourceItem


CLAIM = ("Iran does not operate an aircraft carrier; the clip shows a converted tanker "
         "forward base ship, not a carrier launching fixed-wing jets")


class TestPruneIrrelevant(unittest.TestCase):
    def test_drops_zero_overlap_keeps_relevant(self):
        src = [
            SourceItem(url="https://a.example/x", title="Makran forward base ship",
                       snippet="Iran's converted tanker forward base ship"),
            SourceItem(url="https://b.example/y", title="Giri/Haji",
                       snippet="British crime drama television series"),
        ]
        kept, reason = research.prune_irrelevant(src, CLAIM)
        self.assertEqual(len(kept), 1)
        self.assertIn("Makran", kept[0].title)
        self.assertTrue(reason.startswith("relevance_drop"))

    def test_all_zero_falls_back_to_three(self):
        src = [SourceItem(url=f"https://n{i}.example/z", title=f"unrelated {i}", snippet="")
               for i in range(6)]
        kept, reason = research.prune_irrelevant(src, CLAIM)
        self.assertEqual(len(kept), 3)
        self.assertTrue(reason.startswith("relevance_fallback"))

    def test_empty_input(self):
        self.assertEqual(research.prune_irrelevant([], CLAIM), ([], ""))

    def test_env_off_keeps_everything(self):
        # 关掉开关时 research_urls 不调用本函数；这里确认 helper 本身仍是纯函数，
        # 关闭行为由调用点控制（读环境变量），不会误伤单测。
        src = [SourceItem(url="https://c.example/w", title="unrelated", snippet="")]
        kept, _ = research.prune_irrelevant(src, CLAIM, fallback=99)
        self.assertEqual(len(kept), 1)


if __name__ == "__main__":
    unittest.main()
