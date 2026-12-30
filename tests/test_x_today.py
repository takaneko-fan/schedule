"""公式 X の当日の告知と、深夜の投稿の「明日」のテスト（2026-12-30 に直した）。

- 当日の告知（「本日」「このあと」、当日の日付）も、AI で読んで検証を通れば予定に入れる。
  公式が一般に告知したイベントで、メンバー個人の居場所を明かすものではないため。
- 0〜5 時の投稿の「明日」は投稿日の当日の予定で、日付の範囲の検証で外さない。

投稿は実際の例（12/26 の年末大感謝祭、11/29 未明の「明日」の告知）に合わせて短く作り直したもの。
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

TODAY_POST = ("🌸本日開催🌸\n「高嶺のなでしこ」年末大感謝祭 2026\n個別2ショット撮影会\n"
              "📍TOC有明Convention Hall WESTホール\n⏰11:00〜18:00\nお待ちしています！\n#高嶺のなでしこ")
NIGHT_POST = "明日はこちら！\nMARQUEE祭 Vol.186\n📍Spotify O-EAST\n⏰OPEN 15:30 / START 16:00\n#高嶺のなでしこ"


def tweet(text, created, tid="2136597869775729087"):
    return {"id": tid, "created_at": created, "text": text}


def event(**values):
    """AI の返事の予定 1 件。"""
    base = {"title": "個別2ショット撮影会", "when": "today", "date_text": "", "start": "11:00", "end": "18:00",
            "station": "", "venue": "TOC有明Convention Hall WESTホール", "media": "", "members": [], "release": False}
    base.update(values)
    return base


def read(text, events, created):
    reply = ({"is_schedule": bool(events), "events": events}, (1, 1))
    out = io.StringIO()
    with mock.patch.object(fs, "x_llm_read", return_value=reply), contextlib.redirect_stdout(out):
        return fs.x_llm_candidates(tweet(text, created), "openai", "k", [0, 0]), out.getvalue()


class TodayPostTest(unittest.TestCase):
    def test_today_event_with_venue_is_published(self):
        """会場のある当日のイベントも、AI で読んで検証を通れば載せる（今までは「当日の告知」で外していた）。"""
        [c], log = read(TODAY_POST, [event()], "2026-12-25T23:30:00.000Z")  # 12/26 8:30
        self.assertNotIn("当日の告知", log)
        self.assertEqual((c["date"], c["venue"], c["times"]),
                         (date(2026, 12, 26), "TOC有明Convention Hall WESTホール", {"START": "11:00", "END": "18:00"}))
        self.assertTrue(c["today"])
        self.assertTrue(fs.x_publishable(c))

    def test_today_date_text_is_in_range(self):
        """当日の日付を書いた告知（「12/26(土)」）も範囲内（今までは投稿日の翌日からだった）。"""
        text = TODAY_POST.replace("🌸本日開催🌸", "🗓️12/26(土)")
        [c], _ = read(text, [event(when="date", date_text="12/26")], "2026-12-25T23:30:00.000Z")
        self.assertEqual(c["date"], date(2026, 12, 26))

    def test_checks_still_apply(self):
        """当日でも、本文にない会場・時刻は空にし（予定は残す。2026-12-30 の AI 主体化から）、前日の日付の予定は採らない。"""
        posted = "2026-12-25T23:30:00.000Z"
        [c], _ = read(TODAY_POST, [event(venue="幕張メッセ")], posted)
        self.assertEqual(c["venue"], "")
        [c], _ = read(TODAY_POST, [event(start="10:00")], posted)
        self.assertEqual(c["times"], {"END": "18:00"})
        text = TODAY_POST.replace("🌸本日開催🌸", "🗓️12/25(金)")
        self.assertEqual(read(text, [event(when="date", date_text="12/25")], posted)[0], [])

    def test_rule_today_candidate_waits_for_ai(self):
        """ルールで読んだ当日の告知は、投稿全体の会場・メンバーを 1 件に付けるので、確かでも載せずに AI に任せる。
        AI が読めなかったときは、今までどおり会場のない番組だけ載せる。"""
        t = tweet(TODAY_POST, "2026-12-25T23:30:00.000Z")
        [rule] = [c for c in fs.extract_x_candidates(t)]
        self.assertTrue(rule["today"] and rule["sure"])
        self.assertFalse(fs.x_publishable(rule))
        ai = [dict(rule, title="個別2ショット撮影会", ai=True)]
        with mock.patch.object(fs, "x_llm_candidates", return_value=ai), \
                mock.patch.object(fs, "AI_COMPARE_PATH", os.devnull), contextlib.redirect_stdout(io.StringIO()):
            out = fs.read_x_with_llm(t, [rule], "openai", "key", {}, [0, 0])
        self.assertEqual([c["title"] for c in out], ["個別2ショット撮影会"])
        self.assertTrue(all(fs.x_publishable(c) for c in out))
        program = dict(rule, venue="", media="ラジオ", title="Colors")
        self.assertTrue(fs.x_publishable(program))


class NightTomorrowTest(unittest.TestCase):
    def test_tomorrow_before_5am_is_same_day(self):
        """0〜5 時の投稿の「明日」は投稿日の当日。今までは範囲の検証（翌日から）で「日付が範囲外」になっていた。"""
        [c], log = read(NIGHT_POST, [event(title="MARQUEE祭 Vol.186", when="tomorrow", venue="Spotify O-EAST",
                                           start="16:00", end="")],
                        "2026-11-28T16:30:00.000Z")  # 11/29 1:30
        self.assertNotIn("日付が範囲外", log)
        self.assertEqual(c["date"], date(2026, 11, 29))
        self.assertTrue(fs.x_publishable(c))

    def test_tomorrow_in_daytime_is_next_day(self):
        [c], _ = read(NIGHT_POST, [event(title="MARQUEE祭 Vol.186", when="tomorrow", venue="Spotify O-EAST",
                                         start="16:00", end="")],
                      "2026-11-28T03:00:00.000Z")  # 11/28 12:00
        self.assertEqual(c["date"], date(2026, 11, 29))


if __name__ == "__main__":
    unittest.main()
