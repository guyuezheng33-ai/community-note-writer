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
    # Quoted assignment: key = "value" / key: 'value' (a quoted literal).
    ("assigned_quoted", re.compile(
        r"(?i)(api[_-]?key|api[_-]?secret|secret[_-]?key|access[_-]?key|"
        r"access[_-]?token|auth[_-]?token|bearer|password|passwd|"
        r"client[_-]?secret|x-api-key|app[_-]?secret)\s*[:=]\s*"
        r"[\"']([A-Za-z0-9_\-\.]{12,})[\"']"
    )),
    # Unquoted .env/.bak style: UPPERCASE_ENV_NAME=value at line start. Anchored
    # to line start + uppercase key so minified-JS camelCase identifiers don't match.
    ("assigned_env", re.compile(
        r"(?m)^\s*([A-Z0-9_]*?(?:API[_-]?KEY|API[_-]?SECRET|SECRET[_-]?KEY|"
        r"ACCESS[_-]?KEY|ACCESS[_-]?TOKEN|AUTH[_-]?TOKEN|CLIENT[_-]?SECRET|"
        r"APP[_-]?SECRET|PASSWORD|PASSWD|BEARER)[A-Z0-9_]*?)\s*=\s*"
        r"([A-Za-z0-9_\-\.]{16,})"
    )),
]

# Key names that count as a credential assignment (for the env-style gate).
_ASSIGNED_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|api[_-]?secret|secret[_-]?key|access[_-]?key|"
    r"access[_-]?token|auth[_-]?token|bearer|password|passwd|"
    r"client[_-]?secret|x-api-key|app[_-]?secret)"
)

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
    if has_sequential_run(val):
        return True
    body = val.removeprefix("sk-")
    segs = [s for s in body.split("-") if s]
    if len(segs) >= 4:
        alpha = sum(1 for s in segs if re.fullmatch(r"[A-Za-z]+", s))
        if alpha / len(segs) >= 0.8:
            return True
    return False


def is_env_var_name(val: str) -> bool:
    """A value that is just an env/config NAME (e.g. "OPENAI_API_KEY" or
    "openai_api_key") is a reference, not a credential. Real keys carry digits
    or mixed-case randomness and usually a provider prefix."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{8,}", val):
        return False
    if re.search(r"\d", val) or "_" not in val:
        return False
    return bool(re.search(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)$", val, re.IGNORECASE))


def looks_like_real_value(val: str) -> bool:
    """Gate for unquoted env-style assignments: reject pure-identifier placeholders.

    A real provider key usually has a digit, a known prefix, or is a long
    mixed-case token; a JS identifier / env-var name is pure letters+underscore.
    """
    if re.search(r"\d", val):
        return True
    if re.match(r"(?i)^(sk-|ghp_|github_pat_|AKIA|AIza|xox[baprs]-)", val):
        return True
    return bool(
        len(val) >= 32
        and re.search(r"[a-z]", val)
        and re.search(r"[A-Z]", val)
    )


def has_sequential_run(val: str, run: int = 8) -> bool:
    """True for long sequential alphabet/number dummy tokens (sk-abcdefghijklmnop)."""
    low = val.lower()
    for seq in ("abcdefghijklmnopqrstuvwxyz", "0123456789"):
        for i in range(len(seq) - run + 1):
            if seq[i:i + run] in low:
                return True
    return False


def run_git(repo: str, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", repo, *args],
        check=False, capture_output=True, text=True, encoding="utf-8",
        errors="replace",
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
    head_blob = run_git(repo, "grep", "-I", "-i", "-n", "-E",
                        "sk-[A-Za-z0-9]|ghp_|AKIA|AIza|PRIVATE KEY|api_key|api_secret|"
                        "secret_key|access_key|access_token|auth_token|bearer|password|"
                        "passwd|client_secret|app_secret",
                        "HEAD")
    head_hits: set[str] = set()
    for line in head_blob.splitlines():
        # Strip the "HEAD:<path>:<lineno>:" prefix so line-anchored patterns match.
        parts = line.split(":", 3)
        text = parts[3] if len(parts) == 4 else line
        for _, rx in PATTERNS:
            for m in rx.finditer(text):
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
        grep_out = run_git(repo, "grep", "-I", "-i", "-n", "-E",
                           "sk-[A-Za-z0-9]|ghp_|github_pat_|AKIA[0-9A-Z]|AIza|xox[baprs]-|"
                           "PRIVATE KEY|api_key|api_secret|secret_key|access_key|access_token|"
                           "auth_token|bearer|password|passwd|client_secret|app_secret",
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
                    if is_synthetic(val) or is_env_var_name(val):
                        synthetic.add(val)
                        continue
                    if kind == "assigned_env" and not looks_like_real_value(val):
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
