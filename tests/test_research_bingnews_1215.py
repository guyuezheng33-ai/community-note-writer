"""2026-12-15：检索链改造（DDG 在本机整站不可达）的回归测试。

覆盖：
- Bing News RSS 解析（url= 跳转参数解码、字段缺失不补写）
- 检索链顺序（bingnews 优先，返回即止）
- 后端连续失败后的熔断（避免每帖白等 12-25s）
"""

from __future__ import annotations

import urllib.parse

import pytest

from note_writer import research as R

_RSS = """<?xml version="1.0"?><rss><channel>
<item>
  <title>Fed raises rates by 25 bps</title>
  <link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;url=https%3a%2f%2fwww.reuters.com%2fmarkets%2ffed&amp;c=1</link>
  <description>Policymakers lifted the target range.</description>
</item>
<item>
  <title>No url here</title>
  <link>not-a-link</link>
  <description>should be dropped</description>
</item>
</channel></rss>"""


def test_bingnews_target_decodes_redirect() -> None:
    href = (
        "http://www.bing.com/news/apiclick.aspx?ref=FexRss"
        "&url=" + urllib.parse.quote("https://www.reuters.com/markets/fed", safe="")
    )
    assert R._bingnews_target(href) == "https://www.reuters.com/markets/fed"
    assert R._bingnews_target("https://example.com/a") == "https://example.com/a"
    assert R._bingnews_target("javascript:void(0)") == ""


def test_parse_bingnews_rss_keeps_only_real_links() -> None:
    items = R.parse_bingnews_rss(_RSS)
    assert len(items) == 1
    assert items[0].url == "https://www.reuters.com/markets/fed"
    assert items[0].title == "Fed raises rates by 25 bps"
    assert items[0].snippet.startswith("Policymakers lifted")


def test_search_chain_uses_bingnews_first(monkeypatch) -> None:
    monkeypatch.setenv("SEARCH_BACKENDS", "bingnews,ddg")
    monkeypatch.setattr(R, "_BACKEND_FAILS", {})
    calls: list[str] = []

    def fake_fetch(url, params, headers, timeout):
        calls.append(url)
        return _RSS

    items = R.web_search_sources("fed rates", web_fetch=fake_fetch)
    assert len(items) == 1
    assert calls == [R._BINGNEWS_URL]  # 命中即停，不再打 DDG
    assert R.WEB_SEARCH_STATUS["backend"] == "bingnews"


def test_backend_breaker_after_two_failures(monkeypatch) -> None:
    monkeypatch.setenv("SEARCH_BACKENDS", "bingnews,ddg")
    monkeypatch.setattr(R, "_BACKEND_FAILS", {})
    hits: list[str] = []

    def boom(url, params, headers, timeout):
        hits.append(url)
        raise OSError("connect timeout")

    for _ in range(3):
        assert R.web_search_sources("q", web_fetch=boom) == []
    # 两个后端各失败 2 次后进入熔断，第 3 轮不再发起请求
    assert len(hits) == 4
    assert "skipped_down" in R.WEB_SEARCH_STATUS["attempts"]


def test_empty_query_short_circuits() -> None:
    assert R.web_search_sources("") == []
    assert R.WEB_SEARCH_STATUS["last"] == "empty_query"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
