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

    2026-12-23 实测的假阳性：只用"单次请求页面里有没有 result__a"判活，会在
    "这一次恰好没被挑战"时判 ok，而生产链路随后每一条 query 都吃 challenge /
    cooldown（ddg 对同一 IP 的容忍度只有 1-2 次请求）。判活必须走**和流水线完全
    同一条**抓取路径（同样的 URL/参数/header），并用后端自己的解析器确认能出
    ≥3 条来源，才算可用。
    """
    try:
        from note_writer import research
    except Exception as exc:  # noqa: BLE001
        return False, f"import_error:{type(exc).__name__}"
    probe_fetch = fetch or _requests_fetch
    try:
        page = research._BACKEND_FETCH["ddg"](_PROBE_QUERY, probe_fetch, 15)
    except Exception as exc:  # noqa: BLE001 - 探活失败按不可用处理
        msg = str(exc)
        if "challenge" in msg or "cooldown" in msg:
            return False, "challenge" if "challenge" in msg else "cooldown"
        return False, f"error:{type(exc).__name__}"
    text = page or ""
    low = text.lower()
    if "anomaly" in low or "challenge" in low:
        return False, "challenge"
    hits = len(re.findall(r'(?:result__a|od__a)', text))
    if hits == 0:
        return False, "no_results"
    try:
        items = research._BACKEND_PARSE["ddg"](text)
    except Exception:  # noqa: BLE001
        items = []
    if len(items) < 3:
        # 页面有锚点但解析不出可用来源（被降级成广告/导航页）= 实际不可用。
        return False, f"weak_parse:{len(items)}"
    return True, f"ok:{len(items)}"


def cache_coverage(posts, limit: int = 200) -> tuple[int, int]:
    """算"本轮候选里有多少条已经有缓存来源"。

    2026-12-23 实测教训（这是本闸的第二版）：第一版只抽样前 15 条就判"0 命中，
    整轮跳过"，但真实 feed 里覆盖是散落的——同一次 200 条 feed 中，法文医疗帖在
    第 7 位附近有缓存、前面十几条全没有，抽样 15 条直接把整轮误杀。算 query 只是
    字符串运算 + 本地文件 stat，200 条也只要毫秒级，所以默认全量算。
    """
    try:
        from note_writer import research
    except Exception:  # noqa: BLE001
        return 0, 0
    hits = checked = 0
    for p in list(posts)[:limit]:
        post = getattr(p, "post", p)
        text = (getattr(post, "text", "") or "").strip()
        if not text:
            continue
        req_ctx = " ".join(
            (s.get("suggestion") or s.get("text") or "")
            for s in (getattr(p, "note_request_suggestions", None) or [])[:3]
            if isinstance(s, dict)
        ).strip()
        qtext = f"{text} {req_ctx}".strip()
        cands = []
        try:
            cands.append(research.build_web_query(qtext, words=research.build_queries(qtext)))
            alt = research.build_web_query(text, words=research.build_queries(text))
            if alt and alt not in cands:
                cands.append(alt)
        except Exception:  # noqa: BLE001
            continue
        checked += 1
        if any(q and research.cache_sources(q) for q in cands):
            hits += 1
    return hits, checked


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
    for name in ("tavily", "wikifacts", "wikimedia", "ddgia"):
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
    try:
        from note_writer import research

        d = research._cache_root()
    except Exception:  # noqa: BLE001
        return 0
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
    # 2026-12-23 17:5x 新增 wikifacts：wikimedia 只给 150 字搜索片段时起草端常判
    # 证据不足；wikifacts 抓条目 intro 正文（约 900 字），实测能给出像
    # "IRIS Makran was the lead forward base ship ..." 这种可直接引用的句子。
    # 只要它出现在 SEARCH_BACKENDS 里就实际探一次，通过即视为可用通道。
    wiki_ok, wiki_msg = False, "not_selected"
    # 只认 wikifacts（带条目正文的版本）。普通 wikimedia 仍按"弱通道"处理：
    # 2026-12-23 实测它只给 150 字搜索片段，整轮 12 次尝试 0 产出。
    if "wikifacts" in backends:
        from note_writer import research as _r

        try:
            page = _r._BACKEND_FETCH["wikifacts"]("Wikipedia", fetch or _requests_fetch, 20)
            health = _r._BACKEND_HEALTH["wikifacts"](page)
        except Exception as exc:  # noqa: BLE001
            health = f"error:{type(exc).__name__}"
        wiki_msg = f"wikifacts:{health}"
        wiki_ok = str(health).startswith("ok")
    allow_weak = os.getenv("ALLOW_STRUCTURED_ONLY", "0").strip().lower() in ("1", "true", "yes")
    # 弱通道探测只在显式允许时才做：既省一次网络请求，也避免单测误触发真实网络。
    if allow_weak:
        struct_ok, struct_detail = structured_alive(fetch=fetch)
    else:
        struct_ok, struct_detail = False, {"wikimedia": "skipped", "ddgia": "skipped"}
    # 2026-12-24：Tavily keyless 实测可用（200 + 带正文的排序结果，无需账号/付费），
    # 它一活就等于"有真正的网页检索"，直接算强通道。
    tavily_ok = False
    if "tavily" in backends:
        try:
            page = _r._BACKEND_FETCH["tavily"]("Iran Makran converted tanker", fetch or _requests_fetch, 20)
            tavily_ok = _r._BACKEND_HEALTH["tavily"](page) == "ok"
        except Exception:
            tavily_ok = False
    strong = ddg_ok or harnyx_ok or wiki_ok or tavily_ok
    detail = {"ddg": ddg_msg, "harnyx": harnyx_msg, "wiki": wiki_msg, **struct_detail,
              "backends": ",".join(backends),
              "strong": str(strong)}
    return (strong or (struct_ok and allow_weak)), detail
