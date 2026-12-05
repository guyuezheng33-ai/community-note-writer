"""今日问题回归验收（2026-11-30）：每条断言对应一个真实发生过的问题。

全部为离线/mock，不消耗提交配额、不发真实写注请求。

覆盖：
  P1/P2  openweight 记账模型名与启动 key 校验不再沿用 xAI 默认值；
  P3     cap 已达标不再误报 RAISE（suggested_cap 仍等于当前 cap）；
  P5     真实 probe 来源回放：核查站排在百科/个人站前、增量 query 不替换主 query；
  P6     web query 的词只能来自原帖文本（防止虚构主张进入检索实验）；
  P9     gated 原因可分类定位（claim floor / grounding / URL / tone）。

判据零放宽：本脚本不触碰 gate 阈值、selection_score 或 _rank_posts。
"""
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def main() -> int:
    import main as main_mod

    print("=== P1/P2. openweight 配置记账与启动 key ===")
    os.environ["LLM_PROVIDER"] = "openweight"
    os.environ["OPENWEIGHT_MODEL"] = "qwen3.8-27b"
    check("openweight 记账不回退 grok-4.3",
          main_mod._provider_model() == ("openweight", "qwen3.8-27b"),
          str(main_mod._provider_model()))
    check("openweight 启动校验 OPENWEIGHT_API_KEY",
          main_mod._provider_spec("openweight")[0] == "OPENWEIGHT_API_KEY")

    print("\n=== P3. 飞轮 cap 已达标口径 ===")
    from ops.flywheel import MIN_CAP_FOR_WEEK, advise

    ok = advise(0.8, 40, current_cap=MIN_CAP_FOR_WEEK)
    check("达标后不再误报 RAISE", ok.action == "KEEP", ok.action)
    check("达标后建议值不下调", ok.suggested_cap == MIN_CAP_FOR_WEEK)
    higher = advise(0.8, 40, current_cap=20)
    check("高于周线的 cap 不被回退", higher.suggested_cap == 20 and higher.action == "KEEP")

    print("\n=== P5a. 真实 probe 来源排序回放 ===")
    from note_writer.research import SourceItem, rank_sources, source_rank

    # 域名逐字取自 _acceptance_20261130_quality/probe_factcheck_query.txt 的真实回执。
    real_urls = [
        "https://www.britannica.com/topic/Founding-Fathers",
        "https://usconstitution.net/religion.html",
        "https://www.snopes.com/fact-check/example/",
        "https://www.politifact.com/factchecks/example/",
        "https://www.newarab.com/news/example",
        "https://justthenews.com/example",
        "https://en.wikipedia.org/wiki/Example",
        "https://www.facebook.com/example",
        "https://news.meaww.com/fact-check/example",
        "https://www.the-independent.com/news/example",
    ]
    check("核查站排 0", source_rank("https://www.snopes.com/x") == 0)
    check("权威媒体排 1", source_rank("https://www.the-independent.com/x") == 1)
    check("百科不进权威组", source_rank("https://en.wikipedia.org/x") == 2)
    check("SourceItem 与 URL 排序键一致",
          source_rank(SourceItem(url=real_urls[2])) == source_rank(real_urls[2]))
    ranked = rank_sources([SourceItem(url=u) for u in real_urls])
    urls = [s.url for s in ranked]
    check("真实回放：snopes 排在 wikipedia 前",
          urls.index(real_urls[2]) < urls.index(real_urls[6]))
    check("真实回放：politifact 排在 britannica 前",
          urls.index(real_urls[3]) < urls.index(real_urls[0]))
    check("真实回放：meaww fact-check 排在 facebook 前",
          urls.index(real_urls[8]) < urls.index(real_urls[7]))
    check("只排序不剔除（10 条全保留）", len(ranked) == len(real_urls))

    print("\n=== P5b. fact-check 增量不替换主 query（mock 检索）===")
    from note_writer.research import build_queries, build_web_query, research_urls

    def fake_fetch(_url, params, _headers, _timeout):
        q = params.get("q", "")
        if q.endswith(" fact check"):
            # URL/title 带查询有信息词（hijab/report），age 过关且相关性校验过关；
            # 不是放宽 RELEVANCE_FILTER_INCREMENTAL，而是让夹具成为真相关来源。
            return (
                '<div class="web-result"><a class="result__a" '
                'href="/l/?uddg=https%3A%2F%2Fwww.snopes.com%2Ffact-check%2F'
                'el-sayed-hijab-report">Snopes fact check on El-Sayed hijab report</a></div>'
            )
        return (
            '<div class="web-result"><a class="result__a" '
            'href="/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FX">Wiki</a></div>'
        )

    post = "Abdul El-Sayed ordered women in his office to wear hijabs, report says"
    result = research_urls(post, web_fetch=fake_fetch, url_probe=lambda _u: True,
                           run_xurl=lambda _cmd: {})
    got = [s.url for s in result.sources]
    check("主 query 来源保留（增量而非替换）", any("wikipedia.org" in u for u in got), str(got))
    check("fact-check 来源被补回", any("snopes.com" in u for u in got), str(got))
    check("补回后权威源排在前", got and "snopes.com" in got[0], str(got))
    # 与 research_urls 内部调用口径一致：words 来自 build_queries（X 单词 query）。
    wq = build_web_query(post, words=build_queries(post))
    check("queries 记录主 query", wq in result.queries, str(result.queries))
    check("queries 记录 fact-check 增量 query", wq + " fact check" in result.queries)

    print("\n=== P6. query 词必须来自原帖（防虚构主张实验）===")
    original = "Founding Fathers Christian Freedom Religion about denominations talking they"
    q_tokens = build_web_query(original).split()
    check("query 非空", bool(q_tokens))
    check("每个 query 词都出现在原帖",
          all(t.lower() in original.lower() for t in q_tokens), str(q_tokens))
    invented = original + " established a national religion"
    check("虚构主张会改变 query（证明输入由原帖决定）",
          build_web_query(original) != build_web_query(invented))

    print("\n=== P9. gated 原因可定位 ===")
    outcomes = [
        ("gated", "claim_opinion -4.329 < hard floor -2.5"),
        ("gated", "grounding gate: number not traceable"),
        ("gated", "URL check failed: https://x -> 404"),
        ("gated", "tone gate: abusive language"),
        ("submitted", ""),
    ]
    buckets = main_mod.summarize_gated(outcomes)
    expected = Counter({"claim_floor": 1, "grounding": 1, "url": 1, "tone": 1})
    check("四类 gated 原因被正确分类", buckets == expected, str(dict(buckets)))
    check("非 gated 结果不计入", sum(buckets.values()) == 4)

    print("\n=== P10. 检索服务降级可观测（2026-12-01）===")
    from note_writer import research as rs
    # 反爬空首页（HTTP 200 但无结果块）必须被识别为 challenge，而不是"无结果"。
    challenge = "<html><head><title>DuckDuckGo</title></head><body><div>empty</div></body></html>"
    check("挑战页被识别为 empty_page", rs.search_page_health(challenge) == "empty_page(challenge)",
          rs.search_page_health(challenge))
    real_page = '<div class="web-result"><a class="result__a" href="https://x.com/a?uddg=https%3A%2F%2Fsnopes.com%2Fx">t</a></div>'
    check("正常结果页识别为 ok", rs.search_page_health("x" * 2000 + real_page) == "ok")
    # reason 必须显式带 health，避免静默降级被误判为 query 质量差。
    def fake_fetch(url, params, headers, timeout):
        return challenge
    rr = rs.research_urls("Haloti Ngata died 42", web_fetch=fake_fetch, run_xurl=lambda _c: {"data": []})
    check("检索降级写入 reason", "health=empty_page(challenge)" in rr.reason, rr.reason)
    # 真实无结果页（有结果块结构但解析不到）不应误报为 challenge。
    check("健康页无来源仍照常", rs.search_page_health("x" * 2000 + '<div class="web-result"></div>') == "ok")

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", "; ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
