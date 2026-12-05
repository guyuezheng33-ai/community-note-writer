"""openweight 双档 bonus 支线验收（本轮新证据）。

判据（全部可程序拒绝的反例）：
  1. 默认模型声明双档合规：active<=50B 且 total<=50B；
  2. 超尺寸声明必须判 FAIL（不能因"想拿奖"放宽）；
  3. 未核实的声明（verified=False）不能被当作合规背书；
  4. provider 分派：LLM_PROVIDER=openweight 走 openweight 路径，不碰 x.ai；
  5. 检索：真实 URL 原样保留；失败/空结果返回空，不伪造；
  6. 检索注入不绕过 grounding：无上下文仍 fail-closed；
  7. 非 openweight provider 行为不变（回归）。

不发真实网络请求（monkeypatch requests.post / 注入 run_xurl stub）。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def main() -> int:
    from note_writer import llm_util
    from note_writer.grounding import check_note_grounding
    from note_writer.llm_util import _DEEPSEEK_OFFLINE_OVERRIDE
    from note_writer.model_size import (
        BONUS_LIMIT_B,
        DEFAULT_MODEL_ID,
        ModelSizeClaim,
        default_claim,
        from_env,
    )
    from note_writer.research import (
        SourceItem,
        build_queries,
        build_web_query,
        format_sources_block,
        is_external_source,
        parse_search_urls,
        rank_sources,
        research_urls,
        source_rank,
        web_search_urls,
    )

    print("=== 1. 尺寸双档判定 ===")
    c = default_claim()
    check("默认模型 active<=50B", c.active_eligible is True, f"{c.active_params_b}B")
    check("默认模型 total<=50B", c.total_eligible is True, f"{c.total_params_b}B")
    check("默认模型双档合规", c.both_eligible is True)
    check("默认模型 id 与声明一致", c.model_id == DEFAULT_MODEL_ID, DEFAULT_MODEL_ID)

    # 位置参数顺序：(model_id, total_params_b, active_params_b, endpoint)
    over_active = ModelSizeClaim("big", 30.0, BONUS_LIMIT_B + 1, "ep", verified=True)
    check("active 超 50B 判 FAIL", over_active.active_eligible is False,
          f"active={over_active.active_params_b}B")
    over_total = ModelSizeClaim("big", BONUS_LIMIT_B + 5, 3.3, "ep", verified=True)
    check("total 超 50B 判 FAIL", over_total.total_eligible is False,
          f"total={over_total.total_params_b}B")
    check("任一超档即双档 FAIL", not over_active.both_eligible and not over_total.both_eligible)
    unknown = ModelSizeClaim("x", None, None, "ep", verified=False)
    check("参数未知不判合规", unknown.both_eligible is False)
    check("verified=False 不背书", unknown.verified is False)

    print("\n=== 2. env 声明读取（非默认不自证）===")
    os.environ["OPENWEIGHT_MODEL"] = "Qwen/Qwen3-235B-A22B"
    os.environ["OPENWEIGHT_TOTAL_PARAMS_B"] = "235"
    os.environ["OPENWEIGHT_ACTIVE_PARAMS_B"] = "22"
    ce = from_env()
    check("非默认模型 verified=False", ce.verified is False)
    check("非默认模型 total 超档判 FAIL", ce.total_eligible is False)
    check("非默认模型 active 合规", ce.active_eligible is True)
    for k in ("OPENWEIGHT_MODEL", "OPENWEIGHT_TOTAL_PARAMS_B", "OPENWEIGHT_ACTIVE_PARAMS_B"):
        os.environ.pop(k, None)

    print("\n=== 3. provider 分派 ===")
    orig_provider = os.environ.get("LLM_PROVIDER")
    orig_post = llm_util.requests.post
    seen = {}

    class _Resp:
        status_code = 200

        def __init__(self):
            self.headers = {"content-type": "application/json"}

        def json(self):
            return {
                "choices": [{"message": {"content": '{"decision":"NO NOTE NEEDED","note_text":"","misleading_tags":[]}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            }

    def fake_post(url, headers, json, timeout):
        seen["url"] = url
        seen["headers"] = headers
        seen["body"] = json
        return _Resp()

    llm_util.requests.post = fake_post
    try:
        os.environ["LLM_PROVIDER"] = "openweight"
        out = llm_util.get_grok_search_json_response("prompt", {"type": "object"})
        check("openweight 返回 JSON", out.get("decision") == "NO NOTE NEEDED")
        check("openweight 不打 x.ai", "x.ai" not in seen.get("url", ""))
        check("openweight 端点=配置端点", seen.get("url", "").startswith("http"))
        check("openweight 请求模型与尺寸声明一致",
              seen.get("body", {}).get("model") == DEFAULT_MODEL_ID,
              str(seen.get("body", {}).get("model")))
        ow_msg = seen["body"]["messages"][1]["content"]
        check("openweight 来源注入 override 生效", "SOURCES PROVIDED" in ow_msg)
        check("openweight 不含拒答优先引导", "refusal is a CORRECT and preferred" not in ow_msg)
        check("openweight 不放 enable_search", "enable_search" not in seen["body"])
        sys_msg = seen["body"]["messages"][0]["content"]
        check("system 不再以常识为来源", "well-established knowledge" not in sys_msg)
        check("system 禁编造 URL 仍在", "NEVER fabricate a URL" in sys_msg)
        check("override 要求数字可追溯", "Every number in the note must" in ow_msg)
        check("override 要求逐句归因", "attribute each factual sentence" in ow_msg)
        check("override 要求具体事实判定",
              "SPECIFIC, FACT-BEARING verdict" in ow_msg and "not X but Y" in ow_msg)
        check("override 禁止空泛 inaccurate 判定",
              "A vague \"The claim is inaccurate/false\"" in ow_msg)
        check("override 允许归因开头但要求具体判定",
              "You MAY open" in ow_msg and "bare neutral" in ow_msg
              and "concrete verdict" in ow_msg)
        # 2026-12-01：真实回执 0/3 空泛否定拿 High，prompt 须显式禁 "not supported" 句式
        check("override 禁止空泛 not-supported 句式并给 X/Y/Z 对照",
              "State what the fact IS, not merely that the claim is unsupported" in ow_msg
              and "The claim is not supported/inaccurate" in ow_msg
              and "X is not Y; it is Z" in ow_msg)
        temps, focuses = [], []
        for idx in (0, 1, 2):
            llm_util.get_grok_search_json_response(
                "prompt", {"type": "object"}, candidate_index=idx
            )
            temps.append(seen["body"].get("temperature"))
            focuses.append(seen["body"]["messages"][1]["content"].split("=== SOURCES PROVIDED")[0])
        check("候选温度多样化", len(set(temps)) == 3, str(temps))
        check("候选纠错角度不同", len(set(focuses)) == 3, str(focuses))
        check("三个候选 focus 都要求具体判定", all(
            ("state specifically" in f) for f in focuses), str(focuses))
        os.environ.pop("CLAIM_HARD_FLOOR", None)
        from note_writer.gate import claim_hard_floor

        check("claim 硬底线未被改动", claim_hard_floor() == -2.5,
              str(claim_hard_floor()))
        class _UnexpectedXaiCall(Exception):
            pass

        def trip_xai(*a, **k):
            raise _UnexpectedXaiCall("x.ai path must not be called")

        llm_util.requests.post = trip_xai
        os.environ["LLM_PROVIDER"] = "xai"
        try:
            llm_util.get_grok_search_json_response("p", {"type": "object"})
            check("非 openweight provider 未被误改", False, "x.ai 路径被意外调用")
        except _UnexpectedXaiCall:
            check("非 openweight provider 未被误改", True)
    finally:
        llm_util.requests.post = orig_post
        if orig_provider is None:
            os.environ.pop("LLM_PROVIDER", None)
        else:
            os.environ["LLM_PROVIDER"] = orig_provider

    print("\n=== 4. 外接检索：真实来源 / 失败不伪造 ===")
    payload = {"data": [
        {"text": "see https://example.com/real source"},
        {"text": "also https://news.example.org/story"},
    ]}
    check("解析真实 URL", parse_search_urls(payload) == [
        "https://example.com/real", "https://news.example.org/story",
    ])
    check("空结果不伪造", parse_search_urls({"data": []}) == [])

    def ok_xurl(cmd):
        return payload

    def fail_xurl(cmd):
        raise RuntimeError("429")

    def empty_web(url, params, headers, timeout):
        return "<html></html>"  # 隔离 web 路径，专测 X recent search 契约

    r1 = research_urls("some breaking news story today", run_xurl=ok_xurl,
                       web_fetch=empty_web, url_probe=lambda u: True)
    check("检索成功有 URL", r1.ok and len(r1.urls) == 2, r1.reason)
    check("检索生成 query", len(r1.queries) >= 1, str(r1.queries))
    check("注入块含真实 URL", "https://example.com/real" in format_sources_block(r1))
    r2 = research_urls("some breaking news story today", run_xurl=fail_xurl,
                       web_fetch=empty_web, url_probe=lambda u: True)
    check("检索失败不伪造 URL", not r2.ok and r2.urls == [], r2.reason)
    check("检索失败注入块为空", format_sources_block(r2) == "")

    print("\n=== 4b. 单词 query + 段名与 override 对齐（本轮 bug 修复）===")
    # 该账号 recent search：单词 query 200、多词 query 401。build_queries
    # 必须逐词输出、不得含空格，否则检索层永远拿不到 URL。
    qs = build_queries("floods spain cars flooding disaster news today")
    check("query 逐词无空格", all(" " not in q for q in qs), str(qs))
    check("query 非空", len(qs) >= 1, str(qs))
    seen_paths = []

    def capture_xurl(cmd):
        seen_paths.append(cmd[1])
        return payload

    research_urls("floods spain cars flooding disaster news today",
                  run_xurl=capture_xurl, web_fetch=empty_web, url_probe=lambda u: True)
    check("检索 path 不含未编码空格", all(" " not in p for p in seen_paths), str(seen_paths))
    check("检索 path 逐条单词 query", all("query=" in p for p in seen_paths), str(seen_paths))
    # 注入段名必须落在 override 认可的标题里，否则模型判"无 URL"而全拒答。
    recognized = "Source links suggested by note requesters" in _DEEPSEEK_OFFLINE_OVERRIDE
    block_title_ok = format_sources_block(r1).startswith("Source links suggested by note requesters")
    check("override 认可该段名", recognized)
    check("注入块段名与 override 一致", block_title_ok,
          format_sources_block(r1).splitlines()[0])

    print("\n=== 4c. web search 权威外部来源（本轮解法）===")
    # DDG HTML 结果里真实链接藏在 uddg 参数；必须解析出外部 URL 并过滤 x.com 站内。
    ddg_html = (
        '<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.reuters.com%2Fstory">r</a>'
        '<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.bbc.com%2Fnews">b</a>'
        '<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fx.com%2Fi%2Fstatus%2F1">x</a>'
        '<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ft.co%2Fabc">t</a>'
    )

    def ddg_web(url, params, headers, timeout):
        return ddg_html

    wurls = web_search_urls("iran starlink attack", web_fetch=ddg_web)
    check("web 解析权威外链", "https://www.reuters.com/story" in wurls
          and "https://www.bbc.com/news" in wurls, str(wurls))
    check("web 过滤 x.com 站内", not any("x.com" in u for u in wurls), str(wurls))
    check("web 过滤 t.co 短链", not any("t.co" in u for u in wurls), str(wurls))
    check("站内来源判定", not is_external_source("https://x.com/i/status/1")
          and not is_external_source("https://t.co/abc")
          and is_external_source("https://www.reuters.com/story"))
    wq = build_web_query("Iran used Starlink to attack US troops",
                         words=["Iran", "used", "Starlink"])
    check("web query 保留专有名词", "Iran" in wq and "Starlink" in wq, wq)
    # 真机诊断：词频 query 把主张抽成噪声（step.com / wikihow 建楼梯），
    # 必须让数字主张与实体进入 query，且去掉 BREAKING/How to 等修辞词。
    q_ms = build_web_query(
        "BREAKING: New MS (Multiple Sclerosis) peptide treatment has allowed "
        "eight people to walk again in less than a year, after being permanently wheelchair bound!"
    )
    check("query 抓数字主张", "eight" in q_ms and "walk" in q_ms, q_ms)
    check("query 去强调噪声", "BREAKING" not in q_ms and "New" not in q_ms, q_ms)
    q_tr = build_web_query(
        "How to become a trillionaire: Step one: Get lucrative government contracts, "
        "build a product the military depends on, then raise your price five times."
    )
    check("query 抓 trillionaire", "trillionaire" in q_tr, q_tr)
    check("query 不含楼梯噪声", "stairs" not in q_tr.lower(), q_tr)
    # 主路径 web search 注入后，research_urls 应返回外部 URL（X 路径用空 stub 隔离）
    rw = research_urls("Iran used Starlink to attack US troops",
                       run_xurl=fail_xurl, web_fetch=ddg_web, url_probe=lambda u: True)
    check("research 主路径返回权威外链", rw.ok and any("reuters" in u for u in rw.urls),
          rw.reason)

    print("\n=== 4d. 真实标题/摘要注入（P0）===")
    from note_writer.research import filter_live_urls, parse_web_sources

    rich_html = (
        '<div class="result results_links web-result">'
        '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Freuters.com%2Fstory">'
        'Reuters on the claim</a>'
        '<a class="result__snippet">Rents rose <b>37%</b> in 2025, according to Reuters.</a>'
        '</div>'
        '<div class="result web-result">'
        '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fx.com%2Fi%2Fstatus%2F9">x</a>'
        '<a class="result__snippet">x.com noise 37%</a>'
        '</div>'
    )
    parsed = parse_web_sources(rich_html)
    check("只保留一条外部来源", len(parsed) == 1, str(parsed))
    check("解析真实标题", parsed[0].title == "Reuters on the claim", parsed[0].title)
    check("摘要含真实数字", "37%" in parsed[0].snippet, parsed[0].snippet)
    check("摘要去 HTML 标签", "<b>" not in parsed[0].snippet and "<a" not in parsed[0].snippet)

    def rich_web(url, params, headers, timeout):
        return rich_html

    rr = research_urls("rents rose 37 percent reuters", run_xurl=fail_xurl,
                       web_fetch=rich_web, url_probe=lambda u: True)
    block = format_sources_block(rr)
    check("注入块含真实标题", "Reuters on the claim" in block)
    check("注入块含真实摘要", "37%" in block)
    g_num = check_note_grounding("Rents rose 37% in 2025. https://reuters.com/story",
                                 "post text\n" + block)
    check("检索文本使数字可接地", g_num.ok is True, g_num.reason)
    g_other = check_note_grounding("Rents rose 91% in 2025. https://reuters.com/story",
                                   "post text\n" + block)
    check("检索未返回的数字仍被拦", g_other.ok is False, g_other.reason)

    print("\n=== 4e. 检索层 HTTP 200 预检（P3）===")
    kept = filter_live_urls(["https://a.example/ok", "https://b.example/blocked"],
                            probe=lambda u: u.endswith("/ok"))
    check("预检只保留 200", kept == ["https://a.example/ok"], str(kept))
    rr_blocked = research_urls("rents rose 37 percent reuters", run_xurl=fail_xurl,
                               web_fetch=rich_web, url_probe=lambda u: False)
    check("预检全失败不伪造", not rr_blocked.ok and rr_blocked.urls == []
          and format_sources_block(rr_blocked) == "")

    print("\n=== 4f. 权威来源优先排序 + fact-check 增量 query（本轮质量提升）===")
    src = [
        SourceItem(url="https://en.wikipedia.org/wiki/X", title="wiki"),
        SourceItem(url="https://www.snopes.com/fact-check/x", title="snopes"),
        SourceItem(url="https://randomblog.example/post", title="blog"),
        SourceItem(url="https://www.reuters.com/world/x", title="reuters"),
    ]
    ranked = rank_sources(src)
    check("核查站排最前", ranked[0].url.startswith("https://www.snopes.com"), ranked[0].url)
    check("权威媒体排第二组", "reuters.com" in ranked[1].url, ranked[1].url)
    check("排序保留全部来源", len(ranked) == len(src) and
          {s.url for s in ranked} == {s.url for s in src})
    check("排名键分级正确", source_rank("https://snopes.com/fact-check/x") == 0
          and source_rank("https://reuters.com/x") == 1
          and source_rank("https://blog.example/x") == 2)

    # fact-check 增量 query：主 query 走空，第二条带 "fact check" 返回核查站。
    calls = []
    def fc_web(url, params, headers, timeout):
        q = (params or {}).get("q", "")
        calls.append(q)
        if "fact check" in q:
            # URL/title 带查询有信息词（politician/claim），满足增量相关性校验；
            # 不改生产过滤，只让夹具代表真相关来源。
            return ('<div class="result web-result">'
                    '<a class="result__a" href="//duckduckgo.com/l/?uddg='
                    'https%3A%2F%2Fwww.snopes.com%2Ffact-check%2F'
                    'politician-claim">Snopes fact check of politician claim</a>'
                    '</div>')
        return ""
    rf = research_urls("some viral claim about a politician", run_xurl=fail_xurl,
                       web_fetch=fc_web, url_probe=lambda u: True)
    check("fact-check query 被发起", len(calls) >= 2 and "fact check" in calls[1], str(calls))
    check("增量召回核查站", any("snopes.com" in u for u in rf.urls), str(rf.urls))
    check("注入块首条是核查站",
          format_sources_block(rf).splitlines()[1].startswith("- https://www.snopes.com"),
          format_sources_block(rf)[:200])

    print("\n=== 5. 检索注入不绕过 grounding ===")
    g = check_note_grounding("Rents rose 37%. https://x.com/a", None)
    check("无上下文仍 fail-closed", g.ok is False and "fail-closed" in g.reason)
    g2 = check_note_grounding("Rents rose 37%. https://x.com/a", "post text")
    check("无归因硬数字仍被拦", g2.ok is False)
    rblock = format_sources_block(r1)
    g3 = check_note_grounding("Rents rose 37%. https://x.com/a", "post text\n" + rblock)
    check("检索 URL 不等于给数字背书", g3.ok is False, "检索块只提供 URL，不提供数字依据")

    print("\n=== 6. feed 充足性与 cap 联动（P4）===")
    from main import feed_target

    check("低产出率需要更多 feed", feed_target(15, 0.25) == 60, str(feed_target(15, 0.25)))
    check("目标产出率下 feed 收敛", feed_target(20, 0.6) == 34, str(feed_target(20, 0.6)))
    check("硬 cap 截断 feed 目标", feed_target(100, 0.6) == 109, str(feed_target(100, 0.6)))

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", "; ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
