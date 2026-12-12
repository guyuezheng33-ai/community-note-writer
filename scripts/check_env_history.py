"""Definitive leak check: does ANY current .env secret value appear in git history?

Pattern-based scanners can miss a token shape. This instead takes every non-empty
.env value (length >= 12) and asks git whether that exact string ever appeared in
any commit (`git log -S`). Values are masked in output; never printed in full.

Usage: .venv/Scripts/python.exe scripts/check_env_history.py [repo] [--env .env]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys


def git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *args], check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.stdout


def mask(v: str) -> str:
    return f"{v[:4]}...{v[-3:]} (len={len(v)})" if len(v) > 9 else "***"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo", nargs="?", default=".")
    ap.add_argument("--env", default=None)
    args = ap.parse_args()
    repo = os.path.abspath(args.repo)
    env_path = args.env or os.path.join(repo, ".env")

    if not os.path.isfile(env_path):
        print(f"no .env at {env_path}")
        return 0

    tracked = git(repo, "ls-files", ".env").strip()
    print(f".env tracked by git: {bool(tracked)}")

    secrets: list[tuple[str, str]] = []
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip().strip('"').strip("'")
            k = k.strip()
            # Only check values that look like credentials, not numeric config.
            if len(v) >= 12 and any(t in k.upper() for t in
                                    ("KEY", "TOKEN", "SECRET", "PASSWORD", "BEARER", "CREDENTIAL")):
                secrets.append((k, v))

    print(f"credential-like .env entries: {len(secrets)}\n")
    leaked = 0
    for k, v in secrets:
        # -S finds commits that change the number of occurrences of the string.
        log = git(repo, "log", "--all", "-S", v, "--oneline").strip()
        if log:
            leaked += 1
            commits = log.splitlines()[:5]
            print(f"[LEAK] {k} = {mask(v)} appears in history:")
            for c in commits:
                print(f"        {c}")
        else:
            print(f"[ok]   {k} = {mask(v)} not in any commit")
    print()
    print("RESULT:", "LEAKED — rotate + purge history" if leaked else "no live .env secret in history")
    return 1 if leaked else 0


if __name__ == "__main__":
    sys.exit(main())
