"""赛前可算的真实历史对照基线（对应冻结判据五维锚点里的「对照 / 历史基线 / 时间分布」要素）。

口径与 build_signals.py / backtest_selector.py 完全一致：
- CRH = mostRecentNonNMRStatus == "CURRENTLY_RATED_HELPFUL"
- M   = classification == "MISINFORMED_OR_POTENTIALLY_MISLEADING"
- time-to-CRH = timestampMillisOfFirstNonNMRStatus - createdAtMillis（毫秒，仅取非负且 <3 年）

四组对照：
1. time_to_crh_days：全量 M 类 CRH 注记的提交→CRH 中位/p10/p90 天数（真实分布，非本产品计分期结果）。
2. weekly_crh：按首次非 NMR 状态时间做 ISO 周计数，给周均/中位/最大，对应锚点「周均 100 notes」的历史水位。
3. media_crh_rate：isMediaNote=1 vs 0 的 M 类 CRH 率，对应「媒体帖 CRH 率与 note 数」对照。
4. scale：扫描行数、M 注记数、M-CRH 注记数，供样本量核对。

边界：这些都是官方公开数据集的历史分布，不是本产品在计分期的实测结果；
本产品 dry-run 未连比赛计分 API，不声称任何计分期 CRH 数或名次。
"""
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from offline.ingest import load_data

BASE = Path(__file__).resolve().parents[3]
CRH = "CURRENTLY_RATED_HELPFUL"
M = "MISINFORMED_OR_POTENTIALLY_MISLEADING"
DAY_MS = 86400000
MAX_DELTA_MS = 3 * 365 * DAY_MS
OUT = BASE / "note-writer" / "data" / "tables" / "historical_baselines.json"


def _percentile(sorted_vals, q: float):
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * q)))
    return sorted_vals[idx]


def scan_notes(zpath: str) -> dict:
    """Pass 1: notes -> M 类 noteId 集合、创建时间、tweetId、isMediaNote。"""
    m_note, note_time, tweet = set(), {}, {}
    media = {}
    n = 0
    for r in load_data(zpath):
        n += 1
        if (r.get("classification") or "").strip() != M:
            continue
        nid = r.get("noteId")
        if not nid:
            continue
        m_note.add(nid)
        note_time[nid] = (r.get("createdAtMillis") or "").strip()
        tweet[nid] = (r.get("tweetId") or "").strip()
        media[nid] = (r.get("isMediaNote") or "").strip()
    return {"m_note": m_note, "note_time": note_time, "tweet": tweet,
            "media": media, "notes_rows": n}


def scan_status(zpath: str, m_note: set, note_time: dict[str, str]):
    """Pass 2: nsh -> M 类 CRH noteId 集合、time-to-CRH 毫秒、ISO 周计数。"""
    import datetime
    crh, deltas, week = set(), [], Counter()
    for r in load_data(zpath):
        if (r.get("mostRecentNonNMRStatus") or "").strip() != CRH:
            continue
        nid = r.get("noteId")
        if nid not in m_note:
            continue
        crh.add(nid)
        created = (r.get("createdAtMillis") or note_time.get(nid, "")).strip()
        first = (r.get("timestampMillisOfFirstNonNMRStatus") or "").strip()
        if created and first:
            try:
                d = int(first) - int(created)
                if 0 <= d < MAX_DELTA_MS:
                    deltas.append(d)
                    dt = datetime.datetime.fromtimestamp(
                        int(first) / 1000, datetime.UTC)
                    week[dt.strftime("%G-W%V")] += 1
            except (ValueError, OverflowError):
                pass
    return {"crh": crh, "deltas": deltas, "week": week}


def build_baselines(notes_zip: str, status_zip: str) -> dict:
    """Compute the four real baseline groups from official zip paths."""
    notes = scan_notes(notes_zip)
    st = scan_status(status_zip, notes["m_note"], notes["note_time"])
    deltas_ms = sorted(st["deltas"])
    ds = [d / DAY_MS for d in deltas_ms]
    weeks = st["week"]
    weekly = sorted(weeks.values())

    crh_set = st["crh"]
    media = notes["media"]
    rate = {}
    for flag in ("1", "0"):
        ids = [nid for nid, v in media.items() if v == flag]
        if not ids:
            continue
        hit = sum(1 for nid in ids if nid in crh_set)
        rate[flag] = {"n": len(ids), "crh": hit,
                      "crh_rate": round(hit / len(ids), 6)}

    return {
        "source": {"notes": Path(notes_zip).name, "status": Path(status_zip).name},
        "definition": {
            "CRH": "mostRecentNonNMRStatus == " + CRH,
            "M": "classification == " + M,
            "time_to_crh": "timestampMillisOfFirstNonNMRStatus - createdAtMillis",
        },
        "boundary": ("官方公开数据集的历史分布，不是本产品计分期实测；"
                     "dry-run 未连计分 API，不声称计分期 CRH 数或名次。"),
        "scale": {"notes_rows": notes["notes_rows"],
                  "m_notes": len(notes["m_note"]),
                  "m_crh_notes": len(crh_set)},
        "time_to_crh_days": {
            "n": len(ds),
            "median": round(sorted(ds)[len(ds) // 2], 4) if ds else None,
            "p10": round(_percentile(deltas_ms, 0.10) / DAY_MS, 4) if deltas_ms else None,
            "p90": round(_percentile(deltas_ms, 0.90) / DAY_MS, 4) if deltas_ms else None,
        },
        "weekly_crh": {
            "weeks": len(weeks),
            "mean": round(sum(weekly) / len(weekly), 2) if weekly else None,
            "median": round(sorted(weekly)[len(weekly) // 2], 2) if weekly else None,
            "max": max(weekly) if weekly else None,
        },
        "media_crh_rate": rate,
    }


def main() -> int:
    data = build_baselines(
        str(BASE / "notes-00000.zip"),
        str(BASE / "noteStatusHistory-00000.zip"),
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {OUT.relative_to(BASE)}")
    print(json.dumps({k: data[k] for k in
                      ("scale", "time_to_crh_days", "weekly_crh", "media_crh_rate")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
