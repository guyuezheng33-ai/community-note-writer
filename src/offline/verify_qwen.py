"""独立验证千问 provider 分支：全 mock，不消耗额度、不发真实请求。

可拒绝的反例：
- qwen provider 绝不打 x.ai（避免误用未到账的 Grok key）
- 联网档（qwen-plus）必须带 enable_search + 来源配置
- open-weight 档（35b-a3b / 27b）必须强制离线，且 prompt 注入拒编造覆盖段
- QWEN_OFFLINE 显式覆盖优先级高于模型名
- 输出必须能解析出 dict，且 key 不出现在任何 payload 字段
"""
import json
import os
import sys
from unittest import mock

os.environ.setdefault("QWEN_API_KEY", "sk-test-not-a-real-key")

# 直接以 `python src/offline/verify_qwen.py` 运行时，sys.path[0] 是 src/offline，
# 而 note_writer 包在 src 下；不补这一行就 ModuleNotFoundError（曾经实际挂过）。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def run(payload_capture, response_text):
    with mock.patch("note_writer.llm_util._make_qwen_request",
                    side_effect=lambda p: (payload_capture.update(p) or response_text)) as mq, \
         mock.patch("note_writer.llm_util._make_request") as mx, \
         mock.patch("note_writer.llm_util._make_deepseek_request") as md:
        from note_writer.llm_util import get_grok_search_json_response
        out = get_grok_search_json_response("prompt", {"type": "object"})
        return out, mq.call_count, mx.call_count, md.call_count


SCHEMA = {"type": "object", "properties": {"decision": {"type": "string"}}}
GOOD = json.dumps({"decision": "NOT ENOUGH EVIDENCE"})

# 1) 联网档 qwen-plus
os.environ["LLM_PROVIDER"] = "qwen"
os.environ["QWEN_MODEL"] = "qwen-plus"
os.environ.pop("QWEN_OFFLINE", None)
cap = {}
out, nq, nx, nd = run(cap, GOOD)
check("联网档返回 dict", isinstance(out, dict) and out.get("decision") == "NOT ENOUGH EVIDENCE")
check("联网档带 enable_search", cap.get("enable_search") is True)
check("联网档带 enable_source", (cap.get("search_options") or {}).get("enable_source") is True)
check("联网档 prompt 含在线研究说明", "ONLINE MODE" in cap["messages"][1]["content"])
check("联网档 prompt 含 URL 域名硬约束（防域名幻觉）",
      "URL DOMAIN RULE" in cap["messages"][1]["content"] and "NEVER invent" in cap["messages"][1]["content"])
check("只打千问不打 x.ai", nq == 1 and nx == 0 and nd == 0)
check("payload 不含密钥值", "sk-test-not-a-real-key" not in json.dumps(cap))

# 2) open-weight 档强制离线
os.environ["QWEN_MODEL"] = "qwen3.6-35b-a3b"
cap2 = {}
out2, nq2, nx2, nd2 = run(cap2, GOOD)
check("open-weight 档禁用 enable_search", "enable_search" not in cap2)
check("open-weight 档注入离线覆盖段", "OFFLINE MODE OVERRIDE" in cap2["messages"][1]["content"])
check("open-weight 档不打 x.ai", nx2 == 0 and nd2 == 0)

# 3) 27B 档同样离线
os.environ["QWEN_MODEL"] = "qwen3.8-27b"
cap3 = {}
run(cap3, GOOD)
check("27B 档禁用 enable_search", "enable_search" not in cap3)

# 4) 显式覆盖优先：qwen-plus + QWEN_OFFLINE=true
os.environ["QWEN_MODEL"] = "qwen-plus"
os.environ["QWEN_OFFLINE"] = "true"
cap4 = {}
run(cap4, GOOD)
check("显式 QWEN_OFFLINE 覆盖模型名", "enable_search" not in cap4 and "OFFLINE MODE OVERRIDE" in cap4["messages"][1]["content"])
os.environ.pop("QWEN_OFFLINE", None)

# 4b) main._provider_model 记账必须用真实模型名，不能默认 grok-4.3
import main as main_mod

os.environ["LLM_PROVIDER"] = "qwen"
os.environ["QWEN_MODEL"] = "qwen-plus"
check("qwen 记账模型名正确", main_mod._provider_model() == ("qwen", "qwen-plus"))
os.environ["QWEN_MODEL"] = "qwen3.6-35b-a3b"
check("qwen open-weight 记账正确", main_mod._provider_model() == ("qwen", "qwen3.6-35b-a3b"))
os.environ["QWEN_MODEL"] = "qwen-plus"

# 4c) openweight 是正式 bonus 路径：记账模型名与启动 key 都不能沿用 xAI。
# 2026-11-30 真实 bug：缺分支导致 telemetry 把 qwen3.8-27b 记成 grok-4.3。
os.environ["LLM_PROVIDER"] = "openweight"
os.environ["OPENWEIGHT_MODEL"] = "qwen3.8-27b"
check("openweight 记账模型名正确（不回退 grok-4.3）",
      main_mod._provider_model() == ("openweight", "qwen3.8-27b"))
spec = main_mod._provider_spec("openweight")
check("openweight 启动校验用 OPENWEIGHT_API_KEY", spec[0] == "OPENWEIGHT_API_KEY")
check("openweight key 映射与记账同源", spec[1] == "OPENWEIGHT_MODEL")
with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight", "OPENWEIGHT_API_KEY": ""}), \
     mock.patch("main.shutil.which", return_value="/usr/bin/true"), \
     mock.patch("main.os.path.isfile", return_value=True):
    try:
        main_mod._check_setup()
        check("openweight 缺 key 时拒绝启动", False)
    except SystemExit as exc:
        check("openweight 缺 key 时拒绝启动", "OPENWEIGHT_API_KEY" in str(exc))
os.environ["LLM_PROVIDER"] = "qwen"

# 5) 非法 JSON 必须抛错（fail fast，不静默返回空）
with mock.patch("note_writer.llm_util._make_qwen_request", return_value="not json at all"):
    from note_writer.llm_util import get_grok_search_json_response
    try:
        get_grok_search_json_response("prompt", SCHEMA)
        check("非法 JSON 被拒绝", False)
    except Exception:  # noqa: BLE001 - 验收脚本：qwen provider 异常兜底
        check("非法 JSON 被拒绝", True)

passed = sum(1 for _, c in results if c)
print(f"\nPASS={passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
