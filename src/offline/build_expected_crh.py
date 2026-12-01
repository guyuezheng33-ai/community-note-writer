"""构建 expected_crh 的 p_helpful 校准表（只用 train 段，无未来数据）。

输入：data/cache/holdout_samples.json（官方公开 zip 派生的选贴缓存，
n=119,516，由 src/offline/cache_samples.py 重建，可复现）。
方法：时间切分（前 70% train / 后 30% holdout，与 verify_selector_product 同一
切分函数）；在 train 段按 suggestion 计数分桶（0/1/2/3/>=4）统计 CRH 率，
Laplace 平滑向 train 基准率收缩（alpha=20，声明为平滑参数而非拟合结论）。
holdout 段分桶率只作披露对照，不进入运行时校准表。

边界声明：本表是**历史离线代理**，不是本产品计分期实测；计分期须用真实
CRH 回执重校准（见 writeup 边界节）。同输入两次运行输出逐位一致。
"""
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from backtest_selector import time_split_holdout

CACHE = HERE.parent.parent / "data" / "cache" / "holdout_samples.json"
OUT = HERE.parent.parent / "data" / "tables" / "expected_crh_calibration.json"
ALPHA = 20.0
MAX_BUCKET = 4


def bucket(n: int) -> str:
    return str(min(max(int(n), 0), MAX_BUCKET))


def bucket_stats(samples: list[dict], base_rate: float, alpha: float) -> dict:
    agg: dict[str, dict] = {}
    for s in samples:
        b = bucket(s["n_sugg"])
        e = agg.setdefault(b, {"n": 0, "crh": 0})
        e["n"] += 1
        e["crh"] += int(s["y"])
    out = {}
    for b in sorted(agg):
        e = agg[b]
        out[b] = {
            "n": e["n"], "crh": e["crh"],
            "raw_rate": e["crh"] / e["n"] if e["n"] else None,
            "rate": (e["crh"] + alpha * base_rate) / (e["n"] + alpha),
        }
    return out


def main() -> dict:
    raw = CACHE.read_bytes()
    samples = json.loads(raw)["samples"]
    samples.sort(key=lambda s: str(s.get("tid", "")))
    train, holdout, boundary, dropped = time_split_holdout(samples, 0.3)
    base_rate = sum(s["y"] for s in train) / len(train)
    buckets = bucket_stats(train, base_rate, ALPHA)
    holdout_buckets = bucket_stats(holdout, base_rate, 0.0)

    payload = {
        "generated_by": "src/offline/build_expected_crh.py",
        "cache": str(CACHE),
        "cache_sha256": hashlib.sha256(raw).hexdigest(),
        "boundary": boundary, "dropped_no_timestamp": dropped,
        "train_n": len(train), "holdout_n": len(holdout),
        "base_rate": base_rate, "alpha": ALPHA, "max_bucket": MAX_BUCKET,
        "buckets": buckets,
        "holdout_disclosure_only": holdout_buckets,
        "note": ("历史离线代理（train 段时间切分，无未来数据），非计分期实测；"
                 "alpha 为声明的平滑参数。holdout 分桶仅披露，不参与运行时排序。"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print(f"train n={len(train):,} base_rate={base_rate:.4f} boundary={boundary}")
    for b, e in buckets.items():
        h = holdout_buckets.get(b, {})
        print(f"  bucket {b:>2}: n={e['n']:>7,} raw={e['raw_rate']:.4f} "
              f"smoothed={e['rate']:.4f} | holdout raw={h.get('raw_rate')}")
    print(f"written: {OUT}")
    return payload


if __name__ == "__main__":
    main()