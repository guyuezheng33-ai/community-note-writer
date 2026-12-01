"""query 构造策略受控实验（2026-12-01）。

问题：真实诊断里 9/25 帖 web_search 返回空，需区分是 query 质量差还是 DDG 限流。
方法：对这 9 条真实帖文，用多种 query 策略各检索一次，比较召回数；
      同一 query 连测两次以识别限流（第二次若同样空→非随机故障）。
不发真实提交、零配额、不预填结论。
"""
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from cnapi.xurl_util import run_xurl
from note_writer import research

DIAG = ROOT / "data" / "ops" / "retrieval_diagnosis.json"
OUT = ROOT / "data" / "ops" / "query_strategy_probe.json"


def strategies(text: str) -> dict[str, str]:
    """多种 query 策略，全部只用帖子里真实出现的词。"""
    s: dict[str, str] = {}
    s["current"] = research.build_web_query(text, words=research.build_queries(text))
    # 专有名词块（原文里连续大写词）
    proper = re.findall(r"\b[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)*\b", text or "")
    proper = [p for p in proper if p.lower() not in {"the", "in", "a", "https", "http"}]
    s["proper_3"] = " ".join(proper[:3])
    # 数字主张短语
    nums = re.findall(r"\b(?:\d+[%]?|\b(?:thirty|dramatic|five|seven|million|billion)\b)[^.!?\n]{0,40}", text or "", re.IGNORECASE)
    s["numeric"] = " ".join(nums[:1]) if nums else ""
    # 首句前 8 词
    first = re.split(r"[.!?\n]", text or "")[0]
    words = re.findall(r"[A-Za-z][\w'-]*", first)
    s["first_8"] = " ".join(words[:8])
    # 最短（2 个最独特词）
    freq: dict[str, int] = {}
    for w in research.build_queries(text, max_queries=10):
        freq[w] = freq.get(w, 0) + 1
    s["short_2"] = " ".join(sorted(freq, key=lambda w: (-freq[w], w))[:2])
    return s


def main() -> int:
    diag = json.loads(DIAG.read_text(encoding="utf-8"))
    empty_ids = [pid for pid, d in diag["per_post"].items() if d.get("web_search_n") == 0]
    if not empty_ids:
        print("No empty-query posts in diagnosis; nothing to probe.")
        return 0
    q = "/2/tweets?ids=" + ",".join(empty_ids) + "&tweet.fields=text"
    payload = run_xurl(["xurl", q])
    texts = {x["id"]: x["text"] for x in (payload.get("data") or []) if x.get("text")}
    print(f"Probing {len(texts)} real empty-query posts with multiple strategies")

    results: dict[str, dict] = {}
    for pid, text in texts.items():
        per: dict[str, dict] = {}
        for name, query in strategies(text).items():
            if not query.strip():
                per[name] = {"query": query, "n": None, "note": "empty query"}
                continue
            n1 = len(research.web_search_sources(query))
            time.sleep(0.3)
            n2 = len(research.web_search_sources(query))
            per[name] = {"query": query, "n1": n1, "n2": n2}
        results[pid] = per

    # 汇总每种策略的召回率
    summary: dict[str, dict] = {}
    for name in ("current", "proper_3", "numeric", "first_8", "short_2"):
        vals = [results[p][name] for p in results if name in results[p] and results[p][name].get("n1") is not None]
        n_posts = len(vals)
        hit = sum(1 for v in vals if v["n1"] > 0)
        total = sum(v["n1"] for v in vals)
        both_empty = sum(1 for v in vals if v.get("n1") == 0 and v.get("n2") == 0)
        summary[name] = {"posts": n_posts, "hit_posts": hit, "total_results": total,
                         "both_runs_empty": both_empty}
        print(f"{name:10} hit {hit}/{n_posts} posts, {total} results, both-empty {both_empty}")

    OUT.write_text(json.dumps({"n_posts": len(texts), "summary": summary, "per_post": results},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
