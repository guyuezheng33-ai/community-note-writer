"""一条命令核验"本地规则 == 服务端真实规则"。零成本、可重复、给 PASS/FAIL。

为什么需要它：2026-12-23 一天里出现过六次"代码看着对、真打 API 才暴露"的错
（重复帖 403 被当成 auth、CJK 字符少算一半、note 无 URL 本地放行、帖不可写 400
被计入连续被拒等）。人肉记忆靠不住，这里把每条都变成可执行断言；断言用**真实
服务端返回体**当输入，只要有人改规则改坏了，这条命令立刻红。

用法（repo 根）：
    $env:PYTHONPATH='src'; & '.\.venv\Scripts\python.exe' 'scripts\audit_contract.py'
    ... --json      # 机器可读
退出码 0 全过；1 有失败项。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))


# ── 真实服务端返回体（逐字抄自 2026-12-23 的实测 400/403） ───────────────
REAL = {
    "dup_403": ('{"detail":"Failed to create a note. User already created a note for this post.",'
                '"status":403,"title":"Forbidden","type":"about:blank"}'),
    "ineligible_400": ('{"detail":"One or more parameters to your request was invalid.",'
                       '"message":"Failed to create a note. The post is ineligible to write a note '
                       'via API call.","title":"Invalid Request","status":400}'),
    "charlimit_400": ('{"detail":"Failed to create a note. Note should contain at least 1 and at most '
                      '280 characters (urls count as a single character).","status":400}'),
    "no_url_400": ('{"detail":"$.info.text: does not match the regex pattern '
                   '^(?=[\\s\\S]*https?://\\S+)[\\s\\S]+$","status":400}'),
    "saturated_403": ('{"detail":"Failed to create a note. The number of AI API notes on this post '
                      'has reached limit.","status":403}'),
}


def audit_classify() -> None:
    from ops import submit_guard as g
    expect = {
        "dup_403": "duplicate",
        "ineligible_400": "post_ineligible",
        "charlimit_400": "client",
        "no_url_400": "client",
        "saturated_403": "post_saturated",
    }
    for key, want in expect.items():
        rej = g.classify(REAL[key])
        check(f"classify[{key}] == {want}", rej.kind == want, f"got {rej.kind}")

    # 每条 per-post 类拒绝都不得停机、不得收紧当日上限
    from ops import quota
    for key in ("dup_403", "ineligible_400", "saturated_403"):
        state = quota.QuotaState()
        d = g.apply(state, "2123450265927921906", g.classify(REAL[key]))
        check(f"apply[{key}] no halt", not d.halted, f"halt={d.halted}")
        check(f"apply[{key}] mark_seen", d.mark_seen, "seen not marked")


def audit_chars() -> None:
    from note_writer.gate import count_chars
    url = " https://example.org/a"
    cases = [
        ("ascii 279+url == 280", "a" * 279 + url, 280),
        ("ascii 280+url == 281", "a" * 280 + url, 281),
        ("cjk 139+url == 279", "测" * 139 + url, 279),
        ("cjk 140+url == 281", "测" * 140 + url, 281),
        ("emoji x3 + url == 7", "🙂" * 3 + url, 7),
    ]
    for name, text, want in cases:
        got = count_chars(text)
        check(f"count_chars[{name}]", got == want, f"got {got} want {want}")


def audit_gate() -> None:
    from note_writer.gate import gate
    # 无 URL 必须在提交前被拦
    res = gate("Chile is not the only country with potable water.",
               "2135466684194476408", context_text="Chile water potable", tags=None)
    check("gate rejects note without URL", (not res.passed) and "no URL" in res.reason,
          f"passed={res.passed} reason={res.reason}")


def audit_prune() -> None:
    from note_writer import research
    from note_writer.research import SourceItem
    junk = [SourceItem(url="https://leadstories.com/fact-check-fake-tmz-jd-vance",
                       title="fact check fake tmz picture shows jd vance covered in brown",
                       snippet="")]
    kept, reason = research.prune_irrelevant(junk, "Chile is not the only country with potable water")
    check("prune drops zero-relevance junk", kept == [], f"kept={len(kept)} reason={reason}")
    good = SourceItem(url="https://www.france24.com/a/b", title="Chile potable water coverage",
                      snippet="Chile potable water coverage in Latin America")
    kept2, _ = research.prune_irrelevant([good], "Chile potable water Latin America coverage")
    check("prune keeps relevant source", len(kept2) == 1, f"kept={len(kept2)}")


def audit_queries() -> None:
    from note_writer.research import build_queries
    qs = build_queries("No es que Chile sea el único país de Latinoamérica con agua potable.",
                       max_queries=4)
    bad = [q for q in qs if q in ("nico", "rica", "latinoam")]
    check("accents folded in query", not bad, f"qs={qs}")


def audit_cache() -> None:
    """缓存里只要出现"标题=站点名、snippet 为空"的条目，就会把垃圾当证据。"""
    d = ROOT / "data" / "ops" / "search_cache"
    if not d.is_dir():
        check("cache dir present", False, "missing")
        return
    files = sorted(d.glob("*.json"))
    poisoned = []
    for f in files:
        try:
            blob = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            poisoned.append(f"{f.name}: broken json ({exc})")
            continue
        srcs = blob.get("sources") or []
        if not srcs:
            poisoned.append(f"{f.name}: no sources")
            continue
        empty = sum(1 for s in srcs if not (s.get("snippet") or "").strip())
        if empty * 2 > len(srcs):
            poisoned.append(f"{f.name}: {empty}/{len(srcs)} sources without snippet")
    check(f"cache entries clean ({len(files)} files)", not poisoned, "; ".join(poisoned))


def audit_state() -> None:
    from ops import quota
    p = ROOT / "data" / "ops" / "state.json"
    if not p.is_file():
        check("state.json present", False, "missing")
        return
    st = json.loads(p.read_text(encoding="utf-8"))
    attempted = st.get("attempted") or []
    check("state attempted is list", isinstance(attempted, list), type(attempted).__name__)
    active = quota.attempted_active(type("S", (), {"attempted": set(attempted),
                                                  "attempted_at": st.get("attempted_at") or {}})())
    check("attempted soft-TTL bounded", len(active) < 700, f"active={len(active)}")


def audit_quota() -> None:
    try:
        from cnapi.oauth2 import get_quota
        q = get_quota()
        remaining = q.get("remaining_quota") if isinstance(q, dict) else None
        check("official quota reachable", remaining is not None, json.dumps(q)[:160])
    except Exception as exc:  # noqa: BLE001
        check("official quota reachable", False, f"{type(exc).__name__}: {exc}"[:200])


def main() -> int:
    audit_classify()
    audit_chars()
    audit_gate()
    audit_prune()
    audit_queries()
    audit_cache()
    audit_state()
    audit_quota()

    as_json = "--json" in sys.argv
    if as_json:
        print(json.dumps([{"check": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
                         ensure_ascii=False, indent=2))
    else:
        for name, ok, detail in RESULTS:
            print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  — {detail}" if detail and not ok else ""))
        bad = sum(1 for _, ok, _ in RESULTS if not ok)
        print(f"\n{len(RESULTS) - bad}/{len(RESULTS)} passed")
    return 0 if all(ok for _, ok, _ in RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
