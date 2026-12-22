"""factcheck/site 增量来源必须过原始 web_query 相关性校验。

真实 bug（2026-12-04）：一个 BTC 休眠地址帖的 factcheck 增量召回了
Madrid/FBI/911 的无关核查站链接，仅因 URL slug 含泛词 "after" 通过旧校验，
被注入 prompt；模型因证据不相关而正确拒答（NOT ENOUGH EVIDENCE）。
"""
import os
import sys
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from note_writer import research as R
from note_writer.research import SourceItem

QUERY = "BTC billion USD activated after years address"
UNRELATED = SourceItem(
    url="https://leadstories.com/fact-check-madrid-encampment-after-elections",
    title="madrid encampment elections",
)
RELATED = SourceItem(
    url="https://coinfomania.com/reactivated-btc-address",
    title="Reactivated BTC Address After 15.9 Years",
)


class TestIncrementalRelevance(TestCase):
    def _run(self, incremental, filter_on="true"):
        """factcheck 增量返回 unrelated+related；主 web_query 返回空。"""
        def fake_ws(q, web_fetch=None, timeout=25, claim=None):
            if "fact check" in q:
                return [UNRELATED, RELATED]
            return []

        env = {"RELEVANCE_FILTER_INCREMENTAL": filter_on,
               "SITE_PROBE_QUERY": "false", "FACTCHECK_QUERY": "true",
               "OPENWEIGHT_URL_PRECHECK": "false", "OPENWEIGHT_RESEARCH": "true"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(R, "web_search_sources", side_effect=fake_ws), \
             mock.patch.object(R, "build_web_query", return_value=QUERY), \
             mock.patch.object(R, "build_queries", return_value=["btc", "address"]), \
             mock.patch("cnapi.xurl_util.run_xurl", side_effect=Exception("skip")):
            return R.research_urls("post", web_fetch=lambda *a, **k: "")

    def test_unrelated_incremental_source_filtered(self):
        res = self._run(True)
        urls = res.urls
        self.assertNotIn(UNRELATED.url, urls)
        self.assertIn(RELATED.url, urls)

    def test_filter_can_be_disabled(self):
        res = self._run(True, filter_on="false")
        self.assertIn(UNRELATED.url, res.urls)


if __name__ == "__main__":
    import unittest
    unittest.main()
