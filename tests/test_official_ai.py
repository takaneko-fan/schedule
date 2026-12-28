"""公式サイトの AI 読み取り（OfficialReader・ai_post_rows・ai_page_fields・ai_deadlines）と、取りこぼしの点検のテスト。
AI の返事は偽物を使う（外部に通信しない）。

実行: python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

import fetch_schedule as fs  # noqa: E402
import notify  # noqa: E402
from fetch_schedule import GROUP  # noqa: E402

ALL = [full for full, _, _ in fs.MEMBERS]


def post(*lines, title="✿高嶺のなでしこメンバーとオンライン個別お話し会のお知らせ✿", published="2026-12-21T21:24:55",
         link="https://example.invalid/news/45"):
    return {"date": published, "link": link, "title": {"rendered": title},
            "content": {"rendered": "".join(f"<p>{ln}</p>" for ln in lines)}}


def event(**values):
    """記事から AI が読んだ予定 1 件（ARTICLE_EVENT_SCHEMA の形）。"""
    base = {"title": "高嶺のなでしことオンライン個別お話し会", "date": "2026-12-27", "open": "", "start": "", "end": "",
            "parts": [], "venue": "", "station": "", "media": "", "members": []}
    base.update(values)
    return base


def quiet(func, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return func(*args, **kwargs)


SPACE_MAKE = post("✿開催日：2026年12月27日(日)", "実施メンバー：涼海すう、橋本桃呼", "①11:30~12:00", "②12:05~12:35",
                  "③12:45~13:15", "実施メンバー：城月菜央", "①17:00~17:30", "✿開催形式", "SPACE MAKEを使用して行います。")


class ReaderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = {"post_path": os.path.join(tmp.name, "post.json"), "page_path": os.path.join(tmp.name, "page.json")}

    def reader(self, key="k"):
        return fs.OfficialReader("openai", key, **self.paths)

    def test_reads_once_and_reuses(self):
        with mock.patch.object(fs, "x_llm_read", return_value=({"events": []}, (10, 2))) as read:
            r = self.reader()
            self.assertEqual(r.post_events(SPACE_MAKE), {"events": []})
            quiet(r.save)
            r = self.reader()
            r.post_events(SPACE_MAKE)
        self.assertEqual(read.call_count, 1)

    def test_without_key_uses_saved_and_keeps_it(self):
        """キーがない回も保存した結果を使い、保存を消さない（作るときに保存が空で上書きされた不具合）。"""
        with mock.patch.object(fs, "x_llm_read", return_value=({"events": [event()]}, (10, 2))):
            r = self.reader()
            r.post_events(SPACE_MAKE)
            quiet(r.save)
        with mock.patch.object(fs, "x_llm_read") as read:
            r = self.reader(key="")
            self.assertEqual(r.post_events(SPACE_MAKE), {"events": [event()]})
            quiet(r.save)
            read.assert_not_called()
        with open(self.paths["post_path"], encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 1)

    def test_changed_text_is_read_again_and_failure_returns_none(self):
        with mock.patch.object(fs, "x_llm_read", return_value=({"events": []}, (10, 2))):
            r = self.reader()
            r.post_events(SPACE_MAKE)
            quiet(r.save)
        changed = post("✿開催日：2026年12月28日(月)", link=SPACE_MAKE["link"])
        with mock.patch.object(fs, "x_llm_read", side_effect=RuntimeError("boom")):
            self.assertIsNone(quiet(self.reader().post_events, changed))

    def test_limit(self):
        with mock.patch.object(fs, "x_llm_read", return_value=({"events": []}, (10, 2))):
            r = self.reader()
            r.limits["post"] = 0
            self.assertIsNone(r.post_events(SPACE_MAKE))


class InstructionTest(unittest.TestCase):
    def test_online_talk_is_not_program(self):
        """オンラインのお話し会は配信（番組）にしない。番組には参加メモを作らないため（12/27 の SPACE MAKE で消えた）。"""
        self.assertIn("配信ではありません", fs.ARTICLE_EVENT_INSTRUCTION)
        self.assertIn("SPACE MAKE", fs.ARTICLE_EVENT_INSTRUCTION)

    def test_x_thanks_post_is_not_schedule(self):
        """配信の御礼の投稿の「このあと20:00…」を、終わった配信の開始時刻と読まない（12/28 の生配信の御礼の投稿）。"""
        self.assertIn("アーカイブの案内", fs.X_LLM_INSTRUCTION)
        self.assertIn("何の予告か書かれていない時刻", fs.X_LLM_INSTRUCTION)
        tweet = {"id": "1", "created_at": "2026-12-28T10:58:33.000Z",
                 "text": "#高嶺のなでしこ 公式YouTube『 たかねこ2026年もありがとう生配信!! 』ご視聴いただいた皆さまありがとうございました"
                         "\nアーカイブ配信はこちら\n⏰このあと20:00…!!"}
        with mock.patch.object(fs, "x_llm_read", return_value=({"is_schedule": False, "events": []}, (1, 1))):
            self.assertEqual(fs.x_llm_candidates(tweet, "openai", "k", [0, 0]), [])


class PartsTest(unittest.TestCase):
    def test_circled_numbers_and_runs(self):
        """丸数字は正規化で数字にしない（「①11:30」が「111:30」になって時刻が本文にないとされた不具合）。
        同じメンバーの部が 3 つ以上続けば、最初と最後の部でまとめる。"""
        parts = [{"time": t, "members": m} for t, m in [
            ("①11:30~12:00", ["涼海すう", "橋本桃呼"]), ("②12:05~12:35", ["涼海すう", "橋本桃呼"]),
            ("③12:45~13:15", ["涼海すう", "橋本桃呼"]), ("①17:00~17:30", ["城月菜央"]), ("②17:35~18:05", ["城月菜央"])]]
        text = "①11:30~12:00 ②12:05~12:35 ③12:45~13:15 ①17:00~17:30 ②17:35~18:05"
        note, members = fs.ai_parts(parts, text)
        self.assertEqual(note, "①11:30~12:00〜③12:45~13:15（涼海・橋本） ／ ①17:00~17:30（城月） ／ ②17:35~18:05（城月）")
        self.assertEqual(set(members), {"涼海すう", "橋本桃呼", "城月菜央"})

    def test_part_not_in_text_and_former_member(self):
        parts = [{"time": "1部 11:00-12:00 個別2ショット撮影会", "members": ["城月菜央", "星谷美来"]},
                 {"time": "2部 12:10-13:10", "members": []}]
        note, members = fs.ai_parts(parts, "1部 11:00-12:00")
        self.assertEqual((note, members), ("1部 11:00-12:00 個別2ショット撮影会（城月）", ["城月菜央"]))


class PostRowsTest(unittest.TestCase):
    def rows(self, result, p=SPACE_MAKE, rule_rows=()):
        return quiet(fs.ai_post_rows, p, result, list(rule_rows))

    def test_one_event_with_part_members(self):
        parts = [{"time": "①11:30~12:00", "members": ["涼海すう", "橋本桃呼"]},
                 {"time": "①17:00~17:30", "members": ["城月菜央"]}]
        [r] = self.rows({"events": [event(parts=parts, venue="SPACE MAKE")]})
        self.assertEqual(r["members"], "城月菜央、涼海すう、橋本桃呼")
        self.assertEqual(r["time_note"], "①11:30~12:00（涼海・橋本） ／ ①17:00~17:30（城月）")
        self.assertEqual(r["venue"], "SPACE MAKE")
        # AI の予定名が記事のタイトルとほぼ同じなら、記事のタイトルにする（今の予定名・ID と変わらないように）
        self.assertEqual(r["title"], "高嶺のなでしこメンバーとオンライン個別お話し会")

    def test_rejects_and_blanks(self):
        result = {"events": [event(date="2026-12-01"),  # 公開日より前
                             event(date="2027-01-05"),  # 本文にない日付
                             event(start="19:00", venue="どこか", members=["星谷美来"])]}
        [r] = self.rows(result)
        self.assertEqual((r["start"], r["venue"], r["members"]), ("", "", GROUP))

    def test_title_of_schedule_article_has_post_title(self):
        p = post("10月17日(土)", "個別特典会@東京都内某所", title="ニューアルバム リリース記念イベント 10月スケジュール公開！",
                 published="2026-09-16T18:03:45")
        [r] = self.rows({"events": [event(title="個別特典会", date="2026-10-17", venue="東京都内某所")]}, p)
        self.assertEqual(r["title"], "ニューアルバム リリース記念イベント：個別特典会")
        [r] = self.rows({"events": [event(title="カリメン", date="2026-10-17", station="RKBラジオ", media="ラジオ")]},
                        post("10月17日(土)", "RKBラジオ「カリメン」", title="リリースキャンペーンスケジュール公開！",
                             published="2026-09-16T18:03:45"))
        self.assertEqual((r["title"], r["station"]), ("カリメン", "RKBラジオ"))

    def test_fills_from_rule(self):
        rule = {"date": "2026-12-27", "venue": "SPACE MAKE", "open": "", "start": "17:00", "end": "", "members": GROUP}
        [r] = self.rows({"events": [event()]}, rule_rows=[rule])
        self.assertEqual((r["venue"], r["start"]), ("SPACE MAKE", "17:00"))

    def test_fallback_to_rule(self):
        reader = mock.Mock()
        reader.post_events.return_value = None  # キーがない・失敗した
        rows = quiet(fs.official_post_rows, [SPACE_MAKE], date(2026, 12, 1), date(2027, 12, 1), reader)
        self.assertEqual([r["members"] for r in rows], ["涼海すう、橋本桃呼", "城月菜央"])  # ルールで読んだ組ごとの予定

    def test_events_of_same_post_are_not_merged(self):
        """1 つの記事から AI が読んだ予定どうしはまとめない（ラジオのまとめ記事の番組が、本文に互いの名前があって消えた不具合）。"""
        p = post("11月7日(土)", "9:30~9:55", "FM AICHI「沢井里奈のさわやか＃さわーたいむ」", "12:00~16:00",
                 "岐阜放送「ときめきステーション」", title="リリースキャンペーンスケジュール公開！", published="2026-10-27T18:00:00")
        result = {"events": [event(title="沢井里奈のさわやか＃さわーたいむ", date="2026-11-07", start="9:30", end="9:55",
                                   station="FM AICHI", media="ラジオ", members=["葉月紗蘭"]),
                             event(title="ときめきステーション", date="2026-11-07", start="12:00", end="16:00",
                                   station="岐阜放送", media="ラジオ", members=["葉月紗蘭"])]}
        rows = self.rows(result, p)
        self.assertEqual(len(quiet(fs.merge_post_rows, [], rows)), 2)


class PageFieldsTest(unittest.TestCase):
    EV = {"url": "https://example.invalid/event/1", "start": "2026-03-22T00:00:00", "title": "✿籾山ひめり誕生日✿"}

    def rule(self, **values):
        base = {"date": "2026-03-22", "open": "", "start": "", "end": "", "time_note": "", "members": "籾山ひめり",
                "venue": "", "url": self.EV["url"], "title": self.EV["title"]}
        base.update(values)
        return base

    def test_empty_ai_members_keep_rule(self):
        """誕生日の予定のように本文に出演がなければ、予定名から読んだルールの出演のまま。"""
        out = fs.ai_page_fields(self.EV, {"本文": ["お誕生日おめでとう"]},
                                {"open": "", "start": "", "end": "", "parts": [], "venue": "", "members": []}, self.rule())
        self.assertEqual(out["members"], "籾山ひめり")

    def test_ai_values_used(self):
        detail = {"本文": ["NATSLIVE「たかねこ初恋キッチン。」"], "日時": ["START 19:00"], "出演": ["橋本桃呼 / 東山恵里沙"]}
        result = {"open": "", "start": "19:00", "end": "", "parts": [], "venue": "NATSLIVE",
                  "members": ["橋本桃呼", "東山恵里沙"]}
        reader = mock.Mock()
        out = fs.ai_page_fields(self.EV, detail, result, self.rule(members=GROUP, time_note="1部 …"), reader)
        self.assertEqual((out["start"], out["time_note"], out["venue"], out["members"]),
                         ("19:00", "", "NATSLIVE", "橋本桃呼、東山恵里沙"))

    def test_venue_not_in_page_is_not_used(self):
        out = fs.ai_page_fields(self.EV, {"本文": ["お誕生日"]},
                                {"open": "", "start": "", "end": "", "parts": [], "venue": "Zepp", "members": []},
                                self.rule(venue="会場A"))
        self.assertEqual(out["venue"], "会場A")


class DeadlinesTest(unittest.TestCase):
    def item(self, **values):
        base = {"kind": "受付開始", "date": "2026-12-22", "time": "21:00", "event": "お話し会", "held": "2026-12-27",
                "detail": "涼海すう", "note": "涼海すう 21:00~"}
        base.update(values)
        return base

    def test_member_starts_and_event_name(self):
        p = post("2026年12月22日(火)21:00~ 公式LINE上より販売。", "涼海すう 21:00~", "城月菜央 21:50~")
        rows = quiet(fs.ai_deadlines, p, {"items": [self.item(), self.item(time="21:50", detail="城月菜央")]})
        self.assertEqual([(r["time"], r["detail"]) for r in rows], [("21:00", "涼海すう"), ("21:50", "城月菜央")])
        self.assertEqual({r["event"] for r in rows}, {fs.deadline_post_event(p)})  # 予定との結び付けはルールと同じ名前

    def test_before_published(self):
        p = post("1次受付 12/1(火)21:00〜12/10(木)23:59", "2次受付 12/22(火)21:00〜12/28(月)23:59")
        skipped = []
        items = [self.item(date="2026-12-01", detail="1次"), self.item(kind="受付締切", date="2026-12-10", time="23:59", detail="1次"),
                 self.item(date="2026-12-22", detail="2次")]
        rows = quiet(fs.ai_deadlines, p, {"items": items}, skipped)
        self.assertEqual([r["detail"] for r in rows], ["2次"])
        self.assertEqual(len(skipped), 2)

    def test_ongoing_period_keeps_start(self):
        p = post("受付期間 12/15(火)21:00〜12/25(金)23:59")
        items = [self.item(date="2026-12-15", detail="抽選"), self.item(kind="受付締切", date="2026-12-25", time="23:59", detail="抽選")]
        self.assertEqual(len(quiet(fs.ai_deadlines, p, {"items": items})), 2)

    def test_date_after_digits_of_previous_line(self):
        """改行を詰めて前の行の数字とつながり、日付が本文にないとされた不具合。"""
        text = "radiko：https://radiko.jp/share?t=20261031135500\n11月5日(木)\n7:30~10:00"
        item = self.item(kind="受付締切", date="2026-11-05", time="7:30")
        self.assertEqual(fs.x_deadline_reject(item, text, fs.datetime(2026, 10, 27, tzinfo=fs.JST)), "")


class MissedMembersTest(unittest.TestCase):
    def test_name_in_source_but_not_in_members(self):
        rows = [{"date": "2026-12-27", "members": "涼海すう、橋本桃呼", "title": "お話し会", "url": SPACE_MAKE["link"]}]
        out = fs.find_missed_members(rows, [SPACE_MAKE], date(2026, 12, 24))
        self.assertEqual(out[0]["missing"], "城月菜央")
        self.assertIn("城月菜央", notify.build_missed_members_message(out))

    def test_absent_line_group_and_past_are_skipped(self):
        p = post("実施メンバー：涼海すう", "※活動休止に伴い籾山ひめりの実施はございません。", link="https://example.invalid/news/2")
        rows = [{"date": "2026-12-27", "members": "涼海すう", "title": "お話し会", "url": p["link"]},
                {"date": "2026-12-27", "members": GROUP, "title": "全員", "url": SPACE_MAKE["link"]},
                {"date": "2026-12-01", "members": "涼海すう", "title": "過去", "url": "https://example.invalid/x",
                 "source_text": "城月菜央"}]
        self.assertEqual(fs.find_missed_members(rows, [p, SPACE_MAKE], date(2026, 12, 24)), [])


class MarkdownTimeTest(unittest.TestCase):
    def test_many_parts_are_shortened_only_in_markdown(self):
        note = " ／ ".join(f"{i}部 1{i}:00-1{i}:30（城月）" for i in range(1, 6))
        r = {"time_note": note, "open": "", "start": "", "end": ""}
        self.assertEqual(fs.md_time_label(r), "1部 11:00-11:30（城月） ／ … ／ 5部 15:00-15:30（城月）")
        self.assertEqual(fs.time_label(r), note)


class SwitchNotifyTest(unittest.TestCase):
    def test_switched_reading(self):
        with mock.patch.object(notify, "has_file", side_effect=lambda rev, path: rev == "new"):
            self.assertTrue(notify.switched_reading("old", "new"))
        with mock.patch.object(notify, "has_file", return_value=True):
            self.assertFalse(notify.switched_reading("old", "new"))

    def test_switch_message(self):
        message = notify.switch_message([{}], [({}, {})] * 3, [])
        self.assertIn("3 件の表示が変わりました", message)
        self.assertIn("新しい予定 1 件", message)


if __name__ == "__main__":
    unittest.main()
