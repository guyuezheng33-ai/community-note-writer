"""引用来源硬闸（2026-12-15）：note 的 URL 白名单只认注入的检索来源。

背景（真实生产缺陷）：旧的 URL 校验把整段 desc 当白名单，而 desc 含原帖正文，
模型把帖文自带的 TikTok 链接抄进 note 即被视为合法来源，导致
"According to TikTok, ..." 这类必然被判 Not Helpful 的 note 直达提交。
计分期 22 条 note 里至少 2 条引了 UGC，榜单上唯一一条 CRNH 正是这一类。

本闸的判据只有两条：
  1. note 中的每个 URL 必须出现在注入给模型的来源列表里（规范化后比对）；
  2. 该 URL 的主机不得是 UGC/社媒。
不满足即判为不可引用；是否改写成拒答由 write_note 决定，判据本身不放宽。
"""
from note_writer.research import (
    ResearchResult,
    SourceItem,
    citable_url_set,
    non_citable_citations,
)


def _rr(urls):
    return ResearchResult(sources=[SourceItem(url=u) for u in urls])


def test_injected_source_is_citable():
    rr = _rr(["https://www.reuters.com/world/x-2026-12-11/"])
    note = "The rally was not in London; per Reuters it was in Cardiff. https://www.reuters.com/world/x-2026-12-11/"
    assert non_citable_citations(note, rr) == []


def test_tiktok_borrowed_from_post_is_not_citable():
    """帖文自带链接不在注入来源里 —— 即使模型照抄也必须判不合格。"""
    rr = _rr(["https://www.bbc.com/news/x"])
    note = "This clip is a TikTok repost. https://www.tiktok.com/@someone/video/123"
    assert non_citable_citations(note, rr) == ["https://www.tiktok.com/@someone/video/123"]


def test_ugc_host_rejected_even_if_injected():
    """下游兜底：即使上游误把 UGC 注入进来，也不许当权威来源引用。"""
    rr = _rr(["https://www.youtube.com/watch?v=abc"])
    note = "According to YouTube, the video is old. https://www.youtube.com/watch?v=abc"
    assert non_citable_citations(note, rr) == ["https://www.youtube.com/watch?v=abc"]


def test_url_normalization_tolerates_query_hash_and_trailing_slash():
    rr = _rr(["https://www.nfl.com/videos/x/"])
    note = "https://www.NFL.com/videos/x?utm_source=a#t=10"
    assert non_citable_citations(note, rr) == []


def test_fabricated_slug_rejected():
    rr = _rr(["https://www.aljazeera.com/news/2026/12/11/real-slug"])
    note = "Per Al Jazeera, no such event. https://www.aljazeera.com/news/2026/12/11/plausible-but-dead"
    assert len(non_citable_citations(note, rr)) == 1


def test_empty_sources_makes_every_citation_non_citable():
    rr = _rr([])
    note = "Per Reuters. https://www.reuters.com/x"
    assert non_citable_citations(note, rr) == ["https://www.reuters.com/x"]


def test_no_urls_in_note_is_never_flagged_here():
    """无 URL 的 note 由既有 gate 处理（它要求至少一个 URL）；本闸不越权。"""
    rr = _rr(["https://www.reuters.com/x"])
    assert non_citable_citations("No links here.", rr) == []


def test_citable_url_set_is_normalized():
    rr = _rr(["https://www.Reuters.com/a/?b=1#c"])
    assert citable_url_set(rr) == {"www.reuters.com/a"}


def test_multiple_bad_urls_all_reported():
    rr = _rr(["https://www.reuters.com/ok"])
    note = "https://www.tiktok.com/@a/video/1 and https://www.youtube.com/watch?v=2 and https://www.reuters.com/ok"
    bad = non_citable_citations(note, rr)
    assert len(bad) == 2
