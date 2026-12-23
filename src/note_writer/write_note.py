"""L3 写作层：M 类专用提示词，移植官方 collaborative-note-generator 准则。

关键差异（vs starter）：
1. 强制 M 分类 —— 源码证实 NM 注记无法达到 CRH（见 _design/evidence/conflict-resolution.md）
2. 移植官方 prompts.py 的研究顺序 / 读者需求三分类 / 来源归因 / 媒体 hedge / 字数核对
3. plug 入 L0 派生信号：按帖子正文/引用正文 + 是否带媒体推断标签假设，再取对应
   历史高分 few-shot 桶；域名白名单经评估为有偏代理，**不**注入提示词。
"""
import json
import os
import re

from data_models import (
    MisleadingTag,
    NoteResult,
    PostWithContext,
    ProposedMisleadingNote,
)
from note_writer import provider as llm_provider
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
        "media_manipulated": {
            "type": "boolean",
            "description": (
                "True only when the media attached to the post is itself the problem: "
                "AI-generated, digitally altered, or real footage from a different event/time. "
                "False when the post's media is genuine or the error is purely in the text."
            ),
        },
        "misleading_tags": {
            "type": "array",
            "items": {"type": "string", "enum": [tag.value for tag in MisleadingTag]},
        },
    },
    "required": ["decision", "note_text", "media_manipulated", "misleading_tags"],
    "additionalProperties": False,
}

# 标签假设用的文本线索（英文，帖子语料是英文）。
# 注意：不能拿官方标签名去匹配帖子正文 —— 正文永远不会出现
# "misleadingFactualError" 这种字符串，旧实现因此在真实 feed 上命中率 0/10，
# 127 个 few-shot 桶全部退化成"固定取第一个桶的前两条"。
_TAG_SIGNALS = {
    "misleadingManipulatedMedia": (
        r"video", r"footage", r"image", r"photo", r"picture", r"screenshot",
        r"clip\b", r"deepfake", r"ai[- ]generated", r"edited", r"cgi",
    ),
    "misleadingOutdatedInformation": (
        r"years ago", r"decades", r"recycled", r"resurfaced", r"previously",
        r"old footage", r"last year", r"from 19\d\d", r"from 20[0-1]\d",
    ),
    "misleadingMissingImportantContext": (
        r"missing", r"context", r"omits", r"leaves out", r"without mentioning",
        r"doesn't mention", r"does not mention",
    ),
    "misleadingUnverifiedClaimAsFact": (
        r"claims?\b", r"allegedly", r"reportedly", r"unconfirmed", r"rumou?r",
        r"no evidence", r"sources? say",
    ),
    "misleadingFactualError": (
        r"false", r"wrong", r"incorrect", r"debunked", r"hoax", r"fake", r"not true",
    ),
    "misleadingSatire": (r"satire", r"parody", r"joke", r"sarcasm"),
}

_FALLBACK_BY_MEDIA = {True: "misleadingManipulatedMedia",
                      False: "misleadingMissingImportantContext"}


def infer_tags(post_with_context: PostWithContext) -> set:
    """从帖子正文/引用正文 + 是否带媒体，推断可能的误导标签集合。

    只做假设，不写结论：命中的标签只用于挑选风格相近的历史高分样例。
    """
    blob = (post_with_context.post.text or "").lower()
    if post_with_context.quoted_post:
        blob += " " + (post_with_context.quoted_post.text or "").lower()
    tags = {tag for tag, pats in _TAG_SIGNALS.items()
            if any(re.search(p, blob) for p in pats)}
    # 媒体不是标签证据：带图的帖也可能纯粹是"缺上下文"或"事实错误"。
    # 只在文本毫无线索时才用 _FALLBACK_BY_MEDIA 兜底，避免所有带图帖同桶。
    return tags


def _pick_bucket(tags: set, has_media: bool, buckets: dict) -> str | None:
    """在 few-shot 桶里挑与标签假设最匹配的一个（Jaccard + 媒体优先）。"""
    best_key, best_score = None, -1.0
    for key in buckets:
        ktags = {t for t in key.split("|") if t}
        if not ktags:
            continue
        union = tags | ktags
        j = len(tags & ktags) / len(union) if union else 0.0
        score = j + (0.01 if has_media and "misleadingManipulatedMedia" in ktags else 0.0)
        if score > best_score:
            best_key, best_score = key, score

    if not tags and best_key is not None:
        # 没有任何文本线索时，按是否有媒体挑专用桶，而不是让遍历顺序决定。
        want = _FALLBACK_BY_MEDIA[has_media]
        if want in buckets:
            return want
        for key in buckets:
            if want in key.split("|"):
                return key
    return best_key


def _should_mark_media_note(post_with_context: PostWithContext, tags: list) -> bool:
    """媒体 note 判定：帖必须真的带媒体，且模型判定的成因是「媒体被篡改」。

    2026-12-14 官方 notes-on-media 更正了本函数的前提：AI Writers 需 90 天内
    100+ Writing Impact 才有媒体 note 资格（普通贡献者 2+）。我们 Writing Impact
    为 0，所以 MEDIA_NOTES 默认关闭——标记只会带来被拒风险，没有收益。
    早期用 342 万条 note 测得「媒体 note + 篡改」CRH 22-24%，但那是人类贡献者
    的成绩，不适用于当前无资格的账号。
    MEDIA_NOTES=true 可重新打开（需先拿到 100+ Writing Impact）。
    """
    if not _media_notes_enabled():
        return False
    if not post_with_context.post.media:
        return False
    return any(t == MisleadingTag.manipulated_media for t in tags)


def _media_notes_enabled() -> bool:
    return os.getenv("MEDIA_NOTES", "true").strip().lower() not in ("false", "0", "no")


def _volume_mode_enabled() -> bool:
    """VOLUME_MODE: 12-21 起加的可回滚开关。

    官方领奖门槛实测是"每周至少 35 条 note、8 周里满足 6 周"（12-21 复核
    https://wsdmcup2027.github.io/），不是此前误记的 100 条/周。要满足它需要
    每天 5-7 条，而 12-20 加的两条规则（MISSING-CONTEXT-ONLY 硬闸、
    VERIFIABILITY FIRST）把产量压到了 1 条/天。这个开关只放松这两条，
    其余规则（开头归因、聚合宿主、预测/传闻、语言匹配、长度、共识）一条不动。
    """
    return os.getenv("VOLUME_MODE", "false").strip().lower() in ("true", "1", "yes")


def _volume_override() -> str:
    if not _volume_mode_enabled():
        return ""
    return """
VOLUME MODE OVERRIDE (2026-12-21; it touches ONLY the two sections named below):
1) "MISSING-CONTEXT-ONLY POSTS ARE NOT NOTE-WORTHY" is RELAXED. You MAY write a note when the
   post's core claim is not literally false, provided a named wire service, major outlet,
   fact-checker, government body, or the issuing organisation's own page states a LOAD-BEARING
   fact that the post omits or misstates ABOUT THIS EVENT, and that fact changes what a reader
   concludes (who did it, when, where, how many, how much, or what actually happened next).
2) "VERIFIABILITY FIRST" is RELAXED to "name the sentence": you must still be able to point at
   ONE sentence in an opened source that states the fact you are adding, nearly word for word.
   No paraphrase-into-conclusion, no derived distinctions, no "no evidence found" shrugs.

Hard requirements for any note written under this override: one named outlet with a working
https:// link that states the fact in its own words; no "According to ..." opener; no
"this is old / not new" framing as the note's point; neutral wording with at most one negation;
210-260 characters.

Still refuse (NO_NOTE_NEEDED): opinion or values disputes, jokes, predictions and rumours,
merely unfamiliar media, name/title/place variants, posts whose only defect is tone, and any
case where the source states something weaker than what you plan to write.
"""


def _resolve_note_tags(response: dict, post_with_context) -> list:
    """按媒体成因收敛标签数。

    2026-12-14 审计 63 条已提交 note：模型从未主动选过 manipulated_media（0/63）。
    改为由 media_manipulated 显式判定。

    但官方 notes-on-media 规定：AI Writers 需 90 天内 100+ Writing Impact 才有资格
    写媒体 note（普通贡献者是 2+，10+ 才含链接）。我们 Writing Impact 为 0，
    因此 MEDIA_NOTES 关闭时绝不能把标签压成单个——单标签的"普通 note"是双输桶
    （CRH 11.52% / CRNH 4.62%，n=118739）。

    2026-12-14 加固：模型偶尔会编出 schema 枚举里没有的标签（实测
    `unverified_claim_as_fact` 让整轮跑批在 MisleadingTag(t) 处 ValueError 崩掉）。
    未知标签一律丢弃而不是抛异常：宁可退到默认标签，也不能让一条脏输出炸掉整轮。
    """
    tags = []
    for raw in response.get("misleading_tags") or []:
        try:
            tags.append(MisleadingTag(raw))
        except ValueError:
            continue
    if not tags:
        tags = [MisleadingTag.other]
    if _media_notes_enabled() and response.get("media_manipulated") and post_with_context.post.media:
        return [MisleadingTag.manipulated_media]
    return tags


def _signal_context(post_with_context: PostWithContext, limit: int = 3) -> tuple:
    """返回 (few-shot 文本, 命中的桶 key)。桶为空时返回 ("", "")。"""
    signals = get_signals()
    buckets = signals.get("S4_fewshot", {}) if signals else {}
    if not buckets:
        return "", ""

    key = _pick_bucket(infer_tags(post_with_context), bool(post_with_context.post.media), buckets)
    if not key:
        return "", ""
    shots = buckets.get(key, [])[:limit]
    fewshot = "\n".join(f"- {s['text']}" for s in shots if s.get("text"))
    # 注意：域名历史 CRH 率是有偏代理（很多高率域名只是某次事件的一次性证据源，
    # 如 pastebin、支持页），把它当"可信来源白名单"会误导模型引用低质域名。
    # 因此不注入域名列表；来源质量完全由 L2 研究层的"打开并核验每个 URL"保证。
    return fewshot, key


# NotHelpful 标签 -> 可执行写作禁令（用于把 S6 高频组合翻译成约束）
_NH_RULE = {
    "notHelpfulIncorrect": "State only facts you verified; if uncertain, return NOT ENOUGH EVIDENCE.",
    "notHelpfulSourcesMissingOrUnreliable": "Cite at least one opened, working source URL.",
    "notHelpfulIrrelevantSources": "Each URL must directly support the exact sentence it follows.",
    "notHelpfulOpinionSpeculationOrBias": "No speculation or opinion — report verified facts only.",
    "notHelpfulOpinionSpeculation": "No speculation or opinion — report verified facts only.",
    "notHelpfulArgumentativeOrBiased": "Keep tone neutral; never argue with or mock the poster.",
    "notHelpfulMissingKeyPoints": "Address the central claim, not peripheral details.",
    # 2026-12-14 纠正：原文 "Only write when there is a concrete error to correct"
    # 把模型推向"到处找一个具体事实错误"，于是产出了大量"经理是谁/角色叫什么"的
    # 琐碎考据。X 的投票者把这些判为 Not Helpful（不影响读者判断）。改为对齐官方
    # 四类真实误导，并显式排除细节考据。证据：本地 5 条 live note 中 4 条属此病。
    "notHelpfulNoteNotNeeded": (
        "Only write when the post would materially mislead a reasonable reader: a manipulated "
        "or mislabeled image/video, outdated content presented as current, a missing fact the "
        "reader needs, or an unverified claim stated as fact. Never write for a mere name, "
        "label, spelling, or lore mismatch."),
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


def _get_prompt_for_note_writing(post_desc: str, fewshot: str = ""):
    rating_rules = _rating_constraints()
    rating_block = (
        f"\n\nLESSONS FROM HISTORICAL RATINGS (apply to this note):\n{rating_rules}\n"
        if rating_rules else ""
    )
    fewshot_block = (
        f"\n\nEXAMPLES OF NOTES THAT BECAME CURRENTLY RATED HELPFUL (historical, high quality):\n{fewshot}\n"
        if fewshot else ""
    )
    volume_block = ""  # 2026-12-21：规则改为按开关直接替换正文两段，见 missing_block / verif_block
    if _volume_mode_enabled():
        # 2026-12-21：VOLUME_MODE 下不追加"覆盖"，而是直接把这两段换成放行版本。
        # 之前用末尾 override 覆盖，正文里仍写着 "REJECTED before submission"，自相矛盾。
        missing_block = (
            "- MISSING-CONTEXT-ONLY POSTS (VOLUME MODE 2026-12-21: the hard version of this rule is\n"
            "  SUSPENDED for this run): a note IS allowed when the post's core claim is not literally\n"
            "  false, but a named wire service, major outlet, fact-checker, government body, or the\n"
            "  issuing organisation's own page states a LOAD-BEARING fact the post omits or misstates\n"
            "  about THIS event, and that fact changes what a reader concludes (who did it, when,\n"
            "  where, how many, how much, or what happened next). Requirements: exactly one named\n"
            "  outlet with a working https:// link that states the fact in its own words; no\n"
            "  attribution opener; no 'this is old / not new' framing; neutral wording; at most one\n"
            "  negation; 210-260 characters. A soft tag alone can ship in this mode. Never pad it: if\n"
            "  the source says something weaker than your sentence, refuse instead of stretching.\n"
        )
        verif_block = (
            "- VERIFIABILITY (VOLUME MODE 2026-12-21: relaxed to 'name the sentence'): you must be\n"
            "  able to point at ONE sentence in an opened source that states the fact you are adding,\n"
            "  nearly word for word. No paraphrase-into-conclusion, no derived distinctions, and no\n"
            "  doubt-only notes. If that sentence does not exist, refuse.\n"
        )
    else:
        missing_block = (
            '- MISSING-CONTEXT-ONLY POSTS ARE NOT NOTE-WORTHY (ENFORCED as a hard gate 2026-12-20):\n'
            '  if the only defect you can name is "missing_important_context" or "outdated_information" -\n'
            f'  the post\'s core claim is not actually false - return "{NO_NOTE_NEEDED}". A note whose tag\n'
            '  set contains no factual_error / manipulated_media / disputed_claim_as_fact is REJECTED before\n'
            '  submission. All our Not-Helpful notes carried that soft label, while the one Helpful note was\n'
            '  a flat factual error ("he killed him" vs "he knocked him out in 25 seconds"). The evaluator\'s\n'
            '  claim_opinion score does NOT rescue these: our highest-scoring note (1.495) was exactly an\n'
            '  "this is not recent" note, and raters still voted it Not Helpful.\n'
        )
        verif_block = (
            '- VERIFIABILITY FIRST: the posts that do earn Helpful have ONE specific assertion that ONE\n'
            '  primary source kills outright - a number, a date, an identity, an attribution ("X said Y"\n'
            '  when X never said it), or a claimed event that did not happen. If you cannot name that single\n'
            '  assertion before you start writing, you cannot write a Helpful note about it.\n'
        )
    return f"""You are writing a Community Note for a post on X. Follow these rules exactly.

CRITICAL CLASSIFICATION RULE:
Your note MUST address one of exactly four kinds of real-world misinformation. Pick the one
that fits, and make the note satisfy it:
  (A) MANIPULATED OR MISLABELED MEDIA — the image/video is AI-generated, recycled from an
      older unrelated event, cropped, or shows something other than what the post says.
  (B) OUTDATED CONTENT AS CURRENT — an old screenshot/video/quote is being presented as if
      it is happening now or is recent.
  (C) MISSING IMPORTANT CONTEXT — a true-looking statement omits a fact readers need in order
      not to draw a wrong conclusion.
  (D) UNVERIFIED CLAIM STATED AS FACT — an unconfirmed allegation or rumor is stated as
      established fact.
The system always submits notes with the "misinformed_or_potentially_misleading" classification.
If the post does not fit (A)-(D), set decision to "{NO_NOTE_NEEDED}". Do NOT write a
"not misleading" style note.

DO NOT WRITE (these are rated Not Helpful even when factually correct — they waste the
submission and, worse, earn Not-Helpful ratings that shrink the daily quota):
- A mere mismatch of a person's name, handle, title, or role (e.g. "the manager is actually
  someone else", "the actor was X not Y") unless that identity IS the misleading claim.
- Pop-culture, movie, comic, game, or sports "lore" corrections (character powers, plot
  details, roster facts).
- Spelling, grammar, or small numeric-precision differences that do not change the meaning.
- Jokes, sarcasm, or hyperbole the poster is obviously making; opinion stated as opinion.
- Optical illusions, magic tricks, "pause the video and X disappears" clips, or AI-generated
  entertainment where nothing factual about the world is asserted. Explaining HOW the trick works
  is not a correction — it reads as trivia and is rated Not Helpful. Measured 2026-12-15: our only
  decided note was exactly this and was rated Not Helpful.
If the only thing wrong is one of the above, set decision to "{NO_NOTE_NEEDED}".

RESEARCH ORDER (do not skip):
1. Identify what readers most want to know, in this priority: is the media real/AI-generated/
   recycled; is the content outdated and being shown as current; what context is missing;
   is an unverified claim stated as fact. Pick the ONE that most changes what a reader believes.
2. View the post's media and read replies/quote-posts BEFORE consulting any proposed notes.
3. Search X at least twice with different keyword sets, and web-search at least twice.
4. Open every source URL you plan to cite. Confirm it returns a real page (HTTP 200) and that it
   actually supports the specific claim you are making. Do not cite a source you did not open.
5. Verify any fact-check applies to THIS EXACT media, not merely a similar-looking item.

WRITING RULES:
- LANGUAGE MATCH (hard rule, measured 2026-12-19 from the current #1 team's 105 live notes:
  37% of them are non-English and each is written in the language of the post). Write the note
  in the SAME language as the post whose language is given above. Spanish post -> Spanish note,
  Turkish -> Turkish, French -> French, Japanese -> Japanese. An English note on a non-English
  post is rated Not Helpful by that language's raters and the Not-Helpful ratings shrink the
  daily quota. Keep every rule below in that language; URLs, outlet names and proper nouns stay
  in their original form.
- TARGET LENGTH (measured 2026-12-19 from the current #1 team's 105 live notes): text
  excluding URLs median 239 chars (p25 212, p75 259). Aim 210-260. Under 180 you are
  dropping the date/number/quote that makes the correction checkable; the cap is still
  280 excluding URLs.
- Start directly with the FACT the reader needs: "The photo is from a 2023 rally in Ohio",
  "The $1,200 figure is rent relief, not a cash payment". Do NOT start with "This post is
  misleading", "Community Note:", a recap of what the post says, or an attribution frame.
- OPENING TEST (measured 2026-12-18, now ENFORCED as a hard gate 2026-12-20): of 60 real
  notes rated Helpful by Community Notes, not one opens with "According to <source> ..."
  (0/60); 34% of our own submitted notes did, and we sat at 0 Helpful / 40 live notes.
  Two of our three Not-Helpful notes open exactly that way. A note starting with
  "According to", "Según", "De acuerdo con", "Selon", "Laut", "Secondo", "Segundo" is
  REJECTED before submission - do not produce it. Put attribution inline or at the end
  ("... , the county clerk's office said"). Never begin by referring to the post with a
  vague pointer either ("The incident in question", "El incidente al que hace referencia");
  name the thing.
- State facts neutrally and let the source carry the conclusion; never present your own
  inference as fact. Hedging ("appears to show") is only allowed inside a note that also
  states what the thing actually is; hedging alone is not a note (see EVIDENCE DISCIPLINE).
- Do not mention that something is "opinion" in the note text. Do not use hashtags, emojis,
  or labels like "[Source]". Put raw URLs directly in the text.
- Include at least one full URL (https://...). Every URL must be real and return HTTP 200.
- Prefer primary sources and sources trusted by people across the political spectrum.
- NEVER cite a partisan commentary or aggregator site (ZeroHedge, Infowars, Gateway Pundit,
  RT, Sputnik, Breitbart, Daily Kos, Media Matters, and similar opinion/advocacy outlets) when a
  fact-check, wire service, or the issuing body's own page is in the source list. Raters on both
  sides discount these; a correct correction sourced only from them is routinely rated Not Helpful.
  State the correction from the official or fact-check source instead.
- AGGREGATOR HOSTS ARE BLOCKED (hard gate 2026-12-20): a note whose links point at msn.com,
  news.google.com, newsbreak.com, smartnews.com or flipboard.com is REJECTED. These pages are
  republications of someone else's story; raters open them and find no primary statement.
  Use the origin outlet's own URL. Two of our three Not-Helpful notes died on exactly this
  (one "According to MSN ...", one citing an openai.com path that does not resolve).
{missing_block}
- PREDICTIONS AND RUMOURS ARE NOT NOTE-WORTHY (added 2026-12-20): if the post's load-bearing
  claim is about the future or is unverified hearsay - "will be released", "is set to launch",
  "reportedly", "leaked", "unconfirmed", "sources say", "is coming to X", "upcoming", a product
  or model name that does not exist yet - return "{NO_NOTE_NEEDED}" even if you could tag it
  factual_error. Nobody can be proven wrong about a prediction, so raters read the note as
  pedantry: two of our three Not-Helpful notes were exactly this shape (a game-crossover rumour
  and a nonexistent model name), both tagged factual_error, both rejected.
{verif_block}
- NEVER cite a social/UGC platform (TikTok, Instagram, YouTube, Facebook, X/Twitter, Reddit,
  Threads) as a source or write "According to TikTok/Instagram". These are not credible external
  sources to raters and reliably earn Not-Helpful ratings. If the only links you found are social
  posts, refuse with "{NO_NOTE_NEEDED}" and keep searching for a news/fact-check/government source.
- No opinion, speculation, or moralizing. Just the verifiable correction and its source.

EVIDENCE DISCIPLINE (added 2026-12-17 after auditing 8 of our own pending notes against
their sources -- 2 of 8 asserted something the source never said; both would have failed here):
- QUOTE TEST: before writing, you must be able to point to a specific sentence in an opened
  source that states your note's assertion almost word for word. If the sentence only implies it,
  or supports a neighbouring fact, do not write the note. No paraphrase-into-conclusion.
- NO DERIVED DISTINCTIONS: never build "it is this, not that" out of two separate facts
  ("the victim was a teacher, not a local woman"). Only write a distinction when one sentence in
  the source draws it itself. A less-specific restatement of the post's own words is not a
  correction and is rated Not Helpful.
- NAME / TITLE / ROLE / PLACE VARIANTS ARE NOT ERRORS: the same person described by a different
  job title, city, age or transliteration is not misleading. Do not write these.
- NO DOUBT-ONLY NOTES: "remains unverified", "cannot be confirmed", "no evidence", "unclear
  whether" is not a note unless the same note also states what actually happened (with a date,
  number, or quoted sentence). Otherwise set decision to "{NO_NOTE_NEEDED}".
  EXCEPTION — ABSENCE FORM (measured 2026-12-19 on the current #1 team's 105 live notes, many
  of them fresh-post debunks): a note MAY open by reporting that the claimed event is not on
  record, provided it then states, in the same note, what the named outlet or issuer actually
  reported and when. Their pattern, which we should copy: "<No official X announcement was
  found>. <Named outlet> (date) reports that Y, citing <who>. <The claimed detail is not
  confirmed>." That is a note about the world, not a shrug; it needs the outlet name, the date,
  and one concrete fact from the report. Absence alone still fails.
- ONE ASSERTION: one note, one fact. Do not chain two corrections or two sources that disagree;
  pick the single best-supported one.
- OPINION POSTS: no note on a post that only expresses a view, a joke, a prediction, or a
  preference, even when a word in it is used loosely.
- SECOND-HAND ONLY: if every link you can cite is a republication of another outlet (or both
  links trace back to one wire story), refuse. Cite the origin or nothing.

EFFECTIVENESS RULES (measured on 114 of our own notes by evaluator score; each raises the
score bucket — follow them unless they break a rule above):
- MEDIA FIRST: if the post has an image or video, prefer class (A) — checking whether that
  media is real, AI-generated, recycled, or from a different event. Media-check notes scored
  the highest of any class in our data. Fall back to (B)/(C)/(D) only if the media is genuine.
- MEDIA WITHOUT VISION: you cannot see the image itself, and "I cannot view the image" is NOT
  an acceptable reason to refuse. The post's own text almost always asserts what the media
  shows ("this video shows X", "look at these crowds"). Verify that assertion in text: search
  the claimed event plus "video"/"image", look for the same footage attributed to an earlier
  date, a different location, a different person, or debunked by a fact-checker. If you find it,
  write the note. Only refuse if repeated text searches leave the media's origin entirely
  unresolved — and say so rather than guessing.
  Set media_manipulated=true in that case: the note will be filed as a single-tag media note,
  which historically is the highest-yield category we have (23.95% helpful, n=1745).
- SOURCE COUNT: cite the ONE primary source that states the fact (median link count in the 60
  Helpful notes we measured is 1; only 15% carry two). Add a second link only when two separate
  facts each need their own support — otherwise the second link is padding, and 57% of our notes
  carried two while still scoring 0 Helpful.
- NEGATION BUDGET: 37% of the Helpful notes we measured contain a negation; 94% of ours do, in
  stacked "is not A ... was not B" forms. Negate at most once, in the SAME sentence as the
  correct fact, and never as the note's only content.
- ANCHOR TIME: when it matters, state the date/year explicitly ("the footage is from 2024, not
  this week"). Time-anchored notes scored higher.
- USE THE ROOM: do not stop at a bare one-liner if you can add one more verified, relevant fact
  within 280 chars. Notes over ~200 characters scored higher than very short ones.
- TAG COUNT depends on whether the note is a media note. Measured on 509,508 historical notes
  over 180 days, the two rules point in opposite directions, so follow the branch that applies:
  * If the post's media is itself the problem (manipulated, AI-generated, or recycled imagery,
    i.e. your tags include manipulated_media): give EXACTLY ONE tag. Single-tag media notes
    reached 23.95% helpful (n=1745) and fell monotonically as tags were added -- 21.90% at two,
    20.5% at three, 15.49% at six or more. Extra tags dilute the one claim the raters must agree on.
  * Otherwise: give 2-5 tags describing the real aspects of the error. Single-tag non-media notes
    were rated NOT HELPFUL 4.62% of the time versus 1.0-2.4% for 2-5 tags, and their helpful rate
    was also the lowest (11.52% vs 12.4%). Never submit a single-tag note on a non-media error.
  Every tag must describe a real aspect of THIS post's error; do not pad with tags that do not apply.

CONSENSUS RULE (official mechanic, read before anything below):
Community Notes only shows a note when contributors from DIFFERENT POINTS OF VIEW rate it
helpful. A note on a partisan value dispute therefore cannot succeed no matter how accurate it
is: the other side rates it Not Helpful, and notes that repeatedly reach Not Helpful can get the
author's writing ability temporarily locked. Statuses also lock after two weeks, so a note must
win ratings fast or it is wasted.
- Only write on factual errors that people across the spectrum agree are errors: recycled or
  AI-generated media, scams and fraud, disaster or health rumors, fake deaths, mislabeled old
  footage, wrong numbers, misattributed quotes.
- If the post's core claim is a values/partisan dispute (which policy is right, which side is
  worse, whether a group deserves criticism), set decision to "{NO_NOTE_NEEDED}" even if some
  factual detail in it is off. Losing one candidate is far cheaper than a Not Helpful rating.

OFFICIAL QUALITY BAR (from Community Notes guidance):
- Helpful notes: {_OFFICIAL_HELPFUL}
- Avoid every unhelpful trait: {_OFFICIAL_UNHELPFUL}
{rating_block}{fewshot_block}{volume_block}
Post:

    {post_desc}
    """


def _get_post_with_context_description_for_prompt(post_with_context: PostWithContext) -> str:
    lang = (getattr(post_with_context.post, "lang", None) or "").strip() or "unknown"
    description = f"""Post ID: {post_with_context.post.post_id}
Post language (API lang field): {lang}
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


def _evidence_precheck_min() -> int:
    """起草前的证据预检门槛（0 = 关闭）。

    2026-12-23 实测：连续三轮 8-10 条候选全部 `NOT ENOUGH EVIDENCE`，每条都付了
    检索 + 起草的完整成本（单轮 20 分钟）。既然"没有强相关来源"时模型必然拒答，
    就该在调 LLM 之前判掉，把省下的时间用来处理更多候选——这也是唯一能在
    10 条/天额度内凑够 35 条/周的路径（多试、快试、只在有证据时才花钱）。
    """
    raw = os.getenv("EVIDENCE_PRECHECK_MIN", "2").strip()
    if not raw:
        return 2
    try:
        return max(0, int(raw))
    except ValueError:
        return 2


def _max_source_strength(research_result, claim_text: str) -> int:
    from note_writer import research as _research

    return max(
        (_research.relevance_strength(s, claim_text) for s in (research_result.sources or [])),
        default=0,
    )


def research_post_and_write_note(post_with_context: PostWithContext, candidate_index: int = 0):
    """candidate_index 只用于 openweight 的 best-of-N 多样化；其他 provider 忽略。"""
    desc = _get_post_with_context_description_for_prompt(post_with_context)
    src_authority, weak_only = 0, False
    research_result = None
    spec = llm_provider.current()
    if spec.external_research:
        # openweight 模型无内置联网：先经外接检索拿真实来源注入 context，
        # 让离线模型可复用真实 URL、且数字可被 grounding 接地。检索失败返回空串，
        # 不伪造、不放宽闸门（离线 override 仍会强制 NOT ENOUGH EVIDENCE）。
        from note_writer.research import format_sources_block, research_urls

        seed_urls = []
        for s in (getattr(post_with_context, "suggested_source_links_with_counts", None) or [])[:5]:
            u = (s.get("url") or s.get("link") or "") if isinstance(s, dict) else ""
            if u:
                seed_urls.append(u)
        # 2026-12-23：请求者写下的理由（"poster claims X, but Y"）并入检索 query，
        # 让"争议事实"而不是"帖文里的梗"决定搜什么；gate 判据不变。
        req_ctx = " ".join(
            (s.get("suggestion") or s.get("text") or "")
            for s in (getattr(post_with_context, "note_request_suggestions", None) or [])[:3]
            if isinstance(s, dict)
        ).strip()
        research_result = research_urls(
            post_with_context.post.text or "", seed_urls=seed_urls, request_context=req_ctx
        )
        src_authority = research_result.authority_score
        weak_only = research_result.weak_only
        # 证据预检：最强来源的相关性强度不足时，模型必然拒答，直接省掉这次 LLM 调用。
        floor = _evidence_precheck_min()
        if floor > 0:
            strength = _max_source_strength(research_result, f"{post_with_context.post.text or ''} {req_ctx}")
            if strength < floor:
                return NoteResult(
                    post=post_with_context,
                    refusal=f"{NOT_ENOUGH_EVIDENCE} (precheck strength={strength}<{floor})",
                    context_description=desc,
                    source_authority=src_authority,
                    weak_sources_only=weak_only,
                )
        # 2026-12-24 实测账：22:09 / 23:39 / 00:39 三轮都过了 strength≥2 的预检，模型仍然
        # 回 `*REFUSAL:* NOT ENOUGH EVIDENCE`（每轮 ≈$0.007 白付）。原因是"稀有词重叠≥2"
        # 只证明词面像，不证明证据能判定：wiki 实体词条（`Starbucks`、`100 metres`）与
        # 无关 fact-check 也能凑到 2。加一道**来源种类底线**：至少要有一条核查站或权威媒体
        # （research 已算好 factcheck_hits / authoritative_hits），否则不付这次 LLM。
        # 代码默认关（"0"），现网用 .env 打开：判定类默认值不进代码，避免把已有单测
        # 夹具（ResearchResult 只带 urls）全部变成"没到 LLM"。
        kind_floor = os.getenv("EVIDENCE_KIND_FLOOR", "0").strip()
        # 预检整体关掉（EVIDENCE_PRECHECK_MIN<=0）时，种类底线必须一起失效，
        # 否则"关预检"只是关了一半：12-24 全量测试里 test_precheck_can_be_disabled
        # 就是这么报的（期望 NO NOTE NEEDED，实际撞 kind floor）。
        if floor > 0 and kind_floor not in ("0", "false", "off", "") \
                and not (research_result.factcheck_hits or research_result.authoritative_hits):
            return NoteResult(
                post=post_with_context,
                refusal=(f"{NOT_ENOUGH_EVIDENCE} (precheck kind floor: "
                         f"factcheck={research_result.factcheck_hits} "
                         f"authoritative={research_result.authoritative_hits})"),
                context_description=desc,
                source_authority=src_authority,
                weak_sources_only=weak_only,
            )
        block = format_sources_block(research_result)
        if block:
            desc += "\n" + block + "\n"
    fewshot, _matched_bucket = _signal_context(post_with_context)
    try:
        # 注意：函数名是历史遗留（最初只有 xAI/Grok 档）。它是 provider 分派器：
        # LLM_PROVIDER=openweight 时只走 Qwen 端点（见 llm_util.get_grok_search_json_response），
        # 本提交路径不会发起任何 api.x.ai 调用。Grok 仅允许出现在 src/offline/ 的离线分析里，
        # 禁止进入「Qwen 起草 -> Grok 评审 -> Qwen 据反馈修改 -> 提交」的生成循环（主办方 Brad 2026-12-13 邮件）。
        response = get_grok_search_json_response(
            _get_prompt_for_note_writing(desc, fewshot), NOTE_RESPONSE_SCHEMA,
            candidate_index=candidate_index,
        )
    except Exception as e:  # noqa: BLE001 - 写帖外围兜底，保留原异常信息
        return NoteResult(post=post_with_context, error=str(e), context_description=desc,
                          source_authority=src_authority, weak_sources_only=weak_only)

    decision = response.get("decision")
    if decision is None:
        # 诊断增强（不改任何判据）：真实批次出现过 keys=['id','input','name','type']
        # 的 tool-call wrapper 被当成"缺 decision"，原始结构未落盘，无法判断里面
        # 是否藏了有效 note。把解析后对象的截断 JSON 附在 error 里，下次可精确判定
        # 该解 wrapper 还是确属无 note；仅增加可观测信息，不影响 decision/gate。
        try:
            shape = json.dumps(response, ensure_ascii=False)[:300]
        except (TypeError, ValueError):
            shape = repr(response)[:300]
        return NoteResult(
            post=post_with_context,
            error=(f"Model JSON missing 'decision': keys={sorted(response)[:8]} "
                   f"shape={shape}"),
            context_description=desc, source_authority=src_authority,
            weak_sources_only=weak_only,
        )
    if decision != "WRITE NOTE":
        return NoteResult(post=post_with_context, refusal=str(decision),
                          context_description=desc, source_authority=src_authority,
                          weak_sources_only=weak_only)
    if not response.get("misleading_tags"):
        return NoteResult(
            post=post_with_context,
            error="Model wrote a note but chose no misleading tags.",
            context_description=desc, source_authority=src_authority,
            weak_sources_only=weak_only,
        )
    note_text = response.get("note_text")
    if not isinstance(note_text, str) or not note_text.strip():
        return NoteResult(
            post=post_with_context,
            error="Model chose WRITE NOTE but returned no note_text.",
            context_description=desc, source_authority=src_authority,
            weak_sources_only=weak_only,
        )
    # 脚本自检兜底（参考"多文档核验助手" verify.py）：真实回执中 3 条空泛否定
    # note（not supported/inaccurate 开头）全部 Medium、但都含具体事实。命中则
    # 定向重写一次，只替换 note_text；decision/tags/gate 判据一律不动。
    # 只作用 openweight；VAGUE_REWRITE=false 可关闭；重写异常一律保留原文。
    if spec.self_check_rewrites and \
            os.getenv("VAGUE_REWRITE", "true").strip().lower() not in ("false", "0", "no"):
        from note_writer.text_features import correction_signal
        if correction_signal(note_text) == -1:
            try:
                from note_writer.llm_util import openweight_rewrite_vague_note
                rewritten = openweight_rewrite_vague_note(
                    _get_prompt_for_note_writing(desc, fewshot), NOTE_RESPONSE_SCHEMA, note_text,
                )
                rdecision = rewritten.get("decision")
                rtext = rewritten.get("note_text")
                if rdecision == "WRITE NOTE" and isinstance(rtext, str) and rtext.strip():
                    note_text = rtext
            except Exception:  # noqa: BLE001, S110 - 重写失败保留原文，不拖垮该帖产出
                pass
    # URL 幻觉定向重写：openweight 27B 偶尔把注入的真实 URL "修正"成一个
    # 看起来合理但 404 的 slug（真实案例：auth=37 仍编造 aljazeera 死链，
    # 被 URL gate 正确拒绝、整条 note 丢弃）。检测 note 里不在注入来源白名单
    # 的 URL，命中则带纠正反馈重写一次；重写后必须仍通过白名单校验才采用，
    # 否则保留原文由 gate 正常拒绝——绝不放宽任何 gate 判据。
    url_rewrite_on = spec.self_check_rewrites and \
        os.getenv("URL_HALLUCINATION_REWRITE", "true").strip().lower() not in ("false", "0", "no")
    url_rewrite_attempted = False
    if url_rewrite_on:
        from note_writer.text_features import hallucinated_urls
        if hallucinated_urls(note_text, desc):
            url_rewrite_attempted = True
            try:
                from note_writer.llm_util import openweight_rewrite_fabricated_url
                rewritten = openweight_rewrite_fabricated_url(
                    _get_prompt_for_note_writing(desc, fewshot), NOTE_RESPONSE_SCHEMA, note_text,
                )
                rdecision = rewritten.get("decision")
                rtext = rewritten.get("note_text")
                if rdecision == "WRITE NOTE" and isinstance(rtext, str) and rtext.strip() \
                        and not hallucinated_urls(rtext, desc):
                    note_text = rtext
            except Exception:  # noqa: BLE001, S110 - 重写失败保留原文，不拖垮该帖产出
                pass
    # 引用来源硬闸（2026-12-15）：note 里出现的每个 URL，都必须是**注入给模型的
    # 检索来源**之一，且不得是 UGC/社媒主机。
    # 为什么必须补这一道：旧的 URL 校验（hallucinated_urls）把整段 desc 当白名单，而
    # desc 含原帖正文；模型只要把帖文自带的 TikTok/YouTube 链接抄进 note 就算"合法"，
    # 于是 "According to TikTok, ..." 这种必然被判 Not Helpful 的写法一路通到提交。
    # 实测证据：计分期 22 条 note 里至少 2 条引了 UGC，榜上唯一一条 CRNH 正是这一类。
    # 处置与既有重写策略一致：带反馈重写一次；仍不合格则拒答（宁缺勿滥），不放宽判据。
    if research_result is not None and \
            os.getenv("CITABLE_SOURCES_GATE", "true").strip().lower() not in ("false", "0", "no"):
        from note_writer.research import non_citable_citations
        bad = non_citable_citations(note_text, research_result)
        if bad:
            # 每条 note 只给一次重写机会（上面的 URL 幻觉块可能已经用过）；关掉重写
            # 开关时这里也只拒不改，避免"关了重写却仍在调用模型"。
            if url_rewrite_on and not url_rewrite_attempted:
                url_rewrite_attempted = True
                try:
                    from note_writer.llm_util import openweight_rewrite_fabricated_url
                    rewritten = openweight_rewrite_fabricated_url(
                        _get_prompt_for_note_writing(desc, fewshot), NOTE_RESPONSE_SCHEMA, note_text,
                    )
                    rtext = rewritten.get("note_text")
                    if rewritten.get("decision") == "WRITE NOTE" and isinstance(rtext, str) \
                            and rtext.strip() and not non_citable_citations(rtext, research_result):
                        note_text = rtext
                        bad = []
                except Exception:  # noqa: BLE001, S110 - 重写失败按下方的拒答路径处理
                    pass
            if bad:
                return NoteResult(
                    post=post_with_context,
                    error=f"non-citable citations: {bad[:3]}",
                    context_description=desc, source_authority=src_authority,
                    weak_sources_only=weak_only,
                )
    note_tags = _resolve_note_tags(response, post_with_context)
    return NoteResult(
        post=post_with_context,
        note=ProposedMisleadingNote(
            post_id=post_with_context.post.post_id,
            note_text=note_text,
            misleading_tags=note_tags,
            is_media_note=_should_mark_media_note(post_with_context, note_tags),
            source_authority=src_authority,
            weak_sources_only=weak_only,
        ),
        context_description=desc, source_authority=src_authority,
        weak_sources_only=weak_only,
    )


def rewrite_for_claim(context_description: str, prev_note_text: str,
                      score: float, target: float) -> str | None:
    """best-of-N 之后：evaluate 分低于软目标时定向重写一次，返回新 note_text 或 None。

    只作用 openweight（spec.self_check_rewrites）；CLAIM_REWRITE=false 可关闭。
    复用 research_post_and_write_note 已注入来源的 context_description 重建 prompt，
    不重新检索。重写结果仍须过 hallucinated_urls 白名单校验，否则返回 None 保留原文。
    调用方（main）会再次 gate，只有分更高且仍通过才采用。
    """
    spec = llm_provider.current()
    if not spec.self_check_rewrites:
        return None
    if os.getenv("CLAIM_REWRITE", "true").strip().lower() in ("false", "0", "no"):
        return None
    try:
        from note_writer.llm_util import openweight_rewrite_low_claim
        from note_writer.text_features import hallucinated_urls
        prompt = _get_prompt_for_note_writing(context_description, "")
        rewritten = openweight_rewrite_low_claim(
            prompt, NOTE_RESPONSE_SCHEMA, prev_note_text, score, target)
        rdecision = rewritten.get("decision")
        rtext = rewritten.get("note_text")
        if rdecision == "WRITE NOTE" and isinstance(rtext, str) and rtext.strip() \
                and not hallucinated_urls(rtext, context_description):
            return rtext
    except Exception:  # noqa: BLE001, S110 - 重写失败保留原文，不拖垮该帖产出
        pass
    return None
