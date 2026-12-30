"""公式 X の読み取りの AI 主体化（2026-12-30）のテスト。

- AI の予定を使い、ルールは AI が使えないとき・AI の予定がないときの代わりと、AI が取りこぼした予定の予備にする。
- 予定ごと捨てるのは日付・予定名が外れたときだけ。時刻・会場・放送局・メンバーは、本文になければその項目だけ空にする。
- 開場と部ごとの時間を受け取る。

投稿は実際の例（10/22 のオンラインサイン会・お話し会、11/27 の年末大感謝祭、12/7 MARQUEE祭、12/8 新春ライブ）に合わせて短く作り直したもの。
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
from fetch_schedule import GROUP  # noqa: E402

MARQUEE = ("🎤出演情報🎤\n『 MARQUEE祭 Vol.186 』\n🗓️12/7(月)\n⏰OPEN 14:00 / START 14:30\n📍渋谷Spotify O-EAST\n"
           "🎤19:50~20:15\n#高嶺のなでしこ")
SIGN = ("📣オンラインサイン会・お話し会📣\n明日開催！\n⏰1部：17:00~18:00 / 2部：18:20~19:20\nSHOWROOM\n"
        "#城月菜央 #涼海すう")
THANKS = ("「高嶺のなでしこ」年末大感謝祭 2026\n🗓️12月26日(土)\n📍TOC有明Convention Hall WESTホール\n"
          "『個別2ショット撮影会』\n11:00~12:00\n12:10~13:10\n『個別TikTok撮影会』\n13:40~14:40")
NEWYEAR = "『 高嶺のなでしこ 新春ライブ2027〜重大発表〜 』\n🗓️2027年1月3日(日)\n⏰OPEN 16:30 / START 17:30\n📍豊洲PIT"


def tweet(text, created="2026-12-06T12:00:00.000Z", tid="700"):
    return {"id": tid, "created_at": created, "text": text}


def event(**values):
    """AI の返事の予定 1 件（新しい形）。"""
    base = {"title": "MARQUEE祭 Vol.186", "when": "date", "date_text": "12/7", "open": "14:00", "start": "14:30", "end": "",
            "parts": [], "station": "", "venue": "渋谷Spotify O-EAST", "media": "", "members": [], "release": False}
    base.update(values)
    return base


def read(text, events, created="2026-12-06T12:00:00.000Z"):
    reply = ({"is_schedule": bool(events), "events": events}, (1, 1))
    out = io.StringIO()
    with mock.patch.object(fs, "x_llm_read", return_value=reply), contextlib.redirect_stdout(out):
        return fs.x_llm_candidates(tweet(text, created), "openai", "k", [0, 0]), out.getvalue()


class InstructionTest(unittest.TestCase):
    def test_schema_and_instruction(self):
        """開場と部ごとの時間を受け取り、出演時間を催しの開演としない指示がある。"""
        item = fs.X_LLM_SCHEMA["properties"]["events"]["items"]
        self.assertIn("open", item["required"])
        self.assertIn("parts", item["required"])
        self.assertIn("高嶺のなでしこの出演時間", fs.X_LLM_INSTRUCTION)
        self.assertIn("parts は部・時間帯ごとに", fs.X_LLM_INSTRUCTION)
        self.assertNotIn("{parts}", fs.X_LLM_INSTRUCTION)


class FieldsTest(unittest.TestCase):
    def test_open_and_start(self):
        [c], _ = read(MARQUEE, [event()])
        self.assertEqual((c["date"], c["times"]), (date(2026, 12, 7), {"OPEN": "14:00", "START": "14:30"}))
        row = fs.x_event_to_row(fs.x_event(c))
        self.assertEqual((row["open"], row["start"]), ("14:00", "14:30"))

    def test_value_not_in_text_is_emptied(self):
        """本文にない時刻・会場・放送局・メンバーは、予定を捨てずにその項目だけ空にする。"""
        [c], log = read(MARQUEE, [event(end="00:00", venue="Zepp Haneda", station="FM大阪", members=["城月菜央"])])
        self.assertEqual((c["times"], c["venue"], c["station"], c["members"]),
                         ({"OPEN": "14:00", "START": "14:30"}, "", "", GROUP))
        self.assertIn("空にした", log)

    def test_event_without_time_is_kept(self):
        """時刻の書かれていない告知も予定にする（今までは「開始時刻が本文にない」で捨てていた）。"""
        [c], _ = read(MARQUEE.replace("⏰OPEN 14:00 / START 14:30\n", ""), [event(open="", start="")])
        self.assertEqual(c["times"], {})

    def test_full_width_colon(self):
        """「1部：17:00」のように全角のコロンの後にある時刻も本文にあるとみなす。"""
        self.assertTrue(fs.x_time_in_text("17:00", "⏰1部：17:00~18:00"))
        self.assertTrue(fs.x_time_in_text("18:20", "2部：18:20~19:20"))
        self.assertFalse(fs.x_time_in_text("19:40", "12:19:40"))

    def test_parts(self):
        parts = [{"time": "1部：17:00~18:00", "members": []}, {"time": "2部：18:20~19:20", "members": []}]
        [c], _ = read(SIGN, [event(title="オンラインサイン会・お話し会", when="tomorrow", date_text="", open="", start="",
                                   venue="SHOWROOM", parts=parts, members=["城月菜央", "涼海すう"])])
        self.assertEqual(c["date"], date(2026, 12, 7))
        self.assertIn("1部:17:00~18:00", c["time_note"].replace("：", ":"))
        self.assertIn("2部", c["time_note"])
        self.assertEqual(c["members"], "城月菜央、涼海すう")

    def test_title_joined_from_heading(self):
        """AI が見出しと種目をつないだ予定名（「…年末大感謝祭 個別2ショット撮影会」）も、本文の語と合えば使う。"""
        [c], _ = read(THANKS, [event(title="高嶺のなでしこ 年末大感謝祭 個別2ショット撮影会", date_text="12月26日(土)",
                                     open="", start="11:00", end="12:00", venue="TOC有明Convention Hall WESTホール")],
                      created="2026-11-27T13:30:00.000Z")
        self.assertEqual(c["date"], date(2026, 12, 26))
        self.assertEqual(read(THANKS, [event(title="全く別の催し", date_text="12月26日(土)")],
                              created="2026-11-27T13:30:00.000Z")[0], [])

    def test_one_name_is_used_for_every_event(self):
        """『』の名前が 1 つだけの投稿は、どの予定にもその名前を付ける（公式の「…リリース記念個別特典イベント」と結び付けるため）。"""
        text = ("リリースイベントの詳細が決定！\n『 A World in Our Colors 』\n🗓️11月15日(日)\n個別握手会\n📍東京都内某所")
        [c], _ = read(text, [event(title="個別握手会", date_text="11月15日(日)", open="", start="", venue="東京都内某所")],
                      created="2026-10-26T09:30:00.000Z")
        self.assertEqual(c["names"], ["A World in Our Colors"])
        row = fs.x_event_to_row(fs.x_event(c))
        official = {"date": "2026-11-15", "title": "高嶺のなでしこ ニューアルバム『A World in Our Colors』 リリース記念個別特典イベント",
                    "category": "ライブ／イベント", "venue": "", "open": "", "start": "", "end": "", "time_note": "",
                    "members": GROUP, "url": "https://example.invalid/e", "names": [], "media": "", "station": ""}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(len(fs.merge_post_rows([official], [row])), 1)

    def test_announcement_word_in_title(self):
        """予定名の「重大発表」で捨てない（販売・受付の語のリストでは確かめない）。"""
        [c], _ = read(NEWYEAR, [event(title="高嶺のなでしこ 新春ライブ2027〜重大発表〜", date_text="2027年1月3日(日)",
                                      open="16:30", start="17:30", venue="豊洲PIT")],
                      created="2026-12-08T12:00:00.000Z")
        self.assertEqual((c["date"], c["times"]["START"]), (date(2027, 1, 3), "17:30"))


class PriorityTest(unittest.TestCase):
    """AI の予定を使い、ルールは代わりと予備にする。"""

    def rule(self, **values):
        base = {"date": date(2026, 12, 7), "title": "MARQUEE祭 Vol.186", "venue": "渋谷Spotify O-EAST",
                "times": {"START": "19:50"}, "time_note": "", "members": GROUP, "sure": True, "today": False,
                "names": [], "url": "x", "post_id": "700", "posted": "", "media": ""}
        base.update(values)
        return base

    def run_read(self, cands, ai):
        with mock.patch.object(fs, "x_llm_candidates", return_value=ai), \
                mock.patch.object(fs, "AI_COMPARE_PATH", os.devnull), contextlib.redirect_stdout(io.StringIO()) as out:
            got = fs.read_x_with_llm(tweet(MARQUEE), cands, "openai", "key", {}, [0, 0])
        return got, out.getvalue()

    def test_ai_value_is_used(self):
        """ルールで確かに読めた投稿でも、AI の値を使う（今まではルールの値）。"""
        ai = [dict(self.rule(), times={"OPEN": "14:00", "START": "14:30"}, ai=True)]
        got, _ = self.run_read([self.rule()], ai)
        self.assertEqual([c["times"] for c in got], [{"OPEN": "14:00", "START": "14:30"}])

    def test_rule_extra(self):
        """AI が取りこぼした、ルールで確かに読めた予定は足す。予定名が重なれば足さない。"""
        other = self.rule(date=date(2026, 12, 8), title="ZOMBIE FES 2026", venue="横須賀うみかぜ公園")
        ai = [dict(self.rule(), ai=True)]
        got, log = self.run_read([self.rule(), other], ai)
        self.assertEqual([c["title"] for c in got], ["MARQUEE祭 Vol.186", "ZOMBIE FES 2026"])
        self.assertIn("AI が取りこぼした予定", log)
        got, _ = self.run_read([self.rule(date=date(2026, 12, 8))], ai)
        self.assertEqual(len(got), 1)

    def test_rule_used_when_ai_has_nothing(self):
        """AI の予定がない（予定なしと読んだ・すべて検証で外れた）・AI が失敗したときは、ルールの読み取りを使う。"""
        empty = fs.AiEvents()
        empty.returned = 2
        got, log = self.run_read([self.rule()], empty)
        self.assertEqual(len(got), 1)
        self.assertIn("すべて検証で外れた", log)
        got, log = self.run_read([self.rule()], [])
        self.assertIn("予定なしと読んだ", log)
        with mock.patch.object(fs, "x_llm_candidates", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()):
            pending = {}
            got = fs.read_x_with_llm(tweet(MARQUEE), [self.rule()], "openai", "key", pending, [0, 0])
        self.assertEqual((len(got), pending), (1, {"700": 1}))


if __name__ == "__main__":
    unittest.main()
