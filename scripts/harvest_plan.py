"""把 SEARCH_CACHE_TRACE 的漏检清单变成可执行的人工检索计划。

用法：
    $env:PYTHONPATH='src'
    python scripts\\harvest_plan.py data\\ops\\cache_trace_1223.jsonl --top 12

输出每条：cache key、建议的短检索式（Bing 长查询会被拆词，短式命中率最高）、原始 query。
搜到结果后用 scripts\\cache_put.py 写回，key 必须与表里一致。
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_TRUNC = re.compile(r"\b(fact check|site:\S+)\b", re.I)
_FILLER = re.compile(r"\b(the|a|an|of|to|in|on|for|and|or|is|are|was|were|that|this|it)\b", re.I)


def short_query(query: str, max_words: int = 6) -> str:
    q = _TRUNC.sub(" ", query)
    q = re.sub(r"\s+", " ", q).strip()
    words = [w for w in q.split(" ") if w and not _FILLER.fullmatch(w)]
    seen: list[str] = []
    for w in words:
        if len(w) < 3:
            continue
        if w not in seen:
            seen.append(w)
        if len(seen) >= max_words:
            break
    return " ".join(seen) or q


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("trace")
    ap.add_argument("--top", type=int, default=12)
    args = ap.parse_args()
    path = Path(args.trace)
    if not path.exists():
        print(f"trace not found: {path}")
        return 2
    rows: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("hits"):
            continue
        rows.setdefault(str(rec.get("key")), str(rec.get("query") or ""))
    print(f"misses: {len(rows)} unique")
    for key, q in list(rows.items())[: args.top]:
        print(f"{key}  search=\"{short_query(q)}\"  <- {q[:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
