"""Web 版（index.html）の言葉での検索の部品がそろっているかのテスト。

実行: python3 -m unittest discover -s tests
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

with open(os.path.join(os.path.dirname(__file__), "..", "index.html"), encoding="utf-8") as f:
    PAGE = f.read()


class WebSearchTest(unittest.TestCase):
    def test_search_box_and_handlers(self):
        """検索欄・消すボタンと、入力・変換の確定・Esc・✕ の処理がある。"""
        for part in ('id="search"', 'id="searchClear"', 'addEventListener("input"', 'addEventListener("compositionend"',
                     'e.key === "Escape"', "function onSearch()"):
            self.assertIn(part, PAGE)

    def test_visible_uses_search(self):
        """絞り込み（visible）が検索の語を見る。"""
        body = re.search(r"function visible\(r, today, showDone = state\.showDone\) \{(.*?)\n\}", PAGE, re.S).group(1)
        self.assertIn("matchesSearch(r)", body)

    def test_title_and_venue_are_highlighted_and_escaped(self):
        """予定名と会場は highlight を通す（highlight はエスケープも行う）。"""
        self.assertIn("${highlight(mediaPrefix(r) + notice.rest)}", PAGE)  # 中止・欠席の印は札にして外す
        self.assertIn("${highlight(r.venue)}", PAGE)
        body = re.search(r"function highlight\(text\) \{(.*?)\n\}", PAGE, re.S).group(1)
        self.assertIn("esc(ch)", body)

    def test_mark_color_in_both_themes(self):
        """当たった語の色（--mark）は明るい表示と暗い表示の両方にある。"""
        self.assertEqual(len(re.findall(r"--mark:", PAGE)), 2)


if __name__ == "__main__":
    unittest.main()
