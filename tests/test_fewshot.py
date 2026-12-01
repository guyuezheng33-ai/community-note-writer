"""few-shot 桶检索的真实性测试。

旧实现在真实 feed 上命中率 0/10（拿标签名去匹配帖子正文），127 个桶退化成
"永远取第一个桶"。这里固定输入 -> 已知输出，锁住新实现不回退。
"""
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from data_models import Media, Post, PostWithContext
from note_writer.signals import get_signals
from note_writer.write_note import _pick_bucket, _signal_context, infer_tags


def make_post(text="", media=False):
    m = [Media(media_key="3_1", media_type="photo")] if media else []
    return PostWithContext(post=Post(post_id="1", author_id="a",
                                     created_at=datetime(2026, 1, 1, tzinfo=UTC),
                                     text=text, media=m))


class FewshotRouting(unittest.TestCase):
    def test_media_post_routes_to_manipulated_media(self):
        p = make_post("This video shows a crowd celebrating", media=True)
        self.assertIn("misleadingManipulatedMedia", infer_tags(p))
        buckets = get_signals()["S4_fewshot"]
        key = _pick_bucket(infer_tags(p), True, buckets)
        self.assertIn("misleadingManipulatedMedia", key)

    def test_factual_error_text_routes(self):
        p = make_post("This claim is false and was debunked last week")
        self.assertIn("misleadingFactualError", infer_tags(p))
        key = _pick_bucket(infer_tags(p), False, get_signals()["S4_fewshot"])
        self.assertIn("misleadingFactualError", key)

    def test_no_signal_still_returns_examples(self):
        p = make_post("hello world")
        text, key = _signal_context(p)
        self.assertTrue(text.startswith("- "))
        self.assertTrue(key)

    def test_no_signal_media_falls_back_to_media_bucket(self):
        p = make_post("hello world", media=True)
        _, key = _signal_context(p)
        self.assertIn("misleadingManipulatedMedia", key)

    def test_real_buckets_never_empty(self):
        for text, media in (("video shows", True), ("satire joke", False), ("", False)):
            t, k = _signal_context(make_post(text, media))
            self.assertTrue(t and k, f"empty for {text!r}/{media}")


if __name__ == "__main__":
    unittest.main()
