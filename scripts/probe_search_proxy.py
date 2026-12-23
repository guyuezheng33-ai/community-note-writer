"""测代理下哪家搜索引擎还能出真结果（免费，不烧钱）。"""
import re
import sys
from curl_cffi import requests as creq

sys.path.insert(0, "src")
from note_writer.httpfetch import _ca_bundle

CA = _ca_bundle()
Q = '"Makran" Iran converted tanker warship'
PROXY = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}

TARGETS = [
    ("bing", "https://www.bing.com/search?q={q}&ensearch=1&setlang=en-US&cc=US"),
    ("google", "https://www.google.com/search?q={q}&hl=en&num=10"),
    ("brave", "https://search.brave.com/search?q={q}&source=web"),
    ("mojeek", "https://www.mojeek.com/search?q={q}"),
    ("startpage", "https://www.startpage.com/sp/search?query={q}"),
    ("yandex", "https://yandex.com/search/?text={q}&lr=87"),
]

for name, tpl in TARGETS:
    url = tpl.format(q=Q.replace('"', "%22").replace(" ", "+"))
    try:
        r = creq.get(url, impersonate="chrome", timeout=25, proxies=PROXY, verify=CA,
                     headers={"Accept-Language": "en-US,en;q=0.9"})
        body = r.text
        low = body.lower()
        print(f"{name}: HTTP {r.status_code} len={len(body)} makran={low.count('makran')} iran={low.count('iran')}")
        if low.count("makran") >= 2:
            anchors = re.findall(r"<a[^>]*>([^<]{10,120})</a>", body)
            seen = [a.strip() for a in anchors if "makran" in a.lower() or "iran" in a.lower()][:5]
            print("   titles:", seen)
    except Exception as exc:  # noqa: BLE001
        print(f"{name}: ERROR {type(exc).__name__} {exc}")
