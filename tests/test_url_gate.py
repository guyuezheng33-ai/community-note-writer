"""URL 闸的三值判定：只有真正 dead 才拦。

真实案例：arstechnica 对非浏览器客户端返回 405（Human Verification 页），
旧实现只认 200，把真实存在、可人工打开、官方评测也能打开的链接判死，
整条合格 note 被丢掉。这里把 405/403/429 类"存在但拒 bot"与 404 区分开。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import gate as g

URL = "see https://example.com/story"


class UrlVerdict(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("URL_CHECK_RETRIES")
        os.environ["URL_CHECK_RETRIES"] = "0"

    def tearDown(self):
        if self._old is None:
            os.environ.pop("URL_CHECK_RETRIES", None)
        else:
            os.environ["URL_CHECK_RETRIES"] = self._old

    def ok_for(self, status):
        with mock.patch.object(g, "_probe", return_value=status):
            return g.verify_urls(URL)[0]

    def test_200_passes(self):
        self.assertTrue(self.ok_for(200))

    def test_405_bot_block_passes(self):
        self.assertTrue(self.ok_for(405))

    def test_403_and_429_pass(self):
        self.assertTrue(self.ok_for(403))
        self.assertTrue(self.ok_for(429))

    def test_404_fails(self):
        self.assertFalse(self.ok_for(404))

    def test_410_and_500_fail(self):
        self.assertFalse(self.ok_for(410))
        self.assertFalse(self.ok_for(500))

    def test_transport_error_fails(self):
        self.assertFalse(self.ok_for("ConnectionError"))

    def test_no_url_fails(self):
        self.assertFalse(g.verify_urls("no link here")[0])


class AdmissionMode(unittest.TestCase):
    """admission 口径：官方逐链接查 HTTP 200，拒 bot 页面不再放行。"""

    def setUp(self):
        self._old = os.environ.get("URL_CHECK_RETRIES")
        os.environ["URL_CHECK_RETRIES"] = "0"

    def tearDown(self):
        if self._old is None:
            os.environ.pop("URL_CHECK_RETRIES", None)
        else:
            os.environ["URL_CHECK_RETRIES"] = self._old

    def ok_for(self, status, mode):
        with mock.patch.object(g, "_probe", return_value=status):
            return g.verify_urls(URL, mode=mode)[0]

    def test_200_passes_admission(self):
        self.assertTrue(self.ok_for(200, "admission"))

    def test_bot_blocked_fails_admission(self):
        for status in (401, 403, 405, 429):
            self.assertFalse(self.ok_for(status, "admission"), status)

    def test_dead_fails_admission(self):
        self.assertFalse(self.ok_for(404, "admission"))

    def test_live_mode_unchanged(self):
        self.assertTrue(self.ok_for(405, "live"))

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ValueError):
            g.verify_urls(URL, mode="bogus")


if __name__ == "__main__":
    unittest.main()
