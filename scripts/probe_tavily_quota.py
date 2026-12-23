"""Tavily keyless 真实配额探针（2026-12-24）。

目的：keyless 是"按 IP + 10 分钟窗口"的硬限流（429 带 Retry-After: 600）。
要知道一个窗口里到底能发几条，才能把 `TAVILY_MIN_INTERVAL_SEC` 定到"刚好不撞墙"
的间隔，而不是每轮打满撞 429 后整轮 0 产出。

用法：
    & '.\.venv\Scripts\python.exe' 'scripts\probe_tavily_quota.py' [--calls N] [--gap SEC]

输出：每行一条 `#i status=... retry_after=... ok_total=...`，最后一行给结论。
零成本（keyless 免费），只花 HTTP。
"""

from __future__ import annotations

import argparse
import time

import requests

from note_writer.httpfetch import _ca_bundle

URL = "https://api.tavily.com/search"
HDR = {"Content-Type": "application/json", "X-Tavily-Access-Mode": "keyless"}


def one(i: int) -> tuple[int, str]:
    r = requests.post(
        URL,
        json={"query": f"Iran tanker converted warship fact check {i}", "max_results": 3},
        headers=HDR,
        timeout=20,
        verify=_ca_bundle(),
    )
    return r.status_code, str(r.headers.get("Retry-After") or "")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--calls", type=int, default=12)
    ap.add_argument("--gap", type=float, default=20.0)
    args = ap.parse_args()
    ok = 0
    t0 = time.time()
    for i in range(args.calls):
        status, ra = one(i)
        if status == 200:
            ok += 1
        print(f"#{i} t={time.time() - t0:.0f}s status={status} retry_after={ra} ok_total={ok}", flush=True)
        if status == 429:
            print(f"RESULT: {ok} successes then 429 at gap={args.gap}s, retry_after={ra}s", flush=True)
            return
        time.sleep(args.gap)
    print(f"RESULT: {ok}/{args.calls} all 200 at gap={args.gap}s (limit not reached)", flush=True)


if __name__ == "__main__":
    main()
