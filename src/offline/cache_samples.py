"""缓存 holdout 样本到 JSON，供后续特征实验反复使用（只读官方 zip，不改产品）。"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from run_holdout_real import load_real_samples

OUT = Path(r"D:\桌面\Writing Agents for Community Notes\note-writer\data\cache\holdout_samples.json")


def main():
    samples = load_real_samples()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump({"n": len(samples), "samples": samples}, fh)
    pos = sum(s["y"] for s in samples)
    print(f"[cache] {OUT}  n={len(samples):,}  pos={pos:,}  rate={pos/len(samples):.4f}")


if __name__ == "__main__":
    main()
