"""出演メンバーの食い違いの可能性（find_member_conflicts とその通知）のテスト。

予定・投稿は実際の例（11/25 e-radio『キャッチ！』、12/16 GIRL POP VELOCITY）に合わせて短く作り直したもの。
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

TODAY = date(2026, 11, 25)
POST = "https://x.com/takanenofficial/status/2125450657368801605"


def row(**values):
    """まとめた後の予定（公式の記事から）。"""
    base = {"date": "2026-11-25", "title": "キャッチ！", "category": "お知らせ記事", "members": "葉月紗蘭、松本ももな",
            "venue": "", "url": "https://example.invalid/news/schedule"}
    base.update(values)
    return base


def ai(**values):
    """公式 X の投稿を AI で読んだ予定（x_llm_candidates の形）。"""
    base = {"date": date(2026, 11, 25), "title": "キャッチ！", "members": "日向端ひな、松本ももな", "venue": "",
            "names": [], "url": POST, "posted": "2026-11-25T12:30+09:00"}
    base.update(values)
    return base


class FindMemberConflictsTest(unittest.TestCase):
    def test_member_not_in_schedule(self):
        """記事は葉月・松本、当日の公式 X は日向端・松本（11/25 キャッチ！）。"""
        found = fs.find_member_conflicts([row()], [ai()], TODAY)
        self.assertEqual([(c["date"], c["members"], c["x_members"], c["url"]) for c in found],
                         [("2026-11-25", "葉月紗蘭、松本ももな", "日向端ひな、松本ももな", POST)])

    def test_part_members_are_not_conflicts(self):
        """部ごとの出演（予定の出演の一部）は食い違いではない（12/16 GIRL POP VELOCITY の ① 涼海・松本）。"""
        schedule = row(date="2026-12-16", title="GIRL POP VELOCITY 発売記念イベント",
                       members="城月菜央、涼海すう、東山恵里沙、松本ももな")
        read = ai(date=date(2026, 12, 16), title="GIRL POP VELOCITY 発売記念イベント", members="涼海すう、松本ももな")
        self.assertEqual(fs.find_member_conflicts([schedule], [read], TODAY), [])

    def test_group_on_either_side_is_skipped(self):
        self.assertEqual(fs.find_member_conflicts([row(members=GROUP)], [ai()], TODAY), [])
        self.assertEqual(fs.find_member_conflicts([row()], [ai(members=GROUP)], TODAY), [])

    def test_past_other_event_and_same_post_are_skipped(self):
        self.assertEqual(fs.find_member_conflicts([row()], [ai()], date(2026, 11, 26)), [])  # 終わった予定
        self.assertEqual(fs.find_member_conflicts([row(title="別の番組")], [ai()], TODAY), [])  # 同じ予定がない
        self.assertEqual(fs.find_member_conflicts([row(url=POST, category="公式X")], [ai()], TODAY), [])  # その投稿の予定

    def test_generic_words_do_not_make_it_ambiguous(self):
        """番組「Colors」と、アルバム名に Colors を含む同じ日の予定がある（11/17）。番組の方と比べる。"""
        rows = [row(date="2026-11-17", title="Colors", members="城月菜央、橋本桃呼"),
                row(date="2026-11-17", title="高嶺のなでしこ ニューアルバム『A World in Our Colors』リリース記念イベント",
                    members="涼海すう、葉月紗蘭", url="https://example.invalid/event/1")]
        read = ai(date=date(2026, 11, 17), title="Colors", members="城月菜央、涼海すう")
        self.assertEqual([c["members"] for c in fs.find_member_conflicts(rows, [read], date(2026, 11, 17))],
                         ["城月菜央、橋本桃呼"])

    def test_ambiguous_target_is_skipped(self):
        rows = [row(), row(url="https://example.invalid/news/other")]
        self.assertEqual(fs.find_member_conflicts(rows, [ai()], TODAY), [])


class NotifyMemberConflictsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "conflicts.json")
        for patcher in (mock.patch.object(notify, "MEMBER_CONFLICTS_PATH", self.path),
                        mock.patch.object(notify, "MISSED_PATH", os.path.join(tmp.name, "missed.json")),
                        mock.patch.object(notify, "WARNINGS_PATH", os.path.join(tmp.name, "warnings.json")),
                        mock.patch.object(notify, "WARNED_PATH", os.path.join(tmp.name, "warned.json")),
                        mock.patch.dict(os.environ, {"NTFY_TOPIC": "test-topic"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.send = mock.patch.object(notify, "send").start()
        self.addCleanup(mock.patch.stopall)

    def run_notify(self, items):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        with contextlib.redirect_stdout(io.StringIO()):
            notify.notify_warnings(False, "2026-11-25")

    def test_sent_once(self):
        items = fs.find_member_conflicts([row()], [ai()], TODAY)
        self.run_notify(items)
        self.assertEqual(self.send.call_count, 1)
        message, title, click = self.send.call_args.args[1:4]
        self.assertEqual(title, notify.CONFLICTS_TITLE)
        self.assertEqual(message.splitlines(), ["11/25 キャッチ！", "・予定: 葉月紗蘭、松本ももな",
                                                "・公式 X 11/25 12:30: 日向端ひな、松本ももな",
                                                "公式の記事・投稿で出演を確かめてください（予定は変えていません）"])
        self.assertEqual(click, POST)  # 投稿が 1 つなら、その投稿を開く
        self.run_notify(items)
        self.assertEqual(self.send.call_count, 1)  # 同じものは送らない


if __name__ == "__main__":
    unittest.main()
