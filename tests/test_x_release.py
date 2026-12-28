"""公式 X の雑誌などの発売日と、動画の公開の扱いのテスト。

投稿は実際の例（12/24『Ray 2月号』、12/1『オシグラフ vol.5』、12/28 Dance Performance Video）に合わせて短く作り直したもの。
AI の返事は偽物で、通信しない。
実行: python3 -m unittest discover -s tests
"""

import contextlib
import io
import os
import sys
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

import fetch_schedule as fs  # noqa: E402
from fetch_schedule import GROUP, X_CATEGORY  # noqa: E402

RAY = ("📚発売スタート📚\n#橋本桃呼 #松本ももな #籾山ひめり 掲載🩷🎀💙\n『 Ray 2月号 』\n🛒\nAmazon：\nセブンネット：\n"
       "ぜひチェックお願いします🐏🌸\n#高嶺のなでしこ #たかねこ")


def tweet(text, created="2026-12-23T15:10:00.000Z", tid="2135754804471230598"):
    return {"id": tid, "created_at": created, "text": text}


def event(**values):
    """AI の返事の予定 1 件。"""
    base = {"title": "Ray 2月号", "when": "today", "date_text": "", "start": "", "end": "", "station": "", "venue": "",
            "media": "", "members": ["橋本桃呼", "松本ももな", "籾山ひめり"], "release": True}
    base.update(values)
    return base


def read(text, events, **kw):
    reply = ({"is_schedule": bool(events), "events": events}, (1, 1))
    with mock.patch.object(fs, "x_llm_read", return_value=reply), contextlib.redirect_stdout(io.StringIO()):
        return fs.x_llm_candidates(tweet(text, **kw), "openai", "k", [0, 0])


def row(**values):
    base = {"date": "2026-12-24", "open": "", "start": "", "end": "", "time_note": "", "title": "『Ray 2月号』発売",
            "category": X_CATEGORY, "members": "橋本桃呼、松本ももな、籾山ひめり", "venue": "", "media": "",
            "url": "https://x.com/takanenofficial/status/1", "names": ["Ray 2月号"]}
    base.update(values)
    return base


class InstructionTest(unittest.TestCase):
    def test_video_and_release(self):
        """動画の公開は予定にせず、雑誌などの発売日は予定にする（2026-12-28 に決めた）。"""
        self.assertIn("動画の公開", fs.X_LLM_INSTRUCTION)
        self.assertIn("TAKANEKO TUBE", fs.X_LLM_INSTRUCTION)
        self.assertIn("Web の記事・インタビューの公開", fs.X_LLM_INSTRUCTION)
        self.assertIn("release", fs.X_LLM_SCHEMA["properties"]["events"]["items"]["required"])


class ReleaseReadTest(unittest.TestCase):
    def test_release_day_post(self):
        """当日の「発売スタート」の投稿も載せる（場所がないので居場所を知らせることにならない）。"""
        [c] = read(RAY, [event()])
        self.assertEqual((c["date"], c["title"], c["members"], c["venue"], c["times"]),
                         (date(2026, 12, 24), "『Ray 2月号』発売", "橋本桃呼、松本ももな、籾山ひめり", "", {}))
        self.assertTrue(fs.x_publishable(c))
        row = fs.x_event_to_row(fs.x_event(c))
        self.assertTrue(fs.is_release(row))

    def test_one_member_and_announcement(self):
        """1 人だけが載る雑誌も入れる。予告の投稿（「12/30発売」）は日付の表記から日付を決める。"""
        text = "📚掲載情報📚\n#城月菜央 掲載\n『 BUBKA 2月号 』\n12/30(水)発売\n#高嶺のなでしこ"
        [c] = read(text, [event(title="BUBKA 2月号", when="date", date_text="12/30", members=["城月菜央"])])
        self.assertEqual((c["date"], c["title"], c["members"]), (date(2026, 12, 30), "『BUBKA 2月号』発売", "城月菜央"))

    def test_rejects(self):
        """誌名・メンバーが本文にない、時刻や会場が付いた発売日は採らない（取り違えを防ぐ）。"""
        self.assertEqual(read(RAY, [event(title="non-no 2月号")]), [])
        self.assertEqual(read(RAY, [event(members=["城月菜央"])]), [])
        self.assertEqual(read(RAY, [event(venue="Amazon")]), [])

    def test_category(self):
        """発売日の行の種類に「発売」を足す（お知らせ記事の CD の発売日も）。"""
        rows = [dict(row(), ai=True), {"title": "ニューアルバム『A World in Our Colors』2026年11月18日(水)リリース",
                                       "category": "お知らせ記事"}]
        fs.add_media(rows)
        self.assertEqual([r["category"] for r in rows], ["公式X / 発売 / AI読み取り", "お知らせ記事 / 発売"])


class ReleaseMergeTest(unittest.TestCase):
    def merge(self, rows, post_rows):
        with contextlib.redirect_stdout(io.StringIO()):
            return fs.merge_post_rows(rows, post_rows)

    def test_calendar_magazine_row(self):
        """公式カレンダーの同じ雑誌の行（種類がメディアで時刻がない）とは 1 件にまとめる。"""
        cal = {"date": "2026-12-01", "open": "", "start": "", "end": "", "time_note": "", "title": "オシグラフ vol.5✿橋本・日向端",
               "category": "メディア", "members": "橋本桃呼、日向端ひな", "venue": "", "url": "https://example.invalid/events/1"}
        out = self.merge([cal], [row(date="2026-12-01", title="『オシグラフ vol.5』発売", names=["オシグラフ vol.5"],
                                     members="橋本桃呼、日向端ひな")])
        self.assertEqual([r["title"] for r in out], ["オシグラフ vol.5✿橋本・日向端"])

    def test_announcement_and_release_day(self):
        """予告の投稿と当日の投稿の同じ雑誌は 1 件。"""
        out = self.merge([], [row(), row(url="https://x.com/takanenofficial/status/2")])
        self.assertEqual(len(out), 1)

    def test_release_event_stays(self):
        """同じ日の発売記念イベントとはまとめない（今までどおり）。"""
        live = {"date": "2026-12-24", "open": "", "start": "18:30", "end": "", "time_note": "",
                "title": "『Ray 2月号』発売記念イベント", "category": "ライブ／イベント", "members": GROUP, "venue": "HMV",
                "url": "https://example.invalid/events/2"}
        out = self.merge([live], [row()])
        self.assertEqual(len(out), 2)


if __name__ == "__main__":
    unittest.main()
