"""2026-12-15 晚间：query 构造三处修复的回归。

真实事故：三帖的 query 分别被污染成
  'NYPD Love WFUFElLcAC white man doesn see https guy'
  '2 thousand AI Wrote L4exLclR8W spring enrolled worked year essay'
  'Pakistani Fighter Jet Destroyed Afghan R0QJ7M0Hqi forces https'
→ Bing News 返回 0 条 → 模型只能报 NOT ENOUGH EVIDENCE。
"""

from __future__ import annotations

import pytest

from note_writer import research as R

_NYPD = (
    "A white man punches a black guy in front of the NYPD after the guy sexually "
    "assaulted his wife.  The NYPD doesn\u2019t arrest the white guy or anything "
    "because they know.  Love to see it. https://t.co/WFUFElLcAC"
)
_AI = (
    "In the spring of 2025, I enrolled an AI agent in an online, accredited college. "
    "It worked for over a year and finally graduated with an associates degree. "
    "Wrote an essay about the entire experience: https://t.co/L4exLclR8W"
)
_JET = (
    "Pakistani  Fighter Jet Destroyed  A Pakistani fighter jet was reportedly shot "
    "down after attempting to breach Afghan airspace. https://t.co/R0QJ7M0Hqi"
)


@pytest.mark.parametrize("post", [_NYPD, _AI, _JET])
def test_no_url_artifacts_in_query(post: str) -> None:
    q = R.build_web_query(post)
    tokens = {t.lower() for t in q.split()}
    for junk in ("https", "http", "t.co", "co", "www"):
        assert junk not in tokens, q
    # t.co 短码本体不能出现
    assert not any(t.isalnum() and any(c.isupper() for c in t[1:]) for t in tokens), q


def test_year_not_turned_into_magnitude() -> None:
    assert "2025" in R.normalize_numbers("In the spring of 2025")
    assert "2 thousand" not in R.normalize_numbers("In the spring of 2025")


def test_large_money_still_normalized() -> None:
    assert R.normalize_numbers("moved $4,200,000,000.00") == "moved $4.2 billion"


def test_contraction_not_fragmented() -> None:
    q = R.build_web_query("The NYPD doesn\u2019t arrest him")
    assert "doesn" not in {t.lower() for t in q.split()}


def test_lead_sentence_keeps_object_words() -> None:
    q = " ".join(R.build_web_query(_NYPD).split()[:6])
    low = q.lower()
    assert "nypd" in low
    assert "black" in low or "punches" in low


def test_strip_links_and_handles() -> None:
    out = R.strip_links_and_handles("see @user #tag here https://t.co/abc123 end")
    assert "@" not in out and "#" not in out
    assert "t.co" not in out and "abc123" not in out
    assert "end" in out


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
