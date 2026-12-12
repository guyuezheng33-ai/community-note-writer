"""Grok 离线交叉评测（RUNBOOK §6.2 阶段 B）。

把**已经出分**的 live note 交给 Grok 独立判断「读者会不会觉得这条 note 有用」，
再与我们拿到的实际 status 对照，产出：

  * 混淆矩阵（agreement / 误判方向）
  * 「实际判 not helpful、但 Grok 认为有用」与「实际 helpful、Grok 认为没用」两类案例
  * 每条 note 的一句话理由（Grok 自述的最弱证据），用于提炼"哪类 note 会被判 CRNH"

红线（不可违反）：
  * 纯离线工具，**不参与提交管线**，不进 `main.py` 的任何路径；
  * 不写 `data/ops/state.json`，不改 `.env`，不改任何 gate/阈值；
  * 结论必须先在历史数据上离线回测，才允许据以改配置（用户既定原则）。

用法：
    python src/offline/grok_crosscheck.py --no-call                     # 只看样本量
    python src/offline/grok_crosscheck.py --live --limit 20             # 拉 live notes 并调用
    python src/offline/grok_crosscheck.py --from-json dump.json --out data/ops/grok_cc.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request

HELPFUL = "currently_rated_helpful"
NOT_HELPFUL = "currently_rated_not_helpful"
DEFAULT_MODEL = "grok-4.7"
API_URL = "https://api.x.ai/v1/chat/completions"
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EVENTS_PATH = os.path.join(PROJECT_ROOT, "data", "ops", "events.jsonl")

SYSTEM_PROMPT = (
    "You are an experienced X Community Notes rater. You see ONE proposed note and the post "
    "it annotates. Decide whether raters would rate the note HELPFUL or NOT_HELPFUL, following "
    "real Community Notes norms: it must be accurate, cite a specific credible source, add "
    "context the post itself lacks, stay neutral, and not repeat information already obvious "
    "in the post. Reply with ONLY a JSON object, no prose, of the form: "
    '{"verdict":"helpful"|"not_helpful","confidence":0-1,"weakest_evidence":"<=20 words",'
    '"reason":"<=30 words"}'
)


# ---------------------------------------------------------------- 纯函数（可离线测试）

def resolved(notes: list[dict]) -> list[dict]:
    """只保留已经有评判结论的 note（needs_more_ratings 无法用于对照）。"""
    return [n for n in notes if (n.get("status") in (HELPFUL, NOT_HELPFUL))]


def note_text(note: dict) -> str:
    return str(((note.get("info") or {}).get("text")) or "")


def post_text_of(note: dict) -> str:
    return str(((note.get("info") or {}).get("post_text")) or "")


def build_messages(post_text: str, note: str, tags: list[str] | None = None) -> list[dict]:
    user = []
    user.append(f"POST:\n{post_text.strip() or '(post text unavailable)'}")
    if tags:
        user.append("NOTE TAGS: " + ", ".join(tags))
    user.append(f"PROPOSED NOTE:\n{note.strip()}")
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n".join(user)}]


def parse_verdict(raw: str) -> dict | None:
    """从模型输出里取出第一个 JSON 对象；容忍 ``` 代码围栏与前后废话。"""
    if not raw:
        return None
    text = raw.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(obj, dict) and obj.get("verdict") in ("helpful", "not_helpful"):
                        return obj
                    break
        start = text.find("{", start + 1)
    return None


def confusion(pairs: list[dict]) -> dict:
    """pairs: [{actual: bool(helpful), predicted: bool(helpful)}]"""
    tp = sum(1 for p in pairs if p["actual"] and p["predicted"])
    fp = sum(1 for p in pairs if not p["actual"] and p["predicted"])
    tn = sum(1 for p in pairs if not p["actual"] and not p["predicted"])
    fn = sum(1 for p in pairs if p["actual"] and not p["predicted"])
    n = len(pairs)
    return {
        "n": n, "tp": tp, "fp": fp, "tn": tn, "fn": fn,
        "agreement": (tp + tn) / n if n else 0.0,
        # 最危险的误判：实际 CRNH 但 Grok 认为没问题（我们以为安全）
        "dangerous_misses": fp,
    }


def summarize(pairs: list[dict]) -> str:
    c = confusion(pairs)
    if not c["n"]:
        return "grok crosscheck: 0 comparable notes (need resolved CRH/CRNH first)"
    return (f"grok crosscheck: n={c['n']} agreement={c['agreement']:.0%} "
            f"| 判对 helpful {c['tp']} · 误判 helpful(实际CRNH) {c['fp']} "
            f"| 判对 not_helpful {c['tn']} · 漏判 helpful {c['fn']}")


# ---------------------------------------------------------------- 取数与调用

def load_env() -> None:
    """读仓库根 .env（XAI_API_KEY 等）；缺 python-dotenv 时静默跳过，靠外部环境变量。"""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return  # dotenv 是可选依赖，缺了就靠外部环境变量
    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))


def load_notes_json(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else (data.get("data") or [])


def load_post_texts(events_path: str = EVENTS_PATH) -> dict[str, str]:
    """从 events.jsonl 的 submit/submitted 事件里恢复 post_id -> 帖文（提交时截断 500 字）。"""
    out: dict[str, str] = {}
    if not os.path.isfile(events_path):
        return out
    with open(events_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or '"post_text"' not in line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            pid, txt = e.get("post_id"), e.get("post_text")
            if pid and isinstance(txt, str) and txt:
                out[str(pid)] = txt
    return out


def call_grok(messages: list[dict], model: str, api_key: str, timeout: int = 90) -> str | None:
    body = json.dumps({"model": model, "messages": messages, "temperature": 0,
                       "max_tokens": 300}).encode()
    req = urllib.request.Request(API_URL, data=body, headers={
        "Authorization": "Bearer " + api_key, "Content-Type": "application/json"})
    try:
        payload = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
        return payload["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001 - 离线工具，失败逐条降级即可
        print(f"  [warn] grok call failed: {type(exc).__name__}: {str(exc)[:120]}")
        return None


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline Grok cross-check of resolved live notes.")
    ap.add_argument("--live", action="store_true", help="fetch live notes via notes_written")
    ap.add_argument("--from-json", default=None, help="read notes from a notes_written JSON dump")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--model", default=os.getenv("GROK_MODEL", DEFAULT_MODEL))
    ap.add_argument("--events", default=EVENTS_PATH, help="events.jsonl for post_text recovery")
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-call", action="store_true", help="only report sample size; no API call")
    args = ap.parse_args(argv)
    load_env()

    if args.live:
        sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))
        from check_scores import get_all_test_notes_written
        notes = get_all_test_notes_written(test_mode=False)
    elif args.from_json:
        notes = load_notes_json(args.from_json)
    else:
        ap.error("pass --live or --from-json")
        return 2

    done = resolved(notes)
    print(f"{len(notes)} live notes, {len(done)} resolved (comparable), "
          f"{len(notes) - len(done)} still pending")
    if len(done) < 20:
        print(f"NOTE: 样本 {len(done)} 条，低于建议的 20 条；结论仅供参考（RUNBOOK §6.2）。")
    if args.no_call or not done:
        return 0

    api_key = os.getenv("GROK_API_KEY") or os.getenv("XAI_API_KEY") or ""
    if not api_key:
        print("no GROK_API_KEY / XAI_API_KEY in env; aborting")
        return 2

    post_texts = load_post_texts(args.events)
    pairs, details, failed = [], [], 0
    for note in done[:args.limit]:
        pid = str((note.get("info") or {}).get("post_id") or "")
        msgs = build_messages(post_texts.get(pid, ""), note_text(note),
                              (note.get("info") or {}).get("misleading_tags"))
        raw = call_grok(msgs, args.model, api_key)
        verdict = parse_verdict(raw or "")
        actual_helpful = note.get("status") == HELPFUL
        if verdict is None:
            failed += 1
            details.append({"note_id": note.get("id"), "post_id": pid, "error": "unparseable",
                            "actual": "helpful" if actual_helpful else "not_helpful"})
            continue
        predicted_helpful = verdict["verdict"] == "helpful"
        pairs.append({"actual": actual_helpful, "predicted": predicted_helpful})
        details.append({
            "note_id": note.get("id"), "post_id": pid,
            "actual": "helpful" if actual_helpful else "not_helpful",
            "grok": verdict["verdict"], "confidence": verdict.get("confidence"),
            "weakest_evidence": verdict.get("weakest_evidence"),
            "reason": verdict.get("reason"), "note": note_text(note)[:300],
            "post_text": post_texts.get(pid, "")[:300],
        })

    print(summarize(pairs))
    if failed:
        print(f"  {failed} notes unparseable / call failed")
    mismatch = [d for d in details if d.get("grok") and
                (d["grok"] == "helpful") != (d["actual"] == "helpful")]
    if mismatch:
        print("\n不一致案例（最值得看的是『实际 CRNH、Grok 认为有用』）：")
        for d in mismatch:
            print(f"  {d['actual']:<11} vs grok={d['grok']:<11} "
                  f"weakest={d.get('weakest_evidence')!r} note={d['note'][:90]!r}")

    if args.out:
        payload = {"model": args.model, "confusion": confusion(pairs),
                   "summary": summarize(pairs), "details": details}
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())