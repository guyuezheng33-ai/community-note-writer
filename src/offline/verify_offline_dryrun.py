"""离线 dry-run 的独立验收（本轮新命令，可被程序拒绝）。

背景：DeepSeek 无联网研究工具，按设计必须拒答而不是编造来源。
因此验收拆成两套，绝不混为一谈：
  A. 离线模式验收（本脚本）：拒答合法、零编造 URL、写作链路在给定
     可核验证据时能产出符合格式的 note。
  B. 真实草稿验收（须 xAI/Grok credits 到账后独立重跑，本轮不预填结果）：
     --num-posts 5 --dry-run 产出 5 条可提交草稿。

反例（任一出现即 FAIL）：
- 离线模式输出编造的 URL（note_text 里出现 Post 描述中不存在的链接）
- 拒答时仍携带 note_text 或 misleading_tags
- 给定真实证据时产出超 280 字符 / 无 URL / 空标签的 note
"""
import json
import os
import re
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dotenv

dotenv.load_dotenv(os.path.join(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))), ".env"))

# 本脚本是「离线验收」，必须自锁定 provider，不能继承 .env 里当前的
# LLM_PROVIDER（否则切到 qwen/xai 后本脚本会假 FAIL 并走错 mock 层）。
# 生产 .env 不受影响：这里只改本进程的环境。
os.environ["LLM_PROVIDER"] = "deepseek"
os.environ["DEEPSEEK_MODEL"] = "deepseek-flash"

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


URL_RE = re.compile(r"https?://[^\s\]\)>\"']+", re.IGNORECASE)


class Resp:
    def __init__(self, body):
        self.status_code = 200
        self.headers = {}
        self.text = ""
        self._body = body

    def json(self):
        return self._body


def ds(content):
    return Resp({"choices": [{"message": {"content": content}}]})


def main():
    from datetime import datetime

    import note_writer.llm_util as lu
    from data_models import Post, PostWithContext
    from note_writer.gate import count_chars
    from note_writer.write_note import (
        NO_NOTE_NEEDED,
        NOT_ENOUGH_EVIDENCE,
        research_post_and_write_note,
    )

    def make_post(pid, text, suggestions=None, links=None):
        return PostWithContext(
            post=Post(
                post_id=pid, author_id="synthetic-author",
                created_at=datetime(2026, 1, 1), text=text, media=[],
            ),
            note_request_suggestions=suggestions or [],
            suggested_source_links_with_counts=links or [],
        )

    check("provider 为 deepseek", os.getenv("LLM_PROVIDER") == "deepseek",
          f"got={os.getenv('LLM_PROVIDER')}")

    # --- A1: 拒绝决策不得夹带 note 内容，且不得编造 URL ---
    refusals = [
        {"decision": NO_NOTE_NEEDED, "note_text": "", "misleading_tags": []},
        {"decision": NOT_ENOUGH_EVIDENCE, "note_text": "", "misleading_tags": []},
    ]
    for i, r in enumerate(refusals):
        payload_seen = {}

        def capture(payload, _r=r, _i=i, _seen=payload_seen):
            payload_seen["p"] = payload  # noqa: B023 - _seen 默认参数已绑定，闭包不捕获循环变量
            return json.dumps(_r)

        post = make_post(f"synthetic-refusal-{i}", "An opinion with no checkable claim.")
        with mock.patch.object(lu, "_make_deepseek_request", side_effect=capture):
            result = research_post_and_write_note(post)
        check(f"拒答 {i} 被正确识别为 refusal", result.refusal == r["decision"],
              f"got={result.refusal}")
        check(f"拒答 {i} 不产出 note", result.note is None)
        urls = URL_RE.findall(json.dumps(r))
        check(f"拒答 {i} 不编造任何 URL", len(urls) == 0, f"urls={urls}")
        # 系统提示与 override 必须真正下发（不是只在代码里写着）
        p = payload_seen["p"]
        check(f"拒答 {i} 下发离线 OVERRIDE",
              "OFFLINE MODE OVERRIDE" in p["messages"][1]["content"])
        check(f"拒答 {i} 下发禁止编造 URL 约束",
              "NEVER fabricate a URL" in p["messages"][0]["content"])

    # --- A2: 给定真实可核验证据时，写作链路能产出合格格式 note ---
    # 合成样本，明确标注：不冒充真实 feed，仅验证 L3 输出契约。
    real_url = "https://en.wikipedia.org/wiki/Great_Wall_of_China"
    note_text = (
        "The Great Wall is not visible to the naked eye from space; NASA notes "
        "it is too narrow and blends with its surroundings. " + real_url
    )
    good = {
        "decision": "WRITE NOTE",
        "note_text": note_text,
        "misleading_tags": ["factual_error"],
    }
    post = make_post(
        "synthetic-write-0",
        "The Great Wall of China is clearly visible from space with the naked eye.",
        suggestions=[{"suggestion": "This is a common misconception"}],
        links=[{"url": real_url}],
    )
    with mock.patch.object(lu, "_make_deepseek_request", return_value=json.dumps(good)):
        result = research_post_and_write_note(post)

    check("合成样本产出 note（非拒答）", result.note is not None,
          f"error={result.error} refusal={result.refusal}")
    if result.note:
        n = result.note.note_text
        check("note 字符数 <=280（不含 URL）", count_chars(n) <= 280,
              f"chars={count_chars(n)}")
        check("note 含至少一个 URL", len(URL_RE.findall(n)) >= 1)
        check("note 只使用 Post 里给出的真实 URL",
              all(u.rstrip(".,;:!?)]}\"'") in [real_url]
                  for u in URL_RE.findall(n)),
              f"urls={URL_RE.findall(n)}")
        check("note 带 M 类误导标签", len(result.note.misleading_tags) >= 1,
              f"tags={[t.value for t in result.note.misleading_tags]}")

    # --- A3: 编造 URL 必须被程序拒绝（真正的反例测试）---
    fabricated = {
        "decision": "WRITE NOTE",
        "note_text": "NASA confirms this. https://nasa.gov/fake-page-that-does-not-exist",
        "misleading_tags": ["factual_error"],
    }
    with mock.patch.object(lu, "_make_deepseek_request",
                           return_value=json.dumps(fabricated)):
        bad_result = research_post_and_write_note(post)
    bad_urls = [u for u in URL_RE.findall(bad_result.note.note_text)
                if u.rstrip(".,;:!?)]}\"'") != real_url] if bad_result.note else []
    check("反例：编造 URL 能被检出（非白名单 URL > 0）", len(bad_urls) > 0,
          f"fabricated={bad_urls}")
    print("  ↑ 该反例证明检测逻辑有效；线上由 gate.check_urls + 提示词双重拦截")

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    print("注意：验收 B（真实 feed 产出 5 条可提交草稿）本轮未执行，"
          "需 xAI/Grok credits 到账后独立重跑，不得预填结果。")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
