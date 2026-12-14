"""媒体成因 → 单标签强制收敛的回归测试。

背景（2026-12-14 审计）：63 条已提交 note 中 is_media_note 全为 False，模型从未主动
选过 manipulated_media。媒体 note 是历史 CRH 最高的类别（单标签 23.95%，n=1745），
因此改为由 media_manipulated 布尔字段显式判定，并在命中时强制收敛为单标签。
"""
from types import SimpleNamespace

from data_models import MisleadingTag
from note_writer.write_note import _resolve_note_tags


def _post(has_media: bool):
    media = [object()] if has_media else []
    return SimpleNamespace(post=SimpleNamespace(media=media))


def test_media_manipulated_forces_single_manipulated_media_tag():
    response = {
        "misleading_tags": ["factual_error", "outdated_information"],
        "media_manipulated": True,
    }
    tags = _resolve_note_tags(response, _post(has_media=True))
    assert tags == [MisleadingTag.manipulated_media]


def test_media_manipulated_ignored_when_post_has_no_media():
    """帖子上没有媒体却判成媒体成因，视为误判，保留模型原标签。"""
    response = {
        "misleading_tags": ["factual_error", "outdated_information"],
        "media_manipulated": True,
    }
    tags = _resolve_note_tags(response, _post(has_media=False))
    assert tags == [MisleadingTag.factual_error, MisleadingTag.outdated_information]


def test_genuine_media_keeps_multi_tag_for_non_media_error():
    """媒体是真的、错误在文字上 → 属于普通 note，必须 2-5 标签，不能压成单标签。"""
    response = {"misleading_tags": ["factual_error", "outdated_information"],
                "media_manipulated": False}
    tags = _resolve_note_tags(response, _post(has_media=True))
    assert len(tags) == 2


def test_missing_field_does_not_crash():
    """旧缓存或 mock 可能没有 media_manipulated 字段。"""
    response = {"misleading_tags": ["factual_error"]}
    tags = _resolve_note_tags(response, _post(has_media=True))
    assert tags == [MisleadingTag.factual_error]
