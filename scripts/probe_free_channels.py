"""测免费可用检索通道（走代理）：GDELT doc API / Google News RSS / Bing News RSS / Wikipedia。"""
import json
import sys
import urllib.parse as up

sys.path.insert(0, "src")
from curl_cffi import requests as creq
from note_writer.httpfetch import _ca_bundle

CA = _ca_bundle()
PROXY = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
       "Accept-Language": "en-US,en;q=0.9"}
Q = "Iran Makran warship"


def show(name, ok, detail):
    print(f"{name}: {'OK' if ok else 'FAIL'} {detail}")


# 1) GDELT
try:
    u = ("https://api.gdeltproject.org/api/v2/doc/doc?query=" + up.quote(Q)
         + "&mode=artlist&maxrecords=10&format=json&sort=hybridrel")
    r = creq.get(u, impersonate="chrome", timeout=25, proxies=PROXY, verify=CA, headers=HDR)
    arts = []
    if r.status_code == 200:
        try:
            arts = (r.json().get("articles") or [])
        except Exception:
            arts = []
    show("gdelt", bool(arts), f"http={r.status_code} n={len(arts)} first={(arts[0]['title'][:70] if arts else '')}")
except Exception as e:
    show("gdelt", False, f"{type(e).__name__} {e}")

# 2) Google News RSS
try:
    u = ("https://news.google.com/rss/search?q=" + up.quote_plus(Q)
         + "&hl=en-US&gl=US&ceid=US:en")
    r = creq.get(u, impersonate="chrome", timeout=25, proxies=PROXY, verify=CA, headers=HDR)
    import re
    items = re.findall(r"<item>(.*?)</item>", r.text, re.S)
    show("gnews_rss", bool(items), f"http={r.status_code} n={len(items)} len={len(r.text)}")
except Exception as e:
    show("gnews_rss", False, f"{type(e).__name__} {e}")

# 3) Bing News RSS
try:
    u = ("https://www.bing.com/news/search?q=" + up.quote_plus(Q) + "&format=RSS")
    r = creq.get(u, impersonate="chrome", timeout=25, proxies=PROXY, verify=CA, headers=HDR)
    import re
    items = re.findall(r"<item>(.*?)</item>", r.text, re.S)
    titles = re.findall(r"<title>(.*?)</title>", r.text, re.S)[:3]
    show("bingnews_rss", bool(items), f"http={r.status_code} n={len(items)} titles={titles}")
except Exception as e:
    show("bingnews_rss", False, f"{type(e).__name__} {e}")

# 4) Wikipedia search
try:
    u = ("https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch="
         + up.quote(Q) + "&format=json&srlimit=5")
    r = creq.get(u, impersonate="chrome", timeout=25, proxies=PROXY, verify=CA, headers=HDR)
    hits = (r.json().get("query", {}).get("search") or []) if r.status_code == 200 else []
    show("wiki_search", bool(hits), f"http={r.status_code} n={len(hits)} first={(hits[0]['title'] if hits else '')}")
except Exception as e:
    show("wiki_search", False, f"{type(e).__name__} {e}")
