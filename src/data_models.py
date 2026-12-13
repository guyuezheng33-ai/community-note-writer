from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel


class ProposedNote(BaseModel):
    post_id: str
    note_text: str
    trustworthy_sources: bool = True
    # 媒体 note：声明"本 note 针对的是帖子里的图片/视频本身"，会挂到所有
    # 包含该媒体的帖上，曝光面远大于单帖 note。官方 create-note 文档未列出
    # 该字段，但 API 实际识别它（test_mode 下会返回
    # "Media notes are not allowed in test mode"），因此只在正式提交时下发。
    # 2026-12-13 全量实证：M 类 2026 年普通 note CRH 10.31%，媒体 note 16.45%，
    # 媒体+篡改媒体 22.12%。默认 False，行为与旧版完全一致。
    is_media_note: bool = False
    # 可观测的来源质量（openweight 路径由检索层填），best-of-N 只作 tie-break。
    # 默认 0/False 保证其他 provider 行为完全不变。
    source_authority: int = 0
    weak_sources_only: bool = False


class MisleadingTag(str, Enum):
    factual_error = "factual_error"
    manipulated_media = "manipulated_media"
    outdated_information = "outdated_information"
    missing_important_context = "missing_important_context"
    disputed_claim_as_fact = "disputed_claim_as_fact"
    misinterpreted_satire = "misinterpreted_satire"
    other = "other"


class ProposedMisleadingNote(ProposedNote):
    misleading_tags: list[MisleadingTag]


class Media(BaseModel):
    media_key: str
    media_type: str
    url: str | None = None
    preview_image_url: str | None = None
    height: int | None = None
    width: int | None = None
    duration_ms: int | None = None
    view_count: int | None = None


class Post(BaseModel):
    post_id: str
    author_id: str
    created_at: datetime
    text: str
    media: list[Media]
    # Observation only. Populated when the feed request includes
    # public_metrics; never read by selection_score, gate or any threshold.
    # Defaults to None so older feeds/datasets parse unchanged.
    engagement: dict[str, int] | None = None
    # BCP-47 language tag from the feed (`lang`). None when the field was not
    # requested. Used only to avoid writing English notes on non-English posts,
    # which X raters treat as not helpful.
    lang: str | None = None


class PostWithContext(BaseModel):
    post: Post
    quoted_post: Post | None = None
    in_reply_to_post: Post | None = None
    # From the note requests on this post (un-vetted user input). Not yet used by the note writer.
    # note_request_suggestions: [{"suggestion_id": str, "suggestion": str}]
    note_request_suggestions: list[dict[str, Any]] = []
    # suggested_source_links_with_counts: [{"url": str, "count": str}]
    suggested_source_links_with_counts: list[dict[str, Any]] = []


class NoteResult(BaseModel):
    note: ProposedMisleadingNote | None = None
    refusal: str | None = None
    error: str | None = None
    post: PostWithContext | None = None
    context_description: str | None = None
    # 可观测的来源质量（openweight 路径由检索层填）；仅作候选排序次级键与
    # 诊断，不参与 gate。默认 0 / False 保证其他 provider 行为不变。
    source_authority: int = 0
    weak_sources_only: bool = False
