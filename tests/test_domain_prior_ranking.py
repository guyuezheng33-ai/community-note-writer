"""改造一：低 CRH 域来源的候选在 best-of-N 中被显著降权，但不被拒绝。

离线夹具：同一条 claim（同一 evaluate_note 分数）分别配高域来源与低域来源，
验证高域候选被选中；再验证"降权不是拒绝"的三条边界。gate 全部 mock，不联网。
"""
import csv
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from note_writer import domain_prior as dprior
from note_writer import gate as gate_mod
from note_writer import research

CLAIM = "The photo is not from 2026; according to the source, it was taken in 2019."
HIGH_URL = "https://www.reuters.com/world/photo-2019-check"
HIGH_URL_2 = "https://edition.cnn.com/2019/photo"
LOW_URL = "https://www.trustamai.com/blog/photo-2019"


def _write_table(dirpath: str) -> str:
    path = os.path.join(dirpath, "domain_prior_full.csv")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["domain", "n", "crh", "smoothed_rate"])
        w.writeheader()
        w.writerow({"domain": "reuters.com", "n": 5000, "crh": 760, "smoothed_rate": 0.1524})
        w.writerow({"domain": "cnn.com", "n": 9000, "crh": 1200, "smoothed_rate": 0.1336})
        w.writerow({"domain": "lowrate.example", "n": 400, "crh": 10, "smoothed_rate": 0.0294})
    with open(os.path.join(dirpath, "domain_prior_full.meta.json"), "w", encoding="utf-8") as fh:
        json.dump({"low_threshold": 0.0, "p10": 0.08}, fh)
    return path


class DomainPriorFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.table = _write_table(self.tmp.name)
        self.tilt = os.path.join(self.tmp.name, "domain_tilt.json")
        self.env = mock.patch.dict(os.environ, {
            "DOMAIN_PRIOR_TABLE": self.table, "DOMAIN_TILT_PATH": self.tilt,
            "DOMAIN_LOW_PENALTY": "", "DOMAIN_LOW_THRESHOLD": "", "DOMAIN_UNKNOWN_PRIOR": "",
            "MIN_CLAIM_SCORE": "-1.5", "SOURCE_TIE_BAND": "0.1",
        })
        self.env.start()
        dprior.reset_caches()

    def tearDown(self):
        self.env.stop()
        dprior.reset_caches()
        self.tmp.cleanup()

    def _pick(self, scored: list[tuple[str, float]], authority: int = 0):
        notes = [SimpleNamespace(note_text=t, source_authority=authority, weak_sources_only=False)
                 for t, _ in scored]
        scores = dict(scored)

        def fake_gate(text, post_id, **kw):
            return gate_mod.GateResult(True, "passed", claim_opinion_score=scores[text],
                                       url_valid=True, char_count=80)

        ctx = {"run_id": "t", "log_path": os.path.join(self.tmp.name, "e.jsonl"),
               "domain_cfg": dprior.config(), "domain_tilt": dprior.load_tilted_domains()}
        with mock.patch.object(main_mod, "gate", side_effect=fake_gate), \
             mock.patch.object(main_mod, "_log"):
            best, g = main_mod._best_gated_candidate(notes, "p1", ctx, context_text="ctx")
        return best.note_text if best else None, g


class TestSameClaimHighVsLowDomain(DomainPriorFixture):
    def test_equal_claim_high_domain_wins(self):
        high = f"{CLAIM} {HIGH_URL}"
        low = f"{CLAIM} {LOW_URL}"
        # 低域候选放在前面，排除"先到先得"
        chosen, _ = self._pick([(low, -0.40), (high, -0.40)])
        self.assertEqual(chosen, high)

    def test_low_domain_slightly_higher_claim_still_loses(self):
        """低域候选 claim 高 0.5 分，仍输给高域候选（扣分 1.0）。"""
        high = f"{CLAIM} {HIGH_URL}"
        low = f"{CLAIM} {LOW_URL}"
        chosen, _ = self._pick([(low, -0.10), (high, -0.60)])
        self.assertEqual(chosen, high)

    def test_mixed_sources_rank_between(self):
        """一半低域 URL 的候选扣 0.5：输给纯高域，赢过纯低域。"""
        high = f"{CLAIM} {HIGH_URL}"
        mixed = f"{CLAIM} {HIGH_URL_2} {LOW_URL}"
        low = f"{CLAIM} {LOW_URL}"
        self.assertEqual(self._pick([(mixed, -0.40), (high, -0.40)])[0], high)
        self.assertEqual(self._pick([(low, -0.40), (mixed, -0.40)])[0], mixed)

    def test_subdomain_resolves_to_parent(self):
        p = dprior.url_prior(HIGH_URL_2, dprior.config(), set())
        self.assertEqual((p.domain, p.source, p.low), ("cnn.com", "table", False))


class TestDownweightIsNotRejection(DomainPriorFixture):
    def test_single_low_domain_candidate_is_still_selected(self):
        low = f"{CLAIM} {LOW_URL}"
        chosen, g = self._pick([(low, -0.40)])
        self.assertEqual(chosen, low)
        self.assertTrue(g.passed)

    def test_much_higher_claim_low_domain_beats_weak_high_domain(self):
        """扣分有上限：低域候选 claim 高出 1.5 分时仍能胜出（不压死好候选）。"""
        high = f"{CLAIM} {HIGH_URL}"
        low = f"{CLAIM} {LOW_URL}"
        chosen, _ = self._pick([(low, 1.20), (high, -0.30)])
        self.assertEqual(chosen, low)

    def test_penalty_never_touches_gate_floor(self):
        """扣分只进排序键：gate 的硬地板判据不读 domain_prior。"""
        import inspect
        self.assertNotIn("domain", inspect.getsource(gate_mod.gate))

    def test_penalty_zero_restores_old_ordering(self):
        with mock.patch.dict(os.environ, {"DOMAIN_LOW_PENALTY": "0"}):
            dprior.reset_caches()
            high = f"{CLAIM} {HIGH_URL}"
            low = f"{CLAIM} {LOW_URL}"
            chosen, _ = self._pick([(low, -0.10), (high, -0.60)])
        self.assertEqual(chosen, low)


class TestKnownLowRateDefaultNotPenalised(DomainPriorFixture):
    def test_known_low_rate_domain_not_low_by_default(self):
        p = dprior.url_prior("https://lowrate.example/x", dprior.config(), set())
        self.assertEqual(p.source, "table")
        self.assertFalse(p.low)

    def test_threshold_env_enables_rate_based_low(self):
        with mock.patch.dict(os.environ, {"DOMAIN_LOW_THRESHOLD": "0.05"}):
            p = dprior.url_prior("https://lowrate.example/x", dprior.config(), set())
        self.assertTrue(p.low)


class TestTiltFileFeedsRanking(DomainPriorFixture):
    def test_tilted_known_domain_is_downweighted(self):
        with open(self.tilt, "w", encoding="utf-8") as fh:
            json.dump({"downweighted": [{"domain": "reuters.com", "rule": "A_high_rate"}]}, fh)
        p = dprior.url_prior(HIGH_URL, dprior.config(), dprior.load_tilted_domains())
        self.assertEqual((p.source, p.low), ("tilt", True))
        a = f"{CLAIM} {HIGH_URL}"
        b = f"{CLAIM} {HIGH_URL_2}"
        self.assertEqual(self._pick([(a, -0.40), (b, -0.40)])[0], b)

    def test_corrupt_tilt_file_is_ignored(self):
        with open(self.tilt, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(dprior.load_tilted_domains(), set())


class TestResearchOrdering(DomainPriorFixture):
    def test_known_domain_before_unknown_within_same_group(self):
        srcs = [research.SourceItem(url=LOW_URL), research.SourceItem(url="https://cnn.com/a"),
                research.SourceItem(url="https://www.snopes.com/fact-check/x")]
        ranked = [s.url for s in research.rank_sources(srcs)]
        self.assertEqual(ranked[0], "https://www.snopes.com/fact-check/x")
        self.assertEqual(ranked[-1], LOW_URL)
        self.assertEqual(len(ranked), 3)  # 只排序不剔除

    def test_flag_off_keeps_retrieval_order(self):
        with mock.patch.dict(os.environ, {"RESEARCH_KNOWN_DOMAIN_FIRST": "false"}):
            srcs = [research.SourceItem(url=LOW_URL), research.SourceItem(url="https://www.example-x.org/a")]
            self.assertEqual([s.url for s in research.rank_sources(srcs)],
                             [LOW_URL, "https://www.example-x.org/a"])


class TestShippedTable(unittest.TestCase):
    """真实全量域表（data/tables/domain_prior_full.csv）上的 12-04 三个站点。"""

    def setUp(self):
        if not os.path.isfile(dprior.DEFAULT_TABLE_PATH):
            self.skipTest("domain_prior_full.csv not built")
        self.env = mock.patch.dict(os.environ, {"DOMAIN_PRIOR_TABLE": "", "DOMAIN_TILT_PATH": os.devnull,
                                                "DOMAIN_LOW_THRESHOLD": "", "DOMAIN_UNKNOWN_PRIOR": ""})
        self.env.start()
        dprior.reset_caches()

    def tearDown(self):
        self.env.stop()
        dprior.reset_caches()

    def test_1204_obscure_domains_are_unknown_and_mainstream_known(self):
        cfg = dprior.config()
        for u in ("https://www.trustamai.com/blog/x", "https://antigravityban.com/appeal",
                  "https://www.diplomacyandlaw.com/post/x"):
            self.assertEqual(dprior.url_prior(u, cfg, set()).source, "unknown", u)
        for u in ("https://www.gov.uk/pip", "https://www.reuters.com/x", "https://apnews.com/x",
                  "https://www.snopes.com/x", "https://leadstories.com/x"):
            p = dprior.url_prior(u, cfg, set())
            self.assertEqual((p.source, p.low), ("table", False), u)


if __name__ == "__main__":
    unittest.main()
