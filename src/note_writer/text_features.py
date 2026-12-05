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

_URL_TOKEN_RE = re.compile(r"https?://[^\s\]\)>\"'，。；]+", re.IGNORECASE)

# X/Twitter 站内域名：另一个用户的帖子不是独立核查证据。
_INTERNAL_HOSTS = ("x.com", "twitter.com", "t.co")


def only_internal_sources(note_text: str) -> bool:
    """True iff the note cites at least one URL and EVERY cited URL is an
    X/Twitter in-site link (x.com / twitter.com / t.co).

    Evidence (_analysis_official_notes.json, 75 scored notes, 2026-12-05):
    0/48 High notes cite x.com as their sole URL; 4 Medium + 1 Low do.
    A lone post by another X user is the poster's own platform, not independent
    corroboration. This is a DETECTION signal only: it triggers one rewrite in
    write_note; it never rejects a note or changes any gate threshold. Notes
    with zero URLs or with any external URL are left untouched.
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


def _norm_url(u: str) -> str:
    """Normalise only trailing punctuation / fragment; never alter the slug."""
    u = (u or "").strip().rstrip(".,;:!?)>")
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
    }
