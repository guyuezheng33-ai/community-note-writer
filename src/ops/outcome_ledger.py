"""逐条 note 结果台账（2026-12-15）。

WHY：官方没开逐条评分（`scoring_status.has_access=false`），榜上也只给团队聚合数。
我们过去四天只能看「CRH 0」这一个总数，无法回答三个决定策略的问题：
  1) 一条 note 到底有没有被判定（P(decided) 是我们最大的乘数，约 0.1）；
  2) 被判定的那些是 CRH 还是 CNRH（P(CRH|decided) 约 0.74-0.89）；
  3) 哪类帖/哪种写法把这两项拉高或压低。
没有这三项，任何「改提示词」的决策都只能靠猜，A/B 也无从判定。

可用的唯一标签是 `notes_written?test_mode=false` 的 `status` 字段：
pending -> CURRENTLY_RATED_HELPFUL / CURRENTLY_RATED_NOT_HELPFUL 的翻转。
本模块把每次轮询落盘成快照，再从快照重建「首判时间 + 首判结果」，
并按提交特征（请求数、曝光、claim 分、字数）分桶，给出带 Wilson 区间的命中率。

设计约束：
  * 只读 GET，不写任何平台状态；只向 data/ops/ 追加自己的台账文件；
  * 纯函数（snowflake 解码 / 状态归一 / 台账重建 / 区间）与网络、文件 IO 分离，便于单测；
  * 快照可重复轮询，同一 note 多次出现取「首次被判定的时刻」，后续翻转只更新 current；
  * vanish（曾被看到、最新快照里消失）单独记账 —— 那是删稿/撤回，不能算 pending。

用法（note-writer/ 下）：
  PYTHONPATH=src .venv/Scripts/python.exe src/ops/outcome_ledger.py poll
  PYTHONPATH=src .venv/Scripts/python.exe src/ops/outcome_ledger.py report
  PYTHONPATH=src .venv/Scripts/python.exe src/ops/outcome_ledger.py --dry-shape
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime

CRH = "CURRENTLY_RATED_HELPFUL"
CNRH = "CURRENTLY_RATED_NOT_HELPFUL"
PENDING = "NEEDS_MORE_RATINGS"

# X snowflake: 高 41 位是毫秒时间戳，纪元固定为 1288834974657。
SNOWFLAKE_EPOCH_MS = 1288834974657

DEFAULT_LEDGER = os.path.join("data", "ops", "outcome_ledger.jsonl")
DEFAULT_EVENTS = os.path.join("data", "ops", "events.jsonl")


# ---------------------------------------------------------------- 纯函数


def snowflake_ms(note_id: str | int) -> int | None:
    """由 note_id 解出创建毫秒时间戳；无法解析返回 None。"""
    try:
        raw = int(str(note_id).strip())
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    return (raw >> 22) + SNOWFLAKE_EPOCH_MS


def normalize_status(raw: str | None) -> str:
    """官方 status -> pending / crh / crnh。大小写与空值都吃。"""
    s = (raw or "").strip().lower()
    if s in (CRH.lower(), "crh"):
        return "crh"
    if s in (CNRH.lower(), "crnh"):
        return "crnh"
    return "pending"


def snapshot_row(note: dict) -> dict:
    """把 API 的一条 note 压成台账需要的四个字段。"""
    info = note.get("info") or {}
    return {
        "id": str(note.get("id") or ""),
        "post_id": str(info.get("post_id") or ""),
        "status": normalize_status(note.get("status")),
    }


def take_snapshot(notes: list[dict], ts: float | None = None) -> dict:
    """一次轮询的完整快照；ts 缺省用当前时间。"""
    rows = [snapshot_row(n) for n in notes]
    rows = [r for r in rows if r["id"]]
    return {
        "ts": time.time() if ts is None else float(ts),
        "n": len(rows),
        "notes": rows,
    }


def append_snapshot(path: str, snap: dict) -> None:
    """追加一行 JSON；目录不存在时创建。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(snap, ensure_ascii=False) + "\n")


def read_snapshots(path: str) -> list[dict]:
    """读回全部快照；坏行跳过，保证轮询不会因为历史脏数据崩掉。"""
    if not os.path.exists(path):
        return []
    out: list[dict] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                snap = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(snap, dict) and isinstance(snap.get("notes"), list):
                out.append(snap)
    out.sort(key=lambda s: s.get("ts") or 0.0)
    return out


def load_features(events_path: str) -> dict[str, dict]:
    """从 events.jsonl 取每条已提交 note 的提交期特征（只认 submitted 事件）。"""
    feats: dict[str, dict] = {}
    if not os.path.exists(events_path):
        return feats
    with open(events_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("decision") != "submitted":
                continue
            nid = str(ev.get("note_id") or "")
            if not nid:
                continue
            eng = ev.get("engagement") or {}
            feats[nid] = {
                "post_id": str(ev.get("post_id") or ""),
                "submitted_ts": float(ev.get("ts") or 0.0),
                "claim_score": ev.get("claim_score"),
                "req": ev.get("note_request_count"),
                "post_impressions": eng.get("impression_count"),
                "post_likes": eng.get("like_count"),
                "chars": len(ev.get("note_text") or ""),
                "has_url": "http" in (ev.get("note_text") or ""),
                "tags": ",".join(ev.get("misleading_tags") or []),
                "test_mode": bool(ev.get("test_mode")),
            }
    return feats


def build_ledger(
    snapshots: list[dict], features: dict[str, dict] | None = None
) -> list[dict]:
    """从快照序列重建每条 note 的首判时刻、首判结果、时延与当前状态。

    - first_seen / last_seen：第一次和最后一次出现在快照里的时刻；
    - first_decided_ts：第一次看到非 pending 状态的时刻（真正的判定时延）；
    - current_status：最后一次看到的 status（判定可能被翻回 pending）；
    - vanished：曾出现、但最后一次快照里不见了（删稿/撤稿），不计入 pending 分母时单列。
    """
    feats = features or {}
    seen: dict[str, dict] = {}
    for snap in snapshots:
        ts = float(snap.get("ts") or 0.0)
        ids_now: set[str] = set()
        for row in snap.get("notes") or []:
            nid = str(row.get("id") or "")
            if not nid:
                continue
            ids_now.add(nid)
            rec = seen.setdefault(
                nid,
                {
                    "id": nid,
                    "post_id": str(row.get("post_id") or ""),
                    "first_seen_ts": ts,
                    "last_seen_ts": ts,
                    "current_status": "pending",
                    "first_decided_ts": None,
                    "first_decided_status": None,
                    "vanished": False,
                },
            )
            rec["last_seen_ts"] = ts
            rec["post_id"] = rec["post_id"] or str(row.get("post_id") or "")
            status = normalize_status(row.get("status"))
            rec["current_status"] = status
            if status != "pending" and rec["first_decided_ts"] is None:
                rec["first_decided_ts"] = ts
                rec["first_decided_status"] = status
        for nid, rec in seen.items():
            rec["vanished"] = nid not in ids_now

    rows: list[dict] = []
    for nid, rec in seen.items():
        created_ms = snowflake_ms(nid)
        created_ts = created_ms / 1000.0 if created_ms else None
        feat = dict(feats.get(nid) or {})
        row = dict(rec)
        row["created_ts"] = created_ts
        row["submitted_ts"] = feat.get("submitted_ts")
        row["age_h"] = (
            (rec["last_seen_ts"] - created_ts) / 3600.0 if created_ts else None
        )
        row["latency_h"] = (
            (rec["first_decided_ts"] - created_ts) / 3600.0
            if created_ts and rec["first_decided_ts"]
            else None
        )
        row.update({k: v for k, v in feat.items() if k not in row})
        rows.append(row)
    rows.sort(key=lambda r: r.get("created_ts") or 0.0)
    return rows


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """二项比例的 Wilson 区间；n=0 返回 (0,1)。"""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    lo = 0.0 if k <= 0 else max(0.0, centre - half)
    hi = 1.0 if k >= n else min(1.0, centre + half)
    return (lo, hi)


def summarize(rows: list[dict]) -> dict:
    """总账：判定率 / 命中率 / 时延，两个比例都给 Wilson 95% 区间。"""
    live = [r for r in rows if not r.get("vanished")]
    vanished = [r for r in rows if r.get("vanished")]
    n = len(live)
    crh = sum(
        1
        for r in live
        if (r.get("first_decided_status") or r.get("current_status")) == "crh"
    )
    crnh = sum(
        1
        for r in live
        if (r.get("first_decided_status") or r.get("current_status")) == "crnh"
    )
    decided = crh + crnh
    lat = sorted(r["latency_h"] for r in live if r.get("latency_h") is not None)
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "n_live": n,
        "n_vanished": len(vanished),
        "crh": crh,
        "crnh": crnh,
        "decided": decided,
        "pending": n - decided,
        "p_decided": decided / n if n else 0.0,
        "p_decided_ci": wilson(decided, n),
        "hit_rate": crh / n if n else 0.0,
        "hit_rate_ci": wilson(crh, n),
        "hit_given_decided": crh / decided if decided else None,
        "latency_median_h": lat[len(lat) // 2] if lat else None,
        "latency_p90_h": lat[min(len(lat) - 1, int(len(lat) * 0.9))] if lat else None,
        "vanished_ids": [r["id"] for r in vanished],
    }


def bucket_by(
    rows: list[dict], key: str, edges: list[float] | None = None
) -> list[dict]:
    """按某个特征分桶统计 n / decided / crh。edges 给数值特征切档。"""
    live = [r for r in rows if not r.get("vanished")]
    buckets: dict[str, list[dict]] = {}
    for r in live:
        val = r.get(key)
        if edges is not None and isinstance(val, (int, float)):
            label = f"<{edges[0]:g}"
            for i, e in enumerate(edges):
                if val >= e:
                    label = (
                        f">={e:g}" if i == len(edges) - 1 else f"{e:g}-{edges[i + 1]:g}"
                    )
        else:
            label = "None" if val is None else str(val)
        buckets.setdefault(label, []).append(r)
    out = []
    for label, items in sorted(buckets.items()):
        d = sum(1 for r in items if r.get("first_decided_ts"))
        c = sum(
            1
            for r in items
            if (r.get("first_decided_status") or r.get("current_status")) == "crh"
        )
        out.append({"bucket": label, "n": len(items), "decided": d, "crh": c})
    return out


def print_report(rows: list[dict]) -> None:
    s = summarize(rows)
    lo, hi = s["hit_rate_ci"]
    dlo, dhi = s["p_decided_ci"]
    print(f"=== 逐条台账 | {s['generated_at']} ===")
    print(
        f"live {s['n_live']} 条（另有 vanish {s['n_vanished']} 条）"
        f" | 已判 {s['decided']}（{s['p_decided']:.1%}，95%CI {dlo:.1%}-{dhi:.1%}）"
        f" | CRH {s['crh']} · CRNH {s['crnh']}"
    )
    print(
        f"逐条命中率 h = {s['hit_rate']:.1%}（95%CI {lo:.1%}-{hi:.1%}）"
        + (
            f" | 判定后 CRH 率 {s['hit_given_decided']:.1%}"
            if s["hit_given_decided"] is not None
            else " | 判定后 CRH 率 n/a"
        )
    )
    if s["latency_median_h"] is not None:
        print(
            f"判定时延：median {s['latency_median_h']:.1f}h · p90 {s['latency_p90_h']:.1f}h"
        )
    if s["vanished_ids"]:
        print(f"vanish（删稿/撤稿，不计入分母）：{', '.join(s['vanished_ids'])}")

    for key, edges in (
        ("req", [3, 5]),
        ("post_impressions", [1e6, 5e6]),
        ("claim_score", [-1.0, 0.0, 1.0]),
        ("chars", [200, 300]),
    ):
        rows_b = bucket_by(rows, key, edges)
        if len(rows_b) <= 1:
            continue
        print(f"\n按 {key} 分桶：")
        for b in rows_b:
            print(
                f"  {b['bucket']:>12s}  n={b['n']:>3d}  已判={b['decided']:>2d}  CRH={b['crh']:>2d}"
            )


# ---------------------------------------------------------------- IO / CLI


def fetch_live_notes() -> list[dict]:
    """只读拉取计分期 note（test_mode=false），带分页。"""
    from cnapi.xurl_util import run_xurl

    notes: list[dict] = []
    token = None
    while True:
        path = (
            "/2/notes/search/notes_written?test_mode=false&max_results=100"
            "&note.fields=id,info,status,test_result,scoring_status"
        )
        if token:
            path += f"&pagination_token={token}"
        resp = run_xurl(["xurl", path])
        notes.extend(resp.get("data") or [])
        token = (resp.get("meta") or {}).get("next_token")
        if not token:
            return notes


def cmd_poll(ledger_path: str, events_path: str) -> None:
    notes = fetch_live_notes()
    snap = take_snapshot(notes)
    append_snapshot(ledger_path, snap)
    rows = build_ledger(read_snapshots(ledger_path), load_features(events_path))
    print(
        f"polled {snap['n']} notes -> {ledger_path}（累计快照 "
        f"{len(read_snapshots(ledger_path))} 次）"
    )
    print_report(rows)


def cmd_report(ledger_path: str, events_path: str) -> None:
    snaps = read_snapshots(ledger_path)
    if not snaps:
        sys.exit(f"台账为空：{ledger_path}。先跑 poll。")
    print_report(build_ledger(snaps, load_features(events_path)))


def dry_shape() -> None:
    """离线自检：用合成快照验证首判时刻、vanish、Wilson 与分桶。"""
    base = 1797300000.0

    # note_id 由时间戳反推，保证 snowflake 解码与快照时间自洽。
    def make_id(ts: float) -> str:
        return str((int(ts * 1000) - SNOWFLAKE_EPOCH_MS) << 22)

    live_id = make_id(base - 3600)
    crnh_id = make_id(base - 7200)
    gone_id = make_id(base - 10800)

    snaps = [
        {
            "ts": base,
            "notes": [
                {"id": live_id, "post_id": "p1", "status": "pending"},
                {"id": crnh_id, "post_id": "p2", "status": "pending"},
                {"id": gone_id, "post_id": "p3", "status": "pending"},
            ],
        },
        {
            "ts": base + 7200,
            "notes": [
                {"id": live_id, "post_id": "p1", "status": "crh"},
                {"id": crnh_id, "post_id": "p2", "status": "crnh"},
            ],
        },
    ]
    rows = build_ledger(snaps, {})
    by_id = {r["id"]: r for r in rows}

    assert by_id[live_id]["first_decided_status"] == "crh"
    assert by_id[live_id]["first_decided_ts"] == base + 7200
    assert abs(by_id[live_id]["latency_h"] - 3.0) < 0.01, by_id[live_id]["latency_h"]
    assert by_id[crnh_id]["current_status"] == "crnh"
    assert by_id[gone_id]["vanished"] is True

    s = summarize(rows)
    assert s["n_live"] == 2 and s["n_vanished"] == 1, s
    assert s["crh"] == 1 and s["crnh"] == 1 and s["decided"] == 2, s
    assert abs(s["hit_rate"] - 0.5) < 1e-9, s

    lo, hi = wilson(0, 22)
    assert lo == 0.0 and 0.13 < hi < 0.16, (lo, hi)
    lo2, hi2 = wilson(5, 50)
    assert lo2 < 0.05 and hi2 > 0.15, (lo2, hi2)

    assert normalize_status("") == "pending"
    assert normalize_status(None) == "pending"
    assert normalize_status("currently_rated_helpful") == "crh"

    print_report(rows)
    print("DRY-SHAPE PASS: 首判时刻/vanish/Wilson/分桶 全部自洽，未联网、未写文件。")


def main() -> None:
    ap = argparse.ArgumentParser(description="逐条 note 结果台账（只读 + 本地落盘）")
    ap.add_argument("command", nargs="?", default="report", choices=["poll", "report"])
    ap.add_argument("--ledger", default=DEFAULT_LEDGER)
    ap.add_argument("--events", default=DEFAULT_EVENTS)
    ap.add_argument("--dry-shape", action="store_true", help="离线自检，不联网不写文件")
    args = ap.parse_args()

    if args.dry_shape:
        dry_shape()
        return

    try:
        import dotenv

        dotenv.load_dotenv()
    except ImportError:
        pass

    if args.command == "poll":
        from cnapi.xurl_util import resolve_xurl

        bin_path = resolve_xurl()
        import shutil

        if shutil.which(bin_path) is None and not os.path.isfile(bin_path):
            sys.exit("xurl 未安装或不在 PATH；见 README A.1")
        try:
            cmd_poll(args.ledger, args.events)
        except subprocess.CalledProcessError as e:
            sys.exit(
                "xurl GET 失败：" + ((e.stdout or "") + (e.stderr or "")).strip()[:400]
            )
    else:
        cmd_report(args.ledger, args.events)


if __name__ == "__main__":
    main()
