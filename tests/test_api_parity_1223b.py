"""2026-12-23 21:4x：三条真实 4xx/边界事实的回归测试。

1. `User already created a note for this post.`（真实 403 原文）必须判 duplicate，
   不能被当成 auth 把当天整批停掉。
2. CJK/emoji 按 2 计权（X 官方计权区间），否则中文 note 本地通过、服务端 400。
3. 变音字母折成 ASCII 基字母，否则 `único`→`nico`、`Latinoamérica`→`Latinoam rica`。
"""
import unittest

from note_writer.gate import count_chars
from note_writer.research import build_queries
from ops import submit_guard
from ops import quota


class TestDuplicateClassification(unittest.TestCase):
    # 真实 403 响应体原文（test_mode 对同一条帖二次提交时机位返回）
    BODY = ('{"detail":"Failed to create a note. User already created a note for this post.",'
            '"status":403,"title":"Forbidden","type":"about:blank"}')

    def test_kind_is_duplicate_not_auth(self):
        rej = submit_guard.classify(self.BODY)
        self.assertEqual(rej.kind, "duplicate")
        self.assertEqual(rej.status, 403)

    def test_detail_only_still_duplicate(self):
        rej = submit_guard.classify("Failed to create a note. "
                                    "User already created a note for this post.")
        self.assertEqual(rej.kind, "duplicate")

    def test_duplicate_does_not_halt_the_day(self):
        state = quota.QuotaState()
        rej = submit_guard.classify(self.BODY)
        decision = submit_guard.apply(state, "2123399563587551730", rej)
        self.assertFalse(decision.halted)
        self.assertIsNone(decision.new_day_cap)
        self.assertTrue(decision.mark_seen)

    def test_other_403_still_auth(self):
        rej = submit_guard.classify('{"detail":"Forbidden","status":403}')
        self.assertEqual(rej.kind, "auth")


class TestPostIneligible(unittest.TestCase):
    """真实 400：拉回来合格的帖在起草期间变得不可写。必须只影响这一条。"""

    BODY = ('{"detail":"One or more parameters to your request was invalid.",'
            '"message":"Failed to create a note. The post is ineligible to write a note '
            'via API call.","title":"Invalid Request","status":400}')

    def test_kind_is_post_ineligible(self):
        rej = submit_guard.classify(self.BODY)
        self.assertEqual(rej.kind, "post_ineligible")

    def test_does_not_halt_or_tighten(self):
        state = quota.QuotaState()
        decisions = [submit_guard.apply(state, f"21234502659279219{i}",
                                        submit_guard.classify(self.BODY)) for i in range(4)]
        self.assertFalse(any(d.halted for d in decisions))
        self.assertTrue(all(d.mark_seen for d in decisions))


class TestGateRequiresUrl(unittest.TestCase):
    """服务端正则 `^(?=[\\s\\S]*https?://\\S+)[\\s\\S]+$`：note 必须含 URL。"""

    def test_note_without_url_rejected_before_submit(self):
        from note_writer.gate import gate
        res = gate("Chile is not the only country with potable water.", "2135466684194476408",
                   context_text="Chile water potable", tags=None)
        self.assertFalse(res.passed)
        self.assertIn("no URL", res.reason)


class TestAmbiguousWriteMarksSeen(unittest.TestCase):
    """xurl 超时/空 stdout → 结果未知，服务端可能已写入；必须记 seen，别再花一次钱。"""

    def test_timeout_marks_seen_and_counts_toward_streak(self):
        rej = submit_guard.classify("xurl 子进程超时（>45s），按失败处理")
        self.assertEqual(rej.kind, "unknown")
        decision = submit_guard.apply(quota.QuotaState(), "2123450265927921906", rej)
        self.assertTrue(decision.mark_seen)
        self.assertEqual(decision.streak, 1)

    def test_three_unknowns_halt(self):
        state = quota.QuotaState()
        rej = submit_guard.classify("xurl 返回空 stdout（无输出/解码失败），按失败处理")
        halted = False
        for i in range(3):
            d = submit_guard.apply(state, f"212360456269956719{i}", rej)
            halted = halted or d.halted
        self.assertTrue(halted)


class TestWeightedCharCount(unittest.TestCase):
    URL = " https://example.org/a"

    def test_cjk_counts_double(self):
        self.assertEqual(count_chars("测" * 140 + self.URL), 281)
        self.assertEqual(count_chars("测" * 139 + self.URL), 279)

    def test_ascii_unchanged(self):
        self.assertEqual(count_chars("a" * 279 + self.URL), 280)
        self.assertEqual(count_chars("a" * 280 + self.URL), 281)

    def test_emoji_counts_double(self):
        self.assertEqual(count_chars("🙂" * 3 + self.URL), 7)

    def test_curly_dash_counts_single(self):
        # U+2014 在 [0,4351] 区间内，记 1
        self.assertEqual(count_chars("a—b" + self.URL), 4)


class TestAccentFolding(unittest.TestCase):
    def test_spanish_accents_survive_as_base_letters(self):
        post = ("No es que Chile sea el único país de Latinoamérica con agua potable. "
                "Es que somos de los pocos.")
        qs = build_queries(post, max_queries=10)
        self.assertNotIn("nico", qs)
        self.assertNotIn("rica", qs)
        self.assertNotIn("latinoam", qs)
        joined = " ".join(qs)
        self.assertIn("unico", joined)
        self.assertIn("latinoamerica", joined)

    def test_english_unaffected(self):
        qs = build_queries("Canada auto industry tariff shutdown plants layoffs workers")
        self.assertTrue(qs)
        self.assertNotIn("https", qs)


if __name__ == "__main__":
    unittest.main()
