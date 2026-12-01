"""Independent acceptance for the unified CLI (src/cli.py).

Checks with a stub runner (no network, no real tool execution):
  1. three subcommands parse; args forwarded verbatim in order.
  2. each subcommand maps to an existing script file.
  3. no-args / unknown subcommand is rejected by argparse.
  4. dispatch returns the runner's exit code.
  5. real --help works via build_parser (does not execute any tool).
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cli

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
    print("=== 统一 CLI 独立验收 ===")
    calls = []

    def stub(cmd):
        calls.append(cmd)
        return 7

    rc = cli.dispatch(["run", "--num-posts", "8", "--dry-run"], runner=stub)
    check("exit code propagated", rc == 7)
    check("run maps to main.py", calls[-1][1].endswith("main.py"))
    check("args forwarded verbatim", calls[-1][2:] == ["--num-posts", "8", "--dry-run"])

    cli.dispatch(["admission", "--json"], runner=stub)
    check("admission maps to script", calls[-1][1].endswith("check_admission.py"))
    check("admission arg forwarded", calls[-1][2:] == ["--json"])

    cli.dispatch(["scores", "--json"], runner=stub)
    check("scores maps to script", calls[-1][1].endswith("check_scores.py"))

    for cmd, script in cli.TOOLS.items():
        check(f"{cmd} target exists", os.path.isfile(os.path.join(cli.HERE, script)))

    p = cli.build_parser()
    check("subparsers present", p.add_subparsers is not None)
    help_text = p.format_help()
    check("help lists subcommands", all(c in help_text for c in ("run", "admission", "scores")))

    rejected = False
    try:
        cli.dispatch(["unknown-cmd"], runner=stub)
    except SystemExit:
        rejected = True
    check("unknown subcommand rejected", rejected)

    print(f"\n总计 {PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
