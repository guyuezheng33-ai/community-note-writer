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
from datetime import UTC, datetime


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


def request_floor() -> int:
    """note-request 软门槛（默认 2）。

    2026-12-18：默认从 0 改到 2。依据是本机对官方 feed 的直接探测（100 条：
    req 0=20 / 1=33 / 2=20 / 3=13 / 4=7 / 5=3 / 6=3），req>=2 占 47%，供给够
    10/天窗口；而新鲜池口径下 req 0/1 的单条 CRH 先验 6.55%，req 2/3 是
    9.66%/10.55%——差一倍。我们已提交的 35 条里 req=1 占 21 条，等于把产能
    全砸在最低先验格。12-14 用过硬门槛 2 会砍到 11 条，所以主流程里另有
    「池子 < REQUEST_POOL_MIN 就逐级放宽」的保底，避免断供。
    """
    return max(0, _env_int("MIN_NOTE_REQUESTS", 2))


def request_pool_min() -> int:
    """软门槛的保底池：低于这个数就逐级放宽（默认 10，约等于一天窗口）。"""
    return max(0, _env_int("REQUEST_POOL_MIN", 10))


def filter_note_requests(posts: list, floor: int | None = None) -> tuple[list, int]:
    if floor is None:
        floor = request_floor()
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


def _impressions_per_hour(p) -> float | None:
    """曝光速度。绝对曝光对「刚发出去的帖」是系统性惩罚：帖龄 3h 的爆款
    绝对曝光只有 10 万量级，但它 6h 后必然超过 30 万。用速度口径才能把
    这类帖放进候选池。时间戳缺失返回 None（交由调用方按"不惩罚"处理）。
    """
    v = _impressions(p)
    created = getattr(getattr(p, "post", None), "created_at", None)
    if v is None or created is None:
        return None
    moment = created if created.tzinfo is not None else created.replace(tzinfo=UTC)
    hours = (datetime.now(UTC) - moment).total_seconds() / 3600.0
    if hours <= 0:
        return None
    return v / hours


def filter_reach(posts: list) -> tuple[list, int]:
    """绝对曝光（MIN_IMPRESSIONS）或曝光速度（MIN_IMPRESSIONS_PER_HOUR）任一达标即保留。

    2026-12-16：只留绝对口径时，帖龄 <=12h 的实时 feed 400 条里只有 24 条过关，
    而这 24 条里大半是 10-12h 的旧帖；按 28,896 条 12 月真实 note 统计，写入
    时延 3-6h 的单条 CRH 率 8.64%，24-48h 只有 4.55%。绝对门槛等于把我们
    永久推向低命中区间，因此加一条速度口径放新鲜爆款进来。
    指标缺失仍不惩罚（否则 API 少给一个字段就会清空整批）。
    """
    floor = _env_int("MIN_IMPRESSIONS", 0)
    ph_floor = _env_int("MIN_IMPRESSIONS_PER_HOUR", 0)
    # 2026-12-23：带 note request 的帖单独给一条更低的曝光门槛。
    # 依据当晚实测：真实 feed 200 条里有 97 条带 >=1 request，但经过 48h 龄窗和
    # 500k 曝光门槛后只剩 1 条 —— reach 与 request 几乎互斥（爆款帖很少有人喊缺上下文，
    # 喊缺上下文的帖往往不是爆款）。整轮因此空转，W2 交不上量。
    # 未设置（-1）时行为与旧代码逐字相同。
    req_floor = _env_int("MIN_IMPRESSIONS_WITH_REQUEST", -1)
    # 两个主口径都关掉时，豁免口径一律不生效：它只能"额外放行"，绝不单独变成筛子。
    if floor <= 0 and ph_floor <= 0:
        return posts, 0
    kept = []
    for p in posts:
        v = _impressions(p)
        if v is None:
            kept.append(p)
            continue
        if req_floor > 0 and v >= req_floor and len(
                getattr(p, "note_request_suggestions", None) or []) >= 1:
            kept.append(p)
            continue
        if floor > 0 and v >= floor:
            kept.append(p)
            continue
        if ph_floor > 0:
            rate = _impressions_per_hour(p)
            if rate is None or rate >= ph_floor:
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


def zero_request_bypass_max_age() -> float:
    """req=0 新鲜帖豁免窗口（小时），<=0 表示关闭。默认 12。

    2026-12-19：榜首 105 条 live note 写入时帖龄中位 5.6h，而 12h 内候选几乎
    全是 req=0——拿「没有 request」当「没人看得到」在新鲜帖上是错的。
    """
    raw = os.getenv("ZERO_REQUEST_BYPASS_MAX_AGE_H", "12").strip()
    if not raw:
        return 12.0
    try:
        return float(raw)
    except ValueError:
        return 12.0


def _post_age_hours(p) -> float | None:
    created = getattr(getattr(p, "post", None), "created_at", None)
    if created is None:
        return None
    if isinstance(created, str):
        try:
            moment = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
    else:
        moment = created if created.tzinfo is not None else created.replace(tzinfo=UTC)
    return (datetime.now(UTC) - moment).total_seconds() / 3600.0


def filter_zero_request_deadweight(posts: list, enabled: bool) -> tuple[list, int]:
    """起草前剔除 req=0 的帖：结果与"起草后被 guard 拦掉"完全一致，只省成本。

    2026-12-19：帖龄 <= ZERO_REQUEST_BYPASS_MAX_AGE_H（默认 12）的 req=0 帖保留，
    与 main._zero_request_guard 的豁免口径保持一致（否则豁免永远轮不到）。
    """
    if not enabled:
        return posts, 0
    max_age = zero_request_bypass_max_age()
    kept = []
    for p in posts:
        if len(p.note_request_suggestions or []) > 0:
            kept.append(p)
            continue
        if max_age > 0:
            age = _post_age_hours(p)
            if age is not None and age <= max_age:
                kept.append(p)
    return kept, len(posts) - len(kept)


def relax_request_floor(
    pre_request: list, floor: int | None = None, pool_min: int | None = None
) -> tuple[list, int]:
    """软门槛保底：过门槛的池子 < pool_min 时逐级放宽（floor-1 ... 0）。

    返回 (kept, used_floor)。只要放宽到某一级能凑够 pool_min 就停；放宽到 0
    仍不够就返回 0 级结果（含 req=0，后续 zero-request deadweight 会再筛一遍）。
    目的：既把产能压到 req>=2 的高先验格，又不让某小时的 feed 缺请求帖时整轮空转。
    """
    floor = request_floor() if floor is None else floor
    pool_min = request_pool_min() if pool_min is None else pool_min
    kept, _ = filter_note_requests(pre_request, floor=floor)
    if floor > 0 and len(kept) < pool_min:
        for f in range(floor - 1, -1, -1):
            cand, _ = filter_note_requests(pre_request, floor=f)
            if len(cand) >= pool_min or f == 0:
                return cand, f
    return kept, floor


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
