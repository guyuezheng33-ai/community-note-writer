"""离线证据桥的覆盖率预检：缓存非空 ≠ 本轮有覆盖，必须按真实 query 抽样。"""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from main import _cache_only_backends, _cache_primary_mode  # noqa: E402
from note_writer import research  # noqa: E402
from ops import search_health  # noqa: E402

TEXT = "Tesla crash involving tractor trailer Autopilot did not happen as claimed"


def _post(text=TEXT):
    return SimpleNamespace(post=SimpleNamespace(text=text), note_request_suggestions=[])


def _queries_for(text):
    words = research.build_queries(text)
    q = research.build_web_query(text, words=words)
    alt = research.build_web_query(text, words=words)
    return [q] + ([alt] if alt and alt != q else [])


class TestCacheOnlyBackends(TestCase):
    def test_cache_only_true(self):
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "cache"}):
            self.assertTrue(_cache_only_backends())

    def test_cache_with_other_backend_false(self):
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "cache,ddg"}):
            self.assertFalse(_cache_only_backends())

    def test_empty_selection_false(self):
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": ""}):
            self.assertFalse(_cache_only_backends())


class TestCachePrimaryMode(TestCase):
    """覆盖率闸只在"缓存为主、且余额未确认"时生效。"""

    def test_cache_plus_harnyx_without_credit(self):
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "cache,harnyx",
                                          "HARNYX_CREDIT_CONFIRMED": "0"}):
            self.assertTrue(_cache_primary_mode())

    def test_credit_confirmed_disables_gate(self):
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "cache,harnyx",
                                          "HARNYX_CREDIT_CONFIRMED": "1"}):
            self.assertFalse(_cache_primary_mode())

    def test_no_cache_backend_false(self):
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "ddg", "HARNYX_CREDIT_CONFIRMED": "0"}):
            self.assertFalse(_cache_primary_mode())


class TestCacheCoverage(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_relative_dir_is_cwd_independent(self):
        # 相对 SEARCH_CACHE_DIR 必须锚在仓库根：换个 CWD 也要读得到同一条缓存。
        # Windows 不能跨盘 relpath（tempfile 默认在 C:，仓库在 D:），所以临时目录建在仓库内。
        import shutil

        tmp = tempfile.mkdtemp(dir=str(ROOT), prefix="_tmpcache_")
        self.addCleanup(shutil.rmtree, tmp, True)
        rel = os.path.relpath(tmp, ROOT)
        key = research._cache_key(_queries_for(TEXT)[0])
        (Path(tmp) / f"{key}.json").write_text(json.dumps({"sources": [
            {"url": "https://example.com/1", "title": "t", "snippet": "s"}]}), encoding="utf-8")
        old = os.getcwd()
        try:
            os.chdir(tempfile.mkdtemp())
            with mock.patch.dict(os.environ, {"SEARCH_CACHE_DIR": rel}):
                hits, checked = search_health.cache_coverage([_post()])
        finally:
            os.chdir(old)
        self.assertEqual((hits, checked), (1, 1))

    def _write_cache(self, query, n=3):
        key = research._cache_key(query)
        payload = {"query": query, "sources": [
            {"url": f"https://example.com/{i}", "title": f"t{i}", "snippet": "s"} for i in range(n)]}
        (Path(self.tmp) / f"{key}.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_hit_counts_as_covered(self):
        self._write_cache(_queries_for(TEXT)[0])
        with mock.patch.dict(os.environ, {"SEARCH_CACHE_DIR": self.tmp}):
            hits, checked = search_health.cache_coverage([_post()])
        self.assertEqual((hits, checked), (1, 1))

    def test_miss_is_not_covered(self):
        with mock.patch.dict(os.environ, {"SEARCH_CACHE_DIR": self.tmp}):
            hits, checked = search_health.cache_coverage([_post()])
        self.assertEqual((hits, checked), (0, 1))

    def test_empty_text_skipped(self):
        with mock.patch.dict(os.environ, {"SEARCH_CACHE_DIR": self.tmp}):
            hits, checked = search_health.cache_coverage([_post("")])
        self.assertEqual((hits, checked), (0, 0))
