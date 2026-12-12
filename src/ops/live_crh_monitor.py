"""Read-only live-period CRH monitor (2026-12-11).

WHY: in test-mode every note's `status` is empty and `scoring_status` only carries
`has_access:false` — CRH is invisible there. The primary metric (total CRH notes)
only exists on live notes (test_mode=false) once the scoring period starts.
ClaimOpinion High buckets are a PROXY and must never be counted as CRH.

This tool:
  * fetches live notes via the same xurl path as check_scores.py (read-only GET),
  * counts CRH / CRNH / pending strictly by the official `status` field,
  * buckets CRH notes by the 8 scoring weeks (2026-12-12 -> 2027-02-05),
  * writes ONLY to an isolated output dir (default _claude/live_monitor/),
    never to data/ops/ (production logs stay byte-identical),
  * prints a human-readable summary suitable for the daily RUNBOOK loop.

Usage (from note-writer/, with venv on PATH):
  PYTHONPATH=src .venv/Scripts/python.exe src/ops/live_crh_monitor.py --out ../_claude/live_monitor
  PYTHONPATH=src .venv/Scripts/python.exe src/ops/live_crh_monitor.py --dry-shape   # no network
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import UTC, date, datetime

import dotenv

from cnapi.xurl_util import resolve_xurl, run_xurl

SCORING_START = date(2026, 12, 12)
SCORING_WEEKS = 8

CRH = "CURRENTLY_RATED_HELPFUL"
CRNH = "CURRENTLY_RATED_NOT_HELPFUL"


def fetch_live_notes() -> list[dict]:
    """GET /2/notes/search/notes_written?test_mode=false, paginated (read-only)."""
    notes: list[dict] = []
    token = None
    while True:
        # note.fields accepts only id,info,status,test_result,scoring_status;
        # created_at is not a valid note field (see ops/admission.py). The API
        # is newest-first and carries no note timestamp, so week bucketing is
        # best-effort via _note_date's no_timestamp fallback. CRH/CRNH/pending
        # counting uses `status` only and is unaffected.
        path = (
            "/2/notes/search/notes_written?test_mode=false&max_results=100"
            "&note.fields=id,info,status,test_result,scoring_status"
        )
        if token:
            path += f"&pagination_token={token}"
        resp = run_xurl(["xurl", path])
        notes.extend(resp.get("data", []))
        token = (resp.get("meta") or {}).get("next_token")
        if not token:
            return notes


def classify(note: dict) -> str:
    s = (note.get("status") or "").strip().upper()
    if s == CRH:
        return "crh"
    if s == CRNH:
        return "crnh"
    return "pending"


def _note_date(note: dict) -> date | None:
    """Best-effort note creation date; None when the field is absent."""
    info = note.get("info") or {}
    raw = note.get("created_at") or info.get("created_at")
    if raw is None:
        return None
    try:
        if isinstance(raw, (int, float)):
            # X timestamps are ms since epoch.
            return datetime.fromtimestamp(raw / 1000.0, tz=UTC).date()
        # Python 3.12 (pinned in .python-version) parses a trailing "Z" natively.
        return datetime.fromisoformat(str(raw)).astimezone(UTC).date()
    except (ValueError, OSError, OverflowError):
        return None


def week_of(d: date | None) -> int | None:
    if d is None:
        return None
    delta = (d - SCORING_START).days
    if 0 <= delta < SCORING_WEEKS * 7:
        return delta // 7 + 1
    return None


def summarize(notes: list[dict]) -> dict:
    buckets: Counter = Counter(classify(n) for n in notes)
    weekly: dict[str, int] = {f"w{k}": 0 for k in range(1, SCORING_WEEKS + 1)}
    weekly["outside_scoring_window"] = 0
    weekly["no_timestamp"] = 0
    for n in notes:
        if classify(n) != "crh":
            continue
        w = week_of(_note_date(n))
        if w is None:
            weekly["outside_scoring_window" if _note_date(n) else "no_timestamp"] += 1
        else:
            weekly[f"w{w}"] += 1
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "live (test_mode=false)",
        "total_notes": len(notes),
        "crh": buckets["crh"],
        "crnh": buckets["crnh"],
        "pending": buckets["pending"],
        "crh_by_week": weekly,
        "weeks_met_100": sum(1 for k in range(1, SCORING_WEEKS + 1)
                             if weekly[f"w{k}"] >= 100),
        "warning": (
            "CRH is only visible on live notes; test-mode status is always empty. "
            "ClaimOpinion High buckets are NOT CRH and are not counted here."
        ),
    }


def dry_shape() -> dict:
    """Offline self-check with synthetic notes — proves the CRH口径 and week math."""
    synthetic = [
        {"id": "1", "status": CRH, "created_at": "2026-12-13T10:00:00Z"},
        {"id": "2", "status": CRNH, "created_at": "2026-12-13T11:00:00Z"},
        {"id": "3", "status": "", "created_at": "2026-12-14T10:00:00Z"},
        {"id": "4", "status": CRH, "created_at": "2026-12-21T10:00:00Z"},
        {"id": "5", "status": "CURRENTLY_RATED_HELPFUL", "created_at": None},
    ]
    return summarize(synthetic)


def print_summary(s: dict) -> None:
    print(f"=== live CRH monitor | {s['generated_at']} | {s['mode']} ===")
    print(f"notes={s['total_notes']}  CRH={s['crh']}  CRNH={s['crnh']}  pending={s['pending']}")
    ws = ", ".join(f"{k}={v}" for k, v in s["crh_by_week"].items())
    print(f"CRH by week (8 scoring weeks from 2026-12-12): {ws}")
    print(f"weeks with CRH>=100: {s['weeks_met_100']}/8")
    print(f"note: {s['warning']}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only live CRH monitor.")
    ap.add_argument("--out", default="../_claude/live_monitor",
                    help="Isolated output dir (default ../_claude/live_monitor).")
    ap.add_argument("--dry-shape", action="store_true",
                    help="Offline口径 self-check; no network, no files written.")
    args = ap.parse_args()

    if args.dry_shape:
        s = dry_shape()
        print_summary(s)
        assert s["crh"] == 3 and s["crnh"] == 1 and s["pending"] == 1, s
        # 12-13 CRH -> w1; 12-21 CRH -> w2; no-timestamp CRH -> no_timestamp.
        # 12-13 CRNH and 12-14 pending are NOT counted as CRH.
        assert s["crh_by_week"]["w1"] == 1 and s["crh_by_week"]["w2"] == 1, s
        assert s["crh_by_week"]["no_timestamp"] == 1, s
        print("DRY-SHAPE PASS: CRH口径 + week math verified, no files written.")
        return

    dotenv.load_dotenv()
    xurl_bin = resolve_xurl()
    if shutil_which_missing(xurl_bin):
        sys.exit("xurl not installed; see SETUP.md A.1")

    try:
        notes = fetch_live_notes()
    except subprocess.CalledProcessError as e:
        sys.exit("xurl GET failed: " + ((e.stdout or "") + (e.stderr or "")).strip()[:400])

    s = summarize(notes)
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    out_file = os.path.join(out_dir, "live_crh_latest.json")
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(s, fh, ensure_ascii=False, indent=2)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    history = os.path.join(out_dir, f"live_crh_{stamp}.json")
    with open(history, "w", encoding="utf-8") as fh:
        json.dump(s, fh, ensure_ascii=False, indent=2)
    print_summary(s)
    print(f"wrote {out_file} (isolated; data/ops/ untouched)")


def shutil_which_missing(bin_path: str) -> bool:
    import shutil
    return shutil.which(bin_path) is None and not os.path.isfile(bin_path)


if __name__ == "__main__":
    main()
