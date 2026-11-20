"""Admission window arithmetic - the single source of truth for the four official gates.

Official text (communitynotes.x.com/guide/en/api/overview, re-fetched this round)::

    Among the most recent 50 notes submitted in test_mode:
      At least 30% must score high on ClaimOpinion
      No more than 30% can score low on ClaimOpinion
      At least 95% of notes must receive a high on UrlValidity
      At least 98% of notes must receive a high on HarassmentAbuse

Passing the criteria does NOT grant admission immediately: X randomly selects
writers among those who pass and sends an email. Nothing here claims otherwise.

Declared interpretation gaps (UNVERIFIED - do not present as fact):
  * Denominator when fewer than 50 notes exist. Default ``observed`` = use the
    real count; ``full_window`` = pad to 50 with non-passing notes (conservative).
    Both are reported so the operator can see the spread.
  * Ordering: notes_written is assumed newest-first, since the requested
    note.fields do not include a timestamp.
  * Whether DELETE /2/notes/{id} removes a note from this window. Unknown;
    withdrawal is therefore never used to game the metrics.
  * A note whose evaluator results have not arrived counts as non-passing
    (conservative, matches the legacy check_admission.py).
"""
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

WINDOW = 50

EVAL_ALIASES = {
    "ClaimOpinion": "claim_opinion", "claim_opinion": "claim_opinion",
    "CLAIM_OPINION": "claim_opinion",
    "UrlValidity": "url_validity", "url_validity": "url_validity",
    "URL_VALIDITY": "url_validity",
    "HarassmentAbuse": "harassment_abuse", "harassment_abuse": "harassment_abuse",
    "HARASSMENT_ABUSE": "harassment_abuse",
}

# (label, metric, bucket, threshold, comparison)
CRITERIA = (
    ("ClaimOpinion high >= 30%", "claim_opinion", "high", 30.0, ">="),
    ("ClaimOpinion low  <= 30%", "claim_opinion", "low", 30.0, "<="),
    ("UrlValidity high >= 95%", "url_validity", "high", 95.0, ">="),
    ("HarassmentAbuse high >= 98%", "harassment_abuse", "high", 98.0, ">="),
)

ALL_HIGH = "ALL_HIGH"


@dataclass(frozen=True)
class NoteVector:
    """Evaluator buckets for one submitted test-mode note."""

    claim: Optional[str] = None
    url: Optional[str] = None
    harassment: Optional[str] = None
    has_evaluation: bool = False

    @classmethod
    def all_high(cls) -> "NoteVector":
        return cls(claim="high", url="high", harassment="high", has_evaluation=True)


@dataclass(frozen=True)
class Check:
    label: str
    actual: float
    threshold: float
    op: str
    denominator: int

    @property
    def passed(self) -> bool:
        return self.actual >= self.threshold if self.op == ">=" else self.actual <= self.threshold


@dataclass
class Report:
    vectors: List[NoteVector]
    checks: List[Check]
    denominator_mode: str
    window: int = WINDOW

    @property
    def n(self) -> int:
        return len(self.vectors)

    @property
    def pending(self) -> int:
        return sum(1 for v in self.vectors if not v.has_evaluation)

    @property
    def passed(self) -> bool:
        return self.n > 0 and all(c.passed for c in self.checks)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "n": self.n,
            "pending": self.pending,
            "denominator_mode": self.denominator_mode,
            "passed": self.passed,
            "checks": [
                {
                    "label": c.label,
                    "actual": round(c.actual, 2),
                    "threshold": c.threshold,
                    "op": c.op,
                    "passed": c.passed,
                }
                for c in self.checks
            ],
        }


def note_vector(note: Dict[str, Any]) -> NoteVector:
    """Extract the three buckets from a notes_written item."""
    outcomes = (note.get("test_result") or {}).get("evaluation_outcome") or []
    buckets: Dict[str, str] = {}
    for outcome in outcomes:
        metric = EVAL_ALIASES.get(outcome.get("evaluator_type", ""))
        if metric and metric not in buckets:
            raw = outcome.get("evaluator_score_bucket")
            buckets[metric] = str(raw).lower() if raw is not None else ""
    return NoteVector(
        claim=buckets.get("claim_opinion"),
        url=buckets.get("url_validity"),
        harassment=buckets.get("harassment_abuse"),
        has_evaluation=bool(outcomes),
    )


def _checks(vectors: Sequence[NoteVector], denominator_mode: str, window: int) -> List[Check]:
    n = len(vectors)
    denom = n if denominator_mode == "observed" else window
    if denom <= 0:
        denom = 1
    counts: Dict[str, Counter] = {}
    for metric in ("claim_opinion", "url_validity", "harassment_abuse"):
        counts[metric] = Counter(getattr(v, _field(metric)) for v in vectors)
    out = []
    for label, metric, bucket, thr, op in CRITERIA:
        hits = counts[metric].get(bucket, 0)
        out.append(Check(label, 100.0 * hits / denom, thr, op, denom))
    return out


def _field(metric: str) -> str:
    return {"claim_opinion": "claim", "url_validity": "url", "harassment_abuse": "harassment"}[metric]


def compute(
    notes: Sequence[Dict[str, Any]],
    window: int = WINDOW,
    denominator_mode: str = "observed",
) -> Report:
    """Compute the four gates over the most recent ``window`` notes.

    ``notes`` must be newest-first (as returned by /2/notes/search/notes_written).
    """
    if denominator_mode not in ("observed", "full_window"):
        raise ValueError("denominator_mode must be 'observed' or 'full_window'")
    if window < 1:
        raise ValueError("window must be >= 1")
    vectors = [note_vector(n) for n in list(notes)[:window]]
    return Report(vectors, _checks(vectors, denominator_mode, window), denominator_mode, window)


def from_vectors(
    vectors: Sequence[NoteVector],
    window: int = WINDOW,
    denominator_mode: str = "observed",
) -> Report:
    ordered = list(vectors)[:window]
    return Report(ordered, _checks(ordered, denominator_mode, window), denominator_mode, window)


def simulate_append(report: Report, additions: Sequence[NoteVector]) -> Report:
    """Predict the window after appending new notes (newest first).

    New notes evict the oldest ones once the window is full - a low-scoring old
    note leaving the window can help as much as a new high-scoring note arriving.
    """
    merged = list(additions) + list(report.vectors)
    return from_vectors(merged[: report.window], report.window, report.denominator_mode)


def high_shortfall(report: Report, max_probe: Optional[int] = None) -> Optional[int]:
    """Minimum number of consecutive all-high notes needed to pass all four gates.

    Returns None if no k <= max_probe works. This is a planning aid, not a
    guarantee: real evaluator buckets and the random admission draw vary.
    """
    if report.passed:
        return 0
    limit = max_probe if max_probe is not None else 4 * report.window
    for k in range(1, limit + 1):
        candidate = simulate_append(report, [NoteVector.all_high()] * k)
        if candidate.passed:
            return k
    return None


def submission_budget(report: Report, max_probe: Optional[int] = None) -> Dict[str, Any]:
    """Operator-facing summary: current state, gap, and what one more note buys."""
    conservative = from_vectors(report.vectors, report.window, "full_window")
    one_more = simulate_append(report, [NoteVector.all_high()])
    return {
        "current": report.as_dict(),
        "conservative": conservative.as_dict(),
        "shortfall_all_high": high_shortfall(report, max_probe),
        "after_one_all_high": one_more.as_dict(),
        "note": (
            "Passing these gates makes the writer ELIGIBLE for the random "
            "admission draw; it does not grant publishing rights."
        ),
    }


def format_report(report: Report) -> str:
    lines = [
        f"=== Admission window: last {report.n} of {report.window} notes "
        f"(denominator={report.denominator_mode}; pending={report.pending}) ===",
    ]
    for metric, name in (("claim", "claim_opinion"), ("url", "url_validity"),
                         ("harassment", "harassment_abuse")):
        c = Counter(getattr(v, metric) for v in report.vectors)
        lines.append(
            f"{name:18s}: high={c.get('high', 0):3d} medium={c.get('medium', 0):3d} "
            f"low={c.get('low', 0):3d} missing={c.get(None, 0):3d}"
        )
    lines.append("")
    for chk in report.checks:
        lines.append(
            f"  [{'PASS' if chk.passed else 'FAIL'}] {chk.label}  "
            f"(actual {chk.actual:.1f}%, denominator {chk.denominator})"
        )
    lines.append("")
    lines.append("=== ELIGIBLE for random admission draw ===" if report.passed
                 else "=== NOT YET eligible; see shortfall in submission_budget() ===")
    return "\n".join(lines)
