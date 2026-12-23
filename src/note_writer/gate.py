"""L4 decision layer: character limit, live URL check, tone screen, evaluate_note.

Why each gate exists (official admission criteria, re-fetched this round):
  * UrlValidity high >= 95%  - the evaluator checks HTTP 200 for EVERY URL,
    with a short retry. A single dead or hallucinated link fails the note.
  * HarassmentAbuse high >= 98% - an open-source model flags notes perceived
    as harassment/abuse. The tone screen below is a cheap conservative
    pre-filter for unambiguous cases; it is not a replacement for the evaluator.
  * ClaimOpinion high >= 30% / low <= 30% - POST /2/evaluate_note returns a
    continuous score; official text says higher scores have a much higher
    chance of CRH and much lower chance of CRNH.

Backward compatible: count_chars / check_urls / evaluate_claim_opinion / gate
keep their original signatures and original failure semantics. New fields on
GateResult are additive with defaults.
"""
import json
import os
import re
import time
from dataclasses import dataclass, field

from cnapi.xurl_util import run_xurl
from note_writer.grounding import check_doubt_only, check_note_grounding

# 允许 URL 内含成对括号（维基/Ballotpedia 条目如 ..._(2026)），同时仍排除
# markdown 的尾括号 `[text](url)`：括号内不允许空白或嵌套括号，裸 `)` 不入户。
# 真实失败：旧正则遇 `)` 即截断，`...Initiative_(2026)` → `...Initiative_(2026`
# → 探针 404 → 整条 note 被 URL gate 误杀。修复只还原 URL 提取，判定不变。
URL_RE = re.compile(
    r"https?://(?:[^\s\]\)>\"'()]|\([^\s\]\)>\"'()]*\))+", re.IGNORECASE
)

# High-confidence abusive / argumentative patterns. Deliberately narrow: a
# false rejection of a good note costs a CRH opportunity — and the official
# primary metric is TOTAL CRH count (coverage), with fewer submissions only
# tie-break 1. The gate protects quota from clearly-bad notes, not from volume.
_ABUSIVE_RE = re.compile(
    r"(?i)\b(idiot|moron|stupid|dumb|scumbag|loser|clown|pathetic|disgusting)\b"
    r"|\b(shut up|go away|you people|wake up sheeple)\b"
    r"|\byou (?:are|re) (?:an? )?(?:idiot|liar|fool|moron|clown)\b"
)
_SHOUT_RE = re.compile(r"\b[A-Z]{3,}\b")
_MENTION_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{3,}")

# ── 2026-12-20 两条硬闸：开头归因框架 / 二手聚合来源 ────────────────────────
# 证据：12-20 线上 5 条已定性 note = 1 helpful + 4 not helpful。逐条打开正文：
#   2133584546348294219 "According to MSN, Epic Games confirmed ... not Family Guy"
#   2133377114040840616 "According to OpenAI, GPT-6 Astra is ... not a lie detector"
#   2134004409797640637 "El incidente al que hace referencia no es reciente: según SDP Noticias ..."
# 3 条 CRNH 里 2 条以 "According to" 开头、2 条唯一来源是转载页/小报；唯一一条
# helpful（2134234368688406913）开头就是结论本体（"...no mató a X; lo noqueó en 25
# 秒"），来源是能直接打开的一手报道。榜首 105 条实测 0 条以 "According to" 开头。
# prompt 里这条「软劝」已经存在两轮（OPENING TEST），模型仍然照写，所以升级成闸门。
_HEDGE_OPENER_DEFAULT = (
    "according to",
    "según",
    "segun",
    "de acuerdo con",
    "selon",
    "d'après",
    "laut",
    "secondo",
    "segundo",
)
_LEAD_JUNK = "\"'“”‘’*>-–—•·[]()【】 \t\r\n"

# 二手/聚合宿主：本身不产生报道，只是转载别人。评分员点开看到的不是原始陈述，
# 且这类链接经常 403 给 bot（旧 live 口径把 403 当 alive 放过），于是"假一手来源"
# 一路通到提交。默认只拦最明确的聚合站，可用 source_host_blocklist 覆盖。
_SOURCE_DOMAIN_BLOCK_DEFAULT = (
    "msn.com",
    "news.google.com",
    "newsbreak.com",
    "smartnews.com",
    "flipboard.com",
)

# 「硬错误」类标签：帖子本身说错了 / 被做了手脚。只有这几种才有跨立场共识可言。
# 2026-12-20 实测（我们全部 5 条已定性 note 与提交事件对齐，见
# data/ops/_design/rate_attr_out.txt）：唯一 helpful 的那条 tags 含 factual_error；
# 两条只写 outdated/missing 的都被判 not helpful，其中一条的 claim 分是 1.495
# ——全场最高分，仍然 not helpful。所以 claim 分不能替代标签类型判断。
HARD_ERROR_TAGS = frozenset({"factual_error", "manipulated_media", "disputed_claim_as_fact",
                             "misinterpreted_satire"})

LAST_EVALUATION_ERROR: str | None = None


@dataclass
class ToneScreen:
    ok: bool
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass
class GateResult:
    passed: bool
    reason: str
    claim_opinion_score: float | None = None
    url_valid: bool | None = None
    char_count: int | None = None
    # additive, observability only
    tone_ok: bool | None = None
    evaluation_available: bool | None = None
    url_detail: list[tuple[str, object]] = field(default_factory=list)
    # additive: numeric grounding (note numbers must trace to post-side context)
    grounding_ok: bool | None = None
    grounding_reason: str | None = None
    # additive: claim score below the soft target (passes, but ranked lower)
    below_target: bool | None = None


def _char_weight(ch: str) -> int:
    """X/Community Notes 的字符计权：官方文档规定
    「[0,4351]、[8192,8205]、[8208,8231]、[8242,8247] 区间的字符记 1，
    其余字符记 2」——即 CJK、假名、谚文、emoji 各记 2 个字符。

    旧实现只数码点（`len`），一条 200 个汉字的 note 本地算 200、服务端算 400，
    直接 400 被拒并白付一次起草。ALLOWED_LANGS=* 允许中日韩帖，这不是边角场景。
    """
    cp = ord(ch)
    if cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8231 or 8242 <= cp <= 8247:
        return 1
    return 2


def count_chars(text: str) -> int:
    """按服务端口径数 note 长度：URL 记 1 字符 + 其余字符按 _char_weight 加权。

    2026-12-23 21:0x 实测 API 原文：`Note should contain at least 1 and at most 280
    characters (urls count as a single character)`。旧实现把 URL 整段删掉算 0 字符，
    在 280 边界上会多放 1 个 URL 长度的余量；且未按权重计 CJK，遇到中文 note 会
    差一倍。两处都在这里收口。
    """
    stripped = URL_RE.sub("", text or "").strip()
    weights = sum(_char_weight(ch) for ch in stripped)
    return weights + len(URL_RE.findall(text or ""))


def screen_tone(text: str) -> ToneScreen:
    """Conservative pre-filter for HarassmentAbuse.

    Blocks only unambiguous personal attacks / harassment markers. Weak signals
    (shouting, many exclamation marks, @mentions) are reported as warnings so
    the operator can inspect them in telemetry without dropping good notes.
    """
    without_urls = URL_RE.sub("", text or "")
    warnings: list[str] = []
    hit = _ABUSIVE_RE.search(without_urls)
    if hit:
        return ToneScreen(False, f"abusive language: {hit.group(0)!r}", warnings)
    if _MENTION_RE.search(without_urls):
        warnings.append("contains @mention")
    if len(_SHOUT_RE.findall(without_urls)) >= 5:
        warnings.append("excessive capitalization")
    if without_urls.count("!") >= 3:
        warnings.append("excessive exclamation marks")
    return ToneScreen(True, "ok", warnings)


def hedge_opener_block_enabled() -> bool:
    """GATE_HEDGE_OPENER=0 可回滚（默认开）。"""
    return os.getenv("GATE_HEDGE_OPENER", "1").strip().lower() not in ("0", "false", "no", "off")


def hedge_opener_patterns() -> tuple[str, ...]:
    raw = os.getenv("HEDGE_OPENER_PATTERNS", "").strip()
    if raw:
        return tuple(p.strip().lower() for p in raw.split(";") if p.strip())
    return _HEDGE_OPENER_DEFAULT


def _lead(note_text: str) -> str:
    """去掉 URL 与开头的引号/星号/破折号后的小写正文头。"""
    return URL_RE.sub(" ", note_text or "").lstrip(_LEAD_JUNK).lower()


def check_hedge_opener(note_text: str) -> tuple[bool, str]:
    """开头若是「归因框架」（According to X / Según X），直接拦。

    评分员要的是结论本身；把"我查到了什么来源"写在第一句，等于把判断权推给
    来源，历史上这类开头 0/60 helpful。允许把来源写在中段或句末。
    """
    if not hedge_opener_block_enabled():
        return True, "ok (gate off)"
    lead = _lead(note_text)
    if not lead:
        return True, "ok"
    for pat in hedge_opener_patterns():
        if lead.startswith(pat):
            return False, (f"attribution opener {pat!r}: start with the fact, "
                           "not with the source")
    return True, "ok"


def source_host_blocklist() -> tuple[str, ...]:
    raw = os.getenv("SOURCE_DOMAIN_BLOCKLIST", "").strip()
    if raw:
        return tuple(d.strip().lower().lstrip(".") for d in raw.split(",") if d.strip())
    return _SOURCE_DOMAIN_BLOCK_DEFAULT


def note_hosts(text: str) -> list[str]:
    from urllib.parse import urlsplit

    out: list[str] = []
    for url in URL_RE.findall(text or ""):
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            continue
        if host.startswith("www."):
            host = host[4:]
        if host:
            out.append(host)
    return out


def check_source_hosts(note_text: str) -> tuple[bool, str]:
    """note 引用的宿主若是二手聚合站，直接拦（不看状态码）。"""
    blocked = source_host_blocklist()
    if not blocked:
        return True, "ok"
    bad = sorted({h for h in note_hosts(note_text)
                  if any(h == b or h.endswith("." + b) for b in blocked)})
    if bad:
        return False, f"aggregator/second-hand host {bad}: cite the origin instead"
    return True, "ok"


def tag_floor_required() -> bool:
    """TAG_HARD_ERROR_REQUIRED=0 可回滚（默认开）。"""
    return os.getenv("TAG_HARD_ERROR_REQUIRED", "1").strip().lower() not in ("0", "false", "no", "off")


def check_tags_hard_error(tags) -> tuple[bool, str]:
    """标签里没有任何硬错误类（只有 outdated / missing-context）→ 不该花这个名额。

    依据见 HARD_ERROR_TAGS 上方注释：5 条已定性样本里，唯 helpful 是硬错误；
    只补背景/只说"这事不新"的两条都判 not helpful，且其中一条 claim 分全场最高。
    tags 为 None（未产出标签，兼容旧调用）时放行。
    """
    if tags is None:
        return True, "ok (no tags)"
    if not tag_floor_required():
        return True, "ok (gate off)"
    vals = {getattr(t, "value", str(t)) for t in tags}
    if not vals:
        return True, "ok (empty tags)"
    if vals & HARD_ERROR_TAGS:
        return True, "ok"
    return False, (f"soft-only tags {sorted(vals)}: adding context to a post that is not "
                   "wrong is rated not helpful")


def _probe(url: str, timeout: int) -> object:
    """Return 200 or the last status/exception description.

    2026-12-16：stream=True 且不读 body。只需要状态码；整页下载会被慢服务器
    用"持续滴字节"无限续命（requests 的 timeout 是读间隔超时，不是总时长），
    当天 08:00 那轮因此静默挂死 30 分钟。
    """
    import requests

    for variant in (url, url.rstrip(".,;:!?)]}\"'")):
        try:
            r = requests.get(
                variant,
                timeout=(5, timeout),
                allow_redirects=True,
                stream=True,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            try:
                if r.status_code == 200:
                    return 200
                status: object = r.status_code
            finally:
                r.close()
        except Exception as exc:  # DNS / TLS / timeout / connection reset  # noqa: BLE001 - DNS/TLS/timeout/connection reset 等多类异常统一兜底
            status = type(exc).__name__
    return status


# Statuses that prove the resource exists even though it refuses our bot.
_ALIVE_NON_200 = frozenset({401, 403, 405, 406, 429, 451})


def _url_verdict(status: object) -> str:
    """ok / bot_blocked / dead. Only 'dead' fails the gate."""
    if status == 200:
        return "ok"
    if isinstance(status, int) and status in _ALIVE_NON_200:
        return "bot_blocked"
    return "dead"


def verify_urls(text: str, timeout: int = 10, mode: str | None = None) -> tuple[bool, list[tuple[str, object]]]:
    """Canonical URL check with a short retry. Two modes, one implementation.

    Both check_urls() and gate() go through here, so there is exactly one
    implementation of the official UrlValidity rule.

    mode="live" (default; env URL_GATE_MODE overrides the default):
      * 200 -> ok
      * 401/403/405/406/429/451 -> alive but bot-blocked (the resource exists;
        a human reviewer can open it). A real page that bot-blocks us
        (arstechnica answers 405; many newsrooms 403/429) used to be scored
        dead, which threw away a perfectly good note.
      * anything else, incl. 404/410/5xx/DNS/TLS errors -> dead (fails).

    mode="admission": EVERY URL must return 200. The official admission
    evaluator checks HTTP 200 for every link (starter README, re-fetched);
    bot-blocked pages are not guaranteed to pass UrlValidity high >= 95%,
    so during the 50-note admission window we only submit 200-verified links.
    """
    mode = (mode or os.getenv("URL_GATE_MODE", "live")).strip().lower()
    if mode not in ("live", "admission"):
        raise ValueError(f"unknown URL gate mode: {mode!r}")
    urls = URL_RE.findall(text or "")
    if not urls:
        return False, []
    retries = int(os.getenv("URL_CHECK_RETRIES", "1"))
    detail: list[tuple[str, object]] = []
    verdicts: list[str] = []
    for url in urls:
        status = _probe(url, timeout)
        for _ in range(retries):
            if status == 200:
                break
            time.sleep(0.4)
            status = _probe(url, timeout)
        detail.append((url, status))
        verdicts.append(_url_verdict(status))
    if mode == "admission":
        return all(v == "ok" for v in verdicts), detail
    return all(v != "dead" for v in verdicts), detail


def check_urls(text: str, timeout: int = 10, mode: str | None = None) -> bool:
    """Backward-compatible boolean wrapper. Never silently passes on error."""
    try:
        import requests  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("requests is required for the URL gate; refusing to silently pass") from exc
    return verify_urls(text, timeout, mode=mode)[0]


def evaluate_claim_opinion(note_text: str, post_id: str) -> float | None:
    """POST /2/evaluate_note, return claim_opinion_score.

    Any failure returns None (never blocks a submission) but is recorded in
    LAST_EVALUATION_ERROR so an outage cannot masquerade as a passing gate.
    """
    global LAST_EVALUATION_ERROR
    LAST_EVALUATION_ERROR = None
    payload = {"note_text": note_text, "post_id": post_id}
    try:
        resp = run_xurl([
            "xurl", "-X", "POST", "/2/evaluate_note", "-d", json.dumps(payload)
        ], verbose_if_failed=False)
        data = resp.get("data") or resp
        if isinstance(data, dict):
            score = data.get("claim_opinion_score")
            if score is not None:
                return float(score)
        LAST_EVALUATION_ERROR = "response contained no claim_opinion_score"
        return None
    except Exception as exc:  # noqa: BLE001 - URL 校验外围兜底，任何异常都视为不可达
        LAST_EVALUATION_ERROR = f"{type(exc).__name__}: {str(exc)[:200]}"
        return None


def claim_hard_floor() -> float:
    """硬底线：只拒「明确差」的 note，保住配额不被 CRNH 打穿。

    2026-11-25 真实 POST /2/notes/evaluate 校准：好事实 note -0.89 / +1.02；
    差 note（观点/无关/无来源）-5.80 .. -3.07。-2.5 高于全部实测差 note、
    低于全部实测好 note。MIN_CLAIM_SCORE（-1.5）自 2026-11-28 起降为软目标：
    低于它不再跳过（coverage-first，官方主指标是 CRH 总数），只影响候选排序。
    """
    raw = os.getenv("CLAIM_HARD_FLOOR", "-2.5").strip()
    return float(raw) if raw else -2.5


def soft_note_daily_cap() -> int:
    """VOLUME_MODE 下"软档"每天最多几条（0 = 不限）。

    2026-12-21 用户拍板选 C（折中）：保留 VOLUME_MODE，但软标签稿每天封顶 2 条，
    主攻净 CRH 转正。硬错误标签的稿不受此限额约束。
    """
    raw = os.getenv("SOFT_NOTE_DAILY_CAP", "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _event_tags(e: dict) -> list:
    return [str(t) for t in (e.get("misleading_tags") or [])]


def soft_notes_in_window(hours: int = 24, events_path: str | None = None) -> int:
    """滚动窗口内已提交的"软标签"稿数量（硬错误标签不计）。

    数据源：events.jsonl。submit 事件没有标签，所以用同 post_id 的 llm note 事件回填；
    找不到就按"软"计（宁可少写，也不放行来历不明的稿）。
    """
    path = events_path or os.getenv("EVENTS_PATH") or os.path.join("data", "ops", "events.jsonl")
    cutoff = time.time() - hours * 3600
    tags_by_post: dict = {}
    subs: list = []
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    e = json.loads(ln)
                except (json.JSONDecodeError, TypeError):
                    continue
                ts = e.get("ts") or 0
                if ts < cutoff - 3600:
                    continue
                if e.get("stage") == "llm" and e.get("decision") == "note":
                    tags_by_post[str(e.get("post_id"))] = _event_tags(e)
                elif e.get("stage") == "submit" and e.get("decision") == "submitted":
                    subs.append((float(ts), str(e.get("post_id"))))
    except OSError:
        return 0
    n = 0
    for ts, pid in subs:
        if ts < cutoff:
            continue
        tags = tags_by_post.get(pid) or []
        if not any(t in HARD_ERROR_TAGS for t in tags):
            n += 1
    return n


def check_soft_lane_cap(tags) -> tuple:
    """软档限额闸：返回 (ok, reason)。tags=None 视为软（无法证明是硬错误）。"""
    cap = soft_note_daily_cap()
    if cap <= 0:
        return True, ""
    tags_str = None
    if tags is not None:
        tags_str = [str(getattr(t, "value", t)) for t in tags]
    if tags_str is not None and any(t in HARD_ERROR_TAGS for t in tags_str):
        return True, ""
    used = soft_notes_in_window()
    if used >= cap:
        return False, f"{used}/{cap} soft notes in the last 24h"
    return True, ""


def gate(note_text: str, post_id: str, min_claim_score: float | None = None,
         context_text: str | None = None, mode: str | None = None, tags=None) -> GateResult:
    """Ordered gates: characters -> grounding -> live URL -> tone -> claim floor.

    ``min_claim_score`` is a SOFT target (ranking term), not a skip threshold:
    a note scoring between the hard floor and the target still passes with
    ``below_target=True``; best-of-N prefers above-target candidates. Only
    scores below ``claim_hard_floor()`` are rejected. None reads
    MIN_CLAIM_SCORE at CALL time (not import time).

    ``mode`` selects the URL verdict rule: "admission" requires HTTP 200 for
    every link; "live" (default) tolerates alive-but-bot-blocked pages.

    ``context_text=None`` now FAILS the grounding gate (fail-closed,
    2026-11-28): a note whose numbers cannot be traced to any post-side
    material must not be submitted.
    """
    if min_claim_score is None:
        raw = os.getenv("MIN_CLAIM_SCORE", "-1.5").strip()
        min_claim_score = float(raw) if raw else -1.5
    n = count_chars(note_text)
    if n < 1 or n > 280:
        return GateResult(False, f"char count {n} outside 1..280", char_count=n)

    # 2026-12-23 硬闸零：必须含至少一条完整 URL。
    # 服务端 400 原文：`$.info.text: does not match the regex pattern
    # ^(?=[\s\S]*https?://\S+)[\s\S]+$`。旧 gate 只数长度、不查 URL 是否存在，
    # 一条没链接的 note 可以本地全绿、提交才 400——而 400 之前已经付过一次起草。
    if not URL_RE.search(note_text or ""):
        return GateResult(False, "no URL in note (API requires at least one link)",
                          char_count=n)

    # 2026-12-20 硬闸一：不得以归因框架开头（According to X / Según X）。
    opener_ok, opener_reason = check_hedge_opener(note_text)
    if not opener_ok:
        return GateResult(False, f"opener gate: {opener_reason}", char_count=n)

    # 2026-12-20 硬闸二：不得把二手/聚合宿主当唯一来源（msn.com 等）。
    src_ok, src_reason = check_source_hosts(note_text)
    if not src_ok:
        return GateResult(False, f"source gate: {src_reason}", char_count=n)

    # 2026-12-20 硬闸三：标签必须是硬错误类（只有缺背景/过时 → 不花名额）。
    tag_ok, tag_reason = check_tags_hard_error(tags)
    if not tag_ok:
        return GateResult(False, f"tag gate: {tag_reason}", char_count=n)

    # 2026-12-21 软档限额（VOLUME_MODE 的配套刹车）：软标签稿每天最多 SOFT_NOTE_DAILY_CAP 条。
    soft_ok, soft_reason = check_soft_lane_cap(tags)
    if not soft_ok:
        return GateResult(False, f"soft lane cap: {soft_reason}", char_count=n)

    doubt_on = os.getenv("DOUBT_GATE", "true").strip().lower() != "false"
    if doubt_on:
        d_ok, d_reason = check_doubt_only(note_text)
        if not d_ok:
            return GateResult(False, f"assertion gate: {d_reason}", char_count=n)

    g = check_note_grounding(note_text, context_text)
    if not g.ok:
        return GateResult(False, f"grounding gate: {g.reason}", char_count=n,
                          grounding_ok=False, grounding_reason=g.reason)

    eff_mode = (mode or os.getenv("URL_GATE_MODE", "live")).strip().lower()
    ok, detail = verify_urls(note_text, mode=eff_mode)
    if not ok:
        if eff_mode == "admission":
            bad = [f"{u} -> {s}" for u, s in detail if _url_verdict(s) != "ok"]
        else:
            bad = [f"{u} -> {s}" for u, s in detail if _url_verdict(s) == "dead"]
        return GateResult(False, f"URL check failed: {bad}"[:220], char_count=n,
                          url_valid=False, url_detail=detail,
                          grounding_ok=g.ok, grounding_reason=g.reason)

    tone = screen_tone(note_text)
    strict = os.getenv("TONE_GATE_STRICT", "true").strip().lower() != "false"
    if not tone.ok and strict:
        return GateResult(False, f"tone gate: {tone.reason}", char_count=n,
                          url_valid=True, tone_ok=False, url_detail=detail,
                          grounding_ok=g.ok, grounding_reason=g.reason)

    score = evaluate_claim_opinion(note_text, post_id)
    available = score is not None
    floor = claim_hard_floor()
    if available and score < floor:
        return GateResult(
            False, f"claim_opinion {score:.3f} < hard floor {floor}",
            claim_opinion_score=score, url_valid=True, char_count=n,
            tone_ok=tone.ok, evaluation_available=True, url_detail=detail,
            grounding_ok=g.ok, grounding_reason=g.reason, below_target=True,
        )
    below = available and score < min_claim_score
    return GateResult(
        True, "passed" if not below else "passed_below_target",
        claim_opinion_score=score, url_valid=True, char_count=n,
        tone_ok=tone.ok, evaluation_available=available, url_detail=detail,
        grounding_ok=g.ok, grounding_reason=g.reason, below_target=below,
    )
