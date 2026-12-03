"""多通道外接检索 provider（2026-12-01）。

背景：通用 HTML 搜索在当前网络出口失效——DDG 返回 HTTP 202 挑战页，Bing
普通网页 HTTP 200 但缓存污染（query 与结果无关），Google 普通网页无直链。
本模块补充**结构化、可验证相关性**的通道，只做来源召回：

- Bing News RSS：结构化 RSS，链接可还原为原始媒体 URL；
- PolitiFact / FactCheck.org / LeadStories 站内检索：核查站直连。

硬性边界（与 research.py 一致）：
- 只返回检索真实拿到的 URL，不伪造、不占位；
- 每条来源必须过 query 相关性校验，HTTP 200 仍由 research 层逐条预检；
- 不改 query 构造、不放宽 grounding / claim floor / URL gate；
- 健康度只影响 provider 启停与 reason，不影响任何判据。
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

_RSS_URL = "https://www.bing.com/news/search"
_POLITIFACT_URL = "https://www.politifact.com/search/"
_FACTCHECK_URL = "https://www.factcheck.org/wp-json/wp/v2/search"
_LEADSTORIES_URL = "https://leadstories.com/"

_HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# 来源字段缺省留空，不从 query 推测标题/摘要。
@dataclass(frozen=True)
class SourceItem:
    url: str
    title: str = ""
    snippet: str = ""


@dataclass
class ProviderState:
    status: str = "unknown"
    fail_count: int = 0
    cooldown_until: float = 0.0


PROVIDER_HEALTH: dict[str, ProviderState] = {
    "bing_news": ProviderState(),
    "politifact": ProviderState(),
    "factcheckorg": ProviderState(),
    "leadstories": ProviderState(),
}
_MAX_FAILS = 2
_COOLDOWN_SECONDS = 300.0


def reset_health() -> None:
    """测试用：清空所有 provider 的健康状态。"""
    for state in PROVIDER_HEALTH.values():
        state.status = "unknown"
        state.fail_count = 0
        state.cooldown_until = 0.0


def _provider_available(name: str) -> bool:
    return time.monotonic() >= PROVIDER_HEALTH[name].cooldown_until


def _record(name: str, ok: bool, detail: str = "") -> None:
    state = PROVIDER_HEALTH[name]
    if ok:
        state.status = "ok"
        state.fail_count = 0
        state.cooldown_until = 0.0
        return
    state.fail_count += 1
    state.status = detail or "degraded"
    if state.fail_count >= _MAX_FAILS:
        state.cooldown_until = time.monotonic() + _COOLDOWN_SECONDS
        state.status = "cooldown"


def _enabled(env_name: str) -> bool:
    return os.getenv(env_name, "true").strip().lower() not in ("false", "0", "no")


def _looks_blocked(page: str) -> bool:
    """只把传输/反爬异常当 provider 故障；正常空结果不是故障。

    2026-12-01 实测教训：把"某 query 无相关结果"计入失败，会让两次普通空查询
    触发 5 分钟冷却，后续所有帖子都拿不到新通道来源。空结果必须继续服务。
    """
    if not page:
        return True
    stripped = page.strip()
    if stripped in ("[]", "{}"):
        return False
    low = stripped.lower()
    markers = ("captcha", "unusual traffic", "verification required", "anubis_challenge")
    if any(marker in low for marker in markers):
        return True
    # 合法但很短的空 RSS/HTML 页不算故障；只有既无结构又极短才视为异常。
    if "<rss" in low or "<html" in low or "<!doctype" in low:
        return False
    return len(stripped) < 100


def _default_fetch(url: str, params: dict, headers: dict, timeout: int) -> str:
    try:
        import requests
    except ImportError:
        return ""
    return requests.get(url, params=params, headers=headers, timeout=timeout).text


_QUERY_STOP = {
    "the", "a", "an", "is", "are", "was", "were", "this", "that", "these", "those",
    "of", "to", "in", "on", "for", "with", "and", "or", "but", "if", "from", "by",
    "it", "its", "at", "as", "be", "been", "have", "has", "had", "do", "does", "did",
    "how", "what", "when", "where", "who", "why", "about", "your", "you", "they",
    "breaking", "exclusive", "urgent", "just", "now", "really", "very", "today",
    "fact", "check", "site", "com", "https", "http", "www",
    # 2026-12-04: 泛时间/金额词在 URL slug 里极常见，单独命中会造成假相关。
    # 真实案例：BTC 帖 web_query 含 "after years"，一条无关的 Madrid factcheck
    # URL "...cleared-up-after-spanish-elections..." 仅靠 "after" 通过相关性
    # 校验被注入，模型因证据不相关而正确拒答。剔除这些词不影响真正相关的
    # 来源（仍靠 btc/address/activated 等领域词命中）。
    "after", "years", "year", "billion", "million", "usd", "dollars", "percent",
    "amount", "ago", "old", "new", "latest", "update", "says", "said",
}


def query_tokens(query: str) -> set[str]:
    """抽 query 的有信息词；空词集时不因相关性校验误杀来源。"""
    return {
        w.lower()
        for w in re.findall(r"[A-Za-z][A-Za-z0-9'-]{2,}", query or "")
        if w.lower() not in _QUERY_STOP
    }


def is_relevant(source: SourceItem, query: str) -> bool:
    """逐源相关性校验：标题/摘要/真实 URL 至少命中一个 query 有信息词。

    Bing 普通网页 HTTP 200 却把 "trillionaire" 返回成 FedEx 快递页，说明只做
    HTTP 200 + 结构解析还不够。本校验只剔除明显不相关来源，不新增判据门槛。
    """
    tokens = query_tokens(query)
    if not tokens:
        return True
    hay = f"{source.title} {source.snippet} {source.url}".lower()
    return any(token in hay for token in tokens)


def _clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _dedup(items: list[SourceItem]) -> list[SourceItem]:
    seen: set[str] = set()
    out: list[SourceItem] = []
    for item in items:
        if item.url and item.url not in seen:
            seen.add(item.url)
            out.append(item)
    return out


def decode_bing_news_url(link: str) -> str:
    """把 apiclick 跳转还原成检索真实返回的原始媒体 URL。"""
    if not link:
        return ""
    try:
        parsed = urlparse(link)
        qs = parse_qs(parsed.query)
        target = (qs.get("url") or [""])[0]
    except ValueError:
        target = ""
    if target.startswith(("http://", "https://")):
        return target.rstrip("&")
    if link.startswith(("http://", "https://")) and "bing.com" not in parsed.netloc:
        return link
    return ""


def parse_bing_news_rss(page: str, is_external) -> list[SourceItem]:
    """解析 Bing News RSS；XML 非法或空页返回空，不伪造。"""
    if not page or "<item" not in page:
        return []
    try:
        root = ET.fromstring(page)
    except ET.ParseError:
        return []
    out: list[SourceItem] = []
    for item in root.iter("item"):
        url = decode_bing_news_url(item.findtext("link", "") or "")
        if not url or not is_external(url):
            continue
        out.append(SourceItem(
            url=url,
            title=_clean_text(item.findtext("title", "") or "")[:200],
            snippet="",
        ))
        if len(out) >= 10:
            break
    return out


def bing_news_sources(query: str, fetch=None, timeout: int = 12,
                      is_external=None) -> tuple[list[SourceItem], str]:
    """Bing News RSS 通道。返回 (来源, health)。"""
    accept = is_external or (lambda u: bool(urlparse(u).netloc))
    if not _enabled("NEWS_SEARCH"):
        return [], "disabled"
    if not _provider_available("bing_news"):
        return [], "cooldown"
    fn = fetch or _default_fetch
    try:
        page = fn(_RSS_URL, {"q": query, "format": "rss"}, _HDR, timeout)
    except Exception as exc:  # noqa: BLE001 - 外部检索失败不中断主流程
        _record("bing_news", False, f"fetch_error({type(exc).__name__})")
        return [], f"fetch_error({type(exc).__name__})"
    if page and "<rss" not in (page or "").lower():
        _record("bing_news", False, "malformed_response")
        return [], "malformed_response"
    if _looks_blocked(page):
        _record("bing_news", False, "blocked")
        return [], "blocked"
    sources = [
        s for s in parse_bing_news_rss(page or "", accept)
        if is_relevant(s, query)
    ]
    # 空结果只说明这条 query 没有相关新闻，不代表 provider 挂了。
    _record("bing_news", True)
    if not sources:
        return [], "empty_or_irrelevant"
    return sources, "ok"


def _slug_title(url: str) -> str:
    """只从真实 URL 的末段生成可读文本，不编造标题。"""
    slug = (urlparse(url).path or "").rstrip("/").split("/")[-1]
    return re.sub(r"[-_]+", " ", slug)[:200]


def parse_politifact_page(page: str) -> list[SourceItem]:
    pattern = r'https?://(?:www\.)?politifact\.com/factchecks/\d{4}/(?:\d{2}|[a-z]{3})/\d{2}/[^"\'<>\s\\]+'
    urls = re.findall(pattern, page or "")
    return [SourceItem(url=u.rstrip(".,)"), title=_slug_title(u)) for u in urls]


def parse_factcheck_json(page: str) -> list[SourceItem]:
    try:
        payload = json.loads(page or "")
    except (ValueError, TypeError):
        return []
    out: list[SourceItem] = []
    for item in payload if isinstance(payload, list) else []:
        url = item.get("url", "") if isinstance(item, dict) else ""
        raw_title = item.get("title", "") if isinstance(item, dict) else ""
        if not url.startswith(("http://", "https://")):
            continue
        out.append(SourceItem(url=url, title=_clean_text(raw_title)[:200]))
    return out


def parse_leadstories_page(page: str) -> list[SourceItem]:
    pattern = r'https?://leadstories\.com/(?:hoax-alert|analysis)/\d{4}/\d{2}/[^"\'<>\s\\]+'
    urls = re.findall(pattern, page or "")
    return [SourceItem(url=u.rstrip(".,)"), title=_slug_title(u)) for u in urls]


_FACTCHECK_ADAPTERS = (
    ("politifact", _POLITIFACT_URL, {"q": "{q}"}, parse_politifact_page, "text/html"),
    ("factcheckorg", _FACTCHECK_URL, {"search": "{q}", "per_page": 5}, parse_factcheck_json, "json"),
    ("leadstories", _LEADSTORIES_URL, {"s": "{q}"}, parse_leadstories_page, "text/html"),
)


def factcheck_site_sources(query: str, fetch=None, timeout: int = 12,
                           is_external=None) -> tuple[list[SourceItem], list[str]]:
    """核查站直连通道；每个站点独立健康度，一个失败不影响其他站点。"""
    if not _enabled("FACTCHECK_SITE_SEARCH"):
        return [], ["factcheck_site disabled"]
    accept = is_external or (lambda u: bool(urlparse(u).netloc))
    fn = fetch or _default_fetch
    out: list[SourceItem] = []
    reasons: list[str] = []

    def run(adapter):
        name, base, params_tpl, parser, _fmt = adapter
        if not _provider_available(name):
            return name, [], "cooldown"
        params = {
            k: (v.format(q=query) if isinstance(v, str) else v)
            for k, v in params_tpl.items()
        }
        try:
            page = fn(base, params, _HDR, timeout)
        except Exception as exc:  # noqa: BLE001 - 单站失败隔离
            detail = f"fetch_error({type(exc).__name__})"
            _record(name, False, detail)
            return name, [], f"{name} {detail}"
        if _looks_blocked(page):
            _record(name, False, "blocked")
            return name, [], f"{name} blocked"
        if _fmt == "json" and not (page or "").strip().startswith("["):
            _record(name, False, "malformed_response")
            return name, [], f"{name} malformed_response"
        parsed = [
            s for s in (parser(page or ""))
            if accept(s.url) and is_relevant(s, query)
        ]
        # 同 Bing：无相关命中不是 provider 故障，不能触发冷却。
        _record(name, True)
        if not parsed:
            return name, [], f"{name} empty_or_irrelevant"
        return name, parsed[:10], f"{name} ok(n={len(parsed[:10])})"

    with ThreadPoolExecutor(max_workers=len(_FACTCHECK_ADAPTERS)) as ex:
        for name, sources, reason in ex.map(run, _FACTCHECK_ADAPTERS):
            out.extend(sources)
            reasons.append(reason)
    return _dedup(out), reasons


def collect_provider_sources(query: str, fetch=None, timeout: int = 12,
                             is_external=None) -> tuple[list[SourceItem], list[str]]:
    """并发跑全部通道，返回去重后的来源与逐通道 reason。"""
    news, news_reason = bing_news_sources(
        query, fetch=fetch, timeout=timeout, is_external=is_external,
    )
    accept = is_external or (lambda u: bool(urlparse(u).netloc))
    news = [
        s for s in news
        if accept(s.url) and is_relevant(s, query)
    ]
    sites, site_reasons = factcheck_site_sources(
        query, fetch=fetch, timeout=timeout, is_external=is_external,
    )
    reasons = [f"bing_news {news_reason}(n={len(news)})"] + site_reasons
    merged = _dedup(news + sites)
    return merged, reasons
