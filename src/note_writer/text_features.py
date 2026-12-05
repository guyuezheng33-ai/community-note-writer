"""note 文本的可观测纠错特征（客观正则，不用主观判断）。

2026-12-01 新增。依据：24 条真实 evaluator 回执的差分统计
（diagnose_high_features.py）——
  * 明确纠错（not X; it is Y）：HIGH 5/6=83.3% vs 无 5/18=27.8%
  * 空泛否定（not supported/inaccurate）：HIGH 0/3=0% vs 无 10/21=47.6%

本模块只提供**排序信号与诊断特征**，不新增 gate 拦截、不放宽任何判据。
诊断脚本与 best-of-N 排序共用同一份定义，避免口径漂移。
"""
import re

EXPLICIT_RE = re.compile(
    r"\bnot\b.{0,80}\b(?:according to|but|it is|instead|rather|is a|shows?|faces?)\b",
    re.IGNORECASE,
)
VAGUE_RE = re.compile(
    r"not supported|no cause.{0,30}revealed|inaccurate|unsupported|misleading",
    re.IGNORECASE,
)

# 与 gate.URL_RE 同步：允许 URL slug 内含成对括号（Ballotpedia 条目
# `..._(2026)` 曾被旧正则截断成一个 404 死链，被 URL gate 误杀）。括号内
# 不允许空白或嵌套括号，尾随的裸 `)` 不入户，避免 markdown `[t](url)` 尾巴。
_URL_TOKEN_RE = re.compile(
    r"https?://(?:[^\s\]\)>\"'()，。；（）]|\([^\s\]\)>\"'()，。；（）]*\))+",
    re.IGNORECASE,
)

# X/Twitter 站内域名：另一个用户的帖子不是独立核查证据。
_INTERNAL_HOSTS = ("x.com", "twitter.com", "t.co")

# 2026-12-06 只读诊断：非独立核查证据的域名（社交媒体 UGC / 翻译词典 /
# 内容农场样本站）。依据 104 条真实评分：High 5/51 引用，Medium 8/49；
# 且现有排序键判输的 5 对同档 High/Medium 中，5/5 Medium 含此类域名、
# 0/5 High 含。样本仅 13 条，按纪律只做检测与观测，不接 gate、不接排序键、
# 不改任何判据；等 12/12 live 回执验证后再决定是否升级。
_UNINDEPENDENT_HOSTS = (
    "instagram.com", "facebook.com", "tiktok.com", "reddit.com", "youtube.com",
    "translate.com", "swotpal.com", "medium.com", "blogspot.com",
    "wikipedia.org", "quora.com", "pinterest.com",
)

# 2026-12-05 次级排序信号：真实 75 条评分里，基础 EXPLICIT_RE 只识别
# 14/28 High；大量 High 纠错写成 "X, not Y" / "did not ..." / "is fabricated"，
# 原正则要求 not 后面紧跟 according to/but 等触发词，因此漏掉。这里保留
# correction_signal() 原语义（它同时驱动空泛否定重写，不能动），新增一个
# 只用于 best-of-N tie-break 的广义信号；VAGUE_RE 仍优先判 -1。
_BROAD_EXPLICIT_RE = re.compile(
    r"\b(?:not|never)\b"
    r"|\b(?:isn't|wasn't|aren't|weren't|doesn't|didn't|hasn't|haven't|hadn't|cannot|can't)\b"
    r"|\b(?:fabricated|hoax|fake|baseless|misreading|rumou?r)\b",
    re.IGNORECASE,
)


def only_internal_sources(note_text: str) -> bool:
    """True iff the note cites at least one URL and EVERY cited URL is an
    X/Twitter in-site link (x.com / twitter.com / t.co).

    Evidence (_analysis_official_notes.json, 75 scored notes, 2026-12-05):
    0/48 High notes cite x.com as their sole URL; 4 Medium + 1 Low do.
    A lone post by another X user is the poster's own platform, not independent
    corroboration. This is a DETECTION signal only: it feeds the best-of-N
    ranking penalty in main; it never rejects a note or changes any gate
    threshold. Notes with zero URLs or with any external URL are untouched.
    """
    urls = _URL_TOKEN_RE.findall(note_text or "")
    if not urls:
        return False
    for u in urls:
        host = re.sub(r"^https?://", "", u, flags=re.IGNORECASE).split("/", 1)[0]
        host = host.split("@", 1)[-1].split(":", 1)[0].lower()
        if not any(host == d or host.endswith("." + d) for d in _INTERNAL_HOSTS):
            return False
    return True


def weak_unindependent_sources(note_text: str) -> bool:
    """True iff the note cites any social-UGC / dictionary / content-farm host.

    DETECTION ONLY (2026-12-06): backed by 104 real scored notes — 5/51 High
    vs 8/49 Medium cite one of these hosts, and in all 5 same-band High/Medium
    pairs the current rank key loses, the Medium cites such a host while the
    High does not. Sample is small (13 notes); this function is NOT wired into
    any gate, rank key, or decision. It exists for log observability so the
    12/12 live receipts can validate or refute the hypothesis before any
    judgement changes. Notes with no URLs return False.
    """
    for u in _URL_TOKEN_RE.findall(note_text or ""):
        host = re.sub(r"^https?://", "", u, flags=re.IGNORECASE).split("/", 1)[0]
        host = host.split("@", 1)[-1].split(":", 1)[0].lower().removeprefix("www.")
        if any(host == d or host.endswith("." + d) for d in _UNINDEPENDENT_HOSTS):
            return True
    return False


def _norm_url(u: str) -> str:
    """Normalise trailing punctuation / fragment; keep balanced `(...)` slugs."""
    u = (u or "").strip()
    while u and u[-1] in ".,;:!?>":
        u = u[:-1]
    # 只剥掉未配对的右括号（markdown 尾括号）；`..._(2026)` 这类成对括号
    # 是 URL slug 的一部分，不能剥，否则白名单比对会假报幻觉 URL。
    while u.endswith(")") and u.count(")") > u.count("("):
        u = u[:-1]
    u = u.split("#", 1)[0]
    return u.rstrip("/")


def hallucinated_urls(note_text: str, context_text: str | None) -> list[str]:
    """URLs cited by the note that were NOT literally provided in context.

    openweight models have no live web access; the only legitimate URLs are the
    ones injected into the post description by research. A URL in the note that
    does not appear verbatim in context is a fabrication (27B models sometimes
    "repair" a slug into a plausible-but-dead link, e.g. a 404). This is a
    deterministic detector used only to trigger ONE rewrite attempt; it does
    not change any gate verdict. If context is empty, return [] (no whitelist
    to compare against) so non-openweight / no-research paths are unaffected.
    """
    if not context_text:
        return []
    allowed = {_norm_url(u) for u in _URL_TOKEN_RE.findall(context_text)}
    if not allowed:
        return []
    return [u for u in _URL_TOKEN_RE.findall(note_text or "") if _norm_url(u) not in allowed]


def correction_signal(text: str) -> int:
    """候选排序信号：明确纠错 > 中性 > 空泛否定。范围 {-1, 0, 1}。

    只用于在已过闸候选中做 tie-break，不决定某条 note 是否通过 gate。
    """
    if VAGUE_RE.search(text or ""):
        return -1
    if EXPLICIT_RE.search(text or ""):
        return 1
    return 0


def correction_features(text: str) -> dict:
    """诊断用：返回各布尔特征，与 correction_signal 同源。"""
    return {
        "explicit_correction": bool(EXPLICIT_RE.search(text or "")),
        "vague_negation": bool(VAGUE_RE.search(text or "")),
        "signal": correction_signal(text),
        "broad_explicit_correction": bool(_BROAD_EXPLICIT_RE.search(text or "")),
        "broad_signal": broad_correction_signal(text),
    }


def broad_correction_signal(text: str) -> int:
    """次级纠错信号：保留空泛否定优先，扩大明确纠错的召回。

    只用于 best-of-N 的次级 tie-break；`correction_signal()` 仍驱动空泛否定
    重写，语义不变。真实 61 条已评分提交的同一 claim 分档 10 对 High/Medium
    中，基础信号 4/10 胜，加入本信号 + 多外部来源后 7/10 且零倒退。
    """
    if VAGUE_RE.search(text or ""):
        return -1
    return 1 if _BROAD_EXPLICIT_RE.search(text or "") else 0


def external_source_count(text: str) -> int:
    """note 引用的独立外部 URL 数（X/Twitter 站内帖不计为独立来源）。

    真实 75 条评分：High 10/37、Medium 3/38 引用 >=2 个外部来源；在 claim
    分数相同的 10 对 High/Medium 中，多外部来源信号贡献 2 个净胜且零倒退。
    只用作同分档 tie-break，绝不改变 gate、claim_score 或覆盖率。
    """
    n = 0
    seen: set[str] = set()
    for u in _URL_TOKEN_RE.findall(text or ""):
        key_url = _norm_url(u)
        if key_url in seen:
            continue
        seen.add(key_url)
        host = re.sub(r"^https?://", "", u, flags=re.IGNORECASE).split("/", 1)[0]
        host = host.split("@", 1)[-1].split(":", 1)[0].lower()
        if not any(host == d or host.endswith("." + d) for d in _INTERNAL_HOSTS):
            n += 1
    return n


def multi_external_sources(text: str) -> bool:
    """是否引用 >=2 个独立外部 URL；只用于排序 tie-break。"""
    return external_source_count(text) >= 2
