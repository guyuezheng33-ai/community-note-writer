"""2026-12-15 检索质量加固：数字锚点 + 全大写帖 + 官方一手来源 probe。

事故背景（真实证据）：
  Fed 帖 2132531994487562735，420 万曝光、note_request=4，主张"美联储明天 9:00
  向市场注入 42 亿美元、总额 224 亿支持包、Warsh 下令印钱防崩盘"。事实是纽约联储
  12/14–1/14 约 100 亿储备管理购债 + 约 124 亿再投资，且明确"不是 QE"。
  旧 query 抽出 "INTO MARKETS TOMORROW AM ET BEFORE T SUPPORT PACKAGE FED"
  （数字被正则整段丢掉），DDG 只返回盘前行情页，模型正确拒答但整条高价值帖被放弃。
"""
from note_writer import research as R

FED_POST = (
    "🚨 BREAKING:\n\n🇺🇸 THE FED WILL INJECT $4,200,000,000.00 INTO THE MARKETS "
    "TOMORROW AT 9:00 AM ET, BEFORE THE U.S. MARKET OPENS!\n\nKEVIN WARSH JUST "
    "ORDERED THE FED TO START PRINTING TO PREVENT A MARKET COLLAPSE FOLLOWING "
    "DECEMBER'S RATE HIKE.\n\nTHIS INJECTION IS PART OF A $22,400,000,000.00 "
    "SUPPORT PACKAGE THE FED HAS PREPARED TO EASE MARKET PRESSURE."
)


def test_normalize_numbers_to_news_form():
    assert R.normalize_numbers("$4,200,000,000.00") == "$4.2 billion"
    assert R.normalize_numbers("22,400,000,000") == "22.4 billion"
    assert R.normalize_numbers("950,000") == "950 thousand"
    # 小数字与非数字原样保留
    assert R.normalize_numbers("9:00 AM") == "9:00 AM"
    assert R.normalize_numbers("no digits here") == "no digits here"


def test_all_caps_detected():
    assert R._is_all_caps(FED_POST) is True
    assert R._is_all_caps("Multiple Sclerosis patient walked again in Ohio") is False


def test_fed_query_keeps_number_anchor():
    q = R.build_web_query(FED_POST)
    tokens = q.split()
    # 数字锚点必须排在最前（旧实现整段丢失）
    assert tokens[0] == "4.2", q
    assert "billion" in tokens
    # 泛词不得占据首位
    assert tokens[0].lower() not in {"into", "markets", "tomorrow"}
    # 主体+动作骨架要出现
    assert "FED" in tokens and "INJECT" in tokens, q


def test_non_allcaps_query_keeps_proper_nouns():
    q = R.build_web_query("Multiple Sclerosis patient walked again after treatment in Ohio")
    assert "Multiple" in q and "Sclerosis" in q, q


def test_official_probe_targets_primary_sources():
    q = R.official_probe_query("fed reserve management purchases")
    assert "site:newyorkfed.org" in q
    assert "site:federalreserve.gov" in q
    assert q.endswith("fed reserve management purchases")


def test_official_hosts_ranked_authoritative():
    assert R.source_rank("https://www.newyorkfed.org/markets/domestic-market-operations") == 1
    assert R.source_rank("https://www.federalreserve.gov/newsevents.htm") == 1
    assert R.source_rank("https://www.snopes.com/fact-check/x/") == 0
    # 未收录域仍是"其他"
    assert R.source_rank("https://example-random-blog.test/x") == 2


def test_opinion_hosts_sink_below_other_sources():
    """党争评论站必须排在"其他"之后，否则模型会优先引用其措辞最贴的摘要。"""
    from note_writer.research import SourceItem, rank_sources, source_rank

    assert source_rank("https://www.zerohedge.com/markets/x") == 3
    assert source_rank("https://www.rt.com/news/x") == 3
    assert source_rank("https://example-blog.test/x") == 2
    assert source_rank("https://www.snopes.com/fact-check/x/") == 0
    assert source_rank("https://www.federalreserve.gov/newsevents.htm") == 1

    items = [
        SourceItem(url="https://www.zerohedge.com/markets/x"),
        SourceItem(url="https://example-blog.test/y"),
        SourceItem(url="https://www.federalreserve.gov/newsevents.htm"),
        SourceItem(url="https://www.snopes.com/fact-check/x/"),
    ]
    assert [source_rank(s) for s in rank_sources(items)] == [0, 1, 2, 3]
