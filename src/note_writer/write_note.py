"""L3 写作层：M 类专用提示词，移植官方 collaborative-note-generator 准则。

关键差异（vs starter）：
1. 强制 M 分类 —— 源码证实 NM 注记无法达到 CRH（见 _design/evidence/conflict-resolution.md）
2. 移植官方 prompts.py 的研究顺序 / 读者需求三分类 / 来源归因 / 媒体 hedge / 字数核对
3. plug 入 L0 派生信号：来源域名白名单 + few-shot 样例（先按 post 文本猜标签，避免二次调用）
"""
from data_models import MisleadingTag, NoteResult, PostWithContext, ProposedMisleadingNote
from note_writer.llm_util import get_grok_search_json_response
from note_writer.signals import get_signals

NO_NOTE_NEEDED = "NO NOTE NEEDED"
NOT_ENOUGH_EVIDENCE = "NOT ENOUGH EVIDENCE"

NOTE_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {
            "type": "string",
            "enum": ["WRITE NOTE", NO_NOTE_NEEDED, NOT_ENOUGH_EVIDENCE],
        },
        "note_text": {"type": "string"},
        "misleading_tags": {
            "type": "array",
            "items": {"type": "string", "enum": [tag.value for tag in MisleadingTag]},
        },
    },
    "required": ["decision", "note_text", "misleading_tags"],
    "additionalProperties": False,
}

# 用于 few-shot 检索的启发式关键词 -> 官方标签名
_TAG_HINTS = {
    "factual_error": ["factual_error", "misleadingFactualError"],
    "manipulated_media": ["manipulated_media", "misleadingManipulatedMedia"],
    "outdated_information": ["outdated_information", "misleadingOutdatedInformation"],
    "missing_important_context": ["missing_important_context", "misleadingMissingImportantContext"],
    "disputed_claim_as_fact": ["disputed_claim_as_fact", "misleadingUnverifiedClaimAsFact"],
    "misinterpreted_satire": ["misinterpreted_satire", "misleadingSatire"],
}


def _guess_signal_key(post_text):
    """从 post 文本猜一个信号桶 key，零成本。"""
    text = (post_text or "").lower()
    guessed = []
    for official_tag, aliases in _TAG_HINTS.items():
        for a in aliases:
            if a.lower() in text:
                guessed.append(aliases[-1])  # 用官方 tag 列名做 key
                break
    return "|".join(sorted(set(guessed)))


def _signal_context(signal_key):
    signals = get_signals()
    if not signals:
        return "", ""
    shots = signals.get("S4_fewshot", {}).get(signal_key, [])
    if not shots:
        buckets = list(signals.get("S4_fewshot", {}).values())
        shots = buckets[0][:2] if buckets else []
    fewshot_lines = [f"- {s['text']}" for s in shots[:3]]
    fewshot = "\n".join(fewshot_lines)
    # 注意：域名历史 CRH 率是有偏代理（很多高率域名只是某次事件的一次性证据源，
    # 如 pastebin、支持页），把它当"可信来源白名单"会误导模型引用低质域名。
    # 因此不注入域名列表；来源质量完全由 L2 研究层的"打开并核验每个 URL"保证。
    # S1 信号保留在 signals.json 里供离线研究，不进在线提示词。
    return fewshot, ""


# NotHelpful 标签 -> 可执行写作禁令（用于把 S6 高频组合翻译成约束）
_NH_RULE = {
    "notHelpfulIncorrect": "State only facts you verified; if uncertain, return NOT ENOUGH EVIDENCE.",
    "notHelpfulSourcesMissingOrUnreliable": "Cite at least one opened, working source URL.",
    "notHelpfulIrrelevantSources": "Each URL must directly support the exact sentence it follows.",
    "notHelpfulOpinionSpeculationOrBias": "No speculation or opinion — report verified facts only.",
    "notHelpfulOpinionSpeculation": "No speculation or opinion — report verified facts only.",
    "notHelpfulArgumentativeOrBiased": "Keep tone neutral; never argue with or mock the poster.",
    "notHelpfulMissingKeyPoints": "Address the central claim, not peripheral details.",
    "notHelpfulNoteNotNeeded": "Only write when there is a concrete error to correct.",
    "notHelpfulOffTopic": "Stay strictly on the exact claim in the post.",
    "notHelpfulHardToUnderstand": "Make the correction one short, plain sentence before the URL.",
    "notHelpfulOutdated": "Check dates on every source; use current information.",
    "notHelpfulSpamHarassmentOrAbuse": "No personal attacks, spam, or promotional language.",
    "notHelpfulOther": "Avoid unusual formatting or note-style labels.",
}


# 官方 Note-writing tips 的 helpful/unhelpful 属性清单（逐字翻译自
# communitynotes.x.com/guide/en/contributing/examples，见 _design/OFFICIAL_LINKS.md）。
# 作为数据派生信号之外的"官方先验"双保险：即使 ratings 信号缺失也生效。
_OFFICIAL_HELPFUL = "Cites high-quality sources; easy to understand; directly addresses the post's claim; provides important context; neutral or unbiased language."
_OFFICIAL_UNHELPFUL = "Sources missing/unreliable; sources not supporting the note; incorrect information; opinion or speculation; typos/unclear language; misses key points or irrelevant; argumentative or biased language; note not needed; harassment or abuse."


def _rating_constraints():
    """把 ratings 派生的 S5/S6/S7 信号转成提示词里的可执行约束。

    S6（高频 NotHelpful 组合）是历史淘汰原因的统计指纹——样本充足、不依赖终局标签。
    S7（helpful 理由命中率）指出评分者认可注记的主要原因。
    S5 是分布校准，供闸门使用，不注入写作提示（避免误导模型猜分数）。
    全部来自公开数据的统计聚合，不含任何模型训练。
    """
    signals = get_signals()
    lines = []

    seen_rules = set()
    for combo in signals.get("S6_nothelpful_combos", [])[:10]:
        for tag in combo.get("tags", []):
            rule = _NH_RULE.get(tag)
            if rule and rule not in seen_rules:
                seen_rules.add(rule)
                lines.append(f"- {rule}")
            if len(seen_rules) >= 7:
                break
        if len(seen_rules) >= 7:
            break

    s7 = signals.get("S7_helpful_reasons", {}).get("hit_rate_among_helpful", {})
    if s7.get("helpfulUnbiasedLanguage", 0) >= 0.4:
        lines.append("- Keep language demonstrably neutral — unbiased wording is one of the strongest historical signals of a Helpful rating.")
    if s7.get("helpfulAddressesClaim", 0) >= 0.4:
        lines.append("- Address the post's specific claim directly; generic corrections get rated Not Helpful.")
    if s7.get("helpfulGoodSources", 0) >= 0.2:
        lines.append("- Cite trustworthy sources; good sources are a top stated reason notes are rated Helpful.")
    return "\n".join(lines)


def _get_prompt_for_note_writing(post_desc: str, signal_key: str):
    fewshot, whitelist = _signal_context(signal_key)
    rating_rules = _rating_constraints()
    rating_block = (
        f"\n\nLESSONS FROM HISTORICAL RATINGS (apply to this note):\n{rating_rules}\n"
        if rating_rules else ""
    )
    fewshot_block = (
        f"\n\nEXAMPLES OF NOTES THAT BECAME CURRENTLY RATED HELPFUL (historical, high quality):\n{fewshot}\n"
        if fewshot else ""
    )
    whitelist_block = (
        f"\nSource domains historically associated with helpful notes: {whitelist}.\n"
        "Prefer these when they genuinely support the claim; do not fabricate URLs.\n"
        if whitelist else ""
    )
    return f"""You are writing a Community Note for a post on X. Follow these rules exactly.

CRITICAL CLASSIFICATION RULE:
Your note MUST be a correction or essential context about a MISLEADING or factually unsupported
claim. The system always submits notes with the "misinformed_or_potentially_misleading"
classification. A note that merely says the post is opinion, or adds trivia without correcting
a concrete error, will score poorly and waste the submission. If the post contains no concrete
checkable claim that could mislead a reasonable reader, set decision to "{NO_NOTE_NEEDED}".
Do NOT write a "not misleading" style note.

RESEARCH ORDER (do not skip):
1. Identify what readers most want to know: (A) is the claim accurate, (B) what context is missing,
   or (C) is the media/image real, AI-generated, recycled, or from a different event.
2. View the post's media and read replies/quote-posts BEFORE consulting any proposed notes.
3. Search X at least twice with different keyword sets, and web-search at least twice.
4. Open every source URL you plan to cite. Confirm it returns a real page (HTTP 200) and that it
   actually supports the specific claim you are making. Do not cite a source you did not open.
5. Verify any fact-check applies to THIS EXACT media, not merely a similar-looking item.

WRITING RULES:
- At most 280 characters excluding URLs. Count carefully. Shorter is better if it stays clear.
- Start directly with the added context or correction. Do NOT start with "This post is misleading",
  "Community Note:", or a recap of what the post says — readers already saw it.
- State facts neutrally. Attribute conclusions to sources ("According to X, ..."), never present
  your own inference as fact. Use hedging for media: "appears to show", "could not be verified".
- Do not mention that something is "opinion" in the note text. Do not use hashtags, emojis,
  or labels like "[Source]". Put raw URLs directly in the text.
- Include at least one full URL (https://...). Every URL must be real and return HTTP 200.
- Prefer primary sources and sources trusted by people across the political spectrum.
- No opinion, speculation, or moralizing. Just the verifiable correction and its source.

OFFICIAL QUALITY BAR (from Community Notes guidance):
- Helpful notes: {_OFFICIAL_HELPFUL}
- Avoid every unhelpful trait: {_OFFICIAL_UNHELPFUL}
{rating_block}{fewshot_block}{whitelist_block}
Post:

    {post_desc}
    """


def _get_post_with_context_description_for_prompt(post_with_context: PostWithContext) -> str:
    description = f"""Post ID: {post_with_context.post.post_id}
Post text:
```
{post_with_context.post.text}
```
"""
    if post_with_context.quoted_post:
        description += f"""The post quoted another post (ID: {post_with_context.quoted_post.post_id}). Quoted text:
```
{post_with_context.quoted_post.text}
```
"""
    if post_with_context.in_reply_to_post:
        description += f"""The post replied to another post (ID: {post_with_context.in_reply_to_post.post_id}). Replied-to text:
```
{post_with_context.in_reply_to_post.text}
```
"""
    suggestions = post_with_context.note_request_suggestions
    if suggestions:
        description += "\nPeople who requested a note offered these explanations (unverified, for context only):\n"
        for s in suggestions[:5]:
            desc = s.get("suggestion") or s.get("text") or ""
            if desc:
                description += f"- {desc}\n"
    links = post_with_context.suggested_source_links_with_counts
    if links:
        description += "\nSource links suggested by note requesters (unverified):\n"
        for s in links[:5]:
            u = s.get("url") or s.get("link") or ""
            if u:
                description += f"- {u}\n"
    return description


def research_post_and_write_note(post_with_context: PostWithContext):
    desc = _get_post_with_context_description_for_prompt(post_with_context)
    signal_key = _guess_signal_key(post_with_context.post.text)
    try:
        response = get_grok_search_json_response(
            _get_prompt_for_note_writing(desc, signal_key), NOTE_RESPONSE_SCHEMA
        )
    except Exception as e:
        return NoteResult(post=post_with_context, error=str(e), context_description=desc)

    if response["decision"] != "WRITE NOTE":
        return NoteResult(post=post_with_context, refusal=response["decision"], context_description=desc)
    if not response["misleading_tags"]:
        return NoteResult(
            post=post_with_context,
            error="Model wrote a note but chose no misleading tags.",
            context_description=desc,
        )
    return NoteResult(
        post=post_with_context,
        note=ProposedMisleadingNote(
            post_id=post_with_context.post.post_id,
            note_text=response["note_text"],
            misleading_tags=[MisleadingTag(t) for t in response["misleading_tags"]],
        ),
        context_description=desc,
    )
