"""空泛否定脚本自检兜底验收（2026-12-01）。

依据：24 条真实 evaluator 回执差分——空泛否定（not supported/inaccurate 开头）
3 条全部 Medium（0/3 High），但都含具体事实。参考"多文档资料融合核验助手"
verify.py 的「脚本自检兜底」方法论：不过度加大 prompt 软约束，改为生成后
确定性检测 + 定向重写一次。

本脚本全部 mock，不发真实网络、不提交；只验证可执行拒答反例。
"""
import os
import sys
from datetime import UTC
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"PASS {name}")
    else:
        FAILS.append(name)
        print(f"FAIL {name} :: {detail}")


def main() -> int:
    import note_writer.write_note as wn
    from note_writer import llm_util
    from note_writer.text_features import correction_signal

    # 1) 确定性检测本身：空泛否定命中、具体纠错不命中（诊断与重写同源）。
    check("空泛否定被判 -1", correction_signal(
        "The claim is not supported. According to X, a fact happened."
    ) == -1)
    check("具体纠错不被误判", correction_signal(
        "The city is not Los Angeles; according to Snopes, it is SubTropolis in Kansas City."
    ) == 1)
    check("中性 note 判 0", correction_signal("According to X, the event occurred in June.") == 0)

    # 2) 重写请求体：含自检反馈 + 离线 override + 低温 + 同 schema，不打 x.ai。
    orig_post = llm_util.requests.post
    seen: dict = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "choices": [{"message": {"content": (
                    '{"decision":"WRITE NOTE","note_text":"It is not Los Angeles; '
                    'according to Snopes it is SubTropolis in Kansas City. '
                    'https://snopes.com/x","misleading_tags":["factual_error"]}'
                )}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 15},
            }

    def fake_post(url, headers, json, timeout):
        seen["url"] = url
        seen["body"] = json
        return _Resp()

    try:
        llm_util.requests.post = fake_post
        os.environ["LLM_PROVIDER"] = "openweight"
        out = llm_util.openweight_rewrite_vague_note(
            "prompt-with-sources", {"type": "object"}, "The claim is not supported."
        )
        body = seen.get("body", {})
        user_msg = body.get("messages", [{}])[1].get("content", "")
        check("重写只走 openweight 端点", "x.ai" not in seen.get("url", "") and
              seen.get("url", "").startswith("http"))
        check("重写带自检反馈", "SELF-CHECK" in user_msg and "concrete correction" in user_msg)
        check("重写回灌原草稿", "The claim is not supported." in user_msg)
        check("重写复用离线 override", "SOURCES PROVIDED" in user_msg)
        check("重写不放 enable_search", "enable_search" not in body)
        check("重写用低温", body.get("temperature") == 0.2, str(body.get("temperature")))
        check("重写返回可用 JSON", out.get("decision") == "WRITE NOTE" and "note_text" in out)
    finally:
        llm_util.requests.post = orig_post

    # 3) write_note 端到端 mock：空泛命中→note_text 被替换，decision/tags 不变。
    vague_response = {
        "decision": "WRITE NOTE",
        "note_text": "The claim is not supported. According to X, a fact happened. https://x.test/a",
        "misleading_tags": ["factual_error"],
    }
    rewritten_response = {
        "decision": "WRITE NOTE",
        "note_text": "It is not Y; according to X it is Z. https://x.test/a",
        "misleading_tags": ["factual_error"],
    }
    post = _fake_post()

    with mock.patch.object(wn, "get_grok_search_json_response", return_value=vague_response), \
         mock.patch("note_writer.llm_util.openweight_rewrite_vague_note",
                    return_value=rewritten_response) as rw:
        os.environ["LLM_PROVIDER"] = "openweight"
        os.environ["VAGUE_REWRITE"] = "true"
        result = wn.research_post_and_write_note(post)
        check("空泛命中触发一次重写", rw.call_count == 1, str(rw.call_count))
        check("note_text 被替换为具体纠错", result.note is not None and
              result.note.note_text == rewritten_response["note_text"],
              str(result.note.note_text if result.note else None))
        check("misleading_tags 不被重写改动",
              [t.value for t in result.note.misleading_tags] == ["factual_error"])

    # 4) 非 openweight 不触发重写（其他 provider 行为完全不变）。
    with mock.patch.object(wn, "get_grok_search_json_response", return_value=vague_response), \
         mock.patch("note_writer.llm_util.openweight_rewrite_vague_note") as rw:
        os.environ["LLM_PROVIDER"] = "deepseek"
        result = wn.research_post_and_write_note(post)
        check("非 openweight 不触发重写", rw.call_count == 0, str(rw.call_count))
        check("非 openweight 保留原 note_text",
              result.note is not None and result.note.note_text == vague_response["note_text"])

    # 5) 开关关闭不触发。
    with mock.patch.object(wn, "get_grok_search_json_response", return_value=vague_response), \
         mock.patch("note_writer.llm_util.openweight_rewrite_vague_note") as rw:
        os.environ["LLM_PROVIDER"] = "openweight"
        os.environ["VAGUE_REWRITE"] = "false"
        wn.research_post_and_write_note(post)
        check("VAGUE_REWRITE=false 不触发", rw.call_count == 0, str(rw.call_count))

    # 6) 重写异常保留原文不崩。
    with mock.patch.object(wn, "get_grok_search_json_response", return_value=vague_response), \
         mock.patch("note_writer.llm_util.openweight_rewrite_vague_note",
                    side_effect=RuntimeError("network down")):
        os.environ["LLM_PROVIDER"] = "openweight"
        os.environ["VAGUE_REWRITE"] = "true"
        result = wn.research_post_and_write_note(post)
        check("重写异常保留原文不崩", result.note is not None and
              result.note.note_text == vague_response["note_text"])

    # 7) 重写返回畸形 decision 时保留原文（不误伤）。
    with mock.patch.object(wn, "get_grok_search_json_response", return_value=vague_response), \
         mock.patch("note_writer.llm_util.openweight_rewrite_vague_note",
                    return_value={"decision": "NO NOTE NEEDED", "note_text": "x"}):
        os.environ["LLM_PROVIDER"] = "openweight"
        result = wn.research_post_and_write_note(post)
        check("重写畸形 decision 保留原文", result.note is not None and
              result.note.note_text == vague_response["note_text"])

    # 8) 判据零改动：gate 硬底线与 claim 目标未被自检兜底触碰。
    from note_writer.gate import claim_hard_floor
    check("claim 硬底线未被改动", claim_hard_floor() == -2.5, str(claim_hard_floor()))

    os.environ.pop("LLM_PROVIDER", None)
    os.environ.pop("VAGUE_REWRITE", None)
    print(f"\nRESULT: {'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAIL'}")
    return 1 if FAILS else 0


def _fake_post():
    from datetime import datetime

    from data_models import Post, PostWithContext

    return PostWithContext(
        post=Post(
            post_id="2127000000000000001",
            author_id="999",
            created_at=datetime.now(UTC),
            text="A post with a checkable claim about a city.",
            media=[],
        ),
        note_request_suggestions=[],
        suggested_source_links_with_counts=[],
    )


if __name__ == "__main__":
    sys.exit(main())
