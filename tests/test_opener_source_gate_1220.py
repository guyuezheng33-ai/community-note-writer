"""2026-12-20 两条硬闸 + 标签档级排序。

依据（线上 5 条已定性 note：1 helpful / 4 not helpful，逐条打开正文）：
  - 2/4 CRNH 以 "According to <source>" 开头（MSN、OpenAI）；
  - 2/4 的唯一来源是转载页/小报（msn.com、SDP Noticias）；
  - 唯一 helpful 那条开头就是结论本体，来源是一手报道；
  - 4 条 CRNH 的标签全带 missing_important_context，helpful 那条是硬错误。
所以：归因框架开头 → 拦；聚合宿主 → 拦；同 claim 档内硬错误标签优先。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import gate as g

CONTEXT = "Aeromexico pilot argument with JFK controller happened early Sunday August 25 2024."


class OpenerGate(unittest.TestCase):
    def setUp(self):
        self._old = {k: os.environ.get(k) for k in
                     ("GATE_HEDGE_OPENER", "HEDGE_OPENER_PATTERNS")}
        os.environ.pop("GATE_HEDGE_OPENER", None)
        os.environ.pop("HEDGE_OPENER_PATTERNS", None)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_according_to_opener_blocked(self):
        ok, reason = g.check_hedge_opener(
            "According to MSN, Epic Games confirmed Scott Pilgrim, not Family Guy. "
            "https://www.polygon.com/x")
        self.assertFalse(ok)
        self.assertIn("attribution opener", reason)

    def test_spanish_opener_blocked(self):
        ok, _ = g.check_hedge_opener(
            "Según SDP Noticias, el incidente ocurrió el 25 de agosto. https://sdpnoticias.com/x")
        self.assertFalse(ok)

    def test_leading_quote_and_markdown_stripped(self):
        ok, _ = g.check_hedge_opener('**"According to Reuters, the fire was arson."**')
        self.assertFalse(ok)

    def test_absence_form_passes(self):
        ok, reason = g.check_hedge_opener(
            "No official BCCI announcement of this policy was found; ESPN reported on "
            "3 January that the board denied it. https://espn.com/x")
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_conclusion_first_passes(self):
        ok, _ = g.check_hedge_opener(
            "Andoni did not kill Shelao; he knocked him out in 25 seconds. https://enagenda.com.ar/x")
        self.assertTrue(ok)

    def test_note_that_is_only_a_url_passes(self):
        ok, _ = g.check_hedge_opener("https://example.com/story")
        self.assertTrue(ok)

    def test_gate_can_be_disabled(self):
        os.environ["GATE_HEDGE_OPENER"] = "0"
        ok, _ = g.check_hedge_opener("According to MSN, x. https://msn.com/x")
        self.assertTrue(ok)

    def test_custom_patterns(self):
        os.environ["HEDGE_OPENER_PATTERNS"] = "per reports;il messaggero says"
        ok, _ = g.check_hedge_opener("Per reports, the fire was arson. https://example.com/x")
        self.assertFalse(ok)


class SourceDomainGate(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("SOURCE_DOMAIN_BLOCKLIST")
        os.environ.pop("SOURCE_DOMAIN_BLOCKLIST", None)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SOURCE_DOMAIN_BLOCKLIST", None)
        else:
            os.environ["SOURCE_DOMAIN_BLOCKLIST"] = self._old

    def test_msn_blocked(self):
        ok, reason = g.check_source_hosts(
            "Epic confirmed Scott Pilgrim, not Family Guy. "
            "https://www.msn.com/en-us/entertainment/general/ar-AA2ignYA")
        self.assertFalse(ok)
        self.assertIn("msn.com", reason)

    def test_google_news_blocked(self):
        ok, _ = g.check_source_hosts("Text. https://news.google.com/articles/abc")
        self.assertFalse(ok)

    def test_origin_outlet_passes(self):
        ok, reason = g.check_source_hosts(
            "Epic confirmed Scott Pilgrim, not Family Guy. https://www.polygon.com/x")
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_blocklist_env_override(self):
        os.environ["SOURCE_DOMAIN_BLOCKLIST"] = "sdpnoticias.com"
        ok, _ = g.check_source_hosts("Text. https://www.sdpnoticias.com/x")
        self.assertFalse(ok)
        ok2, _ = g.check_source_hosts("Text. https://www.msn.com/x")
        self.assertTrue(ok2)


class GateIntegration(unittest.TestCase):
    def setUp(self):
        self._old = {k: os.environ.get(k) for k in
                     ("GATE_HEDGE_OPENER", "SOURCE_DOMAIN_BLOCKLIST", "URL_CHECK_RETRIES",
                      "DOUBT_GATE", "CLAIM_HARD_FLOOR")}
        os.environ["URL_CHECK_RETRIES"] = "0"
        os.environ.pop("GATE_HEDGE_OPENER", None)
        os.environ.pop("SOURCE_DOMAIN_BLOCKLIST", None)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _gate(self, text):
        with mock.patch.object(g, "_probe", return_value=200), \
                mock.patch.object(g, "evaluate_claim_opinion", return_value=1.0):
            return g.gate(text, "post1", context_text=CONTEXT)

    def test_opener_blocks_before_network(self):
        with mock.patch.object(g, "_probe") as probe:
            res = g.gate("According to MSN, the argument was old, from 25 August 2024. "
                         "https://example.com/x", "post1", context_text=CONTEXT)
        self.assertFalse(res.passed)
        self.assertIn("opener gate", res.reason)
        probe.assert_not_called()

    def test_aggregator_blocks_before_network(self):
        with mock.patch.object(g, "_probe") as probe:
            res = g.gate("The argument was from 25 August 2024, not this week. "
                         "https://www.msn.com/x", "post1", context_text=CONTEXT)
        self.assertFalse(res.passed)
        self.assertIn("source gate", res.reason)
        probe.assert_not_called()

    def test_clean_note_still_passes(self):
        res = self._gate("The argument between the Aeromexico pilot and the JFK controller "
                         "was from Sunday 25 August 2024, not this week. "
                         "https://example.com/story")
        self.assertTrue(res.passed, res.reason)


class TagFloorGate(unittest.TestCase):
    """只有软标签（缺背景/过时）的 note：不该花掉 10 条/天的名额。

    实测（rate_attr_out.txt）：5 条已定性样本里唯 helpful 那条 tags 含 factual_error；
    两条软标签的全被判 not helpful，其中 claim 分最高（1.495）的那条也是 not helpful。
    """

    def setUp(self):
        self._old = os.environ.get("TAG_HARD_ERROR_REQUIRED")
        os.environ.pop("TAG_HARD_ERROR_REQUIRED", None)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("TAG_HARD_ERROR_REQUIRED", None)
        else:
            os.environ["TAG_HARD_ERROR_REQUIRED"] = self._old

    def test_soft_only_blocked(self):
        from data_models import MisleadingTag
        ok, reason = g.check_tags_hard_error([MisleadingTag.missing_important_context])
        self.assertFalse(ok)
        self.assertIn("soft-only tags", reason)

    def test_outdated_plus_missing_blocked(self):
        from data_models import MisleadingTag
        ok, _ = g.check_tags_hard_error([MisleadingTag.outdated_information,
                                         MisleadingTag.missing_important_context])
        self.assertFalse(ok)

    def test_factual_error_passes(self):
        from data_models import MisleadingTag
        ok, reason = g.check_tags_hard_error([MisleadingTag.factual_error,
                                              MisleadingTag.missing_important_context])
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_media_manipulation_passes(self):
        from data_models import MisleadingTag
        ok, _ = g.check_tags_hard_error([MisleadingTag.manipulated_media])
        self.assertTrue(ok)

    def test_no_tags_is_backward_compatible(self):
        ok, reason = g.check_tags_hard_error(None)
        self.assertTrue(ok)
        self.assertIn("no tags", reason)

    def test_gate_off_reverts(self):
        from data_models import MisleadingTag
        os.environ["TAG_HARD_ERROR_REQUIRED"] = "0"
        ok, _ = g.check_tags_hard_error([MisleadingTag.missing_important_context])
        self.assertTrue(ok)

    def test_gate_integration_blocks_soft_only(self):
        from data_models import MisleadingTag
        with mock.patch.object(g, "_probe") as probe:
            res = g.gate("The argument was from 25 August 2024, not this week. "
                         "https://example.com/x", "post1", context_text=CONTEXT,
                         tags=[MisleadingTag.missing_important_context])
        self.assertFalse(res.passed)
        self.assertIn("tag gate", res.reason)
        probe.assert_not_called()


class HardErrorRanking(unittest.TestCase):
    def test_hard_error_wins_same_claim_band(self):
        import main

        kw = dict(target=0.0, band=0.1, corr=1, authority=1, domain_prior=0.5,
                  domain_penalty=0.0)
        soft = main.candidate_rank_key(1.05, hard_error=0, **kw)
        hard = main.candidate_rank_key(1.05, hard_error=1, **kw)
        self.assertGreater(hard, soft)

    def test_hard_error_never_crosses_claim_band(self):
        import main

        kw = dict(target=0.0, band=0.1, corr=1, authority=1, domain_prior=0.5,
                  domain_penalty=0.0)
        higher_claim_soft = main.candidate_rank_key(1.35, hard_error=0, **kw)
        lower_claim_hard = main.candidate_rank_key(1.05, hard_error=1, **kw)
        self.assertGreater(higher_claim_soft, lower_claim_hard)


class HardErrorTagHelper(unittest.TestCase):
    def test_tag_detection(self):
        import main
        from data_models import MisleadingTag

        class N:
            def __init__(self, tags):
                self.misleading_tags = tags

        self.assertEqual(main._hard_error_tag(N([MisleadingTag.factual_error])), 1)
        self.assertEqual(main._hard_error_tag(N([MisleadingTag.missing_important_context])), 0)
        self.assertEqual(main._hard_error_tag(N([MisleadingTag.outdated_information])), 0)
        self.assertEqual(main._hard_error_tag(N([MisleadingTag.manipulated_media])), 1)
        self.assertEqual(main._hard_error_tag(N([])), 0)


if __name__ == "__main__":
    unittest.main()
