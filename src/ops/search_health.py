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

import os
import re

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_DDG_URL = "https://html.duckduckgo.com/html/"
_PROBE_QUERY = "latest news today"


def _ddg_page(fetch=None) -> str:
    if fetch is not None:
        return fetch(_DDG_URL, {"q": _PROBE_QUERY}, {"User-Agent": _UA}, 15)
    # 2026-12-23：requests 的 TLS 指纹过不了 ddg 的 Bot 检测（恒 202 challenge），
    # 抓取层换成 curl_cffi（浏览器指纹）后同出口同查询立刻 200。
    from note_writer.httpfetch import fetch_text

    return fetch_text(_DDG_URL, {"q": _PROBE_QUERY}, {"User-Agent": _UA}, 15)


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


def _harnyx_last_record() -> dict:
    """读 Harnyx 用量账本最后一条记录（进程重启后 LAST_ERROR 会丢）。"""
    import json
    from pathlib import Path

    ledger = Path(__file__).resolve().parents[2] / "data" / "ops" / "harnyx_tasks.jsonl"
    try:
        last = None
        with open(ledger, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    last = line
        if not last:
            return {}
        rec = json.loads(last)
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def _harnyx_last_error() -> str:
    return str(_harnyx_last_record().get("error") or "")


def _age_minutes(ts: str) -> float:
    """账本 ts（ISO8601 UTC）距现在的分钟数；解析失败返回 inf（当作很旧）。"""
    import datetime as _dt

    try:
        stamp = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return float("inf")
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_dt.timezone.utc)
    now = _dt.datetime.now(_dt.timezone.utc)
    return max(0.0, (now - stamp).total_seconds() / 60.0)


def _no_credits_ttl_minutes() -> float:
    """`insufficient_credits` 判死的有效期（默认 60 分钟）。

    2026-12-23：官方 $100 团队 credit 还没到账，用户明确不自己充值，只能等。
    但"账本最后一条 insuff​icient_credits"如果永久生效，钱一到账流水线也永远不会
    自己恢复——必须有人手工改代码。所以给它一个有效期：过期后允许每小时试一次，
    试失败会在账本里写新记录、有效期自动重置；失败任务不扣费，代价≈几秒。
    """
    import os

    try:
        return max(0.0, float(os.getenv("HARNYX_NO_CREDITS_TTL_MIN", "60").strip() or 60))
    except ValueError:
        return 60.0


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
        # 2026-12-23：余额耗尽时任务会在 5 秒内秒失败，冷却 30 分钟后又"看起来可用"。
        # 只看 available/cooldown 会让轮前体检误判成"有可用通道"，白白跑一轮。
        rec = _harnyx_last_record()
        if "insufficient_credits" in str(rec.get("error") or ""):
            age = _age_minutes(str(rec.get("ts") or ""))
            ttl = _no_credits_ttl_minutes()
            if age < ttl:
                return False, f"no_credits(age={age:.0f}m<{ttl:.0f}m)"
            # 过期：允许本轮试一次，等充值到账自动恢复（失败任务不扣费）。
            return True, f"ok:trial_after_no_credits(age={age:.0f}m)"
        return True, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, f"error:{type(exc).__name__}"


def _requests_fetch(url, params, headers, timeout):
    from note_writer.httpfetch import fetch_text

    return fetch_text(url, params, headers, timeout)


def structured_alive(query: str = None, fetch=None) -> tuple[bool, dict]:
    """结构化 API 通道（维基百科 search / DDG 即时问答）是否可用。

    2026-12-23：网页检索面全线封死，这两条是唯一剩下、零成本、真能取到内容的通道。
    它们只覆盖实体/事实型主张，所以只要有一条能出结果，本轮就值得跑。
    """
    from note_writer import research

    q = query or "Wikipedia"
    detail: dict[str, str] = {}
    ok_any = False
    for name in ("wikimedia", "ddgia"):
        try:
            page = research._BACKEND_FETCH[name](q, fetch or _requests_fetch, 15)
            health = research._BACKEND_HEALTH[name](page)
        except Exception as exc:  # noqa: BLE001
            health = f"error:{type(exc).__name__}"
        detail[name] = health
        if str(health).startswith("ok"):
            ok_any = True
    return ok_any, detail


def _cache_count() -> int:
    """人工检索缓存里已有多少条来源文件（空缓存不算可用通道）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    d = Path(os.getenv("SEARCH_CACHE_DIR") or (root / "data" / "ops" / "search_cache"))
    if not d.is_absolute():
        d = root / d
    try:
        return sum(1 for p in d.glob("*.json") if p.is_file())
    except Exception:  # noqa: BLE001
        return 0


def retrieval_ok(fetch=None) -> tuple[bool, dict]:
    """返回 (是否可用, 明细)。

    2026-12-23 实测：只靠结构化通道（维基百科 + DDG 即时问答）跑整轮，12 次尝试
    0 产出——它们能搜到"实体条目"，但几乎不含帖子在说的那条具体事实，所以预检
    强度恒为 0，整轮白花 ~$0.04。因此默认只认"强通道"（ddg 网页结果 / Harnyx /
    人工检索缓存），结构化通道仅用于明细展示；确实想只跑弱通道时置
    ALLOW_STRUCTURED_ONLY=1。
    """
    backends = [b.strip().lower() for b in os.getenv("SEARCH_BACKENDS", "").split(",") if b.strip()]
    cached = _cache_count() if "cache" in backends else 0
    if cached:
        # 缓存后端是本地文件，不联网、不受封禁影响，有内容才算强通道。
        detail = {"cache": f"ok:{cached}", "backends": ",".join(backends), "strong": "True"}
        return True, detail
    ddg_ok, ddg_msg = ddg_alive(fetch)
    harnyx_ok, harnyx_msg = harnyx_alive()
    allow_weak = os.getenv("ALLOW_STRUCTURED_ONLY", "0").strip().lower() in ("1", "true", "yes")
    # 弱通道探测只在显式允许时才做：既省一次网络请求，也避免单测误触发真实网络。
    if allow_weak:
        struct_ok, struct_detail = structured_alive(fetch=fetch)
    else:
        struct_ok, struct_detail = False, {"wikimedia": "skipped", "ddgia": "skipped"}
    strong = ddg_ok or harnyx_ok
    detail = {"ddg": ddg_msg, "harnyx": harnyx_msg, **struct_detail,
              "backends": ",".join(backends),
              "strong": str(strong)}
    return (strong or (struct_ok and allow_weak)), detail
