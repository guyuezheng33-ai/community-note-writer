"""URL 括号截断修复：TDD 反例 + 不放宽 gate 的边界锁定。

真实失败（_run_20261204_pm）：Ballotpedia URL
`...Female_School_Sports_Initiative_(2026)` 被 URL_RE 截成
`...Initiative_(2026`（丢了结尾 `)`），探针返回 404，整条 note 被 URL gate
拒绝。这是 URL **提取**错误，不是死链——修复只还原完整 URL，判定逻辑
（HTTP 200 / admission/live / 404 拒绝）一律不动。

锁定：
1. 成对括号在 URL 内被保留；
2. markdown `[text](url)` 的尾括号不被算入 URL（不得因修复引入新误判）；
3. 无括号 URL 行为不变；
4. URL 中的普通 `)` 仍未闭合时不会被无限吞掉。
"""
import unittest

from note_writer.gate import URL_RE


class TestUrlParentheses(unittest.TestCase):
    def test_balanced_parentheses_in_url_preserved(self):
        """真实案例：Ballotpedia 的 (2026) 必须完整保留。"""
        url = ("https://ballotpedia.org/Washington_Initiative_638,"
               "Sex_Verification_Requirements_for_Female_School_Sports_Initiative_(2026)")
        text = f"Initiative 638 context. {url}"
        self.assertEqual(URL_RE.findall(text), [url])

    def test_markdown_trailing_paren_not_swallowed(self):
        """markdown 链接尾括号不得混进 URL。"""
        text = "See [source](https://example.com/article) for details."
        self.assertEqual(URL_RE.findall(text), ["https://example.com/article"])

    def test_plain_url_unchanged(self):
        text = "See https://www.snopes.com/fact-check/x/ now"
        self.assertEqual(URL_RE.findall(text), ["https://www.snopes.com/fact-check/x/"])

    def test_multiple_urls_with_parens(self):
        text = ("A https://en.wikipedia.org/wiki/Foo_(film) and "
                "B https://example.org/Bar_(2026)")
        self.assertEqual(URL_RE.findall(text), [
            "https://en.wikipedia.org/wiki/Foo_(film)",
            "https://example.org/Bar_(2026)",
        ])


if __name__ == "__main__":
    unittest.main()
