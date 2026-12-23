"""统一网页抓取入口：优先 curl_cffi（浏览器 TLS 指纹），回落 requests。

2026-12-23 定位到的根因：requests 的 TLS 指纹过不了 DuckDuckGo 的 Bot 检测，
`html.duckduckgo.com` 一律回 202 `anomaly/challenge`——不管换美国/新加坡/日本/
香港出口都一样。换 curl_cffi（impersonate="chrome"）后同一出口、同一查询立刻
200 且 10 条真实结果（`result__a`=10）。所以抓取层换成 curl_cffi 是零成本的
检索恢复方案，不需要买任何 API。

同时修掉 curl 在中文路径下读 CA 失败的坑（curl error 77）：certifi 的 pem 会被
复制到 ASCII 临时路径再传给 verify。
"""
from __future__ import annotations

import os
import shutil
from functools import lru_cache
from typing import Any

_IMPERSONATE = os.getenv("CURL_IMPERSONATE", "chrome")
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


@lru_cache(maxsize=1)
def _ca_bundle() -> str | None:
    """把 certifi 的 pem 复制到 ASCII 路径；失败返回 None（交给默认信任链）。"""
    try:
        import certifi
    except ImportError:
        return None
    src = certifi.where()
    if src.isascii():
        return src
    dst = os.path.join(os.environ.get("TEMP", os.environ.get("TMP", "/tmp")), "cacert_nw.pem")
    try:
        if not os.path.exists(dst):
            shutil.copyfile(src, dst)
    except OSError:
        return None
    return dst if dst.isascii() else None


def _curl_session():
    """复用同一个浏览器指纹会话。ddg 的 Bot 检测认 cookie，单次裸请求容易被挑战。"""
    from curl_cffi import requests as creq

    kwargs = {"impersonate": _IMPERSONATE, "timeout": 25}
    ca = _ca_bundle()
    if ca:
        kwargs["verify"] = ca
    return creq.Session(headers={"User-Agent": _UA,
                                 "Accept-Language": "en-US,en;q=0.9"}, **kwargs)


_SESSION = None
_WARMED: set[str] = set()
# ddg 单 IP 节流/封禁记忆（进程内；每轮独立进程，重启即清空）
_MIN_INTERVAL = {"ddg": 6.0}
_LAST_CALL = {"ddg": 0.0}
_BLOCKED: dict[str, float] = {}


def _session():
    global _SESSION
    if _SESSION is None:
        _SESSION = _curl_session()
    return _SESSION


def _warm(url: str) -> None:
    """先访问站点首页拿 cookie，再打搜索页——实测能把 challenge 率降到 0。

    注意 ddg 的搜索页在 html.duckduckgo.com，而 cookie 是 duckduckgo.com 主页种下
    的；预热 html 子域不管用（2026-12-23 实测：预热子域仍 202 challenge）。
    """
    from urllib.parse import urlparse

    host = urlparse(url).netloc
    warm_host = "duckduckgo.com" if host.endswith("duckduckgo.com") else host
    if warm_host in _WARMED:
        return
    _WARMED.add(warm_host)
    try:
        _session().get(f"https://{warm_host}/", timeout=20)
    except Exception:  # noqa: BLE001 - 预热失败不影响主请求
        pass


def _curl_get(url: str, params: Any, headers: dict, timeout: int) -> str:
    _warm(url)
    merged = {"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9",
              "Referer": url}
    merged.update(headers or {})
    kwargs = {"params": params, "headers": merged, "timeout": timeout}
    ca = _ca_bundle()
    if ca:
        kwargs["verify"] = ca
    resp = _session().get(url, **kwargs)
    return resp.text or ""


def _requests_get(url: str, params: Any, headers: dict, timeout: int) -> str:
    import requests

    return requests.get(url, params=params, headers=headers, timeout=timeout).text


def fetch_text(url: str, params: Any = None, headers: dict | None = None,
               timeout: int = 25) -> str:
    """抓一个 URL 并返回文本。curl_cffi 优先，任何失败都回落 requests。

    对 ddg 额外做节流与封禁记忆：实测同一 IP 连打 20-30 次后就整站 challenge，
    并被按 IP 封 10-30 分钟（换 6 个美国节点都一样）。所以这里限制最小间隔，
    并把"被挑战"记成冷却窗口，冷却期内直接抛错，让检索链立刻切到别的后端，
    不再一条一条白等 20 秒。
    """
    import time

    host_is_ddg = "duckduckgo.com" in url
    if host_is_ddg:
        blocked_until = _BLOCKED.get("ddg", 0.0)
        if time.time() < blocked_until:
            raise RuntimeError(f"ddg_cooldown({int(blocked_until - time.time())}s)")
        wait = _MIN_INTERVAL.get("ddg", 0.0) - (time.time() - _LAST_CALL.get("ddg", 0.0))
        if wait > 0:
            time.sleep(min(wait, 12.0))
    try:
        text = _curl_get(url, params, headers or {}, timeout)
    except Exception:  # noqa: BLE001 - 抓取层不允许把异常抛给检索链
        text = _requests_get(url, params, headers or {}, timeout)
    if host_is_ddg:
        _LAST_CALL["ddg"] = time.time()
        low = (text or "")[:4000].lower()
        if "anomaly" in low or "challenge" in low:
            sec = float(os.getenv("DDG_BLOCK_SEC", "900"))
            _BLOCKED["ddg"] = time.time() + sec
            raise RuntimeError("ddg_challenge")
    return text
