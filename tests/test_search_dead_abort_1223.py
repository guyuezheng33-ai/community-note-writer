"""检索断线的两道闸：轮前体检（search_health）+ 连撞熔断（_search_dead_streak）。"""
import os
import sys
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from main import _search_dead_abort_after, _search_dead_streak  # noqa: E402
from ops import search_health  # noqa: E402

CHALLENGE_PAGE = "<html>anomaly detected challenge</html>"
# 真实结果页至少给 3 条**不同**来源：判活要求后端解析器能出 ≥3 条（同域多条会被去重）。
OK_PAGE = "".join(
    f'<a class="result__a" href="https://example.com/x{i}">t{i}</a>' for i in range(1, 4)
)


class TestDdgAlive(TestCase):
    def test_challenge_page_is_dead(self):
        ok, msg = search_health.ddg_alive(fetch=lambda u, p, h, t: CHALLENGE_PAGE)
        self.assertFalse(ok)
        self.assertEqual(msg, "challenge")

    def test_result_page_is_alive(self):
        ok, msg = search_health.ddg_alive(fetch=lambda u, p, h, t: OK_PAGE)
        self.assertTrue(ok)
        self.assertTrue(msg.startswith("ok:"))

    def test_network_error_is_dead(self):
        def boom(u, p, h, t):
            raise RuntimeError("tls reset")

        ok, msg = search_health.ddg_alive(fetch=boom)
        self.assertFalse(ok)
        self.assertIn("error", msg)

    def test_empty_page_is_dead(self):
        ok, msg = search_health.ddg_alive(fetch=lambda u, p, h, t: "<html></html>")
        self.assertFalse(ok)
        self.assertEqual(msg, "no_results")


class TestRetrievalOk(TestCase):
    def setUp(self):
        # 现网 .env 可能含 cache 后端（离线证据桥）；判死用例必须固定在"无强通道"配置下，
        # 否则本机 .env 一变，断言语义就漂了。
        patcher = mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "ddg,wikimedia,ddgia"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dead_when_ddg_challenges_and_harnyx_offline(self):
        with mock.patch.object(search_health, "harnyx_alive", return_value=(False, "no_key")):
            ok, detail = search_health.retrieval_ok(fetch=lambda u, p, h, t: CHALLENGE_PAGE)
        self.assertFalse(ok)
        self.assertEqual(detail["ddg"], "challenge")
        self.assertEqual(detail["harnyx"], "no_key")

    def test_harnyx_with_insufficient_credits_ledger_is_dead(self):
        # 2026-12-23 实测：余额耗尽的任务 5 秒秒失败，30 分钟冷却后又"看起来可用"，
        # 只看 available/cooldown 会让体检误判，所以用账本最后一条错误兜底。
        import datetime as _dt

        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(search_health, "_harnyx_last_record",
                               return_value={"ts": now,
                                             "error": "task failed: insufficient_credits quota exhausted"}):
            with mock.patch("note_writer.harnyx.available", return_value=True), \
                 mock.patch("note_writer.harnyx.in_cooldown", return_value=False):
                ok, msg = search_health.harnyx_alive()
        self.assertFalse(ok)
        self.assertTrue(msg.startswith("no_credits"))

    def test_harnyx_no_credits_expires_so_credit_arrival_self_heals(self):
        # 用户等官方 $100 credit、不自己充值：账本里的 insufficient_credits 不能永久生效，
        # 过期后必须允许试一次，否则到账了流水线也不会自己恢复。
        import datetime as _dt

        old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(search_health, "_harnyx_last_record",
                               return_value={"ts": old, "error": "task failed: insufficient_credits"}):
            with mock.patch("note_writer.harnyx.available", return_value=True), \
                 mock.patch("note_writer.harnyx.in_cooldown", return_value=False):
                ok, msg = search_health.harnyx_alive()
        self.assertTrue(ok)
        self.assertIn("trial", msg)

    def test_structured_only_does_not_count_as_retrieval(self):
        # 2026-12-23 实测：只有维基/DDG-IA 时整轮 12 次尝试 0 产出、白花 $0.04，
        # 所以默认不认"弱通道"。
        with mock.patch.object(search_health, "ddg_alive", return_value=(False, "challenge")), \
             mock.patch.object(search_health, "harnyx_alive", return_value=(False, "no_credits")), \
             mock.patch.object(search_health, "structured_alive",
                               return_value=(True, {"wikimedia": "ok", "ddgia": "ok"})):
            ok, detail = search_health.retrieval_ok()
            self.assertFalse(ok)
            self.assertEqual(detail["strong"], "False")
        with mock.patch.dict(os.environ, {"ALLOW_STRUCTURED_ONLY": "1"}):
            with mock.patch.object(search_health, "ddg_alive", return_value=(False, "challenge")), \
                 mock.patch.object(search_health, "harnyx_alive", return_value=(False, "no_credits")), \
                 mock.patch.object(search_health, "structured_alive",
                                   return_value=(True, {"wikimedia": "ok"})):
                self.assertTrue(search_health.retrieval_ok()[0])

    def test_alive_when_harnyx_ready_even_if_ddg_dead(self):
        with mock.patch.object(search_health, "harnyx_alive", return_value=(True, "ok")):
            ok, _ = search_health.retrieval_ok(fetch=lambda u, p, h, t: CHALLENGE_PAGE)
        self.assertTrue(ok)

    def test_cache_backend_counts_as_strong(self):
        # 离线证据桥：SEARCH_BACKENDS 含 cache 且缓存有内容时，不联网也是强通道。
        import tempfile

        tmp = tempfile.mkdtemp()
        (Path(tmp) / "abc123.json").write_text('{"sources": []}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "cache", "SEARCH_CACHE_DIR": tmp}):
            with mock.patch.object(search_health, "ddg_alive", return_value=(False, "challenge")), \
                 mock.patch.object(search_health, "harnyx_alive", return_value=(False, "no_credits")):
                ok, detail = search_health.retrieval_ok()
        self.assertTrue(ok)
        self.assertEqual(detail["strong"], "True")
        self.assertEqual(detail["cache"], "ok:1")

    def test_empty_cache_is_not_a_channel(self):
        # 空缓存 = 没有来源可用，轮前体检必须判死，否则整轮起草全拒、白烧 token。
        import tempfile

        tmp = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"SEARCH_BACKENDS": "cache", "SEARCH_CACHE_DIR": tmp}):
            with mock.patch.object(search_health, "ddg_alive", return_value=(False, "challenge")), \
                 mock.patch.object(search_health, "harnyx_alive", return_value=(False, "no_credits")):
                ok, detail = search_health.retrieval_ok()
        self.assertFalse(ok)
        self.assertEqual(detail["strong"], "False")


class TestThresholds(TestCase):
    def test_no_progress_abort_minutes_default_and_zero(self):
        from main import _no_progress_abort_minutes

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_PROGRESS_ABORT_MINUTES", None)
            self.assertEqual(_no_progress_abort_minutes(), 10.0)
        with mock.patch.dict(os.environ, {"NO_PROGRESS_ABORT_MINUTES": "0"}):
            self.assertEqual(_no_progress_abort_minutes(), 0.0)
        with mock.patch.dict(os.environ, {"NO_PROGRESS_ABORT_MINUTES": "6"}):
            self.assertEqual(_no_progress_abort_minutes(), 6.0)


class TestSearchDeadStreak(TestCase):
    def test_counts_consecutive_evidence_refusals(self):
        outs = [("submitted", "-"), ("skip", "NOT ENOUGH EVIDENCE (precheck strength=0<1)"),
                ("skip", "NOT ENOUGH EVIDENCE"), ("skip", "NOT ENOUGH EVIDENCE")]
        self.assertEqual(_search_dead_streak(outs), 3)

    def test_resets_after_any_other_outcome(self):
        outs = [("skip", "NOT ENOUGH EVIDENCE"), ("gated", "non-citable"),
                ("skip", "NOT ENOUGH EVIDENCE"), ("skip", "NOT ENOUGH EVIDENCE")]
        self.assertEqual(_search_dead_streak(outs), 2)

    def test_not_triggered_below_threshold(self):
        outs = [("skip", "NOT ENOUGH EVIDENCE")] * 2
        with mock.patch.dict(os.environ, {"SEARCH_DEAD_ABORT_AFTER": "8"}):
            self.assertEqual(_search_dead_abort_after(), 8)
        self.assertLess(_search_dead_streak(outs), 8)

    def test_threshold_env_zero_disables(self):
        with mock.patch.dict(os.environ, {"SEARCH_DEAD_ABORT_AFTER": "0"}):
            self.assertEqual(_search_dead_abort_after(), 0)
