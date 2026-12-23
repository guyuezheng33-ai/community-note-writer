"""全量冒烟：导入所有模块 + 关键函数真实可调用（不联网、不花钱）。"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, "src")
ROOT = Path(__file__).resolve().parent

FAIL = []


def check(name, fn):
    try:
        out = fn()
        print(f"OK   {name}: {out}")
    except Exception as exc:  # noqa: BLE001
        FAIL.append((name, repr(exc)))
        print(f"FAIL {name}: {exc!r}")


mods = []
for p in sorted((ROOT / "src").rglob("*.py")):
    rel = p.relative_to(ROOT / "src")
    if rel.parts[0] in ("tests",):
        continue
    mod = ".".join(rel.with_suffix("").parts)
    if mod.endswith("__init__"):
        mod = mod[: -len(".__init__")]
    mods.append(mod)

for m in mods:
    check(f"import {m}", lambda m=m: importlib.import_module(m))

from note_writer import research, write_note  # noqa: E402
from ops import search_health  # noqa: E402

check("cache_key stable", lambda: research._cache_key("Hello  World ") == research._cache_key("hello world"))
check("cache_sources hit", lambda: len(research.cache_sources("Trump net worth billionaire fact check Forbes")))
check("cache_sources miss", lambda: len(research.cache_sources("zzz-no-such-query")))
check("retrieval_ok live", lambda: search_health.retrieval_ok())
check("build_web_query", lambda: research.build_web_query("Tesla crash involving tractor trailer Autopilot not")[:60])
check("evidence precheck floor", lambda: write_note._evidence_precheck_min())

from main import _search_dead_abort_after, _no_progress_abort_minutes  # noqa: E402

check("abort_after env", lambda: _search_dead_abort_after())
check("no_progress env", lambda: _no_progress_abort_minutes())

cache_root = Path(os.getenv("SEARCH_CACHE_DIR", "data/ops/search_cache"))
files = sorted(cache_root.glob("*.json"))
print(f"cache files: {len(files)}")
for f in files:
    try:
        import json

        d = json.loads(f.read_text(encoding="utf-8"))
        n = len(d.get("sources") or [])
        assert n > 0, "empty sources"
        print(f"OK   {f.name}: {n} sources")
    except Exception as exc:  # noqa: BLE001
        FAIL.append((f.name, repr(exc)))
        print(f"FAIL {f.name}: {exc!r}")

print("----")
print("failures:", len(FAIL))
for name, err in FAIL:
    print(" -", name, err)
