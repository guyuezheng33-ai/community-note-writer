"""离线证据探针（2026-12-24）：给一段 claim，跑一遍 research_urls，
打印命中的来源、正文长度与强度分。

用途：不碰 X API、不花 LLM 钱，直接看"这条 claim 拿不拿得到可判定证据"。
用法：
    $env:PYTHONPATH='src'; & '.\.venv\Scripts\python.exe' 'scripts\probe_local_claim.py' "claim text here"
"""

from __future__ import annotations

import sys

from dotenv import load_dotenv

from note_writer import research as R

load_dotenv(".env")  # 探针也必须读真实 .env，否则 SEARCH_BACKENDS 会退回默认值


def main() -> None:
    claim = " ".join(sys.argv[1:]).strip()
    if not claim:
        print("need a claim string")
        return
    res = R.research_urls(claim)
    print("available:", res.available, "| reason:", res.reason)
    print("sources:", len(res.sources),
          "| factcheck:", getattr(res, "factcheck_hits", None),
          "| authoritative:", getattr(res, "authoritative_hits", None),
          "| weak_only:", res.weak_only)
    for s in res.sources[:6]:
        print(f"- rank={R.source_rank(s)} {s.url[:70]}")
        print(f"  title={s.title[:80]}")
        print(f"  snippet[{len(s.snippet)}]={s.snippet[:180]}")
    try:
        print("strength:", R._max_source_strength(res, claim))
    except Exception as exc:  # noqa: BLE001
        print("strength unavailable:", type(exc).__name__, exc)


if __name__ == "__main__":
    main()
