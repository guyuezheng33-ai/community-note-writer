"""
List every test-mode note this writer has submitted and the evaluator scores for each.

uv run src/check_scores.py
uv run src/check_scores.py --json > scores.json

Pages through GET /2/notes/search/notes_written (test_mode=true) until there are no more
results, prints one block per note, then a count of score buckets per evaluator.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict

import dotenv

from cnapi.xurl_util import run_xurl


def get_all_test_notes_written(test_mode: bool = True) -> list[dict]:
    """test_mode=False 查 live（计分期）note；默认行为不变。"""
    notes: list[dict] = []
    pagination_token = None
    while True:
        path = (
            "/2/notes/search/notes_written"
            f"?test_mode={'true' if test_mode else 'false'}"
            "&max_results=100"
            "&note.fields=id,info,status,test_result"
        )
        if pagination_token:
            path += f"&pagination_token={pagination_token}"
        resp = run_xurl(["xurl", path])
        notes.extend(resp.get("data", []))
        pagination_token = (resp.get("meta") or {}).get("next_token")
        if not pagination_token:
            return notes


def _evaluation_outcomes(note: dict) -> list[dict]:
    return (note.get("test_result") or {}).get("evaluation_outcome") or []


def print_report(notes: list[dict], live: bool = False) -> None:
    scope = "live (scoring-period)" if live else "test-mode"
    print(f"{len(notes)} {scope} notes written\n")
    buckets: dict[str, Counter] = defaultdict(Counter)
    for note in notes:
        info = note.get("info") or {}
        print(f"Note {note.get('id')}  post {info.get('post_id')}  status {note.get('status')}")
        print(f"  {info.get('text', '')}")
        outcomes = _evaluation_outcomes(note)
        if not outcomes:
            print("  (no evaluator results yet)")
        for outcome in outcomes:
            print(f"  {outcome['evaluator_type']}: {outcome['evaluator_score_bucket']}")
            buckets[outcome["evaluator_type"]][outcome["evaluator_score_bucket"]] += 1
        print()

    if buckets:
        print("Summary")
        for evaluator, counts in sorted(buckets.items()):
            print(f"  {evaluator}: " + ", ".join(f"{b}={n}" for b, n in counts.most_common()))
    pending = sum(1 for note in notes if not _evaluation_outcomes(note))
    if pending:
        print(f"  {pending} notes have no evaluator results yet")


if __name__ == "__main__":
    dotenv.load_dotenv()
    parser = argparse.ArgumentParser(description="Show evaluator scores for test-mode notes.")
    parser.add_argument("--json", action="store_true", help="Print the raw notes as JSON")
    parser.add_argument("--live", action="store_true",
                        help="Query live (scoring-period) notes: test_mode=false. Default: test-mode notes.")
    parser.add_argument("--out", default=None,
                        help="With --json: write to this file as UTF-8 instead of stdout")
    args = parser.parse_args()
    from cnapi.xurl_util import resolve_xurl
    xurl_bin = resolve_xurl()
    if shutil.which(xurl_bin) is None and not os.path.isfile(xurl_bin):
        sys.exit("xurl is not installed, or its folder is not on your PATH. See step A.1 of the README.")
    try:
        notes = get_all_test_notes_written(test_mode=not args.live)
    except subprocess.CalledProcessError as e:
        sys.exit(
            "Could not fetch your notes. The X API said:\n"
            + ((e.stdout or "") + (e.stderr or "")).strip()
            + "\n\nCheck that xurl is logged in (`xurl auth status`, README step A.1) and that your account is "
            "enrolled as an AI Note Writer (README step 2.2)."
        )
    if args.json and args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(notes, fh, ensure_ascii=False, indent=2)
        print(f"wrote {len(notes)} notes to {args.out}")
    elif args.json:
        print(json.dumps(notes, indent=2))
    else:
        print_report(notes, live=args.live)
