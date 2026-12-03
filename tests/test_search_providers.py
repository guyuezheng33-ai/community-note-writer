"""结构化检索 provider 的不变量测试（2026-12-01 P0）。

不依赖真实网络：全部通过 fetch 注入。重点守住三条：
  1. 只接受检索真实返回的原始 URL，且必须与 query 相关；
  2. HTTP 200 但内容不相关（Bing 普通网页缓存污染）必须被拒绝；
  3. provider 健康度只影响启停/reason，不改变 gate 或预检判据。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import research
from note_writer.search_providers import (
    PROVIDER_HEALTH,
    SourceItem,
    bing_news_sources,
    collect_provider_sources,
    decode_bing_news_url,
    factcheck_site_sources,
    is_relevant,
    parse_bing_news_rss,
    reset_health,
)


def _external(url: str) -> bool:
    from urllib.parse import urlparse

    host = (urlparse(url).netloc or "").lower()
    return bool(host) and not any(
        host == bad or host.endswith("." + bad)
        for bad in ("x.com", "twitter.com", "t.co", "bing.com")
    )


RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Musk is the world's first trillionaire - Reuters</title>
<link>http://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fwww.reuters.com%2fworld%2fmusk</link></item>
<item><title>FedEx tracking seems to be so bad</title>
<link>http://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fexample.com%2ffedex</link></item>
</channel></rss>"""

POLITIFACT = (
    '<a href="https://politifact.com/factchecks/2026/nov/11/social-media/'
    'musk-trillionaire-claim/">Musk trillionaire claim</a>'
)
FACTCHECK = (
    '[{"title":"Musk &#8217;trillionaire&#8217; claim",'
    '"url":"https://www.factcheck.org/2026/11/musk-trillionaire/"}]'
)
LEADSTORIES = (
    '<html><body><a href="https://leadstories.com/hoax-alert/2026/11/'
    'fact-check-musk-trillionaire.html">x</a></body></html>'
)


def _fetch(url: str, params: dict, headers: dict, timeout: int) -> str:
    if "bing.com/news" in url:
        return RSS
    if "politifact.com" in url:
        return POLITIFACT
    if "factcheck.org" in url:
        return FACTCHECK
    if "leadstories.com" in url:
        return LEADSTORIES
    return ""


class ProviderParsing(unittest.TestCase):
    def setUp(self):
        reset_health()

    def test_decode_bing_apiclick(self):
        link = (
            "http://www.bing.com/news/apiclick.aspx?url="
            "https%3a%2f%2fwww.reuters.com%2fworld%2fmusk"
        )
        self.assertEqual(decode_bing_news_url(link), "https://www.reuters.com/world/musk")
        self.assertEqual(decode_bing_news_url("https://www.bing.com/news/"), "")

    def test_rss_keeps_only_external_links(self):
        sources = parse_bing_news_rss(RSS, _external)
        self.assertEqual(len(sources), 2)
        self.assertTrue(all(s.url.startswith("https://") for s in sources))
        self.assertIn("Reuters", sources[0].title)

    def test_irrelevant_result_rejected(self):
        polluted = SourceItem(
            url="https://example.com/fedex", title="FedEx tracking seems to be so bad"
        )
        self.assertFalse(is_relevant(polluted, "How to become a trillionaire"))
        self.assertTrue(is_relevant(
            SourceItem(url="https://reuters.com/x", title="Musk trillionaire"),
            "Musk trillionaire",
        ))

    def test_generic_time_amount_words_do_not_make_unrelated_source_relevant(self):
        # 2026-12-04 real false positive: a BTC-dormant-wallet post produced
        # web_query "... activated after years address"; an unrelated Madrid
        # factcheck URL "...cleared-up-after-spanish-elections..." matched
        # ONLY via the generic word "after" and was injected as evidence.
        query = "BTC billion USD activated after years address"
        unrelated = SourceItem(
            url="https://leadstories.com/hoax-alert/2026/12/fact-check-video-"
                "does-not-show-madrid-encampment-being-cleared-up-after-spanish-"
                "elections-in-2026.html",
            title="fact check video does not show madrid encampment",
        )
        self.assertFalse(is_relevant(unrelated, query))
        # Genuinely related sources must still pass.
        self.assertTrue(is_relevant(
            SourceItem(url="https://coinfomania.com/reactivated-btc-address-after-15-9-years",
                       title="Reactivated BTC Address After 15.9 Years Raises Questions"),
            query,
        ))

    def test_empty_query_does_not_kill_sources(self):
        self.assertTrue(is_relevant(SourceItem(url="https://a.example/x"), ""))

    def test_bing_news_filters_polluted_page(self):
        sources, health = bing_news_sources(
            "Musk trillionaire", fetch=_fetch, is_external=_external,
        )
        self.assertEqual(health, "ok")
        self.assertEqual([s.url for s in sources], ["https://www.reuters.com/world/musk"])
        # 缓存污染反例：query 与 RSS 标题毫无重叠时整页判不可用，
        # 不能因为 HTTP 200 就把无关结果注入 note。
        sources, health = bing_news_sources(
            "Arizona State University rankings", fetch=_fetch, is_external=_external,
        )
        self.assertEqual(sources, [])
        self.assertEqual(health, "empty_or_irrelevant")

    def test_factcheck_sites_parse_real_urls(self):
        sources, reasons = factcheck_site_sources(
            "Musk trillionaire", fetch=_fetch, is_external=_external,
        )
        urls = [s.url for s in sources]
        self.assertIn("https://politifact.com/factchecks/2026/nov/11/social-media/musk-trillionaire-claim/", urls)
        self.assertIn("https://www.factcheck.org/2026/11/musk-trillionaire/", urls)
        self.assertIn("https://leadstories.com/hoax-alert/2026/11/fact-check-musk-trillionaire.html", urls)
        self.assertTrue(any("factcheckorg ok" in r for r in reasons))

    def test_collect_dedups_and_reports_each_channel(self):
        sources, reasons = collect_provider_sources(
            "Musk trillionaire", fetch=_fetch, is_external=research.is_external_source,
        )
        urls = [s.url for s in sources]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertTrue(any("bing_news ok" in r for r in reasons))
        self.assertTrue(any("factcheckorg ok" in r for r in reasons))


class ProviderHealth(unittest.TestCase):
    def setUp(self):
        reset_health()

    def test_two_failures_open_cooldown(self):
        def fail(url, params, headers, timeout):
            raise RuntimeError("429")

        calls = []

        def counted(url, params, headers, timeout):
            calls.append(url)
            raise RuntimeError("429")

        for _ in range(2):
            bing_news_sources("x", fetch=counted, is_external=_external)
        self.assertEqual(len(calls), 2)
        self.assertEqual(PROVIDER_HEALTH["bing_news"].status, "cooldown")
        sources, health = bing_news_sources("x", fetch=fail, is_external=_external)
        self.assertEqual((sources, health), ([], "cooldown"))
        self.assertEqual(len(calls), 2)

    def test_empty_results_do_not_open_cooldown(self):
        # 2026-12-01 真机事故：两次"无相关结果"被误判为故障，
        # 触发冷却后 23/25 帖直接失去新通道。空结果必须继续服务。
        empty_rss = '<rss version="2.0"><channel></channel></rss>'

        def empty(url, params, headers, timeout):
            return empty_rss if "bing.com/news" in url else "[]"

        for _ in range(3):
            sources, health = bing_news_sources(
                "no matching phrase", fetch=empty, is_external=_external,
            )
            self.assertEqual(sources, [])
            self.assertEqual(health, "empty_or_irrelevant")
        self.assertEqual(PROVIDER_HEALTH["bing_news"].status, "ok")
        self.assertEqual(PROVIDER_HEALTH["bing_news"].cooldown_until, 0.0)

        sites, reasons = factcheck_site_sources(
            "no matching phrase", fetch=empty, is_external=_external,
        )
        self.assertEqual(sites, [])
        self.assertTrue(all(r.endswith("empty_or_irrelevant") for r in reasons))
        self.assertTrue(all(PROVIDER_HEALTH[k].status == "ok" for k in (
            "politifact", "factcheckorg", "leadstories",
        )))

    def test_success_resets_health(self):
        def fail(url, params, headers, timeout):
            raise RuntimeError("429")

        bing_news_sources("x", fetch=fail, is_external=_external)
        self.assertEqual(PROVIDER_HEALTH["bing_news"].fail_count, 1)
        bing_news_sources("Musk trillionaire", fetch=_fetch, is_external=_external)
        self.assertEqual(PROVIDER_HEALTH["bing_news"].status, "ok")
        self.assertEqual(PROVIDER_HEALTH["bing_news"].fail_count, 0)


class ResearchIntegration(unittest.TestCase):
    def setUp(self):
        reset_health()

    def test_provider_fetch_flows_into_research(self):
        def empty_web(url, params, headers, timeout):
            return ""

        result = research.research_urls(
            "Musk trillionaire", web_fetch=empty_web,
            provider_fetch=_fetch, url_probe=lambda _u: True,
            run_xurl=lambda _cmd: {},
        )
        self.assertTrue(any("reuters.com" in u for u in result.urls), result.reason)
        self.assertTrue(any("factcheck.org" in u for u in result.urls), result.reason)
        self.assertIn("bing_news ok", result.reason)

    def test_hermetic_web_fetch_does_not_call_real_providers(self):
        def empty_web(url, params, headers, timeout):
            return ""

        result = research.research_urls(
            "Musk trillionaire", web_fetch=empty_web,
            url_probe=lambda _u: True, run_xurl=lambda _cmd: {},
        )
        self.assertEqual(result.urls, [])
        self.assertNotIn("bing_news", result.reason)
        self.assertIn("search_unavailable", result.reason)

    def test_provider_sources_still_pass_url_precheck(self):
        def empty_web(url, params, headers, timeout):
            return ""

        result = research.research_urls(
            "Musk trillionaire", web_fetch=empty_web,
            provider_fetch=_fetch, url_probe=lambda _u: False,
            run_xurl=lambda _cmd: {},
        )
        self.assertEqual(result.urls, [])
        self.assertEqual(result.sources, [])
        self.assertEqual(research.format_sources_block(result), "")

    @patch.dict(os.environ, {"NEWS_SEARCH": "false", "FACTCHECK_SITE_SEARCH": "false"})
    def test_provider_flags_can_disable_without_gate_change(self):
        sources, reasons = collect_provider_sources(
            "Musk trillionaire", fetch=_fetch, is_external=_external,
        )
        self.assertEqual(sources, [])
        self.assertTrue(any("disabled" in r for r in reasons))


if __name__ == "__main__":
    unittest.main()
