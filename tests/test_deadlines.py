"""fetch_schedule.py の申込・締切の読み取り（extract_deadlines・collect_deadlines・表示用の列）のテスト。

記事はお知らせ記事（WordPress REST API）の形を、実際の記載の書き方に合わせて小さく作ったもの。
実行: python3 -m unittest discover -s tests
"""

import contextlib
import io
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

import fetch_schedule as fs  # noqa: E402


def post(*lines, title="ニューアルバム発売記念オンラインサイン会開催決定！", published="2026-11-01T12:00:00",
         link="https://example.invalid/news/1"):
    """本文の行を <p> で並べた記事。"""
    body = "".join(f"<p>{line}</p>" for line in lines)
    return {"date": published, "title": {"rendered": title}, "content": {"rendered": body}, "link": link}


def extract(*lines, **kwargs):
    return [(r["date"], r["time"], r["kind"], r["detail"]) for r in fs.extract_deadlines(post(*lines, **kwargs))]


class ExtractKindsTest(unittest.TestCase):
    """DEADLINE_LABELS の見出しごとの種別。"""

    def test_period_gives_start_and_end(self):
        self.assertEqual(extract("＜受付期間＞11/13(金)17:00〜11/23(月)23:59"), [
            ("2026-11-13", "17:00", "受付開始", "受付期間"),
            ("2026-11-23", "23:59", "受付締切", "受付期間"),
        ])

    def test_period_with_only_end(self):
        """「〜まで」だけの期間は終わりの日時にする。"""
        self.assertEqual(extract("応募期間：11月20日(金) 23:59まで"),
                         [("2026-11-20", "23:59", "受付締切", "応募期間")])

    def test_deadline_label(self):
        self.assertEqual(extract("受付締め切り：11月15日(日)23:59"),
                         [("2026-11-15", "23:59", "受付締切", "受付締め切り")])

    def test_lottery_and_payment_period(self):
        self.assertEqual(extract("＜当落・入金期間＞11/25(水)18:00〜11/27(金)21:00"), [
            ("2026-11-25", "18:00", "当落発表", "当落・入金期間"),
            ("2026-11-27", "21:00", "入金締切", "当落・入金期間"),
        ])

    def test_lottery_result(self):
        self.assertEqual(extract("抽選結果発表：11月25日(水)18時以降"),
                         [("2026-11-25", "18:00", "当落発表", "抽選結果発表")])

    def test_ticket_issue(self):
        """「※参加券の発券開始は」の次の行の日時を発券開始にする。区分は見出しではなく何を発券するか。"""
        rows = fs.extract_deadlines(post("◆1回目受付", "2026年12月1日(火)17:00~12月2日(水)14:00",
                                         "※参加券の発券開始は", "12/24（木）18:00頃", "を予定しております。"))
        self.assertEqual([(r["date"], r["time"], r["kind"], r["detail"], r["note"]) for r in rows][-1],
                         ("2026-12-24", "18:00", "発券開始", "参加券", "12/24(木)18:00頃"))
        self.assertEqual(extract("※参加券の発券開始は2026年12月24日(木)18:00頃を予定しております。"),
                         [("2026-12-24", "18:00", "発券開始", "参加券")])

    def test_payment_deadline(self):
        self.assertEqual(extract("＜支払期日＞11月27日(金)"), [("2026-11-27", "", "入金締切", "支払期日")])

    def test_payment_date_before_words(self):
        """「★12月6日(日)23:59までに…決済処理を行ってください」（年末大感謝祭 2026）。日時が言葉より前にある。"""
        self.assertEqual(extract("★2026年12月6日(日)23:59までに支払方法で『クレジットカード』もしくは『paypay』を選択して"
                                 "決済処理を行ってください。なお、決済手続きを行っていない場合、ご注文が全てキャンセルとなります。"),
                         [("2026-12-06", "23:59", "入金締切", "決済処理を行")])
        # 「…以降、決済処理が可能」や、日時のない説明の行は入金締切にしない（次の行の日時も読まない）
        self.assertEqual(extract("★2026年12月4日(金)15:00以降、決済処理が可能になった旨のメールが届きます。",
                                 "マイページの「購入履歴」から決済処理を行ってください。",
                                 "★2026年12月6日(日)23:59までに決済処理を行ってください。"),
                         [("2026-12-06", "23:59", "入金締切", "決済処理を行")])

    def test_general_sale(self):
        self.assertEqual(extract("[チケット一般発売] 2026年12月5日(土)10:00〜"),
                         [("2026-12-05", "10:00", "一般発売", "チケット一般発売")])

    def test_online_sale_start(self):
        self.assertEqual(extract("販売開始：2026年11月14日(土)21:00~ 高嶺のなでしこ公式LINE上より販売。"),
                         [("2026-11-14", "21:00", "受付開始", "販売開始")])

    def test_sale_start_at_venue_is_skipped(self):
        self.assertEqual(extract("グッズ販売開始：11/14(土)10:00〜"), [])

    def test_date_on_next_line(self):
        self.assertEqual(extract("＜受付期間＞", "11/13(金)17:00〜11/23(月)23:59"), [
            ("2026-11-13", "17:00", "受付開始", "受付期間"),
            ("2026-11-23", "23:59", "受付締切", "受付期間"),
        ])


class ExtractRulesTest(unittest.TestCase):
    def test_heading_becomes_detail(self):
        rows = extract("【FC先行受付】", "＜受付期間＞11/13(金)17:00〜11/23(月)23:59")
        self.assertEqual({detail for _, _, _, detail in rows}, {"FC先行受付"})

    def test_unrelated_heading_is_not_used(self):
        rows = extract("【その他ご注意】", "＜受付期間＞11/13(金)17:00〜11/23(月)23:59")
        self.assertEqual({detail for _, _, _, detail in rows}, {"受付期間"})

    def test_round_is_used_when_heading_is_in_title(self):
        """見出し（「★『個別TikTok撮影会』」）が予定名の一部なら、どの回の受付かで区別する（2 つの撮影会の受付が同じ日時）。"""
        title = "「高嶺のなでしこ」年末大感謝祭 2026 『個別2ショット撮影会』・『個別TikTok撮影会』開催決定！"
        rows = extract("★『個別TikTok撮影会』", "◆1回目受付", "2026年12月1日(火)17:00~12月2日(水)14:00",
                       "◆2回目受付", "2026年12月2日(水)17:00~12月3日(木)14:00", title=title)
        self.assertEqual([r[3] for r in rows], ["1回目受付", "1回目受付", "2回目受付", "2回目受付"])
        rows = extract("【FC先行】", "◆1回目受付", "2026年12月1日(火)17:00~12月2日(水)14:00", title=title)
        self.assertEqual([r[3] for r in rows], ["FC先行", "FC先行"])  # 予定名にない見出しは残す

    def test_shop_hours_and_same_day_sale_are_skipped(self):
        self.assertEqual(extract("店舗受付時間：11/14(土)10:00〜20:00", "当日販売期間：11/20(金)10:00〜"), [])

    def test_payment_method_deadline_is_skipped(self):
        self.assertEqual(extract("バーチャル銀行振込", "受付締切：11月22日(日)23:59"), [])

    def test_date_before_published_is_skipped(self):
        skipped = []
        rows = fs.extract_deadlines(post("◆1回目受付 10/01(木)12:00〜10/10(土)23:59",
                                         "◆2回目受付 11/13(金)17:00〜11/23(月)23:59"), skipped)
        self.assertEqual([(r["date"], r["kind"]) for r in rows],
                         [("2026-11-13", "受付開始"), ("2026-11-23", "受付締切")])
        self.assertEqual(len(skipped), 2)

    def test_period_started_before_published_is_kept(self):
        """受付期間の途中で公開された記事は、始まりが公開日より前でも残し、記載ミスの可能性にしない。"""
        skipped = []
        rows = fs.extract_deadlines(post("【抽選予約販売期間】", "2026年10月28日(水) 18:00～2026年10月30日(金) 23:59 まで",
                                         published="2026-10-29T22:43:45"), skipped)
        self.assertEqual([(r["date"], r["kind"]) for r in rows], [("2026-10-28", "受付開始"), ("2026-10-30", "受付締切")])
        self.assertEqual(skipped, [])

    def test_skipped_item_details(self):
        skipped = []
        fs.extract_deadlines(post("＜支払期日＞当選確認後、 10月12日(月・祝) 23:59までに、マイページより決済をお願いいたします。",
                                  published="2026-10-14T20:58:17"), skipped)
        self.assertEqual(len(skipped), 1)
        w = skipped[0]
        self.assertEqual((w["published"], w["date"], w["time"], w["kind"], w["url"]),
                         (date(2026, 10, 14), "2026-10-12", "23:59", "入金締切", "https://example.invalid/news/1"))

    def test_year_is_inferred_across_new_year(self):
        rows = extract("＜受付期間＞12/20(日)12:00〜1/5(火)23:59", published="2026-12-01T12:00:00")
        self.assertEqual([d for d, _, _, _ in rows], ["2026-12-20", "2027-01-05"])

    def test_event_name_and_held_date(self):
        rows = fs.extract_deadlines(post("＜受付期間＞11/13(金)17:00〜11/23(月)23:59",
                                         title="【11月24日(火)】高嶺のなでしこ ミニライブat ららぽーと立川立飛 開催決定！"))
        self.assertEqual({r["event"] for r in rows}, {"11/24 ミニライブ at ららぽーと立川立飛"})


class CollectDeadlinesTest(unittest.TestCase):
    def collect(self, posts, end=date(2027, 1, 1)):
        with contextlib.redirect_stdout(io.StringIO()):
            return fs.collect_deadlines(posts, end, date(2026, 11, 11))

    def test_same_deadline_is_merged_and_newer_post_wins(self):
        old = post("＜受付期間＞11/13(金)17:00〜11/23(月)23:59", published="2026-11-01T12:00:00",
                   link="https://example.invalid/news/old")
        new = post("＜受付期間＞11/13(金)17:00〜11/23(月)23:59", published="2026-11-05T12:00:00",
                   link="https://example.invalid/news/new")
        rows = self.collect([old, new])
        self.assertEqual([(r["kind"], r["url"]) for r in rows],
                         [("受付開始", "https://example.invalid/news/new"),
                          ("受付締切", "https://example.invalid/news/new")])

    def test_warnings_only_for_recent_posts(self):
        recent = post("＜支払期日＞10月12日(月・祝) 23:59", published="2026-10-14T20:58:17")
        old = post("＜支払期日＞9月1日(火) 23:59", published="2026-10-05T12:00:00", link="https://example.invalid/news/2")
        warnings = []
        with contextlib.redirect_stdout(io.StringIO()):
            fs.collect_deadlines([recent, old], date(2027, 1, 1), date(2026, 11, 12), warnings)
        self.assertEqual([(w["date"], w["published"]) for w in warnings], [("2026-10-12", "2026-10-14")])

    def test_ticket_issue_kept_once_from_first_post(self):
        """1 次・2 次の受付の記事のどれにもある同じ発券開始は、最初の記事の 1 件にする。"""
        first = post("※参加券の発券開始は", "12/24（木）18:00頃", published="2026-11-27T12:00:00",
                     title="「高嶺のなでしこ」年末大感謝祭 2026『個別2ショット撮影会』・『個別TikTok撮影会』開催決定",
                     link="https://example.invalid/news/first")
        second = post("※参加券の発券開始は", "12/24（木）18:00頃", published="2026-12-07T12:00:00",
                      title="高嶺のなでしこ 年末大感謝祭 2026『個別2ショット撮影会』『個別TikTok撮影会』キャラアニ・チャンス 2次受付のご案内",
                      link="https://example.invalid/news/second")
        rows = self.collect([first, second])
        self.assertEqual([(r["kind"], r["url"]) for r in rows], [("発券開始", "https://example.invalid/news/first")])

    def test_same_sale_kept_once_as_general(self):
        """同じ発売が「販売期間」と「チケット一般発売」の 2 か所にあれば、一般発売の 1 件にする（ほかの受付開始は残す）。"""
        rows = self.collect([post("＜受付期間＞12/14(月)10:00〜12/17(木)23:59", "＜販売期間＞12/26(土)10:00〜",
                                  "[チケット一般発売] 2026/12/26(土)10:00〜", published="2026-12-08T12:00:00")])
        self.assertEqual([(r["date"], r["kind"], r["detail"]) for r in rows],
                         [("2026-12-14", "受付開始", "受付期間"), ("2026-12-17", "受付締切", "受付期間"),
                          ("2026-12-26", "一般発売", "チケット一般発売")])

    def test_sorted_and_cut_at_end(self):
        rows = self.collect([post("＜支払期日＞11月27日(金)", "受付締め切り：11月15日(日)23:59",
                                  "[チケット一般発売] 2027年1月5日(火)10:00〜")])
        self.assertEqual([(r["date"], r["kind"]) for r in rows],
                         [("2026-11-15", "受付締切"), ("2026-11-27", "入金締切")])


class LabelTest(unittest.TestCase):
    def label(self, kind, detail, time="23:59", note=""):
        r = {"kind": kind, "detail": detail, "time": time, "note": note}
        return fs.deadline_label(r), fs.deadline_time_text(r)

    def test_labels(self):
        self.assertEqual(self.label("受付締切", "抽選受付"), ("抽選の締切", "23:59まで"))
        self.assertEqual(self.label("受付開始", "先着販売", "12:00"), ("先着販売の開始", "12:00〜"))
        self.assertEqual(self.label("受付締切", "オフィシャル先行受付"), ("オフィシャル先行受付の締切", "23:59まで"))
        self.assertEqual(self.label("入金締切", "当落・入金期間", "21:00"), ("入金締切", "21:00まで"))
        self.assertEqual(self.label("受付開始", "販売期間", "10:00"), ("販売開始", "10:00〜"))
        self.assertEqual(self.label("受付開始", "2回目受付", "17:00"), ("2回目受付の開始", "17:00〜"))
        self.assertEqual(self.label("入金締切", "決済処理を行"), ("入金締切", "23:59まで"))
        self.assertEqual(self.label("発券開始", "参加券", "18:00", note="12/24(木)18:00頃"), ("参加券の発券開始", "18:00頃"))
        self.assertEqual(self.label("発券開始", "チケット", "12:00"), ("チケットの発券開始", "12:00〜"))

    def test_deadline_time_from_note(self):
        _, text = self.label("受付締切", "受付期間", time="", note="2026年11月10日(火) 20:00~2026年11月20日(金) 各部開始10分後まで")
        self.assertEqual(text, "各部開始10分後まで")

    def test_deadline_event(self):
        self.assertEqual(fs.deadline_event("11/20 ニューアルバム『A World in Our Colors』発売記念オンラインサイン会"),
                         "11/20 発売記念オンラインサイン会")
        self.assertEqual(fs.deadline_event("ミニライブ at 東京都内某所"), "ミニライブ（東京都内某所）")
        # 先頭の「…」は外して中身を残す（閉じかっこだけが残らないように）
        self.assertEqual(fs.deadline_event("「高嶺のなでしこ」年末大感謝祭 2026『個別2ショット撮影会』・『個別TikTok撮影会』"),
                         "年末大感謝祭 2026『個別2ショット撮影会』・『個別TikTok撮影会』")
        self.assertEqual(fs.deadline_event("「高嶺のなでしこ Live Tour -Bouquet of 9 Flowers-」開催記念『個別2ショット撮影会』"),
                         "Live Tour -Bouquet of 9 Flowers- 開催記念『個別2ショット撮影会』")
        self.assertEqual(fs.deadline_event("「高嶺のなでしこ 年末大感謝祭 2025」『個別2ショット撮影会』"), "年末大感謝祭 2025『個別2ショット撮影会』")
        self.assertEqual(fs.deadline_event("「花は誓いを忘れない」LINE MUSICキャンペーン開催!"), "「花は誓いを忘れない」LINE MUSICキャンペーン開催!")


if __name__ == "__main__":
    unittest.main()


class WebNoticePrefixTest(unittest.TestCase):
    def test_web_uses_same_notice_prefix(self):
        """Web 版で札にする中止・欠席・延期の印は、fetch_schedule.py が予定名に付ける印と同じ決まりで見分ける。"""
        import re
        with open(os.path.join(os.path.dirname(__file__), "..", "index.html"), encoding="utf-8") as f:
            js = re.search(r"const NOTICE_PREFIX_RE = /(.*)/;", f.read()).group(1)
        self.assertEqual(js, fs.NOTICE_PREFIX_RE.pattern)


class WebGenericWordsTest(unittest.TestCase):
    def test_web_uses_same_generic_words(self):
        """Web 版の申込・締切の結び付けは、どの予定にも付く語を fetch_schedule.py と同じ決まりで除く。"""
        import re
        with open(os.path.join(os.path.dirname(__file__), "..", "index.html"), encoding="utf-8") as f:
            js = re.search(r"const GENERIC_TITLE_RE = /(.*)/g;", f.read()).group(1)
        self.assertEqual(js, fs.GENERIC_TITLE_RE.pattern)
