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
from typing import List, Optional, Tuple

from cnapi.xurl_util import run_xurl

URL_RE = re.compile(r"https?://[^\s\]\)>\"']+", re.I)

# High-confidence abusive / argumentative patterns. Deliberately narrow: a
# false rejection costs a submission slot (and tie-break 1 prefers fewer
# submissions), but a false rejection of a good note costs a CRH opportunity.
_ABUSIVE_RE = re.compile(
    r"(?i)\b(idiot|moron|stupid|dumb|scumbag|loser|clown|pathetic|disgusting)\b"
    r"|\b(shut up|go away|you people|wake up sheeple)\b"
    r"|\byou (?:are|re) (?:an? )?(?:idiot|liar|fool|moron|clown)\b"
)
_SHOUT_RE = re.compile(r"\b[A-Z]{3,}\b")
_MENTION_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{3,}")

LAST_EVALUATION_ERROR: Optional[str] = None


@dataclass
class ToneScreen:
    ok: bool
    reason: str = ""
    warnings: List[str] = field(default_factory=list)


@dataclass
class GateResult:
    passed: bool
    reason: str
    claim_opinion_score: Optional[float] = None
    url_valid: Optional[bool] = None
    char_count: Optional[int] = None
    # additive, observability only
    tone_ok: Optional[bool] = None
    evaluation_available: Optional[bool] = None
    url_detail: List[Tuple[str, object]] = field(default_factory=list)


def count_chars(text: str) -> int:
    """URL 不计入字符数（与 API 规则一致）。"""
    return len(URL_RE.sub("", text).strip())


def screen_tone(text: str) -> ToneScreen:
    """Conservative pre-filter for HarassmentAbuse.

    Blocks only unambiguous personal attacks / harassment markers. Weak signals
    (shouting, many exclamation marks, @mentions) are reported as warnings so
    the operator can inspect them in telemetry without dropping good notes.
    """
    without_urls = URL_RE.sub("", text or "")
    warnings: List[str] = []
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


def _probe(url: str, timeout: int) -> object:
    """Return 200 or the last status/exception description."""
    import requests

    for variant in (url, url.rstrip(".,;:!?)]}\"'")):
        try:
            r = requests.get(
                variant,
                timeout=timeout,
                allow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"},
            )
            if r.status_code == 200:
                return 200
            status: object = r.status_code
        except Exception as exc:  # DNS / TLS / timeout / connection reset
            status = type(exc).__name__
    return status


def verify_urls(text: str, timeout: int = 10) -> Tuple[bool, List[Tuple[str, object]]]:
    """Canonical URL check: every URL must return 200, with a short retry.

    Both check_urls() and gate() go through here, so there is exactly one
    implementation of the official UrlValidity rule.
    """
    urls = URL_RE.findall(text or "")
    if not urls:
        return False, []
    retries = int(os.getenv("URL_CHECK_RETRIES", "1"))
    detail: List[Tuple[str, object]] = []
    for url in urls:
        status = _probe(url, timeout)
        for _ in range(retries):
            if status == 200:
                break
            time.sleep(0.4)
            status = _probe(url, timeout)
        detail.append((url, status))
    return all(status == 200 for _, status in detail), detail


def check_urls(text: str, timeout: int = 10) -> bool:
    """Backward-compatible boolean wrapper. Never silently passes on error."""
    try:
        import requests  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("requests is required for the URL gate; refusing to silently pass") from exc
    return verify_urls(text, timeout)[0]


def evaluate_claim_opinion(note_text: str, post_id: str) -> Optional[float]:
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
    except Exception as exc:
        LAST_EVALUATION_ERROR = f"{type(exc).__name__}: {str(exc)[:200]}"
        return None


def gate(note_text: str, post_id: str, min_claim_score: Optional[float] = None) -> GateResult:
    """Ordered gates: characters -> live URL -> tone -> claim_opinion.

    ``min_claim_score=None`` reads the configured threshold at CALL time (not
    import time), so a .env change takes effect without a code edit. An
    explicit float still overrides, keeping the original signature usable.
    """
    if min_claim_score is None:
        raw = os.getenv("MIN_CLAIM_SCORE", "-1.5").strip()
        min_claim_score = float(raw) if raw else -1.5
    n = count_chars(note_text)
    if n < 1 or n > 280:
        return GateResult(False, f"char count {n} outside 1..280", char_count=n)

    ok, detail = verify_urls(note_text)
    if not ok:
        return GateResult(False, "URL check failed", char_count=n,
                          url_valid=False, url_detail=detail)

    tone = screen_tone(note_text)
    strict = os.getenv("TONE_GATE_STRICT", "true").strip().lower() != "false"
    if not tone.ok and strict:
        return GateResult(False, f"tone gate: {tone.reason}", char_count=n,
                          url_valid=True, tone_ok=False, url_detail=detail)

    score = evaluate_claim_opinion(note_text, post_id)
    available = score is not None
    if available and score < min_claim_score:
        return GateResult(
            False, f"claim_opinion {score:.3f} < {min_claim_score}",
            claim_opinion_score=score, url_valid=True, char_count=n,
            tone_ok=tone.ok, evaluation_available=True, url_detail=detail,
        )
    return GateResult(
        True, "passed", claim_opinion_score=score, url_valid=True, char_count=n,
        tone_ok=tone.ok, evaluation_available=available, url_detail=detail,
    )
