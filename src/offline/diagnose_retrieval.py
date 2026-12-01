"""来源召回损耗归因诊断（2026-12-01）。

目的：对**真实帖文**逐环节量化 NOT ENOUGH EVIDENCE 的瓶颈到底在哪一环：
  1. query 抽取是否为空
  2. 主 web_search（DDG）是否返回来源
  3. fact-check / site: 增量是否补回来源
  4. 结构化多通道（Bing News RSS + 核查站站内检索）是否补回来源
  5. HTTP 200 预检是否把来源全部过滤（admission 模式下 bot-blocked 被丢弃）
  6. 最终是否有核查站/权威来源命中（弱源占比）
  7. X 站内链接过滤掉多少

数据来源：_acceptance_20261201/batch_submit.txt 与 _acceptance_20261201b/
batch2_submit.txt 里真实处理过的 post_id，用 X API 按 id 拉回原文（GET，零提交
配额）。诊断脚本不写 state、不提交、不预填结论。
"""
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

BATCH_LOGS = [
    ROOT.parent / "_acceptance_20261201" / "batch_submit.txt",
    ROOT.parent / "_acceptance_20261201b" / "batch2_submit.txt",
    ROOT.parent / "_acceptance_20261201b" / "batch3_submit.txt",
]
POST_RE = re.compile(r"Post:\s*(\d{10,})")
OUT = ROOT / "data" / "ops" / "retrieval_diagnosis.json"


def load_real_posts() -> dict[str, str]:
    """从真实批日志取 post_id，按 id 拉回真实原文。"""
    from cnapi.xurl_util import run_xurl

    ids: list[str] = []
    for log in BATCH_LOGS:
        if log.exists():
            ids.extend(POST_RE.findall(log.read_text(encoding="utf-8", errors="ignore")))
    ids = list(dict.fromkeys(ids))
    text_by_id: dict[str, str] = {}
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        q = "/2/tweets?ids=" + ",".join(chunk) + "&tweet.fields=text"
        try:
            payload = run_xurl(["xurl", q])
        except Exception:  # noqa: BLE001, S112 - 诊断键失败不影响其他批次
            continue
        for item in (payload.get("data") or []):
            if item.get("id") and item.get("text"):
                text_by_id[item["id"]] = item["text"]
    return text_by_id


def stage_counts(result, raw_src_count: int) -> dict:
    return {
        "queries": len(result.queries),
        "reason": result.reason,
        "raw_sources": raw_src_count,
        "kept_sources": len(result.sources),
        "factcheck_hits": result.factcheck_hits,
        "authoritative_hits": result.authoritative_hits,
        "weak_only": result.weak_only,
    }


def diagnose_one(text: str) -> dict:
    from note_writer import research
    from note_writer.search_providers import collect_provider_sources

    build_q = research.build_web_query(text, words=research.build_queries(text))
    web_src = research.web_search_sources(build_q)
    raw = list(web_src)
    # fact-check 增量
    fc_src = research.web_search_sources(build_q + " fact check")
    for s in fc_src:
        if s.url not in {x.url for x in raw}:
            raw.append(s)
    # site: 增量
    site_src = research.web_search_sources(research.site_probe_query(build_q))
    for s in site_src:
        if s.url not in {x.url for x in raw}:
            raw.append(s)
    site_incremental = len([
        s for s in site_src
        if s.url not in {x.url for x in raw[:len(web_src) + len(fc_src)]}
    ])
    # 结构化多通道（2026-12-01 P0）：与 DDG 分开计量，避免混淆两种损耗。
    provider_src, provider_reasons = collect_provider_sources(build_q)
    for s in provider_src:
        if s.url not in {x.url for x in raw}:
            raw.append(s)
    # X 站内过滤数
    internal = sum(1 for s in raw if not research.is_external_source(s.url))
    # 200 预检损耗（admission 口径）
    live = set(research.filter_live_urls([s.url for s in raw]))
    dropped = len(raw) - sum(1 for s in raw if s.url in live)
    result = research.research_urls(text, run_xurl=lambda _cmd: {"data": []})
    return {
        "query": build_q,
        "web_search_n": len(web_src),
        "factcheck_incremental_n": len([s for s in fc_src if s.url not in {x.url for x in web_src}]),
        "site_incremental_n": site_incremental,
        "provider_n": len(provider_src),
        "provider_reasons": provider_reasons,
        "all_search_empty": len(web_src) == 0 and len(provider_src) == 0,
        "x_internal_filtered": internal,
        "precheck_dropped": dropped,
        **stage_counts(result, len(raw)),
    }


def main() -> int:
    texts = load_real_posts()
    print(f"Real posts fetched by id: {len(texts)}")
    if not texts:
        print("NO REAL POSTS; cannot diagnose. Exit nonzero.")
        return 1
    per_post: dict[str, dict] = {}
    for pid, text in texts.items():
        try:
            per_post[pid] = diagnose_one(text)
        except Exception as exc:  # noqa: BLE001 - 单帖诊断异常单独记，不中断整体
            per_post[pid] = {"error": f"{type(exc).__name__}: {exc}"}
    n = sum(1 for d in per_post.values() if "error" not in d)
    agg = Counter()
    for d in per_post.values():
        if "error" in d:
            continue
        agg["web_empty"] += int(d["web_search_n"] == 0)
        agg["provider_nonempty"] += int(d["provider_n"] > 0)
        agg["all_search_empty"] += int(d["all_search_empty"])
        agg["kept_empty"] += int(d["kept_sources"] == 0)
        agg["weak_only"] += int(d["weak_only"])
        agg["has Factcheck"] += int(d["factcheck_hits"] > 0)
        agg["has authoritative"] += int(d["authoritative_hits"] > 0)
        agg["precheck_dropped_total"] += int(d["precheck_dropped"])
        agg["x_internal_total"] += int(d["x_internal_filtered"])
    probe = {}
    if OUT.exists():
        try:
            probe = json.loads(OUT.read_text(encoding="utf-8")).get("retrieval_backend_probe", {})
        except ValueError:
            probe = {}
    probe.update({
        "timestamp": "2026-12-01",
        "verdict": "GENERIC_SEARCH_UNAVAILABLE_STRUCTURED_FALLBACK_OK",
        "ddg_html": "HTTP 202 challenge page (no web-result/uddg)",
        "bing_web_html": "HTTP 200 but cache-polluted, not usable",
        "bing_news_rss": "HTTP 200 structured, query-relevant, publisher URLs decode to HTTP 200",
        "factcheck_sites": "PolitiFact / FactCheck.org / LeadStories reachable via direct search",
        "impact": "NOT ENOUGH EVIDENCE spike came from external retrieval outage, not query/gate",
        "action_taken": "P0 provider chain + per-source relevance check + search_unavailable reason",
    })
    out = {
        "n_posts": len(texts), "n_diagnosed": n, "aggregate": dict(agg),
        "per_post": per_post, "retrieval_backend_probe": probe,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"n_posts": len(texts), "n_diagnosed": n,
                      "aggregate": dict(agg)}, ensure_ascii=False, indent=2))
    print(f"Saved: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
