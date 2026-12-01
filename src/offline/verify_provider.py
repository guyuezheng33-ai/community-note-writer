"""独立验证 LLM provider 切换：全部用 mock，不消耗任何 API 额度。

判定标准（任一 FAIL 即退出码 1）：
- DeepSeek 路径请求 api.deepseek.com，绝不请求 api.x.ai
- DeepSeek payload 含 response_format=json_object 与离线 OVERRIDE
- xAI 路径保持原样（api.x.ai/v1/responses + tools + strict json_schema）
- 未知 provider 立即报错（fail fast，不能静默回退）
- JSON 解析能处理 markdown fence，非法输出必须抛错
- DeepSeek 路径同样遵守重试上限（429 后成功 / 持续 5xx 耗尽）
"""
import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


class Resp:
    def __init__(self, status, text="", headers=None, body=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}
        self._body = body if body is not None else {"output_text": "OK"}

    def json(self):
        return self._body


SCHEMA = {
    "type": "object",
    "properties": {"decision": {"type": "string"}, "note_text": {"type": "string"}},
    "required": ["decision", "note_text"],
}


def deepseek_resp(content):
    return Resp(200, body={"choices": [{"message": {"content": content}}]})


def main():
    import note_writer.llm_util as lu

    valid = json.dumps({"decision": "NOT ENOUGH EVIDENCE", "note_text": ""})

    # 1) DeepSeek 路径：端点与 payload 结构
    with mock.patch.dict(os.environ, {"LLM_PROVIDER": "deepseek",
                                      "DEEPSEEK_API_KEY": "dummy"}), \
         mock.patch.object(lu.requests, "post", return_value=deepseek_resp(valid)) as post:
        out = lu.get_grok_search_json_response("some prompt", SCHEMA)
    call = post.call_args
    url = call.args[0]
    payload = call.kwargs["json"]
    check("DeepSeek 请求的是 deepseek 端点", "api.deepseek.com" in url, f"url={url}")
    check("DeepSeek 绝不请求 x.ai", "api.x.ai" not in url and "x.ai" not in url)
    check("DeepSeek 使用 json_object 模式",
          payload.get("response_format", {}).get("type") == "json_object")
    check("DeepSeek 注入离线 OVERRIDE",
          "OFFLINE MODE OVERRIDE" in payload["messages"][1]["content"])
    check("DeepSeek 系统提示禁止编造 URL",
          "NEVER fabricate a URL" in payload["messages"][0]["content"])
    check("DeepSeek 返回可解析 dict", out.get("decision") == "NOT ENOUGH EVIDENCE",
          f"got={out}")

    # 2) xAI 路径保持原样
    with mock.patch.dict(os.environ, {"LLM_PROVIDER": "xai",
                                      "XAI_API_KEY": "dummy"}), \
         mock.patch.object(lu.requests, "post",
                           return_value=Resp(200, body={"output_text": valid})) as post:
        out = lu.get_grok_search_json_response("some prompt", SCHEMA)
    call = post.call_args
    url = call.args[0]
    payload = call.kwargs["json"]
    check("xAI 请求 api.x.ai/v1/responses", url == "https://api.x.ai/v1/responses",
          f"url={url}")
    check("xAI 保留 web_search / x_search 工具",
          {t["type"] for t in payload.get("tools", [])} >= {"web_search", "x_search"})
    check("xAI 保留 strict json_schema",
          payload["text"]["format"]["strict"] is True)
    check("xAI 返回可解析 dict", out.get("decision") == "NOT ENOUGH EVIDENCE")

    # 3) 默认 provider（未设置环境变量）应为 xai，不能被 .env 之外的状态污染
    with mock.patch.dict(os.environ, {}, clear=False), \
         mock.patch.object(lu.requests, "post",
                           return_value=Resp(200, body={"output_text": valid})) as post:
        os.environ.pop("LLM_PROVIDER", None)
        lu.get_grok_search_json_response("p", SCHEMA)
        check("未设置 LLM_PROVIDER 时默认走 xAI",
              post.call_args.args[0] == "https://api.x.ai/v1/responses")

    # 4) 未知 provider 必须 fail fast
    with mock.patch.dict(os.environ, {"LLM_PROVIDER": "gemini"}), \
         mock.patch.object(lu.requests, "post") as post:
        try:
            lu.get_grok_search_json_response("p", SCHEMA)
            failed = False
        except Exception as e:  # noqa: BLE001 - 验收脚本：验证非法输入被拒绝，捕获任意异常
            failed = "Unknown LLM_PROVIDER" in str(e)
        check("未知 provider 立即报错", failed)
        check("未知 provider 不发任何网络请求", post.call_count == 0)

    # 5) JSON 解析韧性
    fenced = '```json\n{"decision":"WRITE NOTE","note_text":"x"}\n```'
    parsed = lu._parse_json_object(fenced)
    check("能解析带 markdown fence 的 JSON", parsed["decision"] == "WRITE NOTE")
    try:
        lu._parse_json_object("I cannot help with that.")
        bad_rejected = False
    except Exception:  # noqa: BLE001 - 验收脚本：验证网络失败被兜底
        bad_rejected = True
    check("非 JSON 输出必须抛错", bad_rejected)

    # 6) DeepSeek 重试行为与 xAI 一致
    seq = [Resp(429, "rate limited"), deepseek_resp(valid)]
    with mock.patch.object(lu.requests, "post", side_effect=seq) as post, \
         mock.patch.object(lu.time, "sleep"):
        out = lu._make_deepseek_request({"model": "m", "messages": []})
    check("DeepSeek 429 后重试成功", out == valid, f"calls={post.call_count}")
    check("DeepSeek 重试调用次数正确", post.call_count == 2)

    with mock.patch.object(lu.requests, "post", return_value=Resp(503, "down")) as post, \
         mock.patch.object(lu.time, "sleep"):
        try:
            lu._make_deepseek_request({"model": "m", "messages": []})
            exhausted = False
        except Exception:  # noqa: BLE001 - 验收脚本：验证重试失败被兜底
            exhausted = True
    check("DeepSeek 持续 5xx 最终失败", exhausted)
    check("DeepSeek 重试不超上限", post.call_count == lu._MAX_RETRIES + 1,
          f"calls={post.call_count} max={lu._MAX_RETRIES}")

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
