"""连续多查询测 bing_proxy 稳定性（免费）。"""
import sys
sys.path.insert(0, "scripts")
sys.path.insert(0, "src")
from bing_proxy import bing_search

QS = [
    "Iran Makran forward base ship",
    "Iran does not have aircraft carrier",
    "makran warship wikipedia",
    "Reuters Iran navy Makran",
]
for q in QS:
    try:
        r = bing_search(q, count=5)
    except Exception as exc:  # noqa: BLE001
        print(f"{q!r}: ERROR {type(exc).__name__} {exc}")
        continue
    print(f"{q!r}: {len(r)}")
    for s in r[:3]:
        print("   -", s["title"][:80], "|", s["url"][:60])
