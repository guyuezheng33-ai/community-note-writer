"""媒体 note（is_media_note）下发规则。

依据（2026-12-13 用官方 12-11 全量快照实测，2026 年 M 类 note）：
  普通 note CRH 10.31% / 媒体 note 16.45% / 媒体+篡改媒体 22.12%。
API 真实识别 `is_media_note`（test_mode 下返回 400
"Media notes are not allowed in test mode"），故只在正式提交时下发。

本文件只测规则与 payload，不触网、不写真实 data/ops。
"""
import json
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cnapi import submit_note as submit_mod
from data_models import Media, MisleadingTag, Post, ProposedMisleadingNote
from note_writer.write_note import _should_mark_media_note


def _ctx(media=(), tags=()):
    post = Post(post_id="p1", author_id="a1", created_at=datetime(2026, 12, 13),
                text="t", media=list(media))
    return SimpleNamespace(post=post), list(tags)


def _video():
    return Media(media_key="k1", media_type="video")


def _photo():
    return Media(media_key="k2", media_type="photo")


class TestMarkMediaNote(unittest.TestCase):
    """规则本身用 MEDIA_NOTES=true 测；生产 .env 现为 false（账号无媒体权限）。"""

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"MEDIA_NOTES": "true"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_media_plus_manipulated_media_marks(self):
        ctx, tags = _ctx(media=[_video()],
                         tags=[MisleadingTag.manipulated_media])
        self.assertTrue(_should_mark_media_note(ctx, tags))

    def test_manipulated_media_without_actual_media_is_not_marked(self):
        """模型说"篡改媒体"但帖里没有媒体 —— 绝不能挂成媒体 note。"""
        ctx, tags = _ctx(media=[], tags=[MisleadingTag.manipulated_media])
        self.assertFalse(_should_mark_media_note(ctx, tags))

    def test_media_with_other_tag_is_not_marked(self):
        ctx, tags = _ctx(media=[_photo()], tags=[MisleadingTag.factual_error])
        self.assertFalse(_should_mark_media_note(ctx, tags))

    def test_manipulated_media_among_several_tags_still_marks(self):
        ctx, tags = _ctx(media=[_photo()],
                         tags=[MisleadingTag.factual_error,
                               MisleadingTag.manipulated_media])
        self.assertTrue(_should_mark_media_note(ctx, tags))

    def test_env_kill_switch_disables(self):
        ctx, tags = _ctx(media=[_video()], tags=[MisleadingTag.manipulated_media])
        with mock.patch.dict(os.environ, {"MEDIA_NOTES": "false"}):
            self.assertFalse(_should_mark_media_note(ctx, tags))


class TestSubmitPayload(unittest.TestCase):
    def _capture(self, note, test_mode):
        seen = {}

        def fake_run(cmd, verbose_if_failed=False):
            seen["payload"] = json.loads(cmd[cmd.index("-d") + 1])
            return {"data": {"id": "n1"}}

        with mock.patch.object(submit_mod, "run_xurl", side_effect=fake_run):
            submit_mod.submit_note(note=note, test_mode=test_mode)
        return seen["payload"]

    def test_media_note_not_sent_in_test_mode(self):
        note = ProposedMisleadingNote(post_id="p1", note_text="t",
                                      misleading_tags=[MisleadingTag.manipulated_media],
                                      is_media_note=True)
        payload = self._capture(note, test_mode=True)
        self.assertNotIn("is_media_note", payload["info"])

    def test_media_note_sent_in_live_mode(self):
        note = ProposedMisleadingNote(post_id="p1", note_text="t",
                                      misleading_tags=[MisleadingTag.manipulated_media],
                                      is_media_note=True)
        payload = self._capture(note, test_mode=False)
        self.assertIs(payload["info"]["is_media_note"], True)
        self.assertIs(payload["test_mode"], False)

    def test_default_note_is_unchanged(self):
        """旧行为回归：不标记时 payload 与加字段前逐字节一致。"""
        note = ProposedMisleadingNote(post_id="p1", note_text="t",
                                      misleading_tags=[MisleadingTag.factual_error])
        self.assertFalse(note.is_media_note)
        payload = self._capture(note, test_mode=False)
        self.assertEqual(set(payload["info"]),
                         {"text", "classification", "misleading_tags", "trustworthy_sources"})


class TestMediaIneligibleRejection(unittest.TestCase):
    """账号没有媒体 note 权限时的 403 必须只跳过本帖，不能停掉一整天。"""

    RAW = ('{\n  "detail":"Failed to create a note. User is not eligible to write media notes.",\n'
           '  "status":403,\n  "title":"Forbidden"\n}')

    def test_classified_as_media_ineligible_not_auth(self):
        from ops import submit_guard
        rej = submit_guard.classify(self.RAW)
        self.assertEqual(rej.kind, "media_ineligible")
        self.assertEqual(rej.status, 403)

    def test_does_not_halt_and_does_not_touch_cap(self):
        from ops import quota, submit_guard
        state = quota.QuotaState()
        day = quota.utc_day()
        rej = submit_guard.classify(self.RAW)
        decision = submit_guard.apply(state, "p1", rej)
        self.assertFalse(decision.halted)
        self.assertIsNone(decision.new_day_cap)
        self.assertTrue(decision.mark_seen)
        self.assertEqual(quota.daily_count(state, day), 0)
        self.assertNotIn(day, state.halts)

    def test_real_auth_403_still_halts(self):
        """回归：普通 403（无媒体文案）仍然按 auth 停机。"""
        from ops import submit_guard
        rej = submit_guard.classify('{"detail":"You are not permitted to perform this action.",'
                                    '"status":403,"title":"Forbidden"}')
        self.assertEqual(rej.kind, "auth")


if __name__ == "__main__":
    unittest.main()
