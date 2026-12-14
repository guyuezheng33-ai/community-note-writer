"""媒体成因 → 标签收敛的回归测试。

背景：
- 2026-12-14 审计 63 条已提交 note，模型从未主动选过 manipulated_media（0/63）。
- 但官方 notes-on-media 规定 AI Writers 需 90 天内 100+ Writing Impact 才有媒体
  note 资格，我们为 0，故 MEDIA_NOTES 默认关闭。
- 关闭时绝不能把标签压成单个：单标签"普通 note"双输（CRH 11.52% / CRNH 4.62%）。
"""
from types import SimpleNamespace

import pytest

from data_models import MisleadingTag
from note_writer.write_note import _resolve_note_tags


def _post(has_media: bool):
    media = [object()] if has_media else []
    return SimpleNamespace(post=SimpleNamespace(media=media))


@pytest.fixture
def media_notes_on(monkeypatch):
    monkeypatch.setenv("MEDIA_NOTES", "true")


@pytest.fixture
def media_notes_off(monkeypatch):
    monkeypatch.setenv("MEDIA_NOTES", "false")


def test_forces_single_tag_when_enabled(media_notes_on):
    response = {"misleading_tags": ["factual_error", "outdated_information"],
                "media_manipulated": True}
    assert _resolve_note_tags(response, _post(True)) == [MisleadingTag.manipulated_media]


def test_does_not_collapse_tags_when_disabled(media_notes_off):
    """无媒体 note 资格时，单标签会落进 CRNH 4.62% 的最差桶，必须保留多标签。"""
    response = {"misleading_tags": ["factual_error", "outdated_information"],
                "media_manipulated": True}
    tags = _resolve_note_tags(response, _post(True))
    assert tags == [MisleadingTag.factual_error, MisleadingTag.outdated_information]


def test_ignored_when_post_has_no_media(media_notes_on):
    response = {"misleading_tags": ["factual_error", "outdated_information"],
                "media_manipulated": True}
    tags = _resolve_note_tags(response, _post(False))
    assert len(tags) == 2


def test_genuine_media_keeps_multi_tag(media_notes_on):
    response = {"misleading_tags": ["factual_error", "outdated_information"],
                "media_manipulated": False}
    assert len(_resolve_note_tags(response, _post(True))) == 2


def test_missing_field_does_not_crash(media_notes_on):
    response = {"misleading_tags": ["factual_error"]}
    assert _resolve_note_tags(response, _post(True)) == [MisleadingTag.factual_error]
