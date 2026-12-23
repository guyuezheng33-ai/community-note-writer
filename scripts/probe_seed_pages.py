r"""零成本盘点：请求者自带 seed 链接到底能不能给出"判定级"证据。

背景：2026-12-24 全天 0 提交，卡在"没有核查站/权威来源"。而 feed 里 1/3 的帖带
`suggested_source_links`（X 侧人工挑的依据）。这里对当前 feed 逐条真实抓取 seed 页，
只用 HTTP、不调 LLM，回答一个问题：有多少帖的 seed 页能拿到**真正含帖内实体/数字**
的正文段落（=可以直接当依据写）。

输出每帖一行：id / 语言 / req / seed 链接数 / 成功抓到正文的链接数 / 命中实体的链接数 / 最佳 host。
另给汇总：能用的帖数、按 host 类型分布。

用法：$env:PYTHONPATH='src'; python scripts\probe_seed_pages.py [--max-posts 40]
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes  # noqa: E402
from note_writer.httpfetch import fetch_text  # noqa: E402
from note_writer.research import strip_links_and_handles  # noqa: E402

FACTCHECK_HOSTS = ("snopes", "politifact", "factcheck", "leadstories", "fullfact", "afp",
                   "reuters", "apnews", "bbc", "npr", "nytimes", "washingtonpost", "theguardian",
                   "france24", "lemonde", "spiegel", "elpais", "abc.net", "cbc.ca", "cnn",
                   "forbes", "bloomberg", "economist", "who.int", "worldbank", "imf.org",
                   "europa.eu", "gov", "edu", "statcan", "oecd")
SOCIAL = ("x.com", "twitter.com", "t.co", "instagram", "facebook", "tiktok", "youtube",
          "reddit", "threads", "bsky", "telegram", "linkedin")
JUNK = ("bing.com", "google.com", "baidu.com", "taobao", "tmall", "douban", "zhihu")


def host_kind(url: str) -> str:
    try:
        h = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return "bad"
    if any(s in h for s in SOCIAL):
        return "social"
    if any(s in h for s in JUNK):
        return "junk"
    if any(s in h for s in FACTCHECK_HOSTS):
        return "auth"
    return "other"


def claim_tokens(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]{3,}", strip_links_and_handles(text))
            if w.lower() not in {"that", "this", "with", "from", "they", "have", "what", "when",
                                 "will", "your", "about", "there", "which", "their", "been"}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-posts", type=int, default=40)
    args = ap.parse_args()

    posts = get_posts_eligible_for_notes(max_results=100, test_mode=False)
    print(f"feed posts: {len(posts)}", flush=True)
    rows = []
    usable = 0
    for p in posts[: args.max_posts]:
        links = [s.get("url") or s.get("link") or ""
                 for s in (getattr(p, "suggested_source_links_with_counts", None) or [])[:4]
                 if isinstance(s, dict)]
        links = [u for u in links if u.startswith("http")]
        if not links:
            continue
        text = (p.post.text or "") + " " + " ".join(
            (s.get("suggestion") or s.get("text") or "")
            for s in (getattr(p, "note_request_suggestions", None) or [])[:2]
            if isinstance(s, dict))
        toks = claim_tokens(text)
        got = hit = 0
        best_host = ""
        for u in links:
            kind = host_kind(u)
            if kind in ("social", "junk"):
                continue
            try:
                body = fetch_text(u, timeout=20)
            except Exception:  # noqa: BLE001
                body = ""
            body = re.sub(r"<[^>]+>", " ", body or "")
            if len(body) < 200:
                continue
            got += 1
            overlap = len(toks & claim_tokens(body))
            if overlap >= 2:
                hit += 1
                if not best_host:
                    best_host = (urlsplit(u).hostname or "") + f"(ov={overlap})"
            elif not best_host:
                best_host = (urlsplit(u).hostname or "") + f"(ov={overlap})"
        if hit:
            usable += 1
        rows.append((p.post.post_id, (p.post.lang or "?"), len(getattr(p, "note_request_suggestions", None) or []),
                     len(links), got, hit, best_host))
    print(f"{'id':>20} lang req seeds got hit best", flush=True)
    for r in rows:
        print(f"{r[0]:>20} {r[1]:>4} {r[2]:>3} {r[3]:>5} {r[4]:>3} {r[5]:>3} {r[6]}", flush=True)
    print(f"\nposts with seed links: {len(rows)} · usable(>=2 token overlap): {usable}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
