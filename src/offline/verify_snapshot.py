"""Independent acceptance for the data-versioning layer (snapshot digest).

Checks, with a temporary real file (no network, no synthetic competition data):
  1. sha256 matches hashlib on the same bytes.
  2. digest is deterministic for identical bytes.
  3. changing one byte changes the sha256 (mutation guard).
  4. size_bytes equals the real file size; basename is reported.
  5. render_snapshots includes the fingerprint, and says none when empty.
"""
import hashlib
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from offline.ingest import digest_snapshot
from report.render import render_run_report, render_snapshots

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
    print("=== 版本化独立验收 ===")
    stats = {"events": 1, "input_tokens": 0, "output_tokens": 0,
             "mean_latency_ms": None, "unit_prices_configured": False,
             "estimated_cost_usd": None}
    meta = {"run_id": "r", "fetched_utc": "t", "log_path": "p"}
    with tempfile.TemporaryDirectory() as d:
        fp = os.path.join(d, "notes.zip")
        payload = b"header\t\nrow\t1\n"
        with open(fp, "wb") as fh:
            fh.write(payload)

        s1 = digest_snapshot(fp)
        s2 = digest_snapshot(fp)
        check("sha256 matches hashlib", s1["sha256"] == hashlib.sha256(payload).hexdigest())
        check("deterministic", s1 == s2)
        check("size_bytes exact", s1["size_bytes"] == len(payload))
        check("basename reported", s1["file"] == "notes.zip")

        with open(fp, "ab") as fh:
            fh.write(b"x")
        s3 = digest_snapshot(fp)
        check("mutation changes sha256", s3["sha256"] != s1["sha256"])

        block = render_snapshots([s1])
        check("render includes sha256", s1["sha256"] in block)
        check("render includes filename", "notes.zip" in block)
        check("render empty case", "none recorded" in render_snapshots([]))
        full = render_run_report(stats, Counter({"gated": 1}), meta, snapshots=[s1])
        check("report embeds snapshot", s1["sha256"] in full and "Data snapshots" in full)

    print(f"\n总计 {PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
