"""L1 selection 模块不变量（纯逻辑；校准表用固定假数据，不读真实文件）。

注意：expected_crh 乘法排序在 replay 验收中 FAIL（K=1000 -1）后已回退，
生产排序仍是 main.selection_score；本模块保留为计分期 live 重校准的基础设施。
这里锁住的是函数语义，不是「它在线上被使用」。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import selection as sel

FAKE_CALIB = {
    "base_rate": 0.14,
    "buckets": {
        "0": {"rate": 0.10}, "1": {"rate": 0.10}, "2": {"rate": 0.20},
        "3": {"rate": 0.24}, "4": {"rate": 0.30},
    },
}


class Buckets(unittest.TestCase):
    def test_bucket_capped_at_four(self):
        self.assertEqual(sel.bucket(0), "0")
        self.assertEqual(sel.bucket(4), "4")
        self.assertEqual(sel.bucket(99), "4")
        self.assertEqual(sel.bucket(-3), "0")

    def test_missing_bucket_falls_back_to_base_rate(self):
        calib = {"base_rate": 0.14, "buckets": {"0": {"rate": 0.1}}}
        self.assertEqual(sel.p_helpful(3, calib), 0.14)


class WriteablePrior(unittest.TestCase):
    def test_known_values(self):
        self.assertAlmostEqual(sel.p_writeable(False), 0.6)
        self.assertAlmostEqual(sel.p_writeable(True), 0.8)
        self.assertAlmostEqual(sel.p_writeable(True, has_context=True), 0.9)
        self.assertAlmostEqual(sel.p_writeable(False, text_empty=True), 0.3)

    def test_clamped(self):
        self.assertLessEqual(sel.p_writeable(True, True, False), 0.95)
        self.assertGreaterEqual(sel.p_writeable(False, False, True), 0.05)


class ExpectedCrh(unittest.TestCase):
    def test_product_of_factors(self):
        v = sel.expected_crh(2, has_source=True, calib=FAKE_CALIB)
        self.assertAlmostEqual(v, 0.20 * 0.8)

    def test_no_calibration_degrades_to_n_sugg(self):
        with mock.patch.object(sel, "load_calibration", return_value=None):
            self.assertEqual(sel.expected_crh(3, has_source=True), 3.0)

    def test_missing_calibration_file_returns_none(self):
        self.assertIsNone(sel.load_calibration(str(Path(__file__) / "nonexistent.json")))

    def test_corrupt_calibration_returns_none(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{not json")
            path = fh.name
        try:
            self.assertIsNone(sel.load_calibration(path))
        finally:
            Path(path).unlink()


if __name__ == "__main__":
    unittest.main()