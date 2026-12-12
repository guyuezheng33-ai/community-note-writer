"""Scan a git repo's FULL history for high-confidence leaked secrets.

Read-only: never modifies the repo. Prints masked findings only (first 6 / last 4
chars + length), so a secret is never echoed in full into logs or chat.

Usage:
    .venv/Scripts/python.exe scripts/scan_secrets.py [repo_path] [--env .env]

For every distinct secret value it reports:
  * masked value + length + kind
  * first/last commit it appeared in and the files
  * whether it is still present in HEAD (current tree)
  * whether it equals a value currently in the local .env (live key?)
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections import defaultdict

# High-confidence token shapes. Order matters only for labeling.
PATTERNS = [
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("aws_akid", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("google_api", re.compile(r"AIza[0-9A-Za-z_\-]{35}")),
    ("slack", re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}")),
    # Lookbehind boundary: avoid matching the "sk-" inside "flask-"/"risk-".
    ("openai_style_sk", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9][A-Za-z0-9_\-]{15,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    # Generic assigned secret: key = "value" / key: "value"
    ("assigned", re.compile(
        r"(?i)(api[_-]?key|api[_-]?secret|secret[_-]?key|access[_-]?token|"
        r"auth[_-]?token|bearer|password|passwd|client[_-]?secret|"
        r"x-api-key|app[_-]?secret)\s*[:=]\s*[\"']([A-Za-z0-9_\-\.]{12,})[\"']"
    )),
]

# Values that are clearly placeholders / test dummies, not real leaks.
PLACEHOLDER = re.compile(
    r"(?i)(test|dummy|example|sample|placeholder|your[_-]|xxxx+|<[^>]+>|"
    r"changeme|replace|not-a-real|000000|1234567890)"
)


def is_synthetic(val: str) -> bool:
    """True for obvious test fixtures, incl. readable English-phrase sk- strings.

    Real provider keys are high-entropy mixed-case/digit tokens with few hyphens;
    fixtures in this repo look like ``sk-is-running-riot-on-x`` (many pure-alpha
    hyphen segments). Such strings are not credentials.
    """
    if PLACEHOLDER.search(val):
        return True
    body = val[3:] if val.startswith("sk-") else val
    segs = [s for s in body.split("-") if s]
    if len(segs) >= 4:
        alpha = sum(1 for s in segs if re.fullmatch(r"[A-Za-z]+", s))
        if alpha / len(segs) >= 0.8:
            return True
    return False


def run_git(repo: str, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return out.stdout


def mask(value: str) -> str:
    if len(value) <= 12:
        return value[:2] + "***"
    return f"{value[:6]}...{value[-4:]} (len={len(value)})"


def load_env_values(env_path: str) -> dict[str, str]:
    """Return {env_var_name: value} for non-empty, non-comment lines."""
    vals: dict[str, str] = {}
    if not os.path.isfile(env_path):
        return vals
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip().strip('"').strip("'")
            if v:
                vals[k.strip()] = v
    return vals


def scan(repo: str, env_path: str | None) -> None:
    if not os.path.isdir(os.path.join(repo, ".git")):
        print(f"[skip] not a git repo: {repo}")
        return

    commits = run_git(repo, "rev-list", "--all").split()
    if not commits:
        print(f"[skip] no commits: {repo}")
        return

    head_files = set(run_git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
    head_blob = run_git(repo, "grep", "-I", "-n", "-E",
                        "sk-[A-Za-z0-9]|ghp_|AKIA|AIza|PRIVATE KEY|api_key|secret|token|password",
                        "HEAD")
    head_hits: set[str] = set()
    for line in head_blob.splitlines():
        for _, rx in PATTERNS:
            for m in rx.finditer(line):
                val = m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(0)
                head_hits.add(val)

    env_vals = load_env_values(env_path) if env_path else {}
    env_by_value = {v: k for k, v in env_vals.items()}

    # secret -> {kind, commits:set, files:set, first, last}
    findings: dict[str, dict] = defaultdict(
        lambda: {"kinds": set(), "commits": set(), "files": set(), "first": None, "last": None}
    )
    synthetic: set[str] = set()

    for idx, c in enumerate(commits):
        short = c[:8]
        # git grep at this commit across tracked files
        grep_out = run_git(repo, "grep", "-I", "-n", "-E",
                           "sk-[A-Za-z0-9]|ghp_|github_pat_|AKIA[0-9A-Z]|AIza|xox[baprs]-|PRIVATE KEY|api_key|api_secret|secret_key|access_token|bearer|password|client_secret",
                           c)
        for line in grep_out.splitlines():
            # line format: <commit>:<file>:<lineno>:<text>
            parts = line.split(":", 3)
            if len(parts) < 4:
                continue
            _, fpath, _, text = parts
            for kind, rx in PATTERNS:
                for m in rx.finditer(text):
                    val = m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(0)
                    if is_synthetic(val):
                        synthetic.add(val)
                        continue
                    rec = findings[val]
                    rec["kinds"].add(kind)
                    rec["commits"].add(short)
                    rec["files"].add(fpath)
                    if rec["first"] is None:
                        rec["first"] = short
                    rec["last"] = short

    print(f"=== {repo} ===")
    print(f"commits scanned: {len(commits)} | HEAD tracked files: {len(head_files)}")
    if synthetic:
        print(f"(suppressed {len(synthetic)} obvious test-fixture value(s))")
    if not findings:
        print("No high-confidence secrets in full history.")
        return

    print(f"distinct real-looking secrets: {len(findings)}\n")
    for val, rec in sorted(findings.items(), key=lambda kv: kv[1]["first"] or ""):
        in_head = val in head_hits
        env_name = env_by_value.get(val)
        print(f"- {mask(val)}")
        print(f"    kind={sorted(rec['kinds'])}  first={rec['first']} last={rec['last']}")
        print(f"    files={sorted(rec['files'])[:4]}")
        print(f"    in_HEAD={in_head}  matches_.env={env_name or 'no'}")
        if env_name:
            print("    >>> LIVE KEY: identical to current .env value — ROTATE IMMEDIATELY")
        elif in_head:
            print("    >>> still present in current tree (tracked)")
        else:
            print("    >>> history-only (removed from HEAD); purge history before public release")
        print()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo", nargs="?", default=".")
    ap.add_argument("--env", default=None)
    args = ap.parse_args()
    env_path = args.env
    if env_path is None:
        cand = os.path.join(args.repo, ".env")
        env_path = cand if os.path.isfile(cand) else None
    scan(os.path.abspath(args.repo), env_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
