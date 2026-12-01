"""独立验证 API 重试逻辑：用 mock 模拟响应，不依赖真实 API key。

判定标准：
- 429/503 后重试并最终成功 -> 返回正确文本
- 400 客户端错误立即失败，零重试
- 连接错误重试后成功
- 重试次数上限被遵守
"""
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
        self._body = body or {"output_text": "OK"}

    def json(self):
        return self._body


def main():
    import note_writer.llm_util as lu

    payload = {"model": "test", "input": []}

    # 1) 429 两次后 200 成功
    seq = [Resp(429, "rate limited"), Resp(503, "unavailable"), Resp(200)]
    with mock.patch.object(lu.requests, "post", side_effect=seq) as post, \
         mock.patch.object(lu.time, "sleep"):
        out = lu._make_request(payload)
    check("429/503 重试后成功", out == "OK", f"calls={post.call_count}")
    check("重试次数正确（3 次调用）", post.call_count == 3, f"calls={post.call_count}")

    # 2) 400 立即失败，零重试
    with mock.patch.object(lu.requests, "post", return_value=Resp(400, "bad request")) as post, \
         mock.patch.object(lu.time, "sleep"):
        try:
            lu._make_request(payload)
            failed = False
        except Exception:  # noqa: BLE001 - 验收脚本：验证 400 立即失败
            failed = True
    check("400 客户端错误立即失败", failed, f"calls={post.call_count}")
    check("400 不重试", post.call_count == 1, f"calls={post.call_count}")

    # 3) 连接错误重试后成功
    import requests
    seq = [requests.ConnectionError("network"), Resp(200)]
    with mock.patch.object(lu.requests, "post", side_effect=seq) as post, \
         mock.patch.object(lu.time, "sleep"):
        out = lu._make_request(payload)
    check("连接错误重试后成功", out == "OK", f"calls={post.call_count}")

    # 4) 超上限后失败（受环境变量控制的常量为准）
    with mock.patch.object(lu.requests, "post", return_value=Resp(503, "down")) as post, \
         mock.patch.object(lu.time, "sleep"):
        try:
            lu._make_request(payload)
            failed = False
        except Exception:  # noqa: BLE001 - 验收脚本：验证持续 503 最终失败
            failed = True
    check("持续 503 最终失败", failed, f"calls={post.call_count}")
    check("重试次数不超上限", post.call_count == lu._MAX_RETRIES + 1,
          f"calls={post.call_count} max={lu._MAX_RETRIES}")

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
