"""Independent acceptance for the presentation layer (render_report).

Checks (all with fixed inputs, no network):
  1. render_run_report is deterministic: same input -> byte-identical output.
  2. outcomes are rendered as measured counts; no invented numbers.
  3. cost line never quotes a dollar figure when unit prices are unverified.
  4. configured prices do produce the exact computed figure.
  5. HTML wraps the same text and escapes special chars.
  6. write_run_report writes both files under a caller-supplied dir.
  7. mutation guard: changing rendered text changes the output (probe via input).
"""
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import write_run_report
from report.render import render_cost_lines, render_report_html, render_run_report

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


def main():
    stats = {
        "events": 7, "input_tokens": 100, "output_tokens": 20,
        "mean_latency_ms": 12.5, "unit_prices_configured": False,
        "estimated_cost_usd": None,
    }
    outcomes = Counter({"gated": 3, "submitted": 2})
    meta = {"run_id": "r1", "fetched_utc": "2026-01-01T00:00:00Z", "log_path": "data/ops/events.jsonl"}

    print("=== 呈现层独立验收 ===")
    md1 = render_run_report(stats, outcomes, meta)
    md2 = render_run_report(stats, outcomes, meta)
    check("deterministic fixed input", md1 == md2)
    check("run_id rendered", "r1" in md1)
    check("counts rendered", "- gated: 3" in md1 and "- submitted: 2" in md1)
    check("events rendered", "events: 7" in md1)
    check("no invented price when unverified", "NOT QUOTED" in md1 and "$" not in md1)

    priced = dict(stats, unit_prices_configured=True, estimated_cost_usd=0.001234)
    check("configured price exact", "0.001234" in render_cost_lines(priced))
    check("priced line marker", "unit prices configured" in render_cost_lines(priced))

    html = render_report_html("a<b>&c")
    check("html doctype", html.startswith("<!doctype html>"))
    check("html escapes <", "a&lt;b&gt;&amp;c" in html)
    check("html wraps same text", "<pre>" in html and "</pre>" in html)
    check("html has charset", 'charset="utf-8"' in html)

    with tempfile.TemporaryDirectory() as d:
        paths = write_run_report(stats, outcomes, "r2", "data/ops/events.jsonl", out_dir=d)
        check("markdown file exists", os.path.isfile(paths["markdown"]))
        check("html file exists", os.path.isfile(paths["html"]))
        body = Path(paths["markdown"]).read_text(encoding="utf-8")
        check("written file matches render", "NOT QUOTED" in body and "- gated: 3" in body)

    changed = render_run_report(stats, Counter({"gated": 99}), meta)
    check("mutation guard via input", changed != md1 and "- gated: 99" in changed)

    print(f"\n总计 {PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
