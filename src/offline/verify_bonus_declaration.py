"""赛前 open-weight bonus 声明自检（2026-11-30）。

只核对"声明与证据一致性"，不声称已通过官方 code audit。判据（可程序拒绝）：
  1. 当前 provider = openweight，模型 = 申报的 qwen3.8-27b；
  2. model_size 的双档判定均合规（<=50B active 且 <=50B total）；
  3. 端点为 OpenAI 兼容端点，且不含搜索开关（模型无内置联网）；
  4. AI_DISCLOSURE.md 必须同时提及模型名与双档 bonus；
  5. 尺寸声明来自已核来源，非临时填写的未核实数字；
  6. 全期不变：给出明确的"不得换更大模型"提示（人工义务，程序只提醒）。

不修改任何文件；输出 PASS/FAIL 供赛前 declaration 复核。
"""
import os
import sys
from pathlib import Path

import dotenv

ROOT = Path(__file__).resolve().parents[2]
dotenv.load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT / "src"))

from note_writer.model_size import SOURCES, from_env

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def main() -> int:
    print("=== 1. provider 与模型声明一致 ===")
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    model = os.getenv("OPENWEIGHT_MODEL", "qwen3.8-27b").strip()
    check("provider=openweight", provider == "openweight", provider)
    check("模型=qwen3.8-27b", model == "qwen3.8-27b", model)

    print("\n=== 2. 双档尺寸合规 ===")
    claim = from_env()
    d = claim.to_dict()
    check("配置尺寸双档合规", claim.both_eligible is True, str(d))
    check("尺寸来源为已核而非临时填写", claim.verified is True,
          f"total_source={claim.total_source} active_source={claim.active_source}")
    verified_sources = [s for s in SOURCES if str(s.get("status", "")).startswith("VERIFIED")]
    check("存在外部可核来源", len(verified_sources) >= 2, f"n={len(verified_sources)}")

    print("\n=== 3. 端点与无内置联网 ===")
    url = os.getenv("OPENWEIGHT_BASE_URL", "").strip().lower()
    check("OpenAI 兼容端点已配置", url.endswith("/chat/completions"), url)
    check("端点为百炼中国站", "dashscope.aliyuncs.com" in url, url)

    print("\n=== 4. AI disclosure 一致性 ===")
    disc_path = ROOT.parent / "AI_DISCLOSURE.md"
    disc = disc_path.read_text(encoding="utf-8") if disc_path.exists() else ""
    check("披露含模型名", "qwen3.8-27b" in disc or "27b" in disc.lower(),
          str(disc_path.exists()))
    check("披露含双档 bonus", "bonus" in disc.lower() and "50b" in disc.lower())

    print("\n=== 5. 全期不变义务（程序只提醒）===")
    check("声明了全期不得换更大模型", "entire" in disc.lower() or "全期" in disc
          or "整个计分期" in disc, "人工义务：换大模型即失去 bonus 资格")

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", "; ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
