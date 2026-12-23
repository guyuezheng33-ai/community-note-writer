"""Bing（走本地代理 7897 + chrome 指纹）直连检索，零成本替代人工浏览器桥。

背景（2026-12-23 17:4x 实测）：直连 cn.bing.com 会按 IP 返回与 query 无关的垃圾页
（法文查询给 bilibili、英文查询给淘宝），浏览器里 ensearch=1 也会退化；但同一条
查询走 Clash 7897 出口 + curl_cffi impersonate=chrome + ensearch=1&cc=US 时
HTTP 200、115KB、结果里 22 次命中目标词，是真结果。

用法：
  python scripts/bing_proxy.py --query "..." --show
  python scripts/bing_proxy.py --query "..." --key <cache key>   # 写进 search_cache
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import html
import urllib.parse

sys.path.insert(0, "src")
from curl_cffi import requests as creq  # noqa: E402

from note_writer.httpfetch import _ca_bundle  # noqa: E402

CA = _ca_bundle()
PROXY = {
    "http": os.getenv("PROXY_URL", "http://127.0.0.1:7897"),
    "https": os.getenv("PROXY_URL", "http://127.0.0.1:7897"),
}
HDR = {
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_BLOCK = re.compile(r'<li class="b_algo".*?</li>', re.S)
_H2A = re.compile(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_P = re.compile(r"<p[^>]*>(.*?)</p>", re.S)
_TAG = re.compile(r"<[^>]+>")


def _clean(s: str) -> str:
    return html.unescape(_TAG.sub("", s or "")).replace("\u200b", "").strip()


def _real_url(href: str) -> str:
    """bing 的 ck/a 跳转链里 u=a1<base64url> 才是真地址。"""
    if "bing.com/ck/a" not in href:
        return href
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
    u = (qs.get("u") or [""])[0]
    if not u:
        return href
    if u.startswith("a1"):
        raw = u[2:]
        raw += "=" * (-len(raw) % 4)
        try:
            return base64.urlsafe_b64decode(raw).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return href
    return u


def bing_search(query: str, count: int = 8, timeout: int = 25) -> list[dict]:
    url = (
        "https://www.bing.com/search?q="
        + urllib.parse.quote_plus(query)
        + "&ensearch=1&setlang=en-US&cc=US&count=%d" % max(count, 10)
    )
    r = creq.get(url, impersonate="chrome", timeout=timeout, proxies=PROXY,
                 verify=CA, headers=HDR)
    if r.status_code != 200:
        raise RuntimeError(f"bing_proxy_http_{r.status_code}")
    body = r.text
    out: list[dict] = []
    for blk in _BLOCK.findall(body):
        m = _H2A.search(blk)
        if not m:
            continue
        href = _real_url(m.group(1))
        title = _clean(m.group(2))
        para = _P.search(blk)
        snippet = _clean(para.group(1)) if para else ""
        if not title or not href.startswith("http"):
            continue
        out.append({"url": href, "title": title, "snippet": snippet})
        if len(out) >= count:
            break
    return out


def _cache_dir() -> str:
    from note_writer import research
    return research._cache_dir()


def write_cache(key: str, query: str, sources: list[dict]) -> str:
    d = _cache_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{key}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"key": key, "query": query, "sources": sources,
                   "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}, f, ensure_ascii=False, indent=1)
    return path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--query", required=True)
    ap.add_argument("--key", default="")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--count", type=int, default=8)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    src = bing_search(a.query, count=a.count)
    if not a.quiet:
        print(f"[bing] {a.query!r} -> {len(src)} sources")
        if a.show:
            for s in src:
                print(" -", s["title"][:90])
                print("   ", s["url"][:110])
                print("   ", s["snippet"][:130])
    if a.key:
        if not src:
            raise SystemExit("no sources, refuse to write empty cache")
        p = write_cache(a.key, a.query, src)
        print("wrote", p)


if __name__ == "__main__":
    main()

