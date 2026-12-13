"""quota_ramp：服务端日上限爬坡预测的正确性与边界。"""
from datetime import date, timedelta

import pytest

from ops import quota_ramp
from ops.quota import QuotaState

TODAY = date(2026, 12, 12)


def _state(days_map: dict[str, list[str]]) -> QuotaState:
    s = QuotaState()
    s.days = {k: list(v) for k, v in days_map.items()}
    return s


def test_floor_reproduces_the_observed_5_per_day():
    """2026-12-12 实测：第 6 条 403、服务端 new_day_cap=5。

    本地近 30 天有 51 条（含准入期 test-mode），若全计入应给 8/天；实测是 5，
    所以只有「test-mode 不计配额」能解释 —— 本模块按此只数 live note。
    12-11 UTC 那天是真实 live 提交（5 条），必须计入。
    """
    days = {
        "2026-12-11": [f"t{i}" for i in range(5)],
        "2026-12-12": [f"l{i}" for i in range(5)],
        "2026-12-03": [f"a{i}" for i in range(10)],  # 准入期 test-mode，不计
    }
    s = _state(days)
    assert quota_ramp.counted_in_window(s, TODAY) == 10
    # 10 条 -> DN=10/30 -> 5*DN=1.67 -> 仍触下限 5（与服务端一致）
    assert quota_ramp.cap_for(10 / 30, base=10) == 5


def test_live_notes_from_utc_1211_are_not_dropped():
    """回归：新加坡凌晨提交的 4 条落在 UTC 12-11，曾因 LIVE_START=12-12 被漏算。"""
    days = {"2026-12-11": ["a", "b", "c", "d", "e"], "2026-12-12": ["f"]}
    s = _state(days)
    assert quota_ramp.counted_in_window(s, TODAY) == 6
    # 多算 5 条不会改变今天的下游结论（都是下限 5），但会把爬坡日期提前
    assert quota_ramp.first_day_reaching(
        quota_ramp.project_caps(s, TODAY, days=60), 15
    ) <= quota_ramp.first_day_reaching(
        quota_ramp.project_caps(_state({"2026-12-12": ["f"]}), TODAY, days=60), 15
    )


def test_cap_for_respects_floor_hard_cap_and_base():
    assert quota_ramp.cap_for(0.0) == quota_ramp.FLOOR
    assert quota_ramp.cap_for(0.0, base=2) == quota_ramp.FLOOR  # 下限恒为 5
    assert quota_ramp.cap_for(100.0) == quota_ramp.HARD_CAP  # 赛事硬顶 65
    assert quota_ramp.cap_for(4.0, base=15) == 15  # base 先生效
    assert quota_ramp.cap_for(1.0, base=None) == 5


def test_cap_for_uses_floor_not_round():
    """官方公式是 floor(min(5xDN, WL_L))；round 会在 .5 边界多算 1 条。"""
    assert quota_ramp.cap_for(1.1) == 5    # 5.5 -> floor 5（round 会给 6）
    assert quota_ramp.cap_for(1.3) == 6    # 6.5 -> floor 6（round 会给 7）
    assert quota_ramp.cap_for(2.7) == 13   # 13.5 -> floor 13
    assert quota_ramp.cap_for(2.0, base=9) == 9   # base 更低时由 base 决定


def test_project_ramps_up_when_cap_is_filled_daily():
    s = _state({"2026-12-12": [f"l{i}" for i in range(5)]})
    caps = quota_ramp.project_caps(s, TODAY, days=30, base=None)
    assert len(caps) == 30
    assert caps[0][1] >= 5
    assert caps[-1][1] > caps[0][1]  # DN 上升 -> cap 上升
    # 单调不减（DN 只增不减）
    values = [c for _, c in caps]
    assert values == sorted(values)


def test_project_respects_base_ceiling():
    s = _state({"2026-12-12": [f"l{i}" for i in range(5)]})
    caps = quota_ramp.project_caps(s, TODAY, days=56, base=15)
    assert max(c for _, c in caps) <= 15


def test_test_mode_notes_do_not_count_toward_dn():
    s = _state({"2026-12-12": [f"l{i}" for i in range(5)]})
    s.test_days = {"2026-12-12": ["l0", "l1"]}
    assert quota_ramp.counted_in_window(s, TODAY) == 3


def test_first_day_reaching_returns_none_when_unreachable():
    caps = [(TODAY + timedelta(days=i), 5) for i in range(1, 10)]
    assert quota_ramp.first_day_reaching(caps, 15) is None


def test_first_day_reaching_finds_first_hit():
    caps = [(TODAY + timedelta(days=i), 5 if i < 3 else 20) for i in range(1, 10)]
    assert quota_ramp.first_day_reaching(caps, 15) == TODAY + timedelta(days=3)


def test_ramp_note_mentions_a_date_and_the_15_per_day_target():
    s = _state({"2026-12-12": [f"l{i}" for i in range(5)]})
    note = quota_ramp.ramp_note(s, TODAY)
    assert "cap ramp:" in note
    assert "15/day" in note
    assert "2026-" in note


def test_empty_state_does_not_crash():
    s = QuotaState()
    assert quota_ramp.counted_in_window(s, TODAY) == 0
    assert quota_ramp.cap_for(0.0) == 5
    assert "cap ramp:" in quota_ramp.ramp_note(s, TODAY)


@pytest.mark.parametrize("days_ahead", [7, 14, 21, 28])
def test_projection_length_matches_request(days_ahead):
    s = _state({"2026-12-12": ["a", "b", "c", "d", "e"]})
    assert len(quota_ramp.project_caps(s, TODAY, days=days_ahead)) == days_ahead