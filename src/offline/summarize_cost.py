"""Read-only operational-cost summary for the mandatory system description.

Reuses ops.telemetry.summarize() so the口径 is identical to the production
audit path. NEVER invents a dollar figure: when NOTE_USD_PER_1K_* are unset,
estimated_cost_usd is None and the report prints "PENDING_BILL".

Reads the real events.jsonl (default data/ops/events.jsonl) and writes ONLY to
an isolated output path. No production file is touched.

Usage (from note-writer/):
  PYTHONPATH=src .venv/Scripts/python.exe src/offline/summarize_cost.py \
      --events data/ops/events.jsonl --out ../_claude/cost_summary.json
"""
from __future__ import annotations

import argparse
import json
import os

import dotenv

from ops.telemetry import read_events, summarize


def main() -> None:
    ap = argparse.ArgumentParser(description="Summarize real token/call counts; no estimated price.")
    ap.add_argument("--events", default="data/ops/events.jsonl")
    ap.add_argument("--out", default="../_claude/cost_summary.json")
    args = ap.parse_args()

    dotenv.load_dotenv()
    s = summarize(read_events(args.events))
    s["data_source"] = os.path.abspath(args.events)
    s["cost_status"] = (
        "PENDING_BILL" if s["estimated_cost_usd"] is None else "PRICED"
    )

    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(s, fh, ensure_ascii=False, indent=2)

    print("=== operational cost (real measured quantities) ===")
    print(f"events={s['events']}  stages={s['stages']}")
    print(f"input_tokens={s['input_tokens']}  output_tokens={s['output_tokens']}")
    print(f"mean_latency_ms={s['mean_latency_ms']}")
    print(f"estimated_cost_usd={s['estimated_cost_usd']}  status={s['cost_status']}")
    print(f"wrote {out}")
    if s["cost_status"] == "PENDING_BILL":
        print("NOTE: unit prices unset — no dollar figure quoted. Read the provider "
              "billing page and set NOTE_USD_PER_1K_INPUT/OUTPUT before quoting a cost.")


if __name__ == "__main__":
    main()
