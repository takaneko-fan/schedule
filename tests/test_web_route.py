"""Web 版（index.html）の「経路」のリンク（Yahoo!乗換案内）の部品がそろっているかのテスト。

実行: python3 -m unittest discover -s tests
"""

import os
import re
import sys
import unicodedata
import unittest

sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

with open(os.path.join(os.path.dirname(__file__), "..", "index.html"), encoding="utf-8") as f:
    PAGE = f.read()

PLACES = re.findall(r'^  \["([^"]+)", "([^"]+)"\],$',
                    re.search(r"const ROUTE_PLACES = \[\n(.*?)\n\];", PAGE, re.S).group(1), re.M)


def body(name):
    return re.search(r"function " + name + r"\([^)]*\) \{(.*?)\n\}", PAGE, re.S).group(1)


def norm(text):
    """index.html の searchNorm のうち、会場名の比較に効く部分（NFKC・小文字・空白を除く）。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).lower())


def place(venue):
    return next((to for key, to in PLACES if norm(key) in norm(venue)), "")


class WebRouteTest(unittest.TestCase):
    def test_every_place_line_is_read(self):
        """対応表の行はすべて [語, 渡す名前] の形で、同じ語が 2 度出ない。"""
        table = re.search(r"const ROUTE_PLACES = \[\n(.*?)\n\];", PAGE, re.S).group(1)
        self.assertEqual(len(PLACES), len(table.splitlines()))
        self.assertEqual(len(PLACES), len({norm(key) for key, _ in PLACES}))

    def test_venues_are_sent_with_checked_names(self):
        """実際の会場名が、Yahoo!乗換案内で行き先が合うと確かめた名前になる。"""
        for venue, to in (("HMV&BOOKS SHIBUYA 6FイベントスペースA", "HMV&BOOKS SHIBUYA"),
                          ("KT Zepp Yokohama", "KTZeppYokohama"),
                          ("TOC有明Convention Hall WESTホール", "TOC有明"),
                          ("日立市池の川さくらアリーナ", "池の川さくらアリーナ"),
                          ("ヒューリックホール東京（HULIC HALL TOKYO）", "ヒューリックホール東京"),
                          ("渋谷Spotify O-EAST", "Spotify O-EAST"),
                          ("イオンモール常滑　ワンダーフォレストきゅりお内　ワンダーステージ", "イオンモール常滑")):
            self.assertEqual(place(venue), to)

    def test_unchecked_venues_have_no_route(self):
        """確かめていない会場・仮の会場は、別の場所へ案内しないように出さない。"""
        for venue in ("Shibuya LOVEZ", "東京都内某所", "オンライン", "北参道-ROADSIDE-"):
            self.assertEqual(place(venue), "")

    def test_excluded_events(self):
        """番組、中止・延期の予定、会場が複数の予定には出さない。"""
        code = body("routePlace")
        for part in ('r.venue.includes(" / ")', "mediaPrefix(r)", "!/欠席/.test(f)"):
            self.assertIn(part, code)
        self.assertIn("r.date >= today && routePlace(r) ?", PAGE)  # 終わった予定にも出さない

    def test_arrival_is_30_minutes_before_open(self):
        """到着時刻は開場の 30 分前、開場がなければ開始の 60 分前。"""
        self.assertIn("isOpen ? 30 : 60", body("routeArrival"))
        self.assertIn('type: "4"', body("routeURL"))  # 到着時刻の指定

    def test_opens_in_new_tab(self):
        """新しいタブで開き、ブラウザに止められたらリンクを出す。今のページは移動しない。"""
        code = body("openRoute")
        self.assertIn('window.open("", "_blank")', code)
        self.assertIn("btn.replaceWith(link)", code)
        self.assertNotIn(" location.href", code)

    def test_location_is_not_stored(self):
        """現在地は押したときだけ聞き、保存しない。使えなければ出発駅を聞く。"""
        self.assertEqual(PAGE.count("getCurrentPosition("), 1)
        code = body("openRoute")
        self.assertIn("getCurrentPosition(", code)
        self.assertIn("window.prompt(", code)
        self.assertEqual(re.findall(r"localStorage\.setItem\((.*?)\)", code), ["STATION_KEY, station"])


if __name__ == "__main__":
    unittest.main()
