"""Unified CLI: one entry point for the note-writer toolchain.

The product already ships three standalone tools (main.py, check_admission.py,
check_scores.py). This module groups them as subcommands and forwards arguments
verbatim to the existing scripts, so their behaviour is unchanged. It is a real
entry point, not a marker: `python src/cli.py run --help` works.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

TOOLS = {
    "run": "main.py",
    "admission": "check_admission.py",
    "scores": "check_scores.py",
    "flywheel": "check_flywheel.py",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cn", description="Community Notes note-writer toolchain"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    run_sp = sub.add_parser("run", help="write notes: fetch -> rank -> draft -> gate -> submit -> audit")
    run_sp.add_argument("args", nargs=argparse.REMAINDER,
                        help="forwarded to main.py (see: python src/main.py --help)")

    adm_sp = sub.add_parser("admission", help="check official admission criteria and submission budget")
    adm_sp.add_argument("args", nargs=argparse.REMAINDER,
                        help="forwarded to check_admission.py")

    scores_sp = sub.add_parser("scores", help="show evaluate_note scores for test-mode notes")
    scores_sp.add_argument("args", nargs=argparse.REMAINDER,
                           help="forwarded to check_scores.py")

    fw_sp = sub.add_parser("flywheel", help="advisory DAILY_NOTE_CAP from real evaluator receipts")
    fw_sp.add_argument("args", nargs=argparse.REMAINDER,
                       help="forwarded to check_flywheel.py")
    return parser


def dispatch(argv: list, runner=None) -> int:
    """Forward subcommand args to the matching script; return its exit code.

    argparse's REMAINDER does not reliably swallow forwarded `--flags` at the
    top-level parse, so we validate the subcommand name with a minimal parser
    and pass every remaining token through verbatim.
    """
    if not argv or argv[0] not in TOOLS:
        # Let argparse produce the standard error message / SystemExit.
        build_parser().parse_args(argv)
        raise SystemExit(2)
    cmd = argv[0]
    forwarded = list(argv[1:])
    path = os.path.join(HERE, TOOLS[cmd])
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    do_run = runner or subprocess.call
    return do_run([sys.executable, path, *forwarded])


if __name__ == "__main__":
    sys.exit(dispatch(sys.argv[1:]))
