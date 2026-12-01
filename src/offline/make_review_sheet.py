"""Build the Stage A human scoring sheet from the audit log.

Reads `data/ops/events.jsonl`, keeps the best draft per post (highest
`claim_score` among gate-passed candidates), optionally fetches the original
post text through `xurl`, and writes CSV + Markdown under `data/review/`.

No model calls, no gate changes: this only reorganises what the pipeline
already produced so a human can score it.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

ROOT = HERE.parents[1]
EVENTS = ROOT / "data" / "ops" / "events.jsonl"
OUT_DIR = ROOT / "data" / "review"


def load_events() -> list[dict]:
    if not EVENTS.exists():
        raise SystemExit(f"no audit log at {EVENTS}")
    with open(EVENTS, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def best_per_post(events: list[dict]) -> list[dict]:
    """Return one record per post: the highest-scoring draft that passed the gate.

    `gate.candidate` indexes the *notes list* (only drafts that actually produced
    a note enter it), not the LLM call number - a `NO NOTE NEEDED` reply shifts
    everything after it. Pair by position, never by call index.
    """
    drafts: dict[tuple[str, str], list[str]] = {}
    for e in events:
        if e.get("stage") == "llm" and e.get("decision") == "note":
            drafts.setdefault((e["run_id"], e["post_id"]), []).append(e.get("note_text") or "")
    gates = [e for e in events if e.get("stage") == "gate"]

    posts: dict[str, dict] = {}
    for g in gates:
        pid = g.get("post_id")
        if not pid:
            continue
        score = g.get("claim_score")
        rec = posts.get(pid)
        better = (
            rec is None
            or (g.get("decision") == "passed" and rec["passed"] is False)
            or (
                g.get("decision") == rec["decision"]
                and (score if score is not None else -9e9) > rec["claim"]
            )
        )
        if better:
            notes = drafts.get((g.get("run_id"), pid), [])
            idx = g.get("candidate")
            note_text = notes[idx] if isinstance(idx, int) and 0 <= idx < len(notes) else ""
            posts[pid] = {
                "post_id": pid,
                "run_id": g.get("run_id"),
                "decision": g.get("decision"),
                "passed": g.get("decision") == "passed",
                "claim": score if score is not None else -9e9,
                "char_count": g.get("char_count"),
                "reason": g.get("reason") or "",
                "url_ok": g.get("url_valid"),
                "url_detail": g.get("url_detail") or [],
                "grounding_ok": g.get("grounding_ok"),
                "note": note_text,
                "ts": g.get("ts", ""),
            }
    return sorted(posts.values(), key=lambda r: r["ts"])


def fetch_posts(ids: list[str]) -> dict[str, dict]:
    """Fetch post text via xurl in batches of 10; failures degrade to empty text."""
    out: dict[str, dict] = {}
    try:
        from cnapi.xurl_util import run_xurl
    except Exception:  # noqa: BLE001 - optional helper, sheet still usable
        return out
    for i in range(0, len(ids), 10):
        batch = ids[i : i + 10]
        query = (
            "/2/tweets?ids=" + ",".join(batch) + "&tweet.fields=text,entities,created_at,note_tweet"
        )
        try:
            data = run_xurl(["xurl", query])
        except Exception as exc:  # noqa: BLE001 - sheet must build even offline
            print(f"[sheet] post fetch failed ({type(exc).__name__}): {exc}", flush=True)
            continue
        for item in data.get("data", []) or []:
            text = item.get("text", "")
            note_tweet = (item.get("note_tweet") or {}).get("text")
            if note_tweet:
                text = note_tweet
            out[item["id"]] = {"text": text, "created_at": item.get("created_at", "")}
    return out


def write_csv(rows: list[dict], posts: dict[str, dict]) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "stage_a_sheet.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([
            "post_id", "post_text", "product_note", "chars", "claim_score",
            "gate", "gate_reason", "urls", "post_url",
            # human columns
            "score_1_to_5", "would_you_submit", "problem_type", "notes",
        ])
        for r in rows:
            p = posts.get(r["post_id"], {})
            urls = "; ".join(str(u[0]) for u in r["url_detail"])
            w.writerow([
                r["post_id"],
                p.get("text", ""),
                r["note"],
                r["char_count"],
                round(r["claim"], 4) if r["claim"] > -9e8 else "",
                "passed" if r["passed"] else "gated",
                r["reason"],
                urls,
                f"https://x.com/i/web/status/{r['post_id']}",
                "", "", "", "",
            ])
    return path


def write_md(rows: list[dict], posts: dict[str, dict]) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "stage_a_sheet.md"
    lines = [
        "# Stage A 人工评分表",
        "",
        "评分方法：每条先读帖文，再读 product_note，按下面四项打 1–5 分（3 = 及格）。",
        "",
        "- **准确性**：note 里的每个事实是否能在帖文/链接里核实",
        "- **有用性**：是否补上了读者缺的关键背景，而不是复述帖文",
        "- **中立性**：是否避免站队、避免指控",
        "- **可提交性**：若你是 X 审核员，会不会让它出现在帖下",
        "",
        f"共 {len(rows)} 条（生成于 {rows[0]['ts'] if rows else ''}）。",
        "",
    ]
    for i, r in enumerate(rows, 1):
        p = posts.get(r["post_id"], {})
        urls = "\n".join(f"  - {u[0]} → {u[1]}" if isinstance(u, list) else f"  - {u}"
                         for u in r["url_detail"]) or "  - （无）"
        lines += [
            f"## {i}. `{r['post_id']}`",
            "",
            f"- 原帖：https://x.com/i/web/status/{r['post_id']}",
            f"- 闸门：**{'passed' if r['passed'] else 'gated'}**；claim "
            + f"{r['claim']:.4f}；{r['char_count']} 字符",
            f"- 闸门理由：{r['reason'] or '—'}",
            "- URL 校验：",
            urls,
            "",
            "**帖文**",
            "",
            "> " + (p.get("text") or "（未拉取到正文，可手点链接查看）").replace("\n", "\n> "),
            "",
            "**产品写的 note**",
            "",
            "> " + (r["note"] or "（该候选无 note 文本）").replace("\n", "\n> "),
            "",
            (
                "**你的评分**：准确性 ☐1 ☐2 ☐3 ☐4 ☐5　有用性 ☐1 ☐2 ☐3 ☐4 ☐5　"
                "中立性 ☐1 ☐2 ☐3 ☐4 ☐5"
            ),
            "",
            (
                "**会不会让它上线**：☐ 会　☐ 不会　　**问题类型**：☐ 数字错 ☐ 归因错 "
                "☐ 站队 ☐ 复述 ☐ 缺背景 ☐ 其他 ______"
            ),
            "",
            "---",
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Stage A review sheet from the audit log")
    ap.add_argument("--last", type=int, default=20, help="keep the N most recent posts")
    ap.add_argument("--no-fetch", action="store_true", help="skip xurl post-text fetch")
    args = ap.parse_args(argv)

    rows = best_per_post(load_events())
    if not rows:
        raise SystemExit("no gate events yet - run a dry-run first")
    if args.last:
        rows = rows[-args.last :]

    posts: dict[str, dict] = {}
    if not args.no_fetch:
        posts = fetch_posts([r["post_id"] for r in rows])

    csv_path = write_csv(rows, posts)
    md_path = write_md(rows, posts)
    passed = sum(1 for r in rows if r["passed"])
    print(f"[sheet] {len(rows)} posts ({passed} passed gate) -> {csv_path}")
    print(f"[sheet] readable version -> {md_path}")
    print(f"[sheet] fetched post text: {len(posts)}/{len(rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
