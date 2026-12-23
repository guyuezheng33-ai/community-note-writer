"""2026-12-23：非拉丁帖（日/中/韩）不再被抽词正则归零。

实测动因：2135500237007659358 是日文帖，build_queries 的 `[A-Za-z]` 正则抽不到词，
research_urls 直接返回 "no query terms extracted from post"，0 来源 → 必然拒答。
"""

from __future__ import annotations

import unittest

from note_writer import research as R


class CjkPhraseTest(unittest.TestCase):
    def test_japanese_entity_segment_wins(self):
        text = ("12月22日、楠木ともりのバースデーライブが開催されました。"
                "2年前にはキャパ3000の会場を余裕で完売させていた。")
        got = R._cjk_phrase(text)
        self.assertTrue(got)
        self.assertIn("楠木", got)

    def test_korean_text_returns_something(self):
        self.assertTrue(R._cjk_phrase("중국발 항공편 도착하자마자 소독 스프레이를 뿌려댐"))

    def test_chinese_text_returns_something(self):
        self.assertTrue(R._cjk_phrase("这条推文被秒删了，官方统计却不是这个数字。"))

    def test_latin_text_returns_empty(self):
        self.assertEqual(R._cjk_phrase("inflation hit 9.1% in June 2022"), "")


if __name__ == "__main__":
    unittest.main()
