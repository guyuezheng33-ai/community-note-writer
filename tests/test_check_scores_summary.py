"""check_scores.summarize：单行记分板的计数与口径。"""
from check_scores import summarize
from ops import quota_ramp


def _n(status: str) -> dict:
    return {"status": status}


def test_counts_and_hit_rate_use_total_as_denominator():
    notes = [_n("currently_rated_helpful")] * 2 + [_n("currently_rated_not_helpful")] + \
            [_n("needs_more_ratings")] * 7
    line = summarize(notes)
    assert "10 notes" in line
    assert "CRH 2" in line and "CRNH 1" in line and "pending 7" in line
    # HR = (2-1)/10 = +10.0%，不是 1/3
    assert "+10.0%" in line


def test_small_sample_uses_t_tier_base():
    notes = [_n("currently_rated_helpful")] * 5
    line = summarize(notes)
    assert "T<20 tier" in line
    assert "10/day" in line
    assert "WARNING" not in line  # 10 >= 35/7=5，已完成日速，不该再报不可达


def test_no_notes_does_not_crash():
    line = summarize([])
    assert "0 notes" in line
    assert "+0.0%" in line


def test_base_for_segments_match_the_published_table():
    assert quota_ramp.base_for(0.30, 30) == 500
    assert quota_ramp.base_for(0.17, 30) == 320
    assert quota_ramp.base_for(0.12, 30) == 110
    assert quota_ramp.base_for(0.07, 30) == 29
    assert quota_ramp.base_for(0.01, 30) == 3
    # 熔断门优先于 HR 分段
    assert quota_ramp.base_for(0.30, 60, crnh_recent10=8) == 2
    assert quota_ramp.base_for(0.30, 60, crnh_recent5=3) == 5