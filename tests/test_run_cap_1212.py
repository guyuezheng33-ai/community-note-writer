"""本轮提交上限（MAX_NOTES_PER_RUN）解析（2026-12-12）。"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from main import _notes_per_run_cap


class RunCapTest(unittest.TestCase):
    def test_unset_means_unlimited(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_notes_per_run_cap(), 0)

    def test_positive_value(self):
        with mock.patch.dict(os.environ, {"MAX_NOTES_PER_RUN": "2"}):
            self.assertEqual(_notes_per_run_cap(), 2)

    def test_garbage_falls_back_to_unlimited(self):
        with mock.patch.dict(os.environ, {"MAX_NOTES_PER_RUN": "two"}):
            self.assertEqual(_notes_per_run_cap(), 0)

    def test_negative_is_treated_as_unlimited(self):
        with mock.patch.dict(os.environ, {"MAX_NOTES_PER_RUN": "-3"}):
            self.assertEqual(_notes_per_run_cap(), 0)


if __name__ == "__main__":
    unittest.main()