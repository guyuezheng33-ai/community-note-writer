"""2026-12-14 跑批可靠性：脏 LLM 输出不得炸掉整轮。

背景：真实 dry-run 里模型吐出 `unverified_claim_as_fact`（不在 MisleadingTag
枚举中），`MisleadingTag(t)` 抛 ValueError → ThreadPoolExecutor 的 f.result()
把异常抛回主循环 → 整个 run 崩溃、当天额度作废。真实跑批遇到一次就是废一天。
"""
import unittest
from datetime import UTC, datetime

from data_models import MisleadingTag, Post
from note_writer.write_note import _resolve_note_tags


class FakeCtx:
    def __init__(self, media=None):
        self.post = Post(
            post_id="p",
            author_id="a",
            text="t",
            created_at=datetime.now(UTC),
            media=media or [],
        )


class ResolveNoteTagsTest(unittest.TestCase):
    def test_unknown_tag_does_not_crash(self):
        resp = {"misleading_tags": ["unverified_claim_as_fact"]}
        tags = _resolve_note_tags(resp, FakeCtx())
        self.assertEqual(tags, [MisleadingTag.other])

    def test_known_tags_kept(self):
        resp = {"misleading_tags": ["outdated_information", "missing_important_context"]}
        tags = _resolve_note_tags(resp, FakeCtx())
        self.assertEqual(
            tags,
            [MisleadingTag.outdated_information, MisleadingTag.missing_important_context],
        )

    def test_mixed_valid_invalid_keeps_valid(self):
        resp = {"misleading_tags": ["not_a_tag", "missing_important_context"]}
        tags = _resolve_note_tags(resp, FakeCtx())
        self.assertEqual(tags, [MisleadingTag.missing_important_context])

    def test_empty_tags_falls_back_to_default(self):
        tags = _resolve_note_tags({"misleading_tags": []}, FakeCtx())
        self.assertEqual(tags, [MisleadingTag.other])
