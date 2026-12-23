"""轮前检索体检：所有网页检索通道都不可用时，整轮直接跳过，不烧 token。

2026-12-23 实测（见 RUNBOOK §8.23）：ddg 返回 202 challenge（任何出口都一样）、
bingnews 返回 empty_feed、bing 把查询拆成首词返回中文词典页、Harnyx 余额耗尽。
这种状态下跑一轮 = 20~40 次必然拒答的起草，纯浪费。

本模块只回答一个问题：**现在有没有至少一个能拿到真实网页来源的通道**。
- ddg：能解析出 ≥1 条外部来源才算可用；
- Harnyx：可用且不在冷却中才算可用；
- bing/bingnews：当前实测不可用，不参与判定（保留探测信号供日志排查）。
"""
from __future__ import annotations

import re

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_DDG_URL = "https://html.duckduckgo.com/html/"
_PROBE_QUERY = "latest news today"


def _ddg_page(fetch=None) -> str:
    if fetch is not None:
        return fetch(_DDG_URL, {"q": _PROBE_QUERY}, {"User-Agent": _UA}, 15)
    import requests

    r = requests.get(_DDG_URL, params={"q": _PROBE_QUERY},
                     headers={"User-Agent": _UA}, timeout=15)
    return r.text


def ddg_alive(fetch=None) -> tuple[bool, str]:
    """ddg 是否还能拿到结果页。

    判定不依赖 HTML 细节：只要页面里出现 result__a 或 od__a 结果链接，就算可用；
    出现 anomaly / challenge 字样，或结果链接为 0，一律判死。
    """
    try:
        page = _ddg_page(fetch)
    except Exception as exc:  # noqa: BLE001 - 探活失败按不可用处理
        return False, f"error:{type(exc).__name__}"
    text = page or ""
    low = text.lower()
    if "anomaly" in low or "challenge" in low:
        return False, "challenge"
    hits = len(re.findall(r'(?:result__a|od__a)', text))
    if hits == 0:
        return False, "no_results"
    return True, f"ok:{hits}"


def harnyx_alive() -> tuple[bool, str]:
    try:
        from note_writer import harnyx
    except Exception as exc:  # noqa: BLE001
        return False, f"import_error:{type(exc).__name__}"
    try:
        if not harnyx.available():
            return False, "no_key"
        if harnyx.in_cooldown():
            return False, "cooldown"
        return True, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, f"error:{type(exc).__name__}"


def retrieval_ok(fetch=None) -> tuple[bool, dict]:
    """返回 (是否可用, 明细)。任一通道可用即 True。"""
    ddg_ok, ddg_msg = ddg_alive(fetch)
    harnyx_ok, harnyx_msg = harnyx_alive()
    detail = {"ddg": ddg_msg, "harnyx": harnyx_msg}
    return (ddg_ok or harnyx_ok), detail
