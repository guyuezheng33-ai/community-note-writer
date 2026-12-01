"""P0-1 验收 replay：coverage-first 新排序 vs 现策略，holdout 真实 CRH 计数。

判据（预先声明，不事后放宽）：
  对 K ∈ {100, 500, 1000}，holdout 段 Top-K 的**真实 CRH 命中数**
  new_sum >= old_sum 必须全部成立；任一 K 下降即 FAIL（回退 P0-1 排序）。

口径（如实声明边界）：
  * old = main.py::selection_score（连续 n_suggestions）；
    new = note_writer.selection.expected_crh（train 段校准 × 可写性先验）。
  * 离线特征映射：has_source = n_src>0；has_context / text_empty 在缓存中
    不可得，离线一律取 False（与 backtest_selector 对 quoted/reply 的近似
    同一处理方式）。线上这两个项只会进一步区分，不影响本验收方向。
  * 并列分确定性与 backtest_selector.topk_lift 相同：(score, -earliest, tid)。
  * 本 replay 验收的是**选贴+覆盖产出**；闸门 claim-floor 的拦截率无法离线
    replay（历史数据无 evaluate_note 分），须 admission 期小流量实测。
  * 附带披露：feed 顺序随机取 K（旧「fetch 多少写多少」行为的代理）的命中数，
    对照 Top-K 的覆盖增益。随机对照 20 次取均值，seed=0。

同输入两次运行输出逐位一致。
"""
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from backtest_selector import time_split_holdout

from note_writer import selection

CACHE = HERE.parent.parent / "data" / "cache" / "holdout_samples.json"
OUT = HERE.parent.parent / "data" / "tables" / "replay_coverage.json"
KS = (100, 500, 1000)


def topk_sum(samples: list[dict], score_fn, k: int) -> int:
    ranked = sorted(
        samples,
        key=lambda s: (score_fn(s), -(s.get("earliest") or 0), str(s.get("tid", ""))),
        reverse=True,
    )[:k]
    return sum(int(s["y"]) for s in ranked)


def main() -> bool:
    samples = json.loads(CACHE.read_text(encoding="utf-8"))["samples"]
    samples.sort(key=lambda s: str(s.get("tid", "")))
    _train, holdout, boundary, _dropped = time_split_holdout(samples, 0.3)
    calib = selection.load_calibration()
    if calib is None:
        print("FAIL: 校准表缺失，先跑 build_expected_crh.py")
        return False

    def old_score(s):
        return float(s["n_sugg"])

    def new_score(s):
        return selection.expected_crh(
            n_sugg=s["n_sugg"], has_source=s["n_src"] > 0,
            has_context=False, text_empty=False, calib=calib)

    rng = random.Random(0)
    rows, ok_all = [], True
    for k in KS:
        old_sum = topk_sum(holdout, old_score, k)
        new_sum = topk_sum(holdout, new_score, k)
        rnd = [sum(int(s["y"]) for s in rng.sample(holdout, k)) for _ in range(20)]
        rnd_mean = sum(rnd) / len(rnd)
        ok = new_sum >= old_sum
        ok_all = ok_all and ok
        rows.append({"K": k, "old_crh": old_sum, "new_crh": new_sum,
                     "delta": new_sum - old_sum,
                     "feed_random_mean": rnd_mean, "pass": ok})
        print(f"K={k:>5}: old={old_sum:>4} new={new_sum:>4} delta={new_sum - old_sum:+d} "
              f"feed_random≈{rnd_mean:.1f}  [{'PASS' if ok else 'FAIL'}]")

    payload = {
        "generated_by": "src/offline/replay_coverage.py",
        "cache": str(CACHE), "boundary": boundary, "holdout_n": len(holdout),
        "calibration": str(selection.CALIB_PATH),
        "criterion": "对 K∈{100,500,1000}，new_crh >= old_crh 全部成立；任一下降即回退",
        "offline_feature_mapping": "has_source=n_src>0；has_context/text_empty 离线不可得取 False",
        "rows": rows, "verdict_pass": ok_all,
        "note": ("历史 holdout 真实 CRH 标签上的选贴 replay；非计分期实测。"
                 "claim-floor 拦截率须 admission 期小流量实测，不在本 replay 范围。"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print("VERDICT: " + ("PASS — 新排序不降产出，保留 P0-1" if ok_all
                          else "FAIL — 产出下降，按判据回退 P0-1 排序"))
    print(f"written: {OUT}")
    return ok_all


if __name__ == "__main__":
    sys.exit(0 if main() else 1)