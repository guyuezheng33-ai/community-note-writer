import os
from datetime import datetime

from cnapi.xurl_util import run_xurl
from data_models import Media, Post, PostWithContext


def _fetch_posts_eligible_for_notes(
    max_results: int = 2, test_mode: bool = True
) -> dict:
    """
    Fetch posts eligible for notes by calling the Community Notes API.
    For more details, see: https://docs.x.com/x-api/community-notes/introduction
    Args:
        max_results: Maximum number of results to return (default is 2).
        test_mode: If True, use test mode for the API (default is True).
    Returns:
        A dictionary containing the API response.
    """
    path = (
        "/2/notes/search/posts_eligible_for_notes"
        f"?test_mode={'true' if test_mode else 'false'}"
        f"&max_results={max_results}"
        "&tweet.fields=author_id,created_at,referenced_tweets,media_metadata,note_tweet,note_request_suggestions,suggested_source_links_with_counts,public_metrics,lang"
        "&expansions=attachments.media_keys,referenced_tweets.id,referenced_tweets.id.attachments.media_keys"
        "&media.fields=alt_text,duration_ms,height,media_key,preview_image_url,public_metrics,type,url,width,variants"
    )
    cmd = [
        "xurl",
        path,
    ]
    # 取帖是幂等 GET：2026-12-04 一次瞬时非零退出直接打崩整批且无重试。
    # 这里启用有限重试；submit/withdraw 等写操作绝不传 retries。
    # 默认 2 次重试，XURL_FETCH_RETRIES 可调；解析失败仍原样抛出，不伪造数据。
    try:
        retries = max(0, int(os.getenv("XURL_FETCH_RETRIES", "2")))
    except ValueError:
        retries = 2
    return run_xurl(cmd, retries=retries, verbose_if_failed=True)

def _parse_individual_post(item: dict, media_by_key: dict[str, dict]) -> Post:
    media_objs: list[Media] = []
    media_keys = item.get("attachments", {}).get("media_keys", [])

    for key in media_keys:
        if key in media_by_key:
            media_obj = Media(**media_by_key[key])
            media_objs.append(media_obj)

    text = item["text"]
    note_tweet_text = item.get("note_tweet", {}).get("text", "")
    if note_tweet_text:
        text = note_tweet_text

    # Observation only: keep the raw integer counts as returned by the API.
    # The live endpoint returns `retweet_count` although its schema documents
    # `repost_count`, so do not rename or normalise fields here. Missing or
    # malformed metrics degrade to None and never affect selection/gating.
    engagement: dict[str, int] | None = None
    raw_metrics = item.get("public_metrics")
    if isinstance(raw_metrics, dict):
        engagement = {
            k: v for k, v in raw_metrics.items()
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
        } or None

    post = Post(
        post_id=item["id"],
        author_id=item["author_id"],
        created_at=datetime.fromisoformat(item["created_at"]),  # FURB162: fromisoformat 原生支持 Z（Python 3.11+）
        text=text,
        media=media_objs,
        engagement=engagement,
        lang=item.get("lang"),
    )
    return post


def _parse_posts_eligible_response(resp: dict) -> list[PostWithContext]:
    """
    Convert the raw JSON dict returned by `fetch_posts_eligible_for_notes`
    into a list of `Post` objects with their associated `Media`.

    For more details, see: https://docs.x.com/x-api/community-notes/introduction
    Args:
        resp: The raw response from the API, as a dictionary.
    Returns:
        A list of `Post` objects, each containing associated `Media` objects if available.
    """
    includes_media = resp.get("includes", {}).get("media", [])
    media_by_key = {m["media_key"]: m for m in includes_media}

    includes_posts = resp.get("includes", {}).get("tweets", [])
    posts_by_id = {t["id"]: t for t in includes_posts}

    # rename type field to media_type to avoid name conflict with type
    for media_obj in media_by_key.values():
        media_obj["media_type"] = media_obj.pop("type")

    posts: list[Post] = []
    for item in resp.get("data", []):
        post = _parse_individual_post(item, media_by_key)

        # What people who requested a note on this post suggested. These are un-vetted user input.
        # They are stored on PostWithContext but not yet used by the note writer; to use them,
        # add them to the post description in note_writer/write_note.py.
        note_request_suggestions = item.get("note_request_suggestions", [])  # [{"suggestion_id": str, "suggestion": str}]
        suggested_source_links_with_counts = item.get("suggested_source_links_with_counts", [])  # [{"url": str, "count": str}]

        # Handle quoted and in-reply-to posts ("referenced_tweets")
        quoted_post = None
        in_reply_to_post = None
        if 'referenced_tweets' in item:
            for ref in item["referenced_tweets"]:
                referenced_post_id = ref["id"]
                if referenced_post_id not in posts_by_id:
                    print(f"For post {post.post_id}, referenced post {referenced_post_id} not found in posts_by_id; skipping.")
                    continue
                referenced_post_item = posts_by_id[referenced_post_id]
                referenced_post = _parse_individual_post(referenced_post_item, media_by_key)

                if ref["type"] == "quoted":
                    assert quoted_post is None, "Multiple quoted posts found in a single post"
                    quoted_post = referenced_post
                elif ref["type"] == "replied_to":
                    assert in_reply_to_post is None, "Multiple in-reply-to posts found in a single post"
                    in_reply_to_post = referenced_post
                else:
                    raise ValueError(f"Unknown referenced tweet type: {ref['type']} (expected 'quoted' or 'replied_to')")

        post_with_context = PostWithContext(
            post=post,
            quoted_post=quoted_post,
            in_reply_to_post=in_reply_to_post,
            note_request_suggestions=note_request_suggestions,
            suggested_source_links_with_counts=suggested_source_links_with_counts,
        )
        posts.append(post_with_context)

    return posts


def get_posts_eligible_for_notes(
    max_results: int = 2, test_mode: bool = True
) -> list[PostWithContext]:
    """
    Get posts eligible for notes by calling the Community Notes API.
    For more details, see: https://docs.x.com/x-api/community-notes/introduction

    Returns:
        A list of `Post` objects.
    """
    return _parse_posts_eligible_response(
        _fetch_posts_eligible_for_notes(max_results, test_mode)
    )
