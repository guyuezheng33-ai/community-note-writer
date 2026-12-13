"""计分期命中率与配额预测（2026-12-12）。

用途：每天回传时给出「我们现在会被服务端分到多少条/天的额度」，而不是靠猜。
口径来自官方论文 arXiv 2609.40067 Appendix A「Progressive writing quota」：

    if 近10条 CRNH >= 8      -> WL = 2
    elif 近5条 CRNH >= 3     -> WL = 5
    elif 总提交 T < 20       -> WL = 10
    else HR = max(HR14d, HR100);  WL = f(HR)（见下），再取 min(5*日均, WL)，不低于 5

HR 的分子是 CRH-CRNH，分母是该窗口内的全部 note。本地拿不到「近14天」的精确划分
（notes_written 的 info 不含提交时间），这里退化为「全部 live note」，并在输出里标注，
避免把估算当成官方值。

用法：
    .venv\\Scripts\\python.exe src\\offline\\hitrate.py            # 打印 + 落盘
    .venv\\Scripts\\python.exe src\\offline\\hitrate.py --no-write
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import dotenv

STATUS_HELPFUL = {"currently_rated_helpful"}
STATUS_NOT_HELPFUL = {"currently_rated_not_helpful"}


def _wl_from_hr(hr: float, hr20: float) -> int:
    if hr < 0.05:
        wl = 300 * max(hr20, hr)
    elif hr < 0.10:
        wl = 15 + 700 * (hr - 0.05)
    elif hr < 0.15:
        wl = 50 + 3000 * (hr - 0.10)
    elif hr < 0.20:
        wl = 200 + 6000 * (hr - 0.15)
    else:
        wl = 500
    return int(wl)


def analyse(notes: list[dict]) -> dict:
    total = len(notes)
    counts = {"crh": 0, "crnh": 0, "nmr": 0, "other": 0}
    per_note = []
    for n in notes:
        st = (n.get("status") or "").strip()
        if st in STATUS_HELPFUL:
            counts["crh"] += 1
        elif st in STATUS_NOT_HELPFUL:
            counts["crnh"] += 1
        elif st == "needs_more_ratings":
            counts["nmr"] += 1
        else:
            counts["other"] += 1
        per_note.append({"id": n.get("id"), "status": st,
                         "post_id": (n.get("info") or {}).get("post_id")})

    # note id 是雪花号，数值越大越新。官方「近5条/近10条」指最近提交的 5/10 条，
    # 不能依赖接口返回顺序，这里显式按 id 从大到小排。
    def _key(n: dict) -> int:
        try:
            return int(n.get("id"))
        except (TypeError, ValueError):
            return 0

    newest_first = sorted(per_note, key=_key, reverse=True)
    # 官方口径（AI Note Writer API 文档）：NH_5 / NH_10 = "last 5/10 notes **with a
    # non-NMR status**"。NMR（needs_more_ratings）的 note 还没拿到 ≥5 评级，既不计入
    # 熔断，也不该占掉「近 5 条」的名额——否则一堆 pending 会把真实 CRNH 挤出窗口，
    # 让我们高估自己的额度、然后被 403 打回来。
    resolved = [n for n in newest_first if n["status"] in (STATUS_HELPFUL | STATUS_NOT_HELPFUL)]
    last10 = resolved[:10]
    last5 = resolved[:5]
    crnh10 = sum(1 for n in last10 if n["status"] in STATUS_NOT_HELPFUL)
    crnh5 = sum(1 for n in last5 if n["status"] in STATUS_NOT_HELPFUL)
    # HR 同理只算「已定状态」的 note（官方要求 ≥10 评分；本地拿不到评分数，用状态代理）。
    denom = len(resolved)
    hr = (counts["crh"] - counts["crnh"]) / denom if denom else 0.0
    recent20 = resolved[:20]
    hr20 = (sum(1 for n in recent20 if n["status"] in STATUS_HELPFUL)
            - sum(1 for n in recent20 if n["status"] in STATUS_NOT_HELPFUL)) / len(recent20) if recent20 else hr
    if crnh10 >= 8:
        wl, why = 2, "killswitch: 近10条 CRNH>=8"
    elif crnh5 >= 3:
        wl, why = 5, "killswitch: 近5条 CRNH>=3"
    elif total < 20:
        wl, why = 10, f"new writer: T={total}<20"
    else:
        wl, why = _wl_from_hr(hr, hr20), "quota ramp"

    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_live_notes": total,
        "resolved_notes": denom,
        "counts": counts,
        "hit_rate": round(hr, 4),
        "hit_rate_all": round((counts["crh"] - counts["crnh"]) / total if total else 0.0, 4),
        "crnh_last10": crnh10,
        "crnh_last5": crnh5,
        "predicted_daily_limit": wl,
        "reason": why,
        "caveat": (
            "hit_rate 只用已定状态（非 NMR）的 note，对应官方 HR_14d/HR_100 里"
            "「≥10 评分」的口径；本地拿不到评分数，用状态做代理，"
            "所以 pending 多时 hit_rate 会比全量口径高、更接近官方。"
        ),
        "notes": per_note,
    }


def main() -> None:
    dotenv.load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--out-dir", default=os.path.join("data", "ops", "daily"))
    args = ap.parse_args()

    from check_scores import get_all_test_notes_written

    notes = get_all_test_notes_written(test_mode=False)
    res = analyse(notes)
    c = res["counts"]
    print(f"live notes {res['total_live_notes']}: CRH {c['crh']} / CRNH {c['crnh']} / "
          f"NMR {c['nmr']} / other {c['other']}")
    print(f"hit rate(all) {res['hit_rate_all']:.3f}  CRNH(last10) {res['crnh_last10']}  "
          f"CRNH(last5) {res['crnh_last5']}")
    print(f"predicted daily writing limit: {res['predicted_daily_limit']}  ({res['reason']})")
    if not args.no_write:
        os.makedirs(args.out_dir, exist_ok=True)
        path = os.path.join(args.out_dir,
                            f"hitrate_{datetime.now(UTC).strftime('%Y%m%d')}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)
        print(f"wrote {path}")


if __name__ == "__main__":
    main()