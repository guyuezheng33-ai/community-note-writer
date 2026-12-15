"""2026-12-12 计分期选帖硬过滤器。

只决定「这一轮处理哪些帖」，不改 selection_score / gate / 任何阈值判据。
三条依据都来自官方 tips 与当日真实 feed 样本：

1. 语言（ALLOWED_LANGS，默认 en）
   Community Notes 的 note 需要与帖同语言才可能被该语言的 rater 认可。真实
   feed 样本里 14 条 <8h 的帖中有 5 条日文、1 条德文、1 条西班牙文；英文
   writer 在这些帖上写英文 note，几乎必然被判 Not Helpful，而 CRNH 会把
   每日配额从 10 打到 5 或 2。lang 字段缺失时保留（不因缺字段误杀）。

2. note request 数（MIN_NOTE_REQUESTS，默认 0 = 不过滤，只作排序信号）
   官方 feed 里约一半帖没有任何 note request。历史 641 次 LLM 调用中有 410
   次拒答，绝大多数发生在「没人认为这帖需要 note」的帖上。配额只有 10/天
   时，把预算花在有人明确请求的帖上，产出率高得多。
   2026-12-12 曾上调到 2；2026-12-14 回退为 0（硬门槛把带 request 的老帖整片砍掉，\n   候选从 42 掉到 11，而 request 0 与 1 的 CRH 先验几乎相同，见 main._request_bucket）。\n   历史：`expected_crh_calibration.json` 显示 CRH 先验按 request 数
   分桶为 0/1 条 ≈10%、2 条 19.7%、3 条 24.4%、4 条 30.4%。request=1 与 request=0
   的命中率几乎一样（0.0967 vs 0.1013），只有 ≥2 才是真正的信号。实测 12h
   英文高曝光候选里 9 条中 4 条 ≥2，供帖够用。

3. 曝光（MIN_IMPRESSIONS，默认 0 = 关闭）
   官方 tips：note 要有评分才可能到 CRH，而评分来自帖被人看到。曝光过低的
   帖基本攒不到评分。
"""
import os


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def allowed_langs() -> set[str] | None:
    """None 表示不过滤；空串或 '*' 也视为不过滤。"""
    raw = os.getenv("ALLOWED_LANGS", "en").strip().lower()
    if not raw or raw == "*":
        return None
    return {x.strip() for x in raw.split(",") if x.strip()}


def filter_langs(posts: list) -> tuple[list, int]:
    langs = allowed_langs()
    if langs is None:
        return posts, 0
    kept, dropped = [], 0
    for p in posts:
        lang = (getattr(p.post, "lang", None) or "").strip().lower()
        if not lang or lang in langs:
            kept.append(p)
        else:
            dropped += 1
    return kept, dropped


def filter_note_requests(posts: list, floor: int | None = None) -> tuple[list, int]:
    if floor is None:
        floor = max(0, _env_int("MIN_NOTE_REQUESTS", 0))
    if floor <= 0:
        return posts, 0
    kept = [p for p in posts if len(p.note_request_suggestions or []) >= floor]
    return kept, len(posts) - len(kept)


def _impressions(p) -> int | None:
    eng = getattr(p.post, "engagement", None)
    if not isinstance(eng, dict):
        return None
    v = eng.get("impression_count")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def filter_reach(posts: list) -> tuple[list, int]:
    floor = _env_int("MIN_IMPRESSIONS", 0)
    if floor <= 0:
        return posts, 0
    kept = []
    for p in posts:
        v = _impressions(p)
        # 指标缺失不惩罚（否则 API 少给一个字段就会清空整批）
        if v is None or v >= floor:
            kept.append(p)
    return kept, len(posts) - len(kept)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("false", "0", "no", "off")


def zero_request_is_deadweight() -> bool:
    """req=0 的帖在当前配置下是否必然被放弃（用于把放弃点前移到起草之前）。

    2026-12-15：`main._zero_request_guard` 会把「req=0 且非媒体 note」的提交
    拦掉，但那个拦截发生在**起草之后** —— 每条这样的帖仍然要付一次检索 +
    LLM 起草 + evaluate_note + URL 探测的完整成本，最后的决定必然是 skip。
    实测 12-15 的 400 帖队列里 req=0 占前 30 的约 1/3，等于每轮白烧三分之
    一的预算。

    仅当以下三条同时成立时才认为"必然放弃"，任何一条不成立就退回旧行为：
      1) 不是 test_mode（test_mode 提交不消耗真实配额，guard 不生效）
      2) ZERO_REQUEST_MEDIA_ONLY 为真（guard 开启）
      3) MEDIA_NOTES 为假（否则媒体 note 仍可挂在 req=0 的帖上）
    """
    return (
        not _env_flag("TEST_MODE", False)
        and _env_flag("ZERO_REQUEST_MEDIA_ONLY", True)
        and not _env_flag("MEDIA_NOTES", True)
    )


def filter_zero_request_deadweight(posts: list, enabled: bool) -> tuple[list, int]:
    """起草前剔除 req=0 的帖：结果与"起草后被 guard 拦掉"完全一致，只省成本。"""
    if not enabled:
        return posts, 0
    kept = [p for p in posts if len(p.note_request_suggestions or []) > 0]
    return kept, len(posts) - len(kept)


def apply_all(posts: list) -> tuple[list, dict, list]:
    """按 语言 -> 曝光 -> note request 顺序过滤。

    返回 (kept, 各步丢弃数, 通过语言+曝光但未过 note-request 的名单)。
    第三项供主流程在「一条请求帖都没有」时兜底，避免整轮空转。
    """
    stats: dict[str, int] = {}
    posts, stats["lang"] = filter_langs(posts)
    posts, stats["low_reach"] = filter_reach(posts)
    pre_request = list(posts)
    posts, stats["no_request"] = filter_note_requests(posts)
    return posts, stats, pre_request