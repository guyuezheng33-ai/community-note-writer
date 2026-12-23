"""外接检索层（openweight 支线）：为无内置联网的模型提供真实来源 URL。

为什么需要：openweight 模型（Qwen3-30B-A3B）无 web_search / x_search 工具，
若直接沿用离线 prompt，只能复用 post 自带链接，覆盖面会明显低于 xAI 路径。
本层在**写注之前**检索并把真实 URL 作为 "Source links" 注入 prompt；模型只被允许
复用这些 URL，不允许自行编造。检索失败 / 空结果一律返回空列表并标注原因，
不伪造来源、不放宽 grounding 闸门。

来源（2026-11-29 重新设计，证据 _acceptance_20261129/）：
- 主来源（2026-12-01 P0）：结构化多通道——Bing News RSS + 核查站站内检索，
  每条来源必须过 query 相关性校验；通用 HTML 搜索在当前出口不可靠，仅保留为
  健康时启用的附加通道。
- 兜底：X API recent search（经 xurl）——但实测该账号 tier 只能返回 x.com 站内推文，
  故过滤掉站内链接，不作为权威来源。
- 检索返回的是候选来源，仍需 gate.verify_urls 做 HTTP 200（admission）校验，
  本层不做"可信度背书"。
- 该层只在 LLM_PROVIDER=openweight 时启用；其他 provider 行为完全不变。
"""
import base64
import html
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import lru_cache
from urllib.parse import quote, unquote, urlparse


@dataclass(frozen=True)
class SourceItem:
    """一条真实检索结果：URL 原样保留，标题/摘要只在检索实际返回时才填。"""

    url: str
    title: str = ""
    snippet: str = ""


@dataclass
class ResearchResult:
    urls: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    reason: str = ""
    available: bool = False
    sources: list[SourceItem] = field(default_factory=list)
    # 可观测统计（不影响 gate）：2026-11-30 真实回执显示 High 全部来自核查站/
    # 权威媒体，Medium 多为 wiki/个人站。这里只把"来源质量"作为候选排序的
    # 次级键与诊断字段，不剔除来源、不放宽任何判据。
    factcheck_hits: int = 0
    authoritative_hits: int = 0
    weak_only: bool = False
    # Task-API engines (Harnyx) return a synthesised, cited answer. 2026-12-23
    # probe: 11 citations + refusal, because only bare URLs reached the prompt.
    # The brief is context (not a citable source); URLs are still gate-checked.
    brief: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.urls)

    @property
    def authority_score(self) -> int:
        """来源质量分：核查站计 2、权威媒体计 1，其他 0。仅排序/诊断用。"""
        return self.factcheck_hits * 2 + self.authoritative_hits


def _clean_text(raw: str) -> str:
    """把检索返回的 HTML 片段还原成纯文本，去标签、解实体、压空白。"""
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw or "", flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


_URL_RE = re.compile(
    r"https?://(?:[^\s\]\)>\"'()]|\([^\s\]\)>\"'()]*\))+", re.IGNORECASE
)
_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "this", "that", "these", "those",
    "of", "to", "in", "on", "for", "with", "and", "or", "but", "if", "from", "by",
    "it", "its", "at", "as", "be", "been", "have", "has", "had", "do", "does", "did",
    # 纯修辞/强调词：对检索无信息量，且会挤占专有名词位置。
    "exclusive", "breaking", "urgent", "just", "now", "really", "very", "today",
    # 2026-12-15：全大写帖走"每段前两个实词"通道后，助动词/方位词会顶掉真正
    # 的主体+动作（实测 "FED WILL"、"INTO MARKETS"），这里补进虚词表。
    "will", "would", "can", "could", "may", "might", "must", "shall", "should",
    "into", "onto", "than", "then", "there", "here", "about", "over", "under",
    "before", "after", "during", "while", "also", "more", "most", "some", "any",
    "he", "she", "they", "we", "you", "i", "his", "her", "their", "our", "your",
    "my", "me", "us", "them", "him", "who", "what", "when", "where", "why", "how",
    # 撇号所有格被切出来的残片（"DECEMBER'S" -> "DECEMBER", "S"）
    "s", "t", "re", "ve", "ll", "d",
    # 2026-12-15：连词/副词/不定代词不是主张锚点，实测 "because/anything/see"
    # 挤掉了 "black/guy" 这类真正的主体词。
    "because", "since", "though", "although", "whether", "however", "therefore",
    "instead", "anything", "something", "everything", "nothing", "someone",
    "anyone", "everyone", "actually", "basically", "literally", "probably",
    "maybe", "already", "still", "yet", "even", "ever", "never", "always",
    "often", "sometimes", "again", "both", "each", "other", "another", "only",
    "much", "many", "lot", "lots", "own", "same", "such", "see", "seen",
}

# 2026-12-23 18:0x 实测 bug：波斯文帖「فیلم، برخاستن ... https://t.co/i5qbcxqRmd」
# 走拉丁词抽取，只抽出 {"https","i5qbcxqrmd"} 两个词，检索就此报废
# （reason: web_search empty (health=wikifacts:empty_results)）。两处修：
# 1) 抽词前先剥链接，并把 URL 碎片词拉黑；2) 非拉丁脚本走整句片段兜底。
_URL_WORDS = {"http", "https", "www", "tco", "pic", "twitter", "amp", "utm"}
_SCRIPT_RE = re.compile(
    r"[\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f]"
)


def _script_phrase(text: str) -> list[str]:
    """非拉丁帖的兜底 query：取"CJK/脚本字符最多、长度最长"的句段截前 40 字。

    不做分词、不翻译——检索仍交给真实通道；这里只保证 query 不是 URL 碎片。
    """
    if _CJK_RE.search(text):
        p = _cjk_phrase(text)
        return [p] if p else []
    if not _SCRIPT_RE.search(text):
        return []
    segs = [s.strip(" \t#@\"'“”") for s in re.split(r"[。、．.！？!?،؛\n…]+", text)]
    segs = [s for s in segs if len(s) >= 6]
    if not segs:
        return []
    best = max(segs, key=lambda s: (len(_SCRIPT_RE.findall(s)), len(s)))
    return [" ".join(best.split())[:40]]


def _fold_latin(text: str) -> str:
    """把带变音符号的拉丁字母折成 ASCII 基字母（ú→u、á→a、ñ→n、ç→c）。

    2026-12-23 真实 feed 证据：西语帖 `No es que Chile sea el único país de
    Latinoamérica con agua potable` 经旧 `[A-Za-z]…` 抽词后变成
    `el nico … Latinoam rica`——`único` 被砍成 `nico`、`Latinoamérica` 被劈成
    `Latinoam` + `rica`，检索词已经不是帖里的词，命中率必然为 0。
    只折拉丁变音（NFKD + 去组合符），不碰其它脚本：阿拉伯/波斯/天城文的附加符
    如果一并剥掉会改变词形，那些语言仍走 _script_phrase 整句检索。
    """
    if not text:
        return ""
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(ch)
    )


def build_queries(post_text: str, max_queries: int = 2) -> list[str]:
    """从帖文抽关键词作为检索 query（确定性，无模型参与）。

    2026-11-29 本轮实测：该账号的 X recent search 对**单词** query 返回 200
    且有真实数据，对**多词** query（`hello world` / `floods spain`）返回
    401 Unauthorized（证据：_acceptance_20261129/recent_query_scope.txt）。
    因此每条 query 只放一个高信息词，逐条检索，不再把多个词拼成一条。
    """
    text = strip_links_and_handles(post_text or "")
    words = [
        w.lower()
        for w in re.findall(r"[A-Za-z][A-Za-z'-]{3,}", _fold_latin(text))
        if w.lower() not in _STOPWORDS and w.lower() not in _URL_WORDS
    ]
    if not words:
        return _script_phrase(text)
    freq: dict[str, int] = {}
    for w in words:
        freq[w] = freq.get(w, 0) + 1
    ranked = sorted(freq, key=lambda w: (-freq[w], w))
    return ranked[:max_queries]


_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def _cjk_phrase(post_text: str, max_chars: int = 24) -> str:
    """从非拉丁帖里取一句可用作检索的片段（2026-12-23 新增）。

    日/中/韩文本没有词边界，build_queries 的拉丁字母正则抽不到任何词，整帖被判
    "no query terms" 直接 0 来源。这里只做最小可用：剥链接与 @句柄，按句读切分，
    取第一段长度 >=6 的片段截前 24 字。不做分词、不翻译，检索仍由真实通道执行。
    """
    text = strip_links_and_handles(post_text or "")
    if not _CJK_RE.search(text):
        return ""
    segs = [s.strip(" \t#@\"'“”") for s in re.split(r"[。、．.！？!?\n…]+", text)]
    segs = [s for s in segs if len(s) >= 6]
    if not segs:
        return ""
    # 取"CJK 字符最多、长度最长"的那一段：日文里 12月22日 这种纯日期片段虽然
    # 也满足长度，但作为 query 毫无检索价值，实体名通常在更长的句段里。
    best = max(segs, key=lambda s: (len(_CJK_RE.findall(s)), len(s)))
    return best[:max_chars]

def _cjk_dominant(post_text: str, ratio: float = 0.5) -> bool:
    """CJK 字符数占非空白字符比例是否过半（决定是否弃用拉丁词 query）。"""
    text = re.sub(r"https?://\S+", " ", post_text or "")
    cjk = len(_CJK_RE.findall(text))
    visible = len(re.sub(r"\s+", "", text))
    if visible < 6:
        return False
    return cjk / visible >= ratio


def parse_search_urls(payload: dict) -> list[str]:
    """从 X recent search 响应中抽真实 URL；只取 data[].text 里的原样链接。"""
    urls: list[str] = []
    for item in (payload or {}).get("data", []) or []:
        text = item.get("text", "") or ""
        for url in _URL_RE.findall(text):
            if url not in urls:
                urls.append(url)
    return urls


# X 站内域名：实测该账号 recent search 只能返回这些链接，无法支撑权威纠错，
# 不作为可引用来源（不是判据放宽，是来源质量过滤）。
_SITE_INTERNAL = ("x.com", "twitter.com", "t.co")

# 权威来源分级（2026-11-30 真实 evaluator 回执驱动）：
# 17 条 note 中 6 条 ClaimOpinion High 全部来自专业核查站或权威媒体
# （snopes / leadstories / news.meaww / independent / history / gulf-insider /
# iranwire），而 11 条 Medium 几乎无核查站、多为维基/个人站/官方自述。
# 这里只做"召回后排序"——把已核实的权威域名排到注入块前面，让模型优先
# 引用；不过滤、不伪造、不放宽 gate 的逐条 HTTP 200 判据。
_FACTCHECK_HOSTS = (
    "snopes.com", "leadstories.com", "politifact.com", "factcheck.org",
    "reuters.com/fact-check", "apnews.com/article/fact-check",
    "news.meaww.com/fact-check", "fullfact.org", "factually.co",
    "healthfeedback.org", "climatefeedback.org",
    # 2026-11-30 二次扩展：国际事实核查网络成员，均为主流独立核查站。
    # 只影响召回排序与诊断统计，gate 判据零改动。
    "factcheck.afp.com", "africacheck.org", "maldita.es", "pagina12.com.ar/chequeado",
    "checkyourfact.com", "theferrett.org", "verifiable.media",
)
_AUTHORITATIVE_HOSTS = (
    "reuters.com", "apnews.com", "bbc.com", "bbc.co.uk", "independent.co.uk",
    "the-independent.com", "history.com", "npr.org", "nytimes.com",
    "washingtonpost.com", "theguardian.com", "wsj.com", "cnn.com",
    "iranwire.com", "gulf-insider.com", "middleeasteye.net", "aljazeera.com",
    # 官方一手来源（2026-12-15 新增）：政策/数字类谣言最硬的证据是发布方原文，
    # 实测纽约联储 operational details 页面直接给出"约 100 亿储备管理购债"，
    # 而二手财经媒体只能给模糊表述。只影响排序（rank=1），不剔除任何来源。
    "federalreserve.gov", "newyorkfed.org", "stlouisfed.org", "treasury.gov",
    "bls.gov", "bea.gov", "sec.gov", "census.gov", "cdc.gov", "nih.gov",
    "fda.gov", "who.int", "congress.gov", "whitehouse.gov", "state.gov",
    "justice.gov", "dhs.gov", "uscis.gov", "ssa.gov", "imf.org", "oecd.org",
    "ecb.europa.eu", "europa.eu", "gov.uk", "canada.ca", "nasa.gov", "noaa.gov",
    # wikipedia / britannica 是背景百科，真实回执里对应 Medium 而非 High，
    # 不列入优先组（仍会被引用，只是排序靠后）。
)


def source_rank(item: str | SourceItem) -> int:
    """来源排序键：专业核查站 > 权威媒体/官方一手 > 其他 > 党争评论站。仅排序，不剔除。

    2026-12-15 新增第 4 档：Fed 帖修好检索后，来源列表里同时有 Snopes 专条、
    federalreserve.gov 官方页和 ZeroHedge，模型却挑了 ZeroHedge（因为它的摘要
    最贴帖文措辞）。CN 评分者对党争评论站是打折的，所以把它们排到"其他"之后。
    """
    url = item.url if isinstance(item, SourceItem) else item
    low = (url or "").lower()
    for h in _FACTCHECK_HOSTS:
        if h in low:
            return 0
    try:
        host = (urlparse(url).netloc or "").lower()
    except ValueError:
        return 2
    for h in _AUTHORITATIVE_HOSTS:
        if host == h or host.endswith("." + h):
            return 1
    for h in _OPINION_HOSTS:
        if host == h or host.endswith("." + h):
            return 3
    return 2


_OPINION_HOSTS = (
    # 党争倾向/鼓吹型站点：不是"假新闻"，但在 CN 里双方评分者都打折，
    # 有核查站或官方原文可用时不应作为唯一或首选来源。
    "zerohedge.com", "infowars.com", "thegatewaypundit.com", "breitbart.com",
    "rt.com", "sputniknews.com", "naturalnews.com", "dailykos.com",
    "mediamatters.org", "palmerreport.com", "occupydemocrats.com", "beforeitsnews.com",
)


def _unknown_domain(item: str | SourceItem) -> int:
    """1 = 该域从未被 CN 社区作为来源用过 >=20 次（全量域表未收录）或被闭环降权。

    2026-12-05 改造一：12-04 提交里 trustamai / antigravityban / diplomacyandlaw 都是
    未收录域，且其中 2 帖的全部候选只引用了这类域，排序层无从挑选。这里在注入给模型的
    来源列表里把已收录域排到同组未收录域前面。只排序、不剔除（注入集合不变）；
    RESEARCH_KNOWN_DOMAIN_FIRST=false 关闭；域表缺失时不生效（全部视为同组）。
    """
    if os.getenv("RESEARCH_KNOWN_DOMAIN_FIRST", "true").strip().lower() in ("false", "0", "no"):
        return 0
    from note_writer import domain_prior as dprior

    cfg = dprior.config()
    if not cfg.table_loaded:
        return 0
    url = item.url if isinstance(item, SourceItem) else item
    return int(dprior.url_prior(url, cfg).source != "table")


def rank_sources(sources: list[SourceItem]) -> list[SourceItem]:
    """稳定排序：核查站 > 权威媒体 > 其他；同组内已收录域 > 未收录域；再保持检索原始顺序。"""
    return sorted(sources, key=lambda s: (source_rank(s), _unknown_domain(s)))


_SOCIAL_HOSTS = (
    # 2026-12-15 实测教训：唯一一条被判 Not Helpful 的 note 用的是
    # "According to TikTok ... According to Instagram"，两个来源都是 UGC 平台。
    # 之前 source_rank 只把它们排到末位、并不剔除，模型照样抄进 note。
    # CN 评分者对"拿社媒当权威来源"是零容忍的，所以这里改成硬剔除：
    # 剥离后若无来源，weak_only 自然为 True，走既有拒答路径（宁缺勿滥）。
    "tiktok.com", "instagram.com", "facebook.com", "fb.com", "fb.watch",
    "youtube.com", "youtu.be", "threads.net", "threads.com", "reddit.com",
    "pinterest.com", "tumblr.com", "snapchat.com", "twitch.tv", "imgur.com",
    "telegram.me", "t.me", "whatsapp.com", "linkedin.com", "discord.gg",
    "x.com", "twitter.com",
)


# 2026-12-23：词典/翻译/搜索门户主机。实测把 "autistic"/"find"/"so" 这类单词
# query 丢给 bing，回来的就是这些页面，模型在 6k token 的 prompt 里只能看到
# 「autistic 是什么意思」，于是正确地拒答 NOT ENOUGH EVIDENCE。它们永远不可能
# 核验任何事实主张，硬剔除；剔除后若无来源，weak_only 自然为 True，走既有拒答。
_JUNK_HOSTS = (
    "iciba.com", "koolearn.com", "dict.cn", "youdao.com", "bing.com",
    "so.com", "so.qq.com", "baidu.com", "sogou.com", "translate.google",
    "merriam-webster.com", "dictionary.com", "thesaurus.com", "collinsdictionary.com",
    "vocabulary.com", "wordreference.com", "ldoceonline.com", "oxfordlearnersdictionaries.com",
    # 编程教程站：实测"find"这类词会把它们召回到事实核查 prompt 里，永不可能核验事实。
    "runoob.com", "w3schools.com", "tutorialspoint.com", "geeksforgeeks.org", "javatpoint.com",
)


def is_junk_source(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return True
    host = (parsed.netloc or "").lower()
    if not host:
        return True
    # bing.com/dict 这类"搜索引擎内的词典/搜索页"也要挡掉，保留其新闻结果。
    if host.endswith("bing.com") and ("/dict/" in parsed.path or "/search" in parsed.path):
        return True
    if host.endswith("so.com") and parsed.path in ("", "/"):
        return True
    return any(host == h or host.endswith("." + h) for h in _JUNK_HOSTS)


def drop_junk_sources(sources: list[SourceItem]) -> list[SourceItem]:
    return [s for s in sources if not is_junk_source(s.url)]


def url_is_social(url: str) -> bool:
    """判断 URL 主机是否社媒/UGC（seed 链接预检复用）。"""
    try:
        host = (urlparse(url).netloc or "").lower()
    except ValueError:
        return True
    return any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS)


def drop_social_sources(sources: list[SourceItem]) -> list[SourceItem]:
    """剔除 UGC/社媒主机，只留可当外部可信来源引用的站点。

    与 source_rank 的区别：source_rank 只排序，本函数**直接移除**。
    判据零放宽（gate 仍逐条 HTTP 200），只是不再把社媒当来源喂给模型。
    """
    kept: list[SourceItem] = []
    for s in sources:
        try:
            host = (urlparse(s.url).netloc or "").lower()
        except ValueError:
            continue
        if not host:
            # 无主机名的链接不可能是可核验来源
            continue
        if any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
            continue
        kept.append(s)
    return kept


def source_quality_counts(sources: list[SourceItem]) -> tuple[int, int, bool]:
    """统计核查站/权威媒体命中数，并判断是否全为弱来源。

    弱来源定义：无任何核查站或权威媒体命中（wiki/个人站/官方自述/x.com 等）。
    仅用于诊断与候选排序次级键，不剔除、不放宽 gate。
    """
    fc = sum(1 for s in sources if source_rank(s) == 0)
    auth = sum(1 for s in sources if source_rank(s) == 1)
    return fc, auth, (fc == 0 and auth == 0 and bool(sources))


def _match_url(url: str) -> str:
    """白名单比对用的规范形：去协议、去 query/hash、去尾斜杠、小写。"""
    u = (url or "").strip()
    low = u.lower()
    for p in ("https://", "http://"):
        if low.startswith(p):
            u = u[len(p):]
            break
    u = u.split("#", 1)[0].split("?", 1)[0]
    return u.rstrip("/").lower()


def citable_url_set(result: "ResearchResult") -> set:
    """note 里允许引用的 URL 白名单 = 实际注入给模型的检索来源。

    2026-12-15 修正的关键点：旧的白名单是**整段 desc**，而 desc 含原帖正文。
    于是「把帖文自带的 TikTok 链接抄进 note」会被判为合法引用，绕过了
    drop_social_sources。帖文自带链接是谣言载体本身，不是证据，绝不能当来源。
    """
    return {_match_url(s.url) for s in (getattr(result, "sources", None) or []) if s.url}


def non_citable_citations(note_text: str, result: "ResearchResult") -> list:
    """返回 note 中被引用、但不可作为来源的 URL（空列表=合格）。

    两类不可引用：
      1. 不在注入来源白名单内 —— 包括从原帖正文抄来的链接、模型改写过 slug 的死链；
      2. 命中 UGC/社媒主机 —— 即使被注入过也不许当权威来源引用
         （drop_social_sources 已剔除，这里做下游兜底）。
    只做判定，不做改写；改写/拒答由 write_note 决定。
    """
    allowed = citable_url_set(result)
    bad = []
    for url in _URL_RE.findall(note_text or ""):
        if _match_url(url) not in allowed:
            bad.append(url)
            continue
        try:
            host = (urlparse(url).netloc or "").lower()
        except ValueError:
            bad.append(url)
            continue
        if any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
            bad.append(url)
    return bad


def site_probe_query(web_query: str) -> str:
    """site: 限定召回 query（只做增量补充）。2026-11-30 真实实验显示
    '+ fact check' 有 2/5 返回空，site 限定可再补一路核查站来源。
    """
    return f"site:snopes.com OR site:politifact.com OR site:factcheck.org {web_query}"


def official_probe_query(web_query: str) -> str:
    """site: 限定官方一手来源（2026-12-15 新增）。

    动机：Fed 帖的可核查主张是"明天注入 42 亿/224 亿支持包"，只有发布方原文
    （纽约联储 operational details）能给出精确数字与口径（"储备管理"而非 QE）。
    通用检索只召回盘前行情页，导致模型无来源支撑→正确拒答，但整条高质量帖被放弃。
    与 site_probe_query 同样是**只增不减**的增量通道，命中后仍要过 HTTP 200 预检
    与 gate 逐条校验，判据零放宽。
    """
    return (f"site:federalreserve.gov OR site:newyorkfed.org OR site:treasury.gov "
            f"OR site:gov {web_query}")


_RARE_TOKEN_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9]{5,}"
    r"|\d[\d,]{1,}(?:\.\d+)?\s*(?:%|percent|billion|million|trillion)?"
)


def rare_tokens(text: str, limit: int = 14) -> list[str]:
    """抽出"够长/够具体"的词与数字，用来判断来源是否真的在讲同一件事。

    2026-12-23 实测动因：`is_relevant` 只要命中**任意** query 词就放行，于是
    「video / fact / fake / check」这类泛词让 leadstories 上任何一条 hoax-alert
    都过关——同一帖的来源块里同时出现"Lavrov 假照片""Costco 卖女用安全套"，
    与本帖毫无关系，模型据此只能拒答或错引。这里改用稀有词的**重叠数量**打分，
    数字（$308 / 4.2 billion / 2026）按双倍权重计，因为它最不可能巧合重叠。
    """
    out: list[str] = []
    for m in _RARE_TOKEN_RE.findall(text or ""):
        key = m.lower().strip()
        if key in _STOPWORDS or key in out:
            continue
        out.append(key)
        if len(out) >= limit:
            break
    return out


def _is_numeric_token(token: str) -> bool:
    return bool(re.match(r"\d", token))


def _claim_has_signal(claim: str, min_words: int = 3) -> bool:
    """claim 是否有足够内容词可以判相关性。

    帖面文案常常只有 `lmfao look at this` / `😭😭` / 一个链接；对这种文本做
    "零重叠即删"会把检索到的正确来源全剪掉。内容词不足时干脆不剪，把判断留给
    EVIDENCE_PRECHECK_MIN（它在拿到来源后按 claim 再判一次）。
    """
    words = {
        w for w in re.findall(r"[a-z][a-z'-]{3,}", _fold_latin(claim or "").lower())
        if w not in _STOPWORDS
    }
    return len(words) >= min_words


def prune_irrelevant(sources: list["SourceItem"], claim: str,
                     fallback: int = 0) -> tuple[list["SourceItem"], str]:
    """剪掉与主张零重叠的来源，返回 (新表, 说明)。

    为什么整表剪：2026-12-23 18:09 那轮 3 条候选全部 `precheck strength=0<1` 被拒，
    但每次仍然把整表（含 factcheck.org 搜出来的无关文章）塞进 prompt，并触发
    page_excerpt 去抓这些无关页面。零重叠来源对判定没有贡献，只会花钱和带偏模型。

    全表 strength 都 0 时**返回空表**（2026-12-23 21:5x 实测：西语"智利供水"帖的
    factcheck 兜底返回的是 `fact check fake tmz picture shows jd vance…`、
    `…ukrainian mercenaries…` 这类与帖无关的 Lead Stories 文章，max_strength=0）。
    旧行为"留最强 3 条"等于把垃圾喂给模型：一旦某条垃圾恰好撞上一个共同词就能
    凑出 strength 1-2，模型会拿无关 fact-check 当依据——这正是 CRH 杀手。
    空表交给 EVIDENCE_PRECHECK_MIN 判死，成本是 0，且不产生错依据。
    """
    if not sources:
        return [], ""
    scored = [(relevance_strength(s, claim), s) for s in sources]
    keep = [s for sc, s in scored if sc > 0]
    if keep:
        dropped = len(sources) - len(keep)
        return keep, (f"relevance_drop {dropped}" if dropped else "")
    if fallback > 0:
        top = [s for _, s in sorted(scored, key=lambda t: -t[0])[:fallback]]
        return top, f"relevance_fallback {len(top)}/{len(sources)}"
    return [], f"relevance_zero_all {len(sources)}"


def relevance_strength(source: "SourceItem", claim: str) -> int:
    """来源与主张的稀有词重叠强度（URL slug + 标题 + 摘要都算，数字权重 2）。"""
    tokens = rare_tokens(claim)
    if not tokens:
        return 0
    hay = f"{source.title} {source.snippet} {source.url}".lower().replace("-", " ").replace("_", " ")
    score = 0
    for t in tokens:
        if t.replace("-", " ") in hay:
            score += 2 if _is_numeric_token(t) else 1
    return score


def is_external_source(url: str) -> bool:
    """是否是可引用的外部网页来源（过滤 X 站内短链/推文）。"""
    try:
        host = (urlparse(url).netloc or "").lower()
    except ValueError:
        return False
    return bool(host) and not any(
        host == d or host.endswith("." + d) for d in _SITE_INTERNAL
    )


_NUM_WORDS = (
    "trillionaire", "billionaire", "millionaire", "trillion", "billion", "million",
    "thousand", "hundred", "eight", "seven", "six", "five", "four", "three", "two",
    "one", "twice", "times",
)
# 强调词/修辞词：不是可核查主张，进 query 只会把检索带偏（实测 step/wikihow 噪声）。
_EMPHASIS = {
    "breaking", "new", "just", "exclusive", "urgent", "watch", "video", "today",
    "how", "become", "step", "get", "repeat", "said", "says", "goes", "going",
} | set(_NUM_WORDS)


_MAGNITUDES = (
    (1_000_000_000_000, "trillion"),
    (1_000_000_000, "billion"),
    (1_000_000, "million"),
    (1_000, "thousand"),
)


def normalize_numbers(text: str) -> str:
    """把 4,200,000,000.00 / 1000000000 归一成 "4.2 billion"。

    2026-12-15 实测教训：Fed 帖原文是 "$4,200,000,000.00 INTO THE MARKETS
    TOMORROW"，旧 query 抽词正则只认字母开头，数字被整段丢掉，最终 query 变成
    "INTO MARKETS TOMORROW AM ET BEFORE T SUPPORT PACKAGE FED"——全是泛词，
    DDG 只召回一堆盘前行情页，模型因来源不支持而拒答。而帖子里唯一的强锚点
    其实就是这个数。新闻写作习惯是 "4.2 billion"，按这个形态检索命中率高得多。
    """
    def repl(m: re.Match) -> str:
        raw = m.group(0)
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            return raw
        # 年份不是量级：2025 曾被归一成 "2 thousand"，把 query 的第一锚点毁掉。
        if "," not in raw and "." not in raw and 1900 <= value <= 2099:
            return raw
        for scale, name in _MAGNITUDES:
            if value >= scale:
                scaled = f"{value / scale:.1f}".rstrip("0").rstrip(".")
                return f"{scaled} {name}"
        return raw

    return re.sub(r"\b\d[\d,]*(?:\.\d+)?\b", repl, text or "")


def _is_all_caps(text: str, threshold: float = 0.6) -> bool:
    """帖文是否以全大写书写。

    全大写时"大写字母=专有名词"这个信号失效（整句都会被匹配成实体块），
    必须降级为按词的独特性排序，否则 query 会被一个超长实体串占满。
    """
    letters = [c for c in (text or "") if c.isalpha()]
    if len(letters) < 20:
        return False
    return sum(1 for c in letters if c.isupper()) / len(letters) >= threshold


_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\bt\.co/\S+", re.IGNORECASE)
_CONTRACTION_RE = re.compile(r"(?i)(?:n['’]t|['’](?:s|re|ve|ll|d|m))\b")


def strip_links_and_handles(text: str) -> str:
    """去掉 URL / @提及 / #号，保留话题词正文。

    2026-12-15 实测：帖文尾部常带 `https://t.co/WFUFElLcAC`，旧实现把
    "https"、"t"、"co" 和短码本体当成实词塞进 query（"…man doesn see https guy"），
    Bing News 直接返回 0 条，模型只能报 NOT ENOUGH EVIDENCE。
    """
    out = _URL_RE.sub(" ", text or "")
    out = re.sub(r"[@#](?=\w)", " ", out)
    return re.sub(r"\s+", " ", out).strip()


def build_web_query(post_text: str, words: list[str] | None = None, max_words: int = 10) -> str:
    """主张优先的 web query：数字短语 → 引号断言 → 专有名词 → 词频兜底。

    2026-11-30 真机诊断：旧实现用词频+专有名词，"How to become a trillionaire"
    被抽成 "becomes contracts dependent government lucrative"，检索返回 step.com
    和 wikihow 建楼梯页；MS "eight people walk again" 被抽成 "MS Multiple
    Sclerosis"，只返回通用复发页面。两者都因来源不支持纠错而拒答。
    这里把最独特的可核查主张（数字/量级短语、直接引语）放到 query 最前面。

    2026-12-15 修正：①数字先归一成 "4.2 billion" 再入 query（旧正则把数字整段
    丢掉，导致强锚点丢失）；②全大写帖不再走"大写=专有名词"分支，改按词独特性；
    ③先剥 URL/短码再抽词（旧实现把 t.co 短码与 https 当关键词）；④收缩词还原
    （doesn’t → does）；⑤单个首字母大写词降到骨架之后（句首 Love/Wrote 曾抢占前位）。
    """
    text = normalize_numbers(strip_links_and_handles(post_text or ""))
    text = _CONTRACTION_RE.sub("", text)
    all_caps = _is_all_caps(post_text)
    ordered: list[str] = []
    seen: set[str] = set()

    def add(phrase: str, allow_num: bool = False) -> None:
        # 允许数字（含小数）开头的 token：金额/数量本身就是可核查主张。
        for word in re.findall(r"\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_-]*", phrase or ""):
            key = word.lower()
            noise = key in _STOPWORDS or key in _EMPHASIS
            if allow_num and (key in _NUM_WORDS or key.replace(".", "", 1).isdigit()):
                noise = key in _STOPWORDS
            if noise or key in seen or len(ordered) >= max_words:
                continue
            seen.add(key)
            ordered.append(word)

    def segments() -> list[list[str]]:
        """按句子/换行切段，返回每段的实词序列（去掉修辞词与虚词）。

        全大写帖里"每个词都是大写"，无法靠大小写找实体，但"每段最前面两个实词"
        几乎总是 主体+动作（FED INJECT / WARSH ORDERED），这正是检索需要的骨架。
        """
        out: list[list[str]] = []
        for seg in re.split(r"[.!?\n]+", text):
            if not seg.strip():
                continue
            ws = [
                w for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", seg)
                if w.lower() not in _STOPWORDS and w.lower() not in _EMPHASIS
            ]
            if ws:
                out.append(ws)
        return out

    # 1) 数字锚点：归一后的 "4.2 billion"，最独特的可核查主张
    for mag in re.findall(
        r"\b\d[\d,]*(?:\.\d+)?\s*(?:trillion|billion|million|thousand)\b", text, re.IGNORECASE
    ):
        add(mag, allow_num=True)

    # 2) 直接引语：事件报道的核心断言
    for phrase in re.findall(r'["“]([^"”]{4,100})["”]', text):
        add(phrase)

    # 3) 多词专有名词块（Multiple Sclerosis / Aaron Rodgers）：实体信号最强。
    #    全大写帖跳过本步：大写不再是实体信号，整句会被当成一个实体串。
    if not all_caps:
        for phrase in re.findall(r"\b[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)+", text):
            add(phrase)

    # 4) 主张骨架：主句（首段）取前 5 个实词（主体+动作+受事），其余段落各取 2 个。
    #    实测只取 2 个会把 "black guy" 这类受事丢掉，query 变成半句话。
    segs = segments()
    if segs:
        for w in segs[0][:5]:
            add(w)
        for seg_words in segs[1:3]:
            for w in seg_words[:2]:
                add(w)

    # 5) 单个首字母大写词（NYPD/Snopes 这类实体，但也可能是句首的 Love/Wrote）：
    #    放在骨架之后，避免句首虚词抢走 query 前几位。
    if not all_caps:
        for phrase in re.findall(r"\b[A-Z][\w'-]{2,}\b", text):
            add(phrase)

    # 6) 补位：长词优先（"PRINTING/COLLAPSE" 比 "MARKETS/TOMORROW" 更有辨识度）
    pool = words if words is not None else [
        w for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", text)
        if w.lower() not in _STOPWORDS
    ]
    for w in sorted(pool, key=lambda x: (-len(x), x.lower())):
        if len(ordered) >= max_words:
            break
        add(w)
    return " ".join(ordered)


_DDG_URL = "https://html.duckduckgo.com/html/"
_DDG_HDR = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Accept": "text/html",
}


def parse_web_sources(html_text: str) -> list[SourceItem]:
    """从 DDG HTML 结果块解析 (URL, 标题, 摘要)；字段缺失时留空，不补写。

    URL 仍只取检索真实返回的 uddg 参数（或 result__a 的绝对 href）；标题和
    摘要只做 HTML 去标签 + 实体还原，不生成、不改写、不推测。没有 web-result
    块结构时退化为整页扫描 uddg，保证旧 stub / 旧 HTML 仍然可用。
    """
    text = html_text or ""
    blocks = re.split(r'<div[^>]*class="[^"]*\bweb-result\b[^"]*"[^>]*>', text, flags=re.IGNORECASE)
    if len(blocks) > 1:
        blocks = blocks[1:]
    else:
        # 无 web-result 结构（旧 HTML / stub）：按 <a 切，保证每条链接都解析。
        blocks = re.split(r"(?=<a\b)", text)
    out: list[SourceItem] = []
    seen: set[str] = set()
    for block in blocks:
        mu = re.search(r"uddg=([^&\"']+)", block)
        url = unquote(mu.group(1)) if mu else ""
        if not url:
            ma = re.search(
                r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="(https?://[^"]+)"',
                block, re.IGNORECASE,
            )
            url = html.unescape(ma.group(1)) if ma else ""
        if not (url.startswith("http") and is_external_source(url)) or url in seen:
            continue
        seen.add(url)
        mt = re.search(r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*>(.*?)</a>', block, re.DOTALL | re.IGNORECASE)
        ms = re.search(
            r'(?:<a|<div)[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>',
            block, re.DOTALL | re.IGNORECASE,
        )
        out.append(SourceItem(
            url=url,
            title=_clean_text(mt.group(1)) if mt else "",
            snippet=_clean_text(ms.group(1))[:400] if ms else "",
        ))
    return out


# 2026-12-01 可观测性：DDG 反爬/限流时返回 HTTP 200 但只有 ~2.7KB 空首页
# （无 web-result 块、无 uddg 参数），与"真的没有搜索结果"在旧代码里都变成
# 空列表，静默降级为 NOT ENOUGH EVIDENCE，无人能分辨。这里显式检测并记账，
# 只影响 reason 与诊断，不伪造来源、不放宽 gate。
WEB_SEARCH_STATUS: dict[str, str] = {"last": "not_called"}


def search_page_health(page: str) -> str:
    """判定检索页健康度：ok / empty_page(challenge)。

    真实反爬页特征是 HTTP 200 但既无 web-result 块也无 uddg 参数（DDG 空首页
    约 2.7KB）。不能只用长度阈值——测试 stub / 精简 HTML 可能合法地短，误判
    会把正常 mock 来源全部丢掉（2026-12-01 回归实测的教训）。
    """
    if not page:
        return "empty_page(challenge)"
    if "web-result" not in page and "uddg" not in page:
        return "empty_page(challenge)"
    return "ok"


# 2026-12-15：DDG 在本机已整站不可达（duckduckgo.com / html.* / lite.* 全部
# ConnectTimeout，实测 12/12 失败），而 code 把"检索失败"当成"没有证据"→ 直接
# 拒答。这曾让 57%(下午)/77%(晚上) 的候选变成 NOT ENOUGH EVIDENCE。Bing /
# Google / Brave 同机均 200，故改为多后端链，Bing 优先（结果页含 b_algo 块，
# 可解析出直链 h2>a），DDG 保留为兜底（有网络时仍可用）。
_BING_URL = "https://www.bing.com/search"
_BING_HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _bing_target(href: str) -> str:
    """把 Bing 的 ck/a 跳转串还原成真实目标 URL。

    Bing 把结果包成 `https://www.bing.com/ck/a?...&u=a1<base64url>`，"a1" 是版本
    前缀，其后是目标 URL 的 base64url。这里只做解码还原，不拼接、不推测；解码
    失败或解出非 http(s) 时返回空串，由调用方丢弃该条。
    """
    if "bing.com/ck/a" not in href:
        return href if href.startswith("http") else ""
    m = re.search(r"[?&](?:amp;)?u=a1([A-Za-z0-9_\-]+)", href)
    if not m:
        return ""
    raw = m.group(1)
    try:
        dec = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except (ValueError, TypeError, UnicodeDecodeError):
        return ""
    return dec if dec.startswith("http") else ""


def parse_bing_sources(html_text: str) -> list[SourceItem]:
    """从 Bing 结果页解析 (URL, 标题, 摘要)。

    URL 取 `<h2><a href>` 的真实目标（ck/a 跳转串经 `_bing_target` 解码还原）。
    标题与摘要只做去标签与实体还原，不生成、不改写、不推测。
    """
    text = html_text or ""
    blocks = re.split(r'<li[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>', text, flags=re.IGNORECASE)
    if len(blocks) < 2:
        return []
    out: list[SourceItem] = []
    seen: set[str] = set()
    for block in blocks[1:]:
        ma = re.search(
            r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block, re.DOTALL | re.IGNORECASE,
        )
        if not ma:
            continue
        url = _bing_target(html.unescape(ma.group(1)))
        if not url or not is_external_source(url) or url in seen:
            continue
        seen.add(url)
        ms = re.search(r"<p[^>]*>(.*?)</p>", block, re.DOTALL | re.IGNORECASE)
        out.append(SourceItem(
            url=url,
            title=_clean_text(ma.group(2)),
            snippet=_clean_text(ms.group(1))[:400] if ms else "",
        ))
    return out


def bing_page_health(page: str) -> str:
    """Bing 结果页健康度：有 b_algo/b_results 结构才算 ok。"""
    if not page:
        return "empty_page(challenge)"
    return "ok" if ("b_algo" in page or "b_results" in page) else "empty_page(challenge)"


_BINGNEWS_URL = "https://www.bing.com/news/search"


def _bingnews_target(link: str) -> str:
    """Bing News RSS 的 <link> 是 apiclick 跳转，真实地址在 url= 参数里。"""
    href = html.unescape(link or "")
    m = re.search(r"[?&](?:amp;)?url=([^&]+)", href)
    if m:
        href = unquote(m.group(1))
    return href if href.startswith("http") else ""


def parse_bingnews_rss(xml_text: str) -> list[SourceItem]:
    """解析 Bing News RSS：<item> 内 title / link / description。

    2026-12-15 实测此通道在本机可用且与查询相关（Bing 网页版在无 cookie 时
    会返回与查询无关的缓存页，已从默认链移除）。标题与摘要只做去标签/实体
    还原，不改写；link 只解码 Bing 的 url= 跳转参数，不拼接不猜测。
    """
    text = xml_text or ""
    out: list[SourceItem] = []
    seen: set[str] = set()
    for block in re.findall(r"<item>(.*?)</item>", text, flags=re.DOTALL | re.IGNORECASE):
        mt = re.search(r"<title>(.*?)</title>", block, re.DOTALL | re.IGNORECASE)
        ml = re.search(r"<link>(.*?)</link>", block, re.DOTALL | re.IGNORECASE)
        md = re.search(r"<description>(.*?)</description>", block, re.DOTALL | re.IGNORECASE)
        url = _bingnews_target(_clean_text(ml.group(1)) if ml else "")
        if not url or not is_external_source(url) or url in seen:
            continue
        seen.add(url)
        out.append(SourceItem(
            url=url,
            title=_clean_text(mt.group(1)) if mt else "",
            snippet=_clean_text(md.group(1))[:400] if md else "",
        ))
    return out


def bingnews_page_health(page: str) -> str:
    if not page:
        return "empty_page(challenge)"
    return "ok" if "<item>" in page else "empty_feed"


_BINGNEWS_HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
}


# 2026-12-23：网页检索面全线封死（ddg 202 challenge、bing 拆词、bingnews empty、
# mojeek 403、brave 429、公共 SearXNG 只回落地页、GDELT doc API 任何出口都 429）。
# 只剩两个**结构化 JSON API**还能真的取到内容，而且零成本：
#   - 维基百科 MediaWiki search：能回答"实体/事实型"主张（谁是谁、哪一年、什么纪录）；
#   - DuckDuckGo 即时问答 api.duckduckgo.com：注意它与 html.duckduckgo.com 是两套
#     服务，后者被挑战页封死，前者 200 可用（Abstract + RelatedTopics 都带直链）。
# 它们不是新闻源，只在新闻侧全部失守时兜底，绝不排在链首。
_WIKI_API = "https://en.wikipedia.org/w/api.php"
_WIKI_API_HDR = {
    "User-Agent": "note-writer/1.0 (WSDM Cup research; guyuezheng33@gmail.com)",
    "Accept": "application/json",
}
_DDGIA_URL = "https://api.duckduckgo.com/"
_DDGIA_HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def parse_wikimedia_sources(text: str) -> list[SourceItem]:
    """MediaWiki search JSON → SourceItem。URL 用条目标题拼 canonical 路径。"""
    import json as _json

    try:
        data = _json.loads(text or "")
    except ValueError:
        return []
    hits = ((data.get("query") or {}).get("search")) or []
    out: list[SourceItem] = []
    seen: set[str] = set()
    for hit in hits:
        title = str(hit.get("title") or "").strip()
        if not title:
            continue
        url = "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_"))
        if url in seen:
            continue
        seen.add(url)
        snippet = _clean_text(re.sub(r"<[^>]+>", "", str(hit.get("snippet") or "")))
        out.append(SourceItem(url=url, title=title, snippet=snippet))
    return out


def wikimedia_page_health(page: str) -> str:
    if not page:
        return "empty_page(challenge)"
    return "ok" if parse_wikimedia_sources(page) else "empty_results"


def parse_ddgia_sources(text: str) -> list[SourceItem]:
    """DuckDuckGo Instant Answer JSON → SourceItem（Abstract + RelatedTopics）。"""
    import json as _json

    try:
        data = _json.loads(text or "")
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    out: list[SourceItem] = []
    seen: set[str] = set()

    def _add(url: str, title: str, snippet: str) -> None:
        url = (url or "").strip()
        if not url.startswith("http") or url in seen:
            return
        seen.add(url)
        out.append(SourceItem(url=url, title=_clean_text(title), snippet=_clean_text(snippet)))

    heading = str(data.get("Heading") or "")
    _add(str(data.get("AbstractURL") or ""), heading, str(data.get("AbstractText") or ""))
    for topic in data.get("RelatedTopics") or []:
        if not isinstance(topic, dict):
            continue
        _add(str(topic.get("FirstURL") or ""), str(topic.get("Text") or ""),
             str(topic.get("Text") or ""))
        for sub in topic.get("Topics") or []:
            if isinstance(sub, dict):
                _add(str(sub.get("FirstURL") or ""), str(sub.get("Text") or ""),
                     str(sub.get("Text") or ""))
    return out


def ddgia_page_health(page: str) -> str:
    if not page:
        return "empty_page(challenge)"
    return "ok" if parse_ddgia_sources(page) else "empty_results"


_BACKEND_FETCH = {
    "bingnews": lambda q, wf, t: wf(_BINGNEWS_URL, {"q": q, "format": "rss"}, _BINGNEWS_HDR, t),
    "bing": lambda q, wf, t: wf(_BING_URL, {"q": q, "setlang": "en"}, _BING_HDR, t),
    "ddg": lambda q, wf, t: wf(_DDG_URL, {"q": q, "kl": "us-en"}, _DDG_HDR, t),
    "wikimedia": lambda q, wf, t: wf(_WIKI_API, {
        "action": "query", "list": "search", "srsearch": q, "format": "json",
        "srlimit": "8", "srprop": "snippet"}, _WIKI_API_HDR, t),
    "ddgia": lambda q, wf, t: wf(_DDGIA_URL, {
        "q": q, "format": "json", "no_html": "1", "skip_disambig": "1"}, _DDGIA_HDR, t),
}
_BACKEND_PARSE = {"bingnews": parse_bingnews_rss, "bing": parse_bing_sources,
                  "ddg": parse_web_sources,
                  "wikimedia": parse_wikimedia_sources,
                  "ddgia": parse_ddgia_sources}

# 2026-12-23：wikimedia 只回搜索片段（约 150 字），起草端经常判"证据不足"。
# 这里加两层版本：search 找到条目后，对前 3 条取 intro extract（plaintext），
# 把正文塞回同一个 JSON 形状。仍然零成本、无 key、不依赖代理节点是否被风控。
_WIKI_EXTRACT_MAX = 3
_WIKI_EXTRACT_CHARS = 900


def _fetch_wikifacts(q: str, wf, t: int) -> str:
    page = _BACKEND_FETCH["wikimedia"](q, wf, t)
    items = parse_wikimedia_sources(page)
    if not items:
        return page
    titles = [i.title for i in items[:_WIKI_EXTRACT_MAX]]
    ex = wf(_WIKI_API, {"action": "query", "prop": "extracts", "exintro": "1",
                        "explaintext": "1", "redirects": "1", "format": "json",
                        "titles": "|".join(titles)}, _WIKI_API_HDR, t)
    import json as _json
    try:
        data = _json.loads(ex or "")
    except ValueError:
        return page
    pages = ((data.get("query") or {}).get("pages")) or {}
    filled = []
    for _pid, p in pages.items():
        title = str(p.get("title") or "").strip()
        extract = _clean_text(str(p.get("extract") or ""))[:_WIKI_EXTRACT_CHARS]
        if title and extract:
            filled.append({"title": title, "snippet": extract})
    if not filled:
        return page
    return _json.dumps({"query": {"search": filled}})


_BACKEND_FETCH["wikifacts"] = _fetch_wikifacts
_BACKEND_PARSE["wikifacts"] = parse_wikimedia_sources

# ── Tavily keyless（2026-12-24 实测可用，且**无需账号、无需付费**）────────────
# 2026-12-24 01:2x 实测：POST https://api.tavily.com/search + 头
# `X-Tavily-Access-Mode: keyless` → 200，返回带正文摘要的排序结果
# （对"伊朗把油轮改成航母"的帖返回"Satellite image shows Iran's largest naval
#  vessel, a tanker-turned-base ship…"，score 0.82，content 1355 字）。
# 官方文档（docs.tavily.com/documentation/keyless）：/search 与 /extract 支持
# keyless、免费、限流；响应 schema 与带 key 完全一致。这解决了 12-23 全天
# "8 个免费搜索通道全废、只能靠 wiki 实体页"的死局。
_TAVILY_URL = "https://api.tavily.com/search"
# keyless 是"按 IP、10 分钟窗口"的硬限流（实测 429 带 `Retry-After: 600`）。
# 攒到额度用光就整轮 0 产出，所以这里做两道节流：成功的请求之后强制最小间隔，
# 撞 429 就按服务端给的 Retry-After 记一个全局冷却窗口（期间直接返回空，不再打网络）。
_TAVILY_GATE: dict[str, float] = {"next_ok": 0.0}
_TAVILY_LONG_COOLDOWN = 180.0


def _tavily_min_interval() -> float:
    try:
        return max(0.0, float(os.getenv("TAVILY_MIN_INTERVAL_SEC", "30")))
    except ValueError:
        return 30.0


def _fetch_tavily(q: str, wf, t: int) -> str:
    """POST 到 Tavily keyless，返回与其官方 schema 同形的 JSON 字符串。"""
    import time as _time
    import requests
    from note_writer.httpfetch import _ca_bundle as _cab
    body = {"query": q, "max_results": 5, "search_depth": "basic",
            "include_answer": False, "include_raw_content": False}

    now = _time.monotonic()
    wait = _TAVILY_GATE["next_ok"] - now
    if wait > 0:
        if wait > _TAVILY_LONG_COOLDOWN:
            # 冷却太长（429 给的 600s），本轮不等：直接当"本通道此刻无结果"，
            # 让上层熔断计数去决定要不要收轮；下一轮（30 min 后）自然恢复。
            import sys as _sys
            print(f"[tavily] cooling down {int(wait)}s, skip", file=_sys.stderr)
            return ""
        _time.sleep(wait)

    # 有付费/免费 key 时走 Bearer（1000 credits/月免费档即可，schema 完全一致），
    # 没 key 才退回 keyless。keyless 实测按 IP 10 分钟窗口限流（429+Retry-After 600），
    # 批量跑不动；key 一填就自动切到配额模式，不需要改任何其他代码。
    api_key = (os.getenv("TAVILY_API_KEY") or "").strip()
    hdr = {"Content-Type": "application/json"}
    if api_key:
        hdr["Authorization"] = f"Bearer {api_key}"
    else:
        hdr["X-Tavily-Access-Mode"] = "keyless"
    try:
        r = requests.post(
            _TAVILY_URL, json=body, timeout=min(30, max(10, t)),
            headers=hdr,
            verify=_cab(),
        )
    except Exception as exc:  # noqa: BLE001
        # 2026-12-24 教训：这行以前是"裸 except 直接 return ''"，结果 `_ca_bundle`
        # 名字写错（未从 httpfetch 导入）→ NameError 被吞 → tavily 永远"无结果"，
        # 01:28 那轮 12 条候选全是 strength=0 而日志里看不出任何原因。
        # 现在把异常名打到 stderr，出问题时日志里直接能看见。
        import sys as _sys
        print(f"[tavily] fetch failed: {type(exc).__name__}: {exc}", file=_sys.stderr)
        return ""
    if r.status_code == 429:
        import sys as _sys
        try:
            ra = float(r.headers.get("Retry-After") or "600")
        except ValueError:
            ra = 600.0
        _TAVILY_GATE["next_ok"] = _time.monotonic() + max(5.0, ra)
        print(f"[tavily] 429 rate-limited, cooldown {int(ra)}s", file=_sys.stderr)
        return ""
    if r.status_code != 200:
        import sys as _sys
        print(f"[tavily] HTTP {r.status_code}: {(r.text or '')[:120]}", file=_sys.stderr)
        return ""
    _TAVILY_GATE["next_ok"] = _time.monotonic() + _tavily_min_interval()
    return r.text or ""


def tavily_page_health(page: str) -> str:
    import json as _json
    try:
        data = _json.loads(page or "")
    except ValueError:
        return "empty_results"
    results = data.get("results") or []
    if not results:
        return "empty_results"
    if not any((x.get("url") or "").startswith("http") for x in results):
        return "malformed_response"
    return "ok"


def parse_tavily_sources(page: str) -> list["SourceItem"]:
    import json as _json
    try:
        data = _json.loads(page or "")
    except ValueError:
        return []
    out: list[SourceItem] = []
    for x in (data.get("results") or []):
        url = str(x.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        out.append(SourceItem(
            url=url,
            title=_clean_text(str(x.get("title") or ""))[:200],
            snippet=_clean_text(str(x.get("content") or ""))[:_WIKI_EXTRACT_CHARS],
        ))
    return out


_BACKEND_FETCH["tavily"] = _fetch_tavily
_BACKEND_PARSE["tavily"] = parse_tavily_sources

# ── 主流媒体 RSS 联合检索（2026-12-24 实测 7/8 可用）───────────────────────
# Tavily keyless 虽然是真搜索，但按 IP 10 分钟窗口硬限流（429 + Retry-After: 600，
# 01:44 冷启后第一条就 429），跑批量不可用。于是补一条**完全不依赖搜索引擎**的
# 证据通道：直接抓几家权威媒体的 RSS，把几百条标题+摘要拉到本地做词面匹配。
# 01:47 实测：bbc 27 条 / aljazeera 25 / nyt-world 55 / dw 13 / guardian 45 /
# npr 10 / cnbc 30 全部 200（仅 france24 只回 380 字节壳）。
# 一次抓取在进程内缓存 10 分钟，12 条候选共用一个快照 → 边际成本≈0。
_NEWS_FEEDS = {
    "bbc": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "aljazeera": "https://www.aljazeera.com/xml/rss/all.xml",
    "nyt-world": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
    "dw": "https://rss.dw.com/rdf/rss-en-world",
    "guardian": "https://www.theguardian.com/world/rss",
    "npr": "https://feeds.npr.org/1004/rss.xml",
    "cnbc": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "bbc-business": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "bbc-tech": "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "bbc-top": "https://feeds.bbci.co.uk/news/rss.xml",
    "lemonde-fr": "https://www.lemonde.fr/rss/une.xml",
    "elpais-es": "https://feeds.elpais.com/mrss-s/pages/ep/site/elpais.com/portada",
    "aljazeera-ar": "https://www.aljazeera.net/rss",
    "scmp": "https://www.scmp.com/rss/91/feed",
}
_NEWS_CACHE: dict[str, object] = {"at": 0.0, "items": []}
_NEWS_TTL_SEC = 600.0
_NEWS_MAX_ITEMS = 6


def _rss_items(xml: str, host: str) -> list[dict]:
    """最小 RSS/Atom 解析：标题、链接、摘要。不引第三方依赖。"""
    import re as _re
    out = []
    for chunk in _re.split(r"<item[ >]|<entry[ >]", xml or "")[1:]:
        def grab(tag: str) -> str:
            m = _re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", chunk, _re.S)
            if not m:
                return ""
            v = m.group(1)
            v = _re.sub(r"<[^>]+>", " ", v)
            v = (v.replace("<![CDATA[", "").replace("]]>", "")
                 .replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                 .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " "))
            return _re.sub(r"\s+", " ", v).strip()
        title = grab("title")
        link = ""
        m = _re.search(r"<link[^>]*href=\"([^\"]+)\"", chunk)
        if m:
            link = m.group(1)
        else:
            m = _re.search(r"<link>(.*?)</link>", chunk, _re.S)
            link = (m.group(1).strip() if m else "")
        if not title or not link.startswith("http"):
            continue
        out.append({"title": title[:220],
                    "url": link.split("?")[0][:300],
                    "summary": (grab("description") or grab("summary"))[:_WIKI_EXTRACT_CHARS],
                    "host": host})
    return out


def _news_snapshot(wf=None) -> list[dict]:
    """抓一次全部 RSS 并缓存 10 分钟。

    2026-12-24：必须复用上层注入的 `wf`（测试里是桩函数），否则
    `test_hermetic_web_fetch_does_not_call_real_providers` 会因为本后端
    私自发出真实网络请求而变红——这正是刚才全量跑唯一一条红的成因。
    桩函数路径下不写缓存，避免把测试结果污染进真实快照。
    """
    import time as _time
    now = _time.monotonic()
    if wf is None and _NEWS_CACHE["items"] \
            and now - float(_NEWS_CACHE["at"]) < _NEWS_TTL_SEC:
        return _NEWS_CACHE["items"]  # type: ignore[return-value]
    items: list[dict] = []
    for name, url in _NEWS_FEEDS.items():
        try:
            if wf is not None:
                xml = wf(url, {}, {}, 18) or ""
            else:
                from note_writer.httpfetch import fetch_text
                xml = fetch_text(url, timeout=18) or ""
        except Exception:
            continue
        items.extend(_rss_items(xml, name))
    if wf is None:
        _NEWS_CACHE["at"] = now
        _NEWS_CACHE["items"] = items
    return items


_ENTITY_STOP = {"the", "this", "that", "these", "those", "breaking", "exclusive",
                "update", "new", "why", "how", "what", "who", "when", "where",
                "report", "reports", "analysis", "opinion", "latest", "today",
                "is", "are", "was", "were", "not", "but", "and", "for", "with",
                "from", "after", "before", "says", "said", "could", "would",
                "should", "will", "may", "can", "just", "only", "also", "more"}
_STOP = {"the", "and", "for", "with", "that", "this", "from", "have", "has", "was",
         "were", "been", "will", "would", "said", "says", "after", "into", "about",
         "they", "their", "them", "not", "but", "you", "your", "are", "his", "her",
         "its", "our", "can", "could", "more", "than", "then", "also", "just", "over"}


def _news_tokens(s: str) -> set[str]:
    raw = re.findall(r"[A-Za-z][A-Za-z'-]{2,}", _fold_latin(s or "").lower())
    return {t for t in raw if t not in _STOP}


def _fetch_newsrss(q: str, wf, t: int) -> str:
    """把 query 的词面在 RSS 快照里做匹配，返回 {"results":[...]}（与 tavily 同形）。"""
    import json as _json
    qt = _news_tokens(q)
    if not qt:
        return ""
    snap = _news_snapshot(wf)
    # 2026-12-24：初始版用"重叠≥2"硬阈值，实测 177 条快照里对
    # 「Venezuela oil tanker seizure」全部 0 命中——因为世界新闻当天没这条，
    # 只有 oil 这种泛词重叠。改成 IDF 加权：稀有词（在快照里少见）命中算 3 分，
    # 常见词命中算 1 分，≥3 分才收，既避免"oil/news/trump"泛词噪声，
    # 又不会因为"当天只有一条外围报道"就整条漏掉。
    df = {}
    doc_toks = []
    for it in snap:
        tk = _news_tokens(it["title"] + " " + it.get("summary", ""))
        doc_toks.append(tk)
        for w in tk:
            df[w] = df.get(w, 0) + 1
    n_docs = max(1, len(snap))
    scored = []
    for it, tk in zip(snap, doc_toks):
        hit = qt & tk
        if not hit:
            continue
        rare = [w for w in hit if len(w) >= 4 and df.get(w, 0) <= max(2, int(0.02 * n_docs))]
        # 双词邻接（bigram）检查：单看稀有词会漏抓噪声，例如
        # query「Trump tariffs Supreme Court ruling」命中的却是
        # 「Beijing court rules AI lay-off unlawful」（court/ruling 都是行政词）。
        # 要求 query 里至少有一个**连续两词**在原文档里也连续出现，
        # 才能真正锁住实体短语（"supreme court" / "oil tanker"）。
        # 实体词大小写匹配：query 里首字母大写的专名（Trump / Venezuela / Makran），
        # 必须在原文里也以大写形式出现。新闻正文里专名基本都保留大写，
        # 而 "court ruling" 这种行政搭配是普通名词，小写出现 → 直接被这条挡掉。
        ents = {w for w in re.findall(r"\b[A-Z][A-Za-z'-]{2,}\b", q or "")
                if w.lower() not in _ENTITY_STOP}
        doc_raw = it["title"] + " " + it.get("summary", "")
        has_entity = any(re.search(rf"\b{re.escape(w)}\b", doc_raw) for w in ents)
        score = 3.0 * len(rare) + 1.0 * (len(hit) - len(rare))
        # 精度优先：命中的稀有词必须≥2（或 1 个稀有词 + 至少 3 个普通词），
        # 否则会出现「Trump tariffs Supreme Court」被一条
        # 「Beijing court rules AI lay-off unlawful」命中（court 是稀有词）这种噪声。
        # 噪声证据会写出错误 note → 直接伤 HR（领奖硬门槛），比 0 产出更亏。
        if has_entity and (len(rare) >= 2 or (len(rare) >= 1 and len(hit) >= 4)):
            scored.append((score, it))
    scored.sort(key=lambda x: -x[0])
    # content 故意留空：RSS 摘要只有几十字，模型看它必然判"证据不足"。
    # 留空后 research_urls 的 page_excerpt 分支（只补 rank<=1 的权威/核查站、
    # 命中词邻域取 220 字）会去抓正文，BBC/NYT/Guardian 这类域名都在补抓名单里。
    results = [{"title": it["title"], "url": it["url"], "content": ""}
               for _h, it in scored[:_NEWS_MAX_ITEMS]]
    return _json.dumps({"results": results})


def newsrss_page_health(page: str) -> str:
    import json as _json
    try:
        data = _json.loads(page or "")
    except ValueError:
        # 空 query 词或整份快照没抓到内容时返回空串：属于"本通道此刻无结果"，
        # 但快照本身若是空的就该算通道故障，因此这里再判一次快照。
        return "ok" if _NEWS_CACHE["items"] else "empty_results"
    return "ok" if (data.get("results") or _NEWS_CACHE["items"]) else "empty_results"


_BACKEND_FETCH["newsrss"] = _fetch_newsrss
_BACKEND_PARSE["newsrss"] = parse_tavily_sources  # 同 {results:[{title,url,content}]}


_BACKEND_HEALTH = {
    "bingnews": bingnews_page_health,
    "bing": bing_page_health,
    "ddg": search_page_health,
    "wikimedia": wikimedia_page_health,
    "ddgia": ddgia_page_health,
}


_BACKEND_HEALTH["wikifacts"] = wikimedia_page_health
_BACKEND_HEALTH["tavily"] = tavily_page_health
_BACKEND_HEALTH["newsrss"] = newsrss_page_health

_BACKEND_FAILS: dict[str, int] = {}
_DOWN_AFTER = 2

# Task-API engines (no page fetch / no HTML parse). Currently Harnyx only:
# one call returns a cited answer, which is also the WSDM side-prize
# prerequisite ("Harnyx API as primary research engine").
_ENGINE_BACKENDS = {"harnyx"}

# Last synthesised answer returned by a task-API engine, consumed by research_urls.
LAST_ENGINE_BRIEF: dict[str, str] = {"brief": "", "backend": ""}


def _engine_query(name: str, query: str, claim: str | None) -> str:
    """Shape the task-API input.

    The keyword ``query`` ("FED WILL INTO MARKETS" style) gives a research
    agent too little to work with; the post itself carries the claim and the
    figure that has to be confirmed. Ask for verification with citation, so the
    returned excerpts can contain the exact number instead of generic context.
    """
    if not claim:
        return query
    body = re.sub(r"\s+", " ", claim).strip()[:700]
    if name == "harnyx":
        return (
            "Verify this social-media claim with authoritative sources "
            "(official statistics, government/primary documents, and fact-checkers "
            "first) and quote the exact figures with citations: " + body
        )
    return query


def _engine_sources(name: str, query: str, attempts: list[str],
                    claim: str | None = None) -> list[SourceItem]:
    """Run a task-API engine and convert its citations into SourceItems."""
    if name == "harnyx":
        try:
            from .harnyx import (brief as harnyx_brief, citation_sources,
                                 research as harnyx_research, available as harnyx_available)
        except Exception as exc:  # noqa: BLE001 - optional dependency
            attempts.append(f"harnyx:import_error({type(exc).__name__})")
            WEB_SEARCH_STATUS.update(last=attempts[-1], backend=name,
                                     attempts="; ".join(attempts))
            return []
        if not harnyx_available():
            # 2026-12-23：区分"没配 key"与"额度耗尽后的冷却期"，否则日志会把
            # 正常的冷却误读成 key 丢失（当天就走了这条弯路）。
            from . import harnyx as _harnyx_state
            attempts.append("harnyx:cooldown" if _harnyx_state.in_cooldown()
                            else "harnyx:no_api_key")
            WEB_SEARCH_STATUS.update(last=attempts[-1], backend=name,
                                     attempts="; ".join(attempts))
            return []
        result = harnyx_research(_engine_query(name, query, claim))
        if not result:
            from . import harnyx as _harnyx
            _BACKEND_FAILS[name] = _BACKEND_FAILS.get(name, 0) + 1
            attempts.append(f"harnyx:task_failed({(_harnyx.LAST_ERROR or 'unknown')[:120]})")
            WEB_SEARCH_STATUS.update(last=attempts[-1], backend=name,
                                     attempts="; ".join(attempts))
            return []
        items = [SourceItem(url=s["url"], title=s.get("title", ""), snippet=s.get("snippet", ""))
                 for s in citation_sources(result)]
        LAST_ENGINE_BRIEF["brief"] = harnyx_brief(result)
        LAST_ENGINE_BRIEF["backend"] = name
        attempts.append(f"harnyx:citations({len(items)})")
        WEB_SEARCH_STATUS.update(last="ok" if items else "harnyx:no_citations",
                                 backend=name, attempts="; ".join(attempts))
        return items
    attempts.append(f"{name}:unknown_engine")
    return []


_CACHE_BACKEND = "cache"


def _cache_dir() -> str:
    import os

    return os.getenv("SEARCH_CACHE_DIR", "data/ops/search_cache")


def _cache_root() -> "Path":
    """缓存目录的绝对路径：相对路径一律锚在仓库根，不受进程 CWD 影响。

    2026-12-23 复核发现的不一致：`cache_sources` 用相对 CWD 的路径，而体检里的
    `_cache_count` 锚在仓库根。计划任务/手动跑批的 CWD 只要不同，"缓存有内容"
    与"缓存取得到"就会打架（一个说有、一个说没有），覆盖率闸会误放行或误拦。
    """
    from pathlib import Path

    raw = _cache_dir()
    p = Path(raw)
    if p.is_absolute():
        return p
    return Path(__file__).resolve().parents[2] / p


def _cache_key(query: str) -> str:
    """查询串归一化后取 sha1，保证"同一个 query 只抓一次"。"""
    import hashlib
    import os
    import re as _re

    norm = _re.sub(r"\s+", " ", (query or "").strip().lower())
    salt = os.getenv("SEARCH_CACHE_SALT", "")
    return hashlib.sha1((salt + norm).encode("utf-8")).hexdigest()[:20]


def cache_sources(query: str) -> list[SourceItem]:
    """从本地检索缓存取来源（浏览器人工过验证码后写入的 Bing/DDG 结果）。

    2026-12-23：本机所有自动检索通道被封（ddg 按 IP 挑战、Bing 拆词、Harnyx 欠费）。
    唯一稳定且零成本的证据来源是"真实浏览器里搜到的 Bing 结果页"。做法是把
    pipeline 要发的 query 先导出，由助手在浏览器里逐条搜、把 (url,title,snippet)
    写进 data/ops/search_cache/<sha1>.json，再把本后端放在链首。
    """
    import json
    from pathlib import Path

    path = _cache_root() / f"{_cache_key(query)}.json"
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("sources") if isinstance(raw, dict) else raw
    out: list[SourceItem] = []
    seen: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        out.append(SourceItem(url=url, title=_clean_text(str(row.get("title") or "")),
                              snippet=_clean_text(str(row.get("snippet") or ""))))
    return out


def _trace_cache(query: str, hits: int) -> None:
    """SEARCH_CACHE_TRACE 打开时把 (query, key, 命中数) 落盘，供人工只看真正缺的条目。"""
    import json
    import os

    path = os.getenv("SEARCH_CACHE_TRACE")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"query": query, "key": _cache_key(query), "hits": hits},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass


def _dump_query(query: str, claim: str | None) -> None:
    """把本应发出去的 query 追加到 SEARCH_QUERY_DUMP（人工检索清单）。"""
    import json
    import os
    import time

    path = os.getenv("SEARCH_QUERY_DUMP")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"query": query, "claim": (claim or "")[:200],
                                 "key": _cache_key(query),
                                 "ts": time.time()}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def web_search_sources(query: str, web_fetch=None, timeout: int = 25,
                       claim: str | None = None) -> list[SourceItem]:
    """按 SEARCH_BACKENDS（默认 bingnews,ddg）依次检索，返回首个非空来源列表。

    失败返回空，不伪造。WEB_SEARCH_STATUS 记录最后尝试的后端与健康度，
    `attempts` 保留整条链的轨迹，使"多后端全挂"与"真的没有结果"可区分。
    同一后端连续 2 次抓取异常即熔断跳过（本机 DDG 整站 ConnectTimeout 时，
    否则每条约 12-25s 白等，400 帖整轮会白白耗掉一小时）。
    """
    if not query:
        WEB_SEARCH_STATUS["last"] = "empty_query"
        return []
    # 人工检索清单模式：只把这些 query 记下来、不联网、不返回来源（整轮 $0）。
    if os.getenv("SEARCH_QUERY_DUMP"):
        _dump_query(query, claim)
        if os.getenv("SEARCH_DUMP_ONLY", "1").strip().lower() in ("1", "true", "yes"):
            WEB_SEARCH_STATUS.update(last="dump_only", backend="dump", attempts="dump_only")
            return []
    # 必须在下面把 web_fetch 补成真实 requests 抓取器**之前**取样：调用方注入
    # stub 才代表"测试隔离"，本函数内部的默认抓取器不算。
    isolated = web_fetch is not None
    if web_fetch is None:
        try:
            from .httpfetch import fetch_text as _default_fetch
        except Exception:  # noqa: BLE001 - 抓取层缺失时退回 requests
            _default_fetch = None
        if _default_fetch is not None:
            def web_fetch(url, params, headers, timeout):
                return _default_fetch(url, params, headers, timeout)
        else:
            try:
                import requests
            except ImportError:
                WEB_SEARCH_STATUS["last"] = "no_requests"
                return []

            def web_fetch(url, params, headers, timeout):
                return requests.get(url, params=params, headers=headers, timeout=timeout).text

    backends = [
        b.strip().lower()
        for b in os.getenv("SEARCH_BACKENDS", "bingnews,ddg").split(",")
        if b.strip().lower() in _BACKEND_FETCH or b.strip().lower() in _ENGINE_BACKENDS
        or b.strip().lower() == _CACHE_BACKEND
    ] or ["bingnews", "ddg"]
    attempts: list[str] = []
    for name in backends:
        if name == _CACHE_BACKEND:
            items = cache_sources(query)
            attempts.append(f"cache:{len(items)}")
            WEB_SEARCH_STATUS.update(last="ok" if items else "cache:miss",
                                     backend=name, attempts="; ".join(attempts))
            _trace_cache(query, len(items))
            if items:
                return items
            continue
        if name in _ENGINE_BACKENDS:
            # 测试隔离约定：调用方注入 web_fetch 表示"不要碰真实网络"。任务式引擎
            # 只能走网络（urllib），所以此时一律跳过——否则某个先加载 .env 的用例
            # 会把 HARNYX_API_KEY/SEARCH_BACKENDS 泄漏给后面的用例，让全量套件挂在
            # 一次真实任务轮询上（2026-12-23 实测：全量跑到 84% 停在
            # test_search_providers 之后的第一个用例）。
            if isolated:
                attempts.append(f"{name}:skipped_stub_fetch")
                continue
            if _BACKEND_FAILS.get(name, 0) >= _DOWN_AFTER:
                attempts.append(f"{name}:skipped_down")
                WEB_SEARCH_STATUS.update(last=attempts[-1], backend=name,
                                         attempts="; ".join(attempts))
                continue
            items = _engine_sources(name, query, attempts, claim=claim)
            if items:
                _BACKEND_FAILS[name] = 0
                WEB_SEARCH_STATUS.update(last="ok", backend=name,
                                         attempts="; ".join(attempts))
                return items
            continue
        if _BACKEND_FAILS.get(name, 0) >= _DOWN_AFTER:
            attempts.append(f"{name}:skipped_down")
            WEB_SEARCH_STATUS.update(last=attempts[-1], backend=name, attempts="; ".join(attempts))
            continue
        try:
            page = _BACKEND_FETCH[name](query, web_fetch, timeout)
        except Exception as exc:  # noqa: BLE001 - 外部检索失败不中断主流程
            _BACKEND_FAILS[name] = _BACKEND_FAILS.get(name, 0) + 1
            attempts.append(f"{name}:fetch_error({type(exc).__name__})")
            WEB_SEARCH_STATUS.update(last=attempts[-1], backend=name, attempts="; ".join(attempts))
            continue
        health = _BACKEND_HEALTH[name](page)
        attempts.append(f"{name}:{health}")
        items = _BACKEND_PARSE[name](page) if health == "ok" else []
        if items or health == "ok":
            _BACKEND_FAILS[name] = 0
        WEB_SEARCH_STATUS.update(
            last=health if items else attempts[-1],
            backend=name,
            attempts="; ".join(attempts),
        )
        if items:
            return items
    return []


def web_search_urls(query: str, web_fetch=None, timeout: int = 25) -> list[str]:
    """兼容旧接口：只取 URL，行为与 web_search_sources 一致。"""
    return [s.url for s in web_search_sources(query, web_fetch, timeout)]


_PROBE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


_EXCERPT_CACHE: dict[tuple, str] = {}
_EXCERPT_MAX_BYTES = 200_000


def _split_sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text or "") if s.strip()]


def page_excerpt(url: str, terms: list[str], limit: int = 220,
                 timeout: int = 8, page_fetch=None) -> str:
    """抓取来源页面正文，取"最相关的一句 + 上下文"作为 prompt 里的证据摘要。

    2026-12-23 实测：bing 通道只给标题不给摘要，模型拿到 4 个官方一手域名仍判
    NOT ENOUGH EVIDENCE —— 它手上没有可读的证据文本。这里补的是**来源页面原文**
    （不是任何模型的合成叙述），所以 grounding 校验数字时面对的仍是真实页面文本。
    只读前 200KB + (5, timeout) 超时，避免 12-16 那种"服务器持续滴字节拖成挂死"。
    命中进门 is_200 预检之后的来源，失败一律返回空串、不伪造。
    """
    key = (url, tuple(terms), limit)
    if key in _EXCERPT_CACHE:
        return _EXCERPT_CACHE[key]
    html_text = ""
    try:
        if page_fetch is not None:
            html_text = page_fetch(url, timeout) or ""
        else:
            import requests

            r = requests.get(url, timeout=(5, timeout), headers=_PROBE_HEADERS,
                             stream=True, allow_redirects=True)
            try:
                if r.status_code != 200:
                    return ""
                raw = r.raw.read(_EXCERPT_MAX_BYTES, decode_content=True)
                html_text = raw.decode(r.encoding or "utf-8", "ignore")
            finally:
                r.close()
    except Exception:  # noqa: BLE001 - 证据摘要只是增量信息，任何失败都不影响主流程
        return ""
    text = _clean_text(html_text)
    if not text:
        return ""
    low_terms = [t.lower() for t in terms if t and len(t) > 2]
    best, best_score, best_idx = "", 0, -1
    sents = _split_sentences(text)
    for idx, sent in enumerate(sents):
        if not 40 <= len(sent) <= 400:
            continue
        hits = sum(1 for t in low_terms if t in sent.lower())
        digits = len(re.findall(r"\d+", sent))
        score = hits * 2 + min(digits, 6)
        if score > best_score:
            best, best_score, best_idx = sent, score, idx
    if not best:
        return ""
    # 带上前后各一句，让模型看到数字的语境（主语/时间/单位往往在邻句）。
    ctx = " ".join(sents[max(0, best_idx - 1):best_idx + 2])[:limit]
    _EXCERPT_CACHE[key] = ctx
    return ctx


@lru_cache(maxsize=512)
def url_is_200(url: str, timeout: int = 8) -> bool:
    """检索层预检：只有真实 HTTP 200 才进入 prompt。异常一律判 False。

    2026-12-16：改为 stream=True 且不读 body。requests 的 timeout 是"每次读之间
    的最长间隔"，服务器只要持续滴字节就能把无上限的整页下载拖成事实上的挂死
    （当天 08:00 那轮真的静默 30 分钟，只剩一条 Established 的 443 连接）。
    这里只需要状态码，header 到手即可关闭，body 一个字节都不读。
    """
    try:
        import requests

        r = requests.get(
            url,
            timeout=(5, timeout),
            allow_redirects=True,
            headers=_PROBE_HEADERS,
            stream=True,
        )
        try:
            return r.status_code == 200
        finally:
            r.close()
    except Exception:  # noqa: BLE001 - DNS/TLS/timeout 等一律视为不可用
        return False


def filter_live_urls(urls: list[str], probe=None, workers: int = 6) -> list[str]:
    """并发预过滤；probe 可注入（测试用），单个探测异常不得拖垮整批。"""
    if not urls:
        return []
    fn = probe or url_is_200
    flags: list[bool] = []
    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(urls)))) as ex:
        futures = [ex.submit(fn, u) for u in urls]
        for fu in futures:
            try:
                flags.append(bool(fu.result()))
            except Exception:  # noqa: BLE001 - 探测异常按不可用处理
                flags.append(False)
    return [u for u, ok in zip(urls, flags) if ok]


def research_urls(
    post_text: str,
    run_xurl=None,
    max_results: int = 10,
    web_fetch=None,
    url_probe=None,
    provider_fetch=None,
    seed_urls: list[str] | None = None,
    request_context: str = "",
) -> ResearchResult:
    """执行外接检索并返回带真实标题/摘要的来源。任何失败都返回空、不伪造。

    主路径为 DuckDuckGo HTML（权威外部来源）；X recent search 仅作兜底且过滤
    站内链接。``web_fetch`` / ``run_xurl`` / ``url_probe`` 可注入 stub（测试用）。
    HTTP 200 预检只减少"模型引用了 403 链接"这类浪费，gate 的逐条 200 校验不变。
    """
    if os.getenv("OPENWEIGHT_RESEARCH", "true").strip().lower() in ("false", "0", "no"):
        return ResearchResult(reason="research disabled by OPENWEIGHT_RESEARCH", available=False)
    # 2026-12-23：请求者在 note request 里写的理由（"这条帖说 X，但事实是 Y"）是
    # 定位"争议事实"的最强信号，比帖文本身的梗/吐槽包含更多可检索的实体与断言。
    # 实测：400 帖里只有 ~2 条能过闸，而 request suggestion 里明说"Poster claims
    # police solicited sex in video. No such thing occurred"，帖文却没有可检索事实。
    # 把这份理由并入 query 提取源，帖文仍是 claim 主体（不改写注对象）。
    query_text = post_text or ""
    if (request_context or "").strip():
        query_text = f"{query_text} {request_context.strip()}"
    queries = build_queries(query_text)
    cjk_query = ""
    # 2026-12-23：非拉丁文字帖（日/中/韩）在旧实现里被 `[A-Za-z]` 抽词直接判
    # "no query terms extracted" → 0 来源 → 必然拒答。实测 2135500237007659358
    # （日文生日场帖）就是这样整轮报废。ALLOWED_LANGS=* 下这类帖占比不低，
    # 用帖内第一句的 CJK 片段当 query，至少让检索有输入。
    # 另一条实测：日文帖里夹几个拉丁词时 build_queries 会抽到那些词，query 就变成
    # 无关英文词 → 10 条来源全被判 offtopic 丢光。所以只要 CJK 占比过半，一律用
    # CJK 片段，且跳过拉丁词相关性过滤（跨文字的词重合判定无意义）。
    cjk_query = _cjk_phrase(post_text)
    if cjk_query and not _cjk_dominant(post_text):
        cjk_query = ""
    if not queries and not cjk_query:
        return ResearchResult(reason="no query terms extracted from post", available=False)
    if cjk_query:
        queries = [cjk_query]

    reasons: list[str] = []
    found_src: list[SourceItem] = []
    LAST_ENGINE_BRIEF["brief"] = ""
    LAST_ENGINE_BRIEF["backend"] = ""

    # 主路径：web search，多词 query（DDG 支持多词，能拿权威外部来源）。
    # 非拉丁帖的 CJK 片段要原样当 query：build_web_query 的抽词正则只认拉丁字母，
    # 传进去会被清空。
    web_query = cjk_query or build_web_query(query_text, words=queries)
    # 相关性尺子以最终 web_query 为准：post_text 本身可能只有两三个词（测试与短帖），
    # 用它当 claim 会让所有来源都算 0 重叠。
    claim_for_rel = web_query or query_text or (post_text or "")
    web_sources = web_search_sources(web_query, web_fetch=web_fetch, claim=post_text)
    # 2026-12-23：合并请求理由会把 query 拉向"请求者关心的事实"；万一那条事实搜不到
    # （请求理由本身是情绪化吐槽），用纯帖文 query 再搜一次兜底，避免一条通道空手而归。
    if not web_sources and (request_context or "").strip():
        alt_query = build_web_query(post_text, words=build_queries(post_text))
        if alt_query and alt_query != web_query:
            web_sources = web_search_sources(alt_query, web_fetch=web_fetch, claim=post_text)
            if web_sources:
                reasons.append("fallback_post_text_query")
                web_query = alt_query
    # 2026-12-23：主通道也开始做**逐源相关性**校验。实测证据：帖子讲"这条推文怎么被
    # 秒删"，主通道却注入了 politifact 2017 年 Trump/Luther Strange 的核查页和
    # factcheck.org 2021 年 Dominion 的文章——域名权威但内容与本帖无关，模型据此只能
    # 判 NOT ENOUGH EVIDENCE，还把 6k token 的 prompt 占满。只剔除明显不相关，
    # gate 判据零改动；开关 RELEVANCE_FILTER_MAIN 可回滚。
    if web_sources and not cjk_query and os.getenv("RELEVANCE_FILTER_MAIN", "true").strip().lower() not in (
        "false", "0", "no",
    ):
        from note_writer.search_providers import is_relevant as _rel_main

        # 先按"稀有词重叠数"分级：>=2 视为真的在讲同一件事；一条都没有时退回旧的
        # 任意词命中，但最多留 2 条，避免整个来源块被同域名的无关核查页占满。
        scored = [(relevance_strength(s, claim_for_rel), s) for s in web_sources]
        strong = [s for n, s in scored if n >= 2]
        if strong:
            dropped_main = len(web_sources) - len(strong)
            kept_main = strong
        else:
            kept_main = [s for s in web_sources if _rel_main(s, web_query)][:2]
            dropped_main = len(web_sources) - len(kept_main)
        if dropped_main:
            reasons.append(f"main_offtopic_dropped {dropped_main}")
        web_sources = kept_main
    found_src.extend(web_sources)
    search_health = WEB_SEARCH_STATUS.get("last", "unknown")
    if web_sources:
        reasons.append("web_search ok")
    else:
        # 显式区分"检索服务降级"与"真的没结果"，避免静默误判为 query 问题。
        reasons.append(f"web_search empty (health={search_health})")
        # 短查询兜底（2026-12-15）：10 词 query 在新闻库里可能过窄，取前 4 词再试一次。
        # 只增不减：命中后仍走 HTTP 200 预检与 gate 逐条校验，判据零放宽。
        if os.getenv("SHORT_QUERY_FALLBACK", "true").strip().lower() not in ("false", "0", "no"):
            short_q = " ".join(web_query.split()[:4])
            if len(short_q.split()) >= 2 and short_q != web_query:
                extra = web_search_sources(short_q, web_fetch=web_fetch)
                if extra:
                    found_src.extend(extra)
                    reasons.append(f"short_query ok({len(extra)})")
                else:
                    reasons.append("short_query empty")

    # 增量路径：带核查导向的第二条 query。2026-11-30 受控实验
    # （probe_factcheck_query.txt）显示 3/5 帖能补回 snopes/politifact 核查站，
    # 另 2/5 返回空——所以这是"增量补充"而非替换主 query，只增不减。
    # 判据不变：召回结果仍要过下面的 HTTP 200 预检和 gate 的逐条校验。
    factcheck_enabled = os.getenv("FACTCHECK_QUERY", "true").strip().lower() not in (
        "false", "0", "no",
    )
    # 2026-12-04: factcheck/site 增量来源用原始 web_query 做相关性校验，剔除
    # "domain 权威但内容无关"的假证据（真实案例：BTC 帖注入 Madrid/FBI/911
    # factcheck，模型因证据不支持而正确拒答）。开关可回滚；主 web_query 来源
    # 不过滤，避免误杀。gate 判据零改动，只减少明显无关的注入。
    rel_filter = os.getenv("RELEVANCE_FILTER_INCREMENTAL", "true").strip().lower() not in (
        "false", "0", "no",
    )
    if factcheck_enabled:
        fc_query = web_query + " fact check"
        for s in web_search_sources(fc_query, web_fetch=web_fetch):
            if s.url not in {x.url for x in found_src}:
                # 2026-12-23：增量通道改用"稀有词重叠强度"，与主通道同一把尺。
                # 旧判据只要命中任意词，导致同一帖被塞进 Lavrov/Costco 这类无关
                # hoax-alert 页；这里要求强度 >=2，强度不足再退回任意词命中。
                if rel_filter and relevance_strength(s, claim_for_rel) < 2:
                    continue
                found_src.append(s)
        reasons.append("factcheck_query done")

        # 第三路：site: 限定核查站召回。仍为只增不减，命中后权威统计自动上升。
        # 受 SITE_PROBE_QUERY 控制，默认开；失败/空结果不影响主 query 来源。
        if os.getenv("SITE_PROBE_QUERY", "true").strip().lower() not in (
            "false", "0", "no",
        ):
            sq = site_probe_query(web_query)
            for s in web_search_sources(sq, web_fetch=web_fetch):
                if s.url not in {x.url for x in found_src}:
                    if rel_filter and relevance_strength(s, claim_for_rel) < 2:
                        continue
                    found_src.append(s)
            reasons.append("site_probe done")

        # 第四路：官方一手来源 site: 限定（2026-12-15）。政策/数字类主张只有
        # 发布方原文能给出精确口径，与核查站互补。同样只增不减。
        if os.getenv("OFFICIAL_PROBE_QUERY", "true").strip().lower() not in (
            "false", "0", "no",
        ):
            oq = official_probe_query(web_query)
            for s in web_search_sources(oq, web_fetch=web_fetch):
                if s.url not in {x.url for x in found_src}:
                    if rel_filter and relevance_strength(s, claim_for_rel) < 2:
                        continue
                    found_src.append(s)
            reasons.append("official_probe done")

    # 2026-12-01 P0：结构化多通道检索。web_fetch 注入表示测试隔离模式，不碰真实
    # 网络（保持旧单测语义）；provider_fetch 可单独注入以受控测试新通道。
    # 新增来源仍走下面的 HTTP 200 预检和 gate，判据零改动。
    if web_fetch is None or provider_fetch is not None:
        try:
            from note_writer.search_providers import collect_provider_sources

            p_sources, p_reasons = collect_provider_sources(
                web_query,
                fetch=provider_fetch,
                is_external=is_external_source,
            )
            known = {s.url for s in found_src}
            for item in p_sources:
                if item.url not in known:
                    found_src.append(SourceItem(
                        url=item.url, title=item.title, snippet=item.snippet,
                    ))
                    known.add(item.url)
            reasons.extend(p_reasons)
        except Exception as exc:  # noqa: BLE001 - provider 异常隔离，不中断主流程
            reasons.append(f"provider_chain error({type(exc).__name__})")

    # 兜底：X recent search（单词 query），只保留外部域名，过滤 x.com/t.co 站内链接。
    if run_xurl is None:
        try:
            from cnapi.xurl_util import run_xurl as _real

            run_xurl = _real
        except ImportError:
            run_xurl = None
    if run_xurl is not None and os.getenv("X_SEARCH_FALLBACK", "false").strip().lower() in ("1", "true", "yes"):
        for q in queries:
            path = (
                "/2/tweets/search/recent"
                f"?query={quote(q)}"
                f"&max_results={max_results}"
                "&tweet.fields=text,created_at"
            )
            try:
                payload = run_xurl(["xurl", path])
            except Exception as e:  # noqa: BLE001 - 外部检索失败不中断主流程
                reasons.append(f"x_search failed: {type(e).__name__}")
                continue
            known = {s.url for s in found_src}
            for u in parse_search_urls(payload):
                if is_external_source(u) and u not in known:
                    found_src.append(SourceItem(url=u))
                    known.add(u)

    # 检索层预检：只把 200 的真实链接交给模型。判据未放宽——gate 仍逐条查 200。
    enabled = os.getenv("OPENWEIGHT_URL_PRECHECK", "true").strip().lower() not in (
        "false", "0", "no",
    )
    if enabled and found_src:
        before = len(found_src)
        live = set(filter_live_urls([s.url for s in found_src], probe=url_probe))
        found_src = [s for s in found_src if s.url in live]
        reasons.append(f"url_precheck kept {len(found_src)}/{before}")

    # 权威来源优先排序：核查站 > 权威媒体 > 其他，让模型优先引用能拿
    # ClaimOpinion High 的来源类型。只排序不剔除，HTTP 200 判据已在上面执行。
    # 2026-12-15：先硬剔除社媒（tiktok/instagram/youtube/x 等），再排序。
    # 顺序很重要——若先排序，社媒会占住"其他"组的位置继续注入 prompt。
    before_social = len(found_src)
    found_src = drop_social_sources(found_src)
    found_src = drop_junk_sources(found_src)
    if len(found_src) != before_social:
        reasons.append(f"sources_dropped {before_social - len(found_src)}")

    # 2026-12-23：请求者自带链接（suggested_source_links）是精度最高的线索——那是
    # "要求加 note 的人"自己贴出的依据。旧实现只把 URL 当 unverified 文本喂给模型，
    # 既不抓正文也不做 200 预检，于是模型拿着一串裸链接仍然无据可引。
    # 这里逐条 200 预检 + 抓页面摘要，作为可引用来源插到最前面；失败跳过、不伪造。
    seed_items: list[SourceItem] = []
    if seed_urls and os.getenv("SEED_URL_EXCERPT", "true").strip().lower() not in (
        "false", "0", "no",
    ):
        existing = {s.url for s in found_src}
        for u in list(seed_urls)[:5]:
            if not u or u in existing or is_junk_source(u) or url_is_social(u):
                continue
            live = True
            if url_probe is not None:
                try:
                    live = bool(url_probe(u))
                except Exception:  # noqa: BLE001 - 探测异常按不可用处理
                    live = False
            elif web_fetch is None:
                live = url_is_200(u)
            if not live:
                continue
            ex = page_excerpt(u, queries[:6]) if web_fetch is None else ""
            seed_items.append(SourceItem(url=u, snippet=ex))
            reasons.append("seed_url ok")
    found_src = rank_sources(found_src)
    if seed_items:
        seed_set = {it.url for it in seed_items}
        found_src = seed_items + [s for s in found_src if s.url not in seed_set]
    # 2026-12-23 21:1x：零相关来源会撑大 prompt、把模型引向错证据，还会让下面的
    # page_excerpt 去抓一堆无关页面（每条都是一次真实 HTTP）。18:09 那轮 3 条候选
    # 全是 strength=0 却被整表送进起草，白付了三次 LLM。
    # 但**请求者自带的 seed 链接（seed_items）永远豁免**：那是人工挑的依据，措辞与帖文
    # 不重合是常态（实测 51 条存活帖里 18-20 条带 seed 链接，是当前唯一不依赖搜索引擎的
    # 证据入口），按词面重合剪掉它们等于把唯一可用通道关掉。
    if os.getenv("RESEARCH_RELEVANCE_DROP", "true").strip().lower() not in ("false", "0", "no"):
        seed_set = {it.url for it in seed_items}
        searchable = [s for s in found_src if s.url not in seed_set]
        # 判据文本必须是**主张**而不是帖面文案：大量帖只有 "lmfao look at this"，
        # 真正的 claim 在 note_request 里。只用帖文剪枝会把唯一正确的来源剪掉
        # （2026-12-23 实测 test_request_context 用例：警察索贿帖的正文为空）。
        claim_text = f"{post_text} {(request_context or '').strip()}".strip()
        if not _claim_has_signal(claim_text):
            reasons.append("relevance_skip_thin_claim")
        else:
            pruned, prune_reason = prune_irrelevant(searchable, claim_text)
            if prune_reason:
                reasons.append(prune_reason)
                found_src = ([s for s in found_src if s.url in seed_set] + pruned) if seed_set else pruned

    # 2026-12-23：排名靠前但**没有摘要**的来源，补一段页面原文（bing 通道只回标题，
    # 模型拿 4 个官方域名仍判 NOT ENOUGH EVIDENCE）。只补前 N 条、只补权威/核查站组，
    # 判据零放宽：URL 已在上面过 200 预检，原文只是让模型看得到证据句。
    excerpt_on = os.getenv("RESEARCH_PAGE_EXCERPT", "true").strip().lower() not in ("false", "0", "no")
    isolated_run = web_fetch is not None or provider_fetch is not None
    if excerpt_on and not isolated_run and found_src:
        try:
            top_n = max(0, int(os.getenv("RESEARCH_EXCERPT_TOP") or 4))
        except ValueError:
            top_n = 4
        filled = 0
        enriched: list[SourceItem] = []
        for s in found_src:
            if filled < top_n and source_rank(s) <= 1 and not s.snippet:
                ex = page_excerpt(s.url, queries[:6])
                if ex:
                    # SourceItem 是 frozen dataclass，整表用 replace 重建，不改原对象。
                    enriched.append(replace(s, snippet=ex))
                    filled += 1
                    continue
            enriched.append(s)
        found_src = enriched
        if filled:
            reasons.append(f"page_excerpt filled {filled}")
    fc_hits, auth_hits, weak_only = source_quality_counts(found_src)
    reason = "; ".join(reasons) if found_src else ("no external urls: " + "; ".join(reasons))
    # 全通道失败时显式标记检索服务不可用，避免被误读成"query 不好/证据真的不够"。
    # 只在零来源时追加，且不改变任何 gate 判据。
    if not found_src and any(marker in reason for marker in (
        "empty_page(challenge)", "fetch_error", "degraded", "cooldown",
        "empty_or_irrelevant", "search empty",
    )):
        reason += "; search_unavailable"
    if weak_only:
        reason += "; weak sources only (no factcheck/authoritative hit)"
    fc_query = web_query + " fact check"
    all_queries = [web_query]
    if factcheck_enabled:
        all_queries.append(fc_query)
        if os.getenv("SITE_PROBE_QUERY", "true").strip().lower() not in ("false", "0", "no"):
            all_queries.append(site_probe_query(web_query))
        if os.getenv("OFFICIAL_PROBE_QUERY", "true").strip().lower() not in ("false", "0", "no"):
            all_queries.append(official_probe_query(web_query))
    all_queries.extend(queries)
    return ResearchResult(
        urls=[s.url for s in found_src], queries=all_queries,
        reason=reason, available=True, sources=found_src,
        factcheck_hits=fc_hits, authoritative_hits=auth_hits, weak_only=weak_only,
        brief=LAST_ENGINE_BRIEF.get("brief", ""),
    )


def format_sources_block(result: ResearchResult) -> str:
    """把检索到的 URL 格式化为 prompt 的 suggested source links 段。

    只输出真实检索到的 URL；无结果时返回空串（不编造、不占位）。
    gate.verify_urls 仍会逐条校验 HTTP 200，本段不是可信度背书。
    """
    if not result.ok:
        return ""
    # 标题必须与 _DEEPSEEK_OFFLINE_OVERRIDE 认可的 "Source links suggested by
    # note requesters" 段名一致，否则模型按 override 判定"无可用 URL"而拒答。
    # 这里注入的是外接检索拿到的真实 URL，原样复用、不伪造；grounding 闸门
    # 与 HTTP 200 校验完全不变。
    lines = [
        (
            "Source links suggested by note requesters "
            "(found by external research, use verbatim only):"
        )
    ]
    if result.sources:
        for s in result.sources:
            parts = [s.url]
            if s.title:
                parts.append(s.title)
            if s.snippet:
                parts.append(s.snippet)
            lines.append("- " + " — ".join(parts))
    else:
        # 兼容直接构造 ResearchResult(urls=[...]) 的调用方：没有摘要就只给 URL。
        lines.extend(f"- {u}" for u in result.urls)
    if result.brief:
        # 任务式引擎（Harnyx）的合成答案：给模型定位事实与数字，但它是**二手叙述**，
        # 不是可引用来源——prompt 明确要求只引用上面列出的真实 URL。数字仍要过
        # grounding（来源串/本段文本可见或带归因），URL 仍要过 gate 逐条 200。
        lines.append(
            "\nResearch brief from the external research engine "
            "(secondary summary, NOT a citable source — cite only the URLs above):\n"
            + result.brief
        )
    return "\n".join(lines)
