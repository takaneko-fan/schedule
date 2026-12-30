"""高嶺のなでしこ公式サイトからスケジュールを取得し、メンバー別の一覧ファイルを作成する。

使い方:
    python fetch_schedule.py                       # 今日以降の予定
    python fetch_schedule.py --start 2026-01-01    # 期間指定

開始日より前の予定は既存の CSV から引き継ぎ、終わった予定には「済」を付ける。
カレンダーアプリ用の iCalendar（.ics）と、お知らせ記事から読み取った申込・締切の一覧も同時に出力する。
"""

import argparse
import contextlib
import base64
import csv
import difflib
import hashlib
import html
import io
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

BASE_URL = "https://takanenonadeshiko.jp"
AJAX_URL = f"{BASE_URL}/wp-admin/admin-ajax.php"
JST = timezone(timedelta(hours=9))

# (フルネーム, 姓, 名) — 公式サイト /members/ 掲載順
MEMBERS = [
    ("城月菜央", "城月", "菜央"),
    ("涼海すう", "涼海", "すう"),
    ("橋本桃呼", "橋本", "桃呼"),
    ("葉月紗蘭", "葉月", "紗蘭"),
    ("東山恵里沙", "東山", "恵里沙"),
    ("日向端ひな", "日向端", "ひな"),
    ("松本ももな", "松本", "ももな"),
    ("籾山ひめり", "籾山", "ひめり"),
]
GROUP = "グループ（全員）"
# 予定名に付くメンバーの名前（フルネーム・名字。長いものから）。名前（すう・ひな など）は、ほかの語の一部を削らないよう含めない
MEMBER_NAMES_RE = re.compile("|".join(sorted({n for full, last, _ in MEMBERS for n in (full, last)}, key=len, reverse=True)))

CATEGORY_LABELS = {
    "live": "ライブ／イベント",
    "media": "メディア",
    "birth": "誕生日",
    "others": "その他",
}


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (takaneko-fan/schedule)"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return res.read().decode("utf-8")


def fetch_events(start, end):
    query = urllib.parse.urlencode(
        {"action": "eventorganiser-fullcal", "start": start.isoformat(), "end": end.isoformat()}
    )
    return json.loads(fetch(f"{AJAX_URL}?{query}"))


def html_to_lines(fragment):
    text = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", fragment)
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    return [line.strip() for line in text.split("\n") if line.strip()]


def fetch_detail(url):
    """イベント詳細ページの「▼見出し」ごとの本文を dict で返す。"""
    page = fetch(url)
    m = re.search(r'<div class="entry-content">(.*?)<nav class="pagination-single', page, re.S)
    if not m:
        return {}
    body = re.sub(r'<div class="eventorganiser-event-meta">.*?<div style="clear:both"></div>\s*<hr>\s*</div>',
                  "", m.group(1), flags=re.S)
    sections, current = {"本文": []}, "本文"
    for line in html_to_lines(body):
        if line.startswith("▼"):
            head, _, rest = line[1:].partition(" ")
            current = head.strip()
            sections.setdefault(current, [])
            if rest.strip():
                sections[current].append(rest.strip())
        else:
            sections[current].append(line)
    return {k: v for k, v in sections.items() if v}


MEMBER_LINE_RE = r"^[＜<【\[]?(実施|出演|参加)メンバー"
PART_RE = re.compile(r"^(第?[一二三四五1-9１-９]部|[①-⑨])")
DATE_LINE_RE = re.compile(r"^\d{4}年\s*\d{1,2}月\s*\d{1,2}日\s*[(（][^)）]+[)）]\s*")


def find_part_times(lines):
    """「1部 12:00 START」「第一部[OPEN/START] 15:00/16:00」形式の時間を拾う。
    部の表記がなく「12:30 START（優先エリア入場12:10）」が並ぶ形式や、1 部にだけ部の表記がない形式
    （「12:00 START（…）」「2部 15:30 START（…）」）も、書かれた順に拾う。"""
    parts = [re.sub(r"\s+", " ", ln) for ln in lines
             if PART_RE.match(ln) and re.search(r"\d{1,2}[:：]\d{2}", ln)
             or re.match(r"^\d{1,2}[:：]\d{2}\s*START", ln, re.I)]
    if len(parts) > 3:
        parts = parts[:1] + ["…"] + parts[-1:]
    return " ／ ".join(parts)


def find_venue(detail):
    venue = detail.get("会場", []) + detail.get("場所", [])
    if venue:
        return " / ".join(venue)
    body = detail.get("本文", [])
    for i, line in enumerate(body[:-1]):
        if re.fullmatch(r"[【■◆]?\s*会場\s*[】：:]?", line):
            return body[i + 1]  # 「【会場】」→ 会場行
    for i, line in enumerate(body):
        if not DATE_LINE_RE.match(line):
            continue
        rest = DATE_LINE_RE.sub("", line).strip()
        if any(w in rest for w in ("発売", "販売", "受付", "まで")):
            continue  # 「2026年11月18日(水)発売」は会場ではない
        if rest and not re.search(r"\d{1,2}[:：]\d{2}", rest):
            return rest  # 「2026年12月24日(木) ヒューリックホール東京」
        if i > 0 and "会場" in body[i - 1] and i + 1 < len(body):
            return body[i + 1]  # 「【開催日時・会場】」→ 日付行 → 会場行
    return ""


# 本文の「時間：15:00/ 優先エリアご入場開始：14:40」の行（「■CD販売開始時間」のような見出しは除く）
TIME_LINE_RE = re.compile(r"^[◆■●・\s]*(?:開催)?時間\s*[:：]\s*(\d{1,2}[:：]\d{2})(.*)$")


def find_time_line(lines):
    """本文の「時間：」の行の時刻（「15:00〜16:00」なら開始と終了、1 つだけなら開始）。最初の行だけ見る。"""
    for ln in lines:
        m = TIME_LINE_RE.match(ln)
        if m:
            return find_times([m.group(1) + m.group(2)]) or {"START": m.group(1).replace("：", ":")}
    return {}


def find_times(lines):
    text = " ".join(lines)
    times = {}
    for key in ("OPEN", "START", "END"):
        m = re.search(rf"{key}\s*[:：]?\s*(\d{{1,2}}[:：]\d{{2}})", text, re.I)
        if m:
            times[key] = m.group(1).replace("：", ":")
    if not times:
        m = re.search(r"(\d{1,2}[:：]\d{2})\s*[〜～~\-－]\s*(\d{1,2}[:：]\d{2})", text)
        if m:
            times["START"], times["END"] = (t.replace("：", ":") for t in m.groups())
    return times


# 「[開場/開演/終演予定] 16:30/17:30/19:30」「開場 16:30／開演 17:30」のように、日本語の見出しで書かれた時刻
LABELED_TIME_KEYS = {"開場": "OPEN", "開演": "START", "終演": "END"}
LABELED_TIMES_RE = re.compile(r"[\[［【]?((?:開場|開演|終演)(?:予定)?(?:\s*[/／・]\s*(?:開場|開演|終演)(?:予定)?)*)[\]］】]?\s*[:：]?\s*"
                              r"(\d{1,2}[:：]\d{2}(?:\s*[/／]\s*\d{1,2}[:：]\d{2})*)")


def find_labeled_times(lines):
    """日本語の見出し（開場・開演・終演）で書かれた時刻を {OPEN, START, END} にする。見出しと時刻の数が合わなければ読まない。"""
    times = {}
    for m in LABELED_TIMES_RE.finditer(" ".join(lines)):
        keys = re.findall(r"開場|開演|終演", m.group(1))
        values = re.findall(r"\d{1,2}[:：]\d{2}", m.group(2))
        if len(keys) == len(values):
            for k, v in zip(keys, values):
                times.setdefault(LABELED_TIME_KEYS[k], v.replace("：", ":"))
    return times


def detect_members(title, detail):
    """タイトルの「✿姓」やフルネーム、出演メンバー欄から該当メンバーを判定する。"""
    found = []
    marker = title.split("✿", 1)[1] if "✿" in title else ""
    member_text = " ".join(
        " ".join(v) for k, v in detail.items() if "メンバー" in k
    ) + " ".join(
        ln for ln in detail.get("本文", []) if re.match(MEMBER_LINE_RE, ln)
    )
    for full, family, given in MEMBERS:
        if (full in title.replace(" ", "")
                or family in marker
                or family in member_text or given in member_text):
            found.append(full)
    return found


def build_rows(events, with_detail=True, reader=None):
    """カレンダーの予定を行データにする。reader（OfficialReader）があれば、イベントページの時刻・出演・会場は AI の読み取りを使う。"""
    rows = []
    for i, ev in enumerate(events):
        title = html.unescape(ev["title"]).strip()
        detail = {}
        if with_detail:
            try:
                detail = fetch_detail(ev["url"])
            except Exception as e:  # noqa: BLE001 — 1件の失敗で全体を止めない
                print(f"  ! 詳細取得失敗: {title} ({e})")
            time.sleep(0.3)
        members = detect_members(title, detail)
        times = find_times(detail.get("日時", []) + detail.get("時間", []))
        if not times:
            times = find_times([ln for ln in detail.get("本文", []) if "OPEN" in ln and "START" in ln][:1])
        if not times:
            times = find_time_line(detail.get("本文", []))
        if not times and not find_part_times(detail.get("本文", [])):
            # 「[開場/開演/終演予定] 16:30/17:30/19:30」（部ごとの時間がある予定は time_note に任せる）
            times = find_labeled_times([ln for ln in detail.get("本文", []) if re.search(r"開場|開演|終演", ln)][:1])
        # 全メンバーが対象なら個別扱いせずグループ扱いにする
        if len(members) == len(MEMBERS):
            members = []
        row = {
            "date": ev["start"][:10],
            "weekday": "月火水木金土日"[date.fromisoformat(ev["start"][:10]).weekday()],
            "open": times.get("OPEN", ""),
            "start": times.get("START", ""),
            "end": times.get("END", ""),
            "title": title,
            "category": " / ".join(CATEGORY_LABELS.get(c, c) for c in ev.get("category", [])),
            "members": "、".join(members) if members else GROUP,
            "time_note": "" if times else find_part_times(detail.get("本文", [])),
            "venue": find_venue(detail),
            "url": ev["url"],
            # 参加メモの材料（CSV には出力しない）
            "source_text": "\n".join(f"[{k}]\n" + "\n".join(v) for k, v in detail.items()),
        }
        result = reader.page(ev, detail) if reader and detail else None
        rows.append(ai_page_fields(ev, detail, result, row, reader) if result else row)
        print(f"[{i + 1}/{len(events)}] {rows[-1]['date']} {title} -> {rows[-1]['members']}")
    return rows


# ---- お知らせ記事（カレンダー未掲載の予定）からの抽出 ----

POST_DATE_RE = re.compile(
    # 「✿開催日：2026年12月27日(日)」のような見出し付きの日付の行も読む（SPACE MAKE の記事）
    r"^[■◆●・\s【]*(?:✿?開催日\s*[:：]\s*)?(?:(\d{4})年\s*)?(\d{1,2})月\s*(\d{1,2})日\s*[(（]([^)）]{1,6})[)）]】?\s*"
)
ANY_DATE_RE = re.compile(r"\d{1,2}月\s*\d{1,2}日|\d{1,2}/\d{1,2}")
# 予定ではなく販売・受付・締切などの告知行
NON_EVENT_WORDS = ("発売", "販売", "受付", "締切", "締め切", "まで", "当落", "入金", "発表", "お届け",
                   "受け取り", "受取", "取り置き", "以降", "応募", "抽選", "予約", "公開", "解禁")


def is_non_event(text):
    # 「発売記念」はイベント名の一部なので販売告知とはみなさない
    return any(w in text.replace("発売記念", "") for w in NON_EVENT_WORDS)


def fetch_posts(since):
    posts, page = [], 1
    while True:
        query = urllib.parse.urlencode({
            "per_page": 100, "page": page, "after": f"{since.isoformat()}T00:00:00",
            "_fields": "date,title,link,content",
        })
        batch = json.loads(fetch(f"{BASE_URL}/wp-json/wp/v2/posts?{query}"))
        posts += batch
        if len(batch) < 100:
            return posts
        page += 1


def infer_date(year, month, day, published):
    """年の記載がない日付は、記事の公開日以降で最も近い年とみなす。"""
    if year:
        return date(int(year), int(month), int(day))
    y = published.year
    d = date(y, int(month), int(day))
    return d if d >= published - timedelta(days=31) else date(y + 1, int(month), int(day))


def clean_post_title(title):
    title = re.sub(r"^【[^】]*】", "", title)
    title = re.sub(r"^✿|✿$", "", title).strip()  # 「…開催決定✿」の「開催決定」も省けるよう、先に外す
    title = re.sub(r"\s*(\d+月)?スケジュール公開！?$|\s*(開催|詳細)?決定！?$", "", title)
    return re.sub(r"^✿|✿$|のお知らせ✿?$", "", title).strip() or title


# 申込の記事のタイトルの後ろの「キャラアニ・チャンス 2次受付のご案内」「…5/16（土）東京流通センター ２次受付のご案内」
# 「2次受付のご案内」など。予定名からは省く（申込・締切の名前は、1 次と 2 次を区別するため省かない）
TICKET_SUFFIX_RE = re.compile(r"\s*(?:キャラアニ・チャンス.*|[\d０-９]+次受付|予約販売)の(?:ご案内|お知らせ)$")


def post_event_title(title):
    """記事のタイトルから作る予定名。"""
    title = clean_post_title(title)
    return TICKET_SUFFIX_RE.sub("", title).strip() or title


def extract_post_items(post):
    """記事から (日付, タイトル, 付随行) の予定候補を取り出す。"""
    published = date.fromisoformat(post["date"][:10])
    title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
    lines = html_to_lines(post["content"]["rendered"])
    items = []

    # 1) タイトルが【M月D日(曜)】で始まる告知記事
    m = POST_DATE_RE.match(title)
    if title.startswith("【") and m and not is_non_event(title):
        items.append({
            "date": infer_date(*m.groups()[:3], published),
            "title": post_event_title(title),
            "context": lines,
        })

    for i, line in enumerate(lines):
        m = POST_DATE_RE.match(line)
        if not m:
            continue
        rest = line[m.end():].strip()
        if len(ANY_DATE_RE.findall(line)) > 1 or is_non_event(line):
            continue
        # 付随行: 次の日付行までの数行
        context = []
        for nxt in lines[i + 1:i + 12]:
            if POST_DATE_RE.match(nxt):
                break
            context.append(nxt)
        d = infer_date(*m.groups()[:3], published)
        if rest.startswith(("に", "より", "から", "は", "の")):
            # 「2026年11月18日(水)にニューアルバムのリリースが決定」のような文章
            items.append({"date": d, "title": post_event_title(title), "context": []})
        elif context and find_labeled_times(context[:1]) and re.sub(r"[\d:：~〜～\-\s]", "", rest):
            # 「2027年1月3日(日) 豊洲PIT」の次の行が「[開場/開演/終演予定] 16:30/17:30/19:30」: 日付の後ろは会場
            items.append({"date": d, "title": post_event_title(title), "context": context[:1], "venue": rest})
        elif re.sub(r"[\d:：~〜～\-\s]", "", rest):
            # 2) 「10月11日(日)　ミニライブ&グループ特典会@イオンモール幕張新都心」形式
            items.append({"date": d, "title": rest, "context": [], "post_title": post_event_title(title)})
        elif context and re.match(MEMBER_LINE_RE, context[0]):
            # 3) 日付行の直後に「実施メンバー：…」が続く形式（SPACE MAKE など）。
            # 「実施メンバー：…」と時間の行の組が複数続くとき（12/27 の SPACE MAKE: 昼の 5 人・夜の 3 人）は、組ごとに別の予定にする
            for group in member_groups(lines[i + 1:]):
                items.append({"date": d, "title": post_event_title(title), "context": group})
    for it in items:
        it["url"] = post["link"]
        it["post_text"] = " ".join(lines)
    return items


def member_groups(lines):
    """日付行の後ろの「実施メンバー：…」と、それに続く時間の行（「①11:30~12:00」など）を組ごとに分ける。
    メンバーの行でも時間の行でもない行（「✿開催形式」など）で終わる。"""
    groups = []
    for ln in lines:
        if re.match(MEMBER_LINE_RE, ln):
            groups.append([ln])
        elif groups and (PART_RE.match(ln) or re.match(r"^\d{1,2}[:：]\d{2}", ln)):
            groups[-1].append(ln)
        else:
            break
    return groups


# 日付の後ろが「東京：TOC有明Convention Hall WESTホール」「大阪：難波御堂筋ホール ホール10　10：00～」のような
# 「地名：会場」だけの行（撮影会の記事の「■日程・会場」）。予定名ではなく会場として読む（後ろの受付の時刻は除く）
AREA_VENUE_RE = re.compile(r"^[^\s\d:：@＠&＆/／]{1,4}[:：]\s*(.+?)(?:\s+\d{1,2}\s*[:：]\s*\d{2}\s*[~〜～].*)?$")


POST_CATEGORY = "お知らせ記事"


def post_item_to_row(item):
    ctx = item["context"]
    detail = {"本文": ctx, "メンバー": [ln for ln in ctx if re.match(MEMBER_LINE_RE, ln)]}
    text = item["title"]
    members = detect_members(text, detail)
    if len(members) == len(MEMBERS):
        members = []
    times = find_times([ln for ln in ctx if "OPEN" in ln and "START" in ln][:1]) or find_labeled_times(ctx[:1])
    venue = item.get("venue") or find_venue(detail)
    title = text
    area = AREA_VENUE_RE.match(text) if item.get("post_title") else None
    if area and not venue:
        venue, title = area.group(1).strip(), item["post_title"]
    at = re.split(r"[@＠]", text, maxsplit=1)
    if len(at) == 2 and not venue:
        venue = at[1].strip()
    if item.get("post_title") and item["post_title"] not in title:
        title = f"{item['post_title']}：{title}"
    return {
        "date": item["date"].isoformat(),
        "weekday": "月火水木金土日"[item["date"].weekday()],
        "open": times.get("OPEN", ""),
        "start": times.get("START", ""),
        "end": times.get("END", ""),
        "time_note": "" if times else find_part_times(ctx),
        "title": title,
        "category": POST_CATEGORY,
        "members": "、".join(members) if members else GROUP,
        "venue": venue,
        "url": item["url"],
        "post_text": item["post_text"],
    }


# ---- 公式 X（@takanenofficial）の告知（公式サイト未掲載の予定の補完） ----

X_API_URL = "https://api.x.com/2"
X_USER_ID = "1518855666177568769"  # @takanenofficial（メンバー個人のアカウントは対象外。ops/check_x.py にも同じ値がある）
# 前回読んだ最新の投稿 ID（同じ投稿を読み直して課金されないため）。
# Actions の checkout で消えないよう、リポジトリの外（実行ユーザーのホーム）に置く
X_STATE_PATH = os.environ.get("X_STATE_PATH") or os.path.expanduser("~/.local/state/takaneko-fan/x_state.json")
X_FIRST_DAYS = 7                   # 初回（x_state.json がないとき）にさかのぼる日数
X_MAX_PAGES = 3                    # 1 回の実行で読む上限（100 件 × ページ数、1 件 $0.005）
X_POST_PRICE = 0.005               # 投稿 1 件を読む料金（ドル。同じ日（UTC）に読んだ投稿は二重に数えられない）
X_DATE_RE = re.compile(r"(?:(\d{4})[年/.])?(\d{1,2})(?:月\s*|/)(\d{1,2})日?\s*[(（]([^)）]{1,6})[)）]")
# 日付を書かずに「明日」「このあと」の予定を告知する投稿（タグ・語 → 投稿日からの日数）
X_RELATIVE_WORDS = {"#あしたのたかねこ": 1, "このあと": 0, "本日": 0}
X_MARK_RE = re.compile(r"^[📍⏰🔗🎫🛒🎤🎥🎧📱💬]")
X_NIGHT_HOUR = 5  # この時刻（日本時間）より前の「#あしたのたかねこ」は前日の夜の投稿とみなす
X_EVENTS_PATH = "x_events.json"  # 読み取った予定（投稿は一度しか読まないので保存する。本文は保存しない）
X_CATEGORY = "公式X"
X_NOTICES_PATH = "x_notices.json"  # 公式 X の中止・欠席の告知（投稿は一度しか読まないので保存する。本文は保存しない）
# 「【イベント中止のお知らせ】」「城月菜央欠席のお知らせ」「【ミニライブ中止のお知らせ】」のような 1 行目
X_NOTICE_RE = re.compile(r"^【?(?P<head>[^】\s]*?)(?:の(?:イベント)?)?(?P<kind>中止|欠席)(?:のお知らせ|に関するお知らせ)】?$")
X_FULL_CANCEL_HEADS = ("", "イベント", "公演", "開催", "ライブ")  # これ以外（ミニライブなど）は一部の中止
X_NOTICE_NAME_MIN = 6  # 告知の『』「」内の名前と予定名がこの文字数以上一致すれば、その予定への告知とみなす
NOTICE_PREFIX_RE = re.compile(r"^【([^】]*(?:中止|欠席|延期))】")  # 予定名の先頭に付けた告知の印
X_NAME_MIN = 8  # 『』内の名前と公式の予定名がこの文字数以上一致すれば同じ予定（グループ名 7 文字だけでは一致させない）
# 番組の種別。category に足し、カレンダーなどの予定名の先頭に【ラジオ】のように付ける
# 予定名に含まれる語 → 種別。投稿の語句より優先する。空はリアルイベントも兼ねるなど、番組として扱わない予定
MEDIA_PROGRAMS = {"MORNING SPLASH": "ラジオ", "たかねこ初恋キッチン": ""}
MEDIA_WORDS = {  # 投稿にこの語があれば番組とみなす（上から順に判定）
    "ラジオ": re.compile(r"ラジオ|📻|radiko|FM|bayfm|ニッポン放送|文化放送|J-?WAVE"),
    "テレビ": re.compile(r"テレビ|📺|TV|地上波"),
    "配信": re.compile(r"生配信|ライブ配信|配信番組|YouTube|ニコニコ|ABEMA|SHOWROOM|インスタライブ"),
}
# テレビ局の名前。「テレビ」の語を含まない局名（メ〜テレなど）でも、📻 などラジオの語より優先してテレビとする
# （2026-11-12 の推し寺アイドルまつりの放送は「📻本日オンエア📻」「メ〜テレにて放送」だった）
TV_STATION_RE = re.compile(r"メ[〜~ー－]?テレ|日テレ|テレ朝|テレ東|フジテレビ|TOKYO ?MX|BS\d|BS(?:日テレ|朝日|TBS|テレ東|フジ)")
MEDIA_NOT_PROGRAM_RE = re.compile(r"サイン会|お話し?会|握手|撮影会")  # オンラインの特典会は会場がなくても番組ではない
AI_CATEGORY = "AI読み取り"  # ルールで読めず LLM が読み取った予定の category に足す
RELEASE_CATEGORY = "発売"  # 発売日の行（お知らせ記事の CD、公式 X の雑誌など。is_release）の category に足す
IMAGE_CATEGORY = "画像読み取り"  # 公式 X の告知画像の一覧（ラジオ出演のスケジュールなど）にしかない予定の category に足す
IMAGE_MEMBERS_LABEL = "メンバー未記載"  # 画像の一覧は顔写真だけで名前がないので、出演はグループ（全員）として扱い、こう表示する
X_LLM_MAX_TRIES = 3  # LLM の呼び出しに失敗した投稿を読み直す上限


def strip_emoji(text):
    """絵文字と、絵文字をつなぐ記号（ZWJ・異体字セレクタ）を外す。
    Python が知らない新しい絵文字は未定義（Cn）になるので、それも外す。"""
    return "".join(c for c in text if unicodedata.category(c) not in ("So", "Cn") and c not in "\u200d\ufe0f")


def fetch_x_posts(token, since_id=None, days=X_FIRST_DAYS, period=None):
    """公式 X の新しい投稿（リポスト・返信を除く）を古い順に返す。since_id がなければ days 日前から。
    period（(開始, 終了) の datetime）を渡すと、その期間の投稿だけを読む（過去の期間の予定を足すとき）。"""
    params = {"max_results": 100, "exclude": "retweets,replies", "tweet.fields": "created_at,note_tweet,attachments",
              **X_MEDIA_PARAMS}
    if period:
        params["start_time"], params["end_time"] = (t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in period)
    elif since_id:
        params["since_id"] = since_id
    else:
        start = datetime.now(timezone.utc) - timedelta(days=days)
        params["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    tweets, newest = [], since_id
    for _ in range(X_MAX_PAGES):
        req = urllib.request.Request(f"{X_API_URL}/users/{X_USER_ID}/tweets?{urllib.parse.urlencode(params)}",
                                     headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as res:
            body = json.load(res)
        tweets += attach_photos(body)
        if "next_token" not in body["meta"]:
            break
        params["pagination_token"] = body["meta"]["next_token"]
    if tweets:
        newest = max((t["id"] for t in tweets), key=int)
    return sorted(tweets, key=lambda t: int(t["id"])), newest


def fetch_x_tweets(token, ids):
    """投稿 ID から投稿を読む（削除された投稿は返らない）。"""
    params = {"ids": ",".join(ids), "tweet.fields": "created_at,note_tweet,attachments", **X_MEDIA_PARAMS}
    req = urllib.request.Request(f"{X_API_URL}/tweets?{urllib.parse.urlencode(params)}",
                                 headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return attach_photos(json.load(res))


# 画像の URL も一緒にもらう（画像の情報を付けても、X API の料金は投稿の数だけで変わらない。2026-11-18 に確認）
X_MEDIA_PARAMS = {"expansions": "attachments.media_keys", "media.fields": "url,type"}


def attach_photos(body):
    """API の応答の投稿に、添付の画像の URL（t["photos"]）を付けて返す。"""
    media = {m["media_key"]: m for m in body.get("includes", {}).get("media", [])}
    tweets = body.get("data", [])
    for t in tweets:
        t["photos"] = [media[k]["url"] for k in t.get("attachments", {}).get("media_keys", [])
                       if media.get(k, {}).get("type") == "photo" and media[k].get("url")]
    return tweets


def x_lines(tweet):
    text = tweet.get("note_tweet", {}).get("text") or tweet["text"]  # 長文の投稿は note_tweet に全文がある
    text = re.sub(r"https://t\.co/\w+", "", html.unescape(text))
    return [ln.strip() for ln in text.splitlines()]


def x_media(title, text, venue):
    """投稿の予定が番組なら種別を返す。会場のある予定は、配信付きのライブなどを含むので番組としない。"""
    if venue or MEDIA_NOT_PROGRAM_RE.search(title):
        return ""
    if TV_STATION_RE.search(text):
        return "テレビ"
    return next((media for media, words in MEDIA_WORDS.items() if words.search(text)), "")


def x_title(lines):
    """見出しの行をつないで予定名にする（グループ名のタグ・# は外す）。"""
    text = " ".join(ln for ln in lines if ln and not X_MARK_RE.match(ln))
    text = re.sub(r"#(高嶺のなでしこ|たかねこ)(?=\s|$)", "", strip_emoji(text)).replace("#", "")
    text = re.sub(r"\s+", " ", re.sub(r"([『「])\s+|\s+([』」])", r"\1\2", text)).strip()
    text = re.sub(r"^出演(?:決定)?\s+(?=[『「])", "", text)  # 「#高嶺のなでしこ 出演」の行の後に『』の名前が続く書き方
    m = re.fullmatch(r"[『「]([^』」]+)[』」]", text)  # 全体が『』で囲まれていれば外す
    return m.group(1) if m else text


def x_headline(lines):
    """投稿の見出し: 『』「」で囲まれた名前、なければ飾りでない最初の行。"""
    m = re.search(r"[『「]\s*([^』」]+?)\s*[』」]", " ".join(lines))
    if m:
        return x_title([m.group(1)])
    for ln in lines:
        if ln.startswith(("＼", "／")):
            continue  # 「＼オフィシャル先行受付スタート／」のような呼びかけ
        if re.search(r"[\w぀-ヿ一-鿿]{2}", re.sub(r"#\S+", "", ln)):
            return x_title([ln])
    return ""


def x_details(lines):
    """📍会場・時間を拾う。"""
    venue = next((ln.lstrip("📍").strip() for ln in lines if ln.startswith("📍")), "")
    lines = [strip_emoji(ln).strip() for ln in lines if not X_MARK_RE.match(ln) or ln.startswith("⏰")]
    # 「1部」と時間が別の行に書かれていればつなぐ
    for i in range(len(lines) - 1, 0, -1):
        if (PART_RE.match(lines[i - 1]) and not re.search(r"\d[:：]\d", lines[i - 1])
                and re.match(r"\d{1,2}[:：]\d{2}", lines[i])):
            lines[i - 1:i + 1] = [f"{lines[i - 1]} {lines[i]}"]
    times = find_times([ln for ln in lines if "OPEN" in ln and "START" in ln][:1])
    note = "" if times else find_part_times(lines)
    if not times and not note:
        times = find_times(lines)
        m = None if times else re.search(r"(\d{1,2}[:：]\d{2})\s*[〜～~]", " ".join(lines))
        if m:
            times["START"] = m.group(1).replace("：", ":")  # 「19:00~」のように終了の書かれていない時間
    return venue, times, note


def x_posted(tweet):
    return datetime.fromisoformat(tweet["created_at"].replace("Z", "+00:00")).astimezone(JST)


def x_common(tweet):
    """1 つの投稿の予定に共通の項目。"""
    joined = " ".join(x_lines(tweet))
    # 公式の予定名との照合用に『』内の名前と、出演メンバー（本文にフルネームがあれば）を残す
    names = list(dict.fromkeys(x_title([n]) for n in re.findall(r"『\s*([^』]+?)\s*』", joined)))
    members = [full for full, _, _ in MEMBERS if full in joined.replace(" ", "")]
    return {"url": f"https://x.com/takanenofficial/status/{tweet['id']}", "post_id": tweet["id"],
            "posted": x_posted(tweet).isoformat(timespec="minutes"),
            "names": names, "members": "、".join(members) if 0 < len(members) < len(MEMBERS) else GROUP}


def extract_x_candidates(tweet):
    """投稿から予定候補を取り出す。sure=False は抽出に自信がないもの（実行ログに出すだけ）。"""
    posted = x_posted(tweet)
    published = posted.date()
    lines = x_lines(tweet)
    headline = x_headline(lines)
    joined = " ".join(lines)
    common = x_common(tweet)
    found, label = [], ""
    for i, line in enumerate(lines):
        m = X_DATE_RE.search(line)
        if not m:
            if line.startswith("🗓"):
                label = line  # 「🗓️発売日」のような見出し。続く日付行の意味を表す
            continue
        rest = line[m.end():].strip()
        if (len(X_DATE_RE.findall(line)) > 1 or is_non_event(line) or is_non_event(label)
                or rest.startswith("~") or re.search(r"[\w぀-ヿ一-鿿]", line[:m.start()].lstrip("🗓️"))):
            continue  # 期間（〜）、発売日・受付などの告知、「観覧申し込み(10/26(月)…)」のような文中の日付
        d = infer_date(*m.groups()[:3], published)
        if d < published:
            continue
        # 日付行の下、空行または次の日付行までが 1 件分
        block = []
        for nxt in lines[i + 1:]:
            if not nxt or X_DATE_RE.search(nxt):
                break
            block.append(nxt)
        only_time = re.fullmatch(r"[\d:：~〜～\-\s]*", rest)
        venue, times, note = x_details(block + ([rest] if only_time else []))
        # 日付行の直前の段落に『』があればそれを優先（お知らせと出演情報が 1 投稿に並ぶ場合）
        end = i
        while end > 0 and not lines[end - 1]:
            end -= 1
        start = max((k + 1 for k in range(end) if not lines[k]), default=0)
        near = re.search(r"『\s*([^』]+?)\s*』", " ".join(lines[start:end]))
        title = (x_title([rest]) if not only_time
                 else x_title(block[:1]) or (x_title([near.group(1)]) if near else headline))
        found.append({**common, "date": d, "title": title, "venue": venue, "times": times, "time_note": note,
                      "today": False,
                      "sure": line.startswith("🗓") and bool(only_time) and bool(venue or times or note)})
    if not found:
        text = " ".join(lines)
        offset = next((n for w, n in X_RELATIVE_WORDS.items() if w in text), None)
        # 「#あしたのたかねこ」などの行がある段落の、次の段落が予定名
        paras = re.split(r"\n{2,}", "\n".join(lines).strip())
        k = next((k for k, p in enumerate(paras) if any(w in p for w in X_RELATIVE_WORDS)), None)
        title = x_title(paras[k + 1].splitlines()) if k is not None and k + 1 < len(paras) else ""
        # 販売・受付の告知かは予定名の段落で判断する（本文の「受付終了」などで捨てないため）
        # ライブ後のお礼投稿の「このあと物販」は、その日の予定の続きなので拾わない
        if offset is not None and not is_non_event(title or headline) and "ありがとうございました" not in text:
            base = published - timedelta(days=1) if offset and posted.hour < X_NIGHT_HOUR else published
            venue, times, note = x_details(lines)
            # 「このあと」「本日」は当日の告知。ルールの読み取りは番組・発売日だけ載せ、ほかは AI に任せる（x_publishable）
            found.append({**common, "date": base + timedelta(days=offset), "title": title or headline,
                          "venue": venue, "times": times, "time_note": note, "today": offset == 0,
                          "sure": bool(venue or times or note)})
    for c in found:
        c["media"] = x_media(c["title"], joined, c["venue"])
    return found


def load_x_state(path=X_STATE_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def x_same_venue(a, b):
    """X と公式で会場が同じか。「汐留シオサイト」と「汐留シオサイト地下歩道 特設ステージ」のように
    詳しさが違うことが多いので、どちらかがもう一方を含めば同じ会場とみなす。"""
    a, b = normalize(a), normalize(b)
    return len(a) >= 4 and len(b) >= 4 and (a in b or b in a)


def x_listed_rows(c, rows):
    """公式サイトの予定のうち、候補と同じとみなせるもの（統合は merge_post_rows が行う）。"""
    return [r for r in rows if r["date"] == c["date"].isoformat()
            and (same_event(c, r) or x_same_venue(c["venue"], r["venue"])
                 or any(shares_phrase(r["title"], n, X_NAME_MIN) for n in c["names"]))]


def x_listed(c, rows):
    """公式サイトの予定に同じものがあるか（実行ログの目安）。"""
    return bool(x_listed_rows(c, rows))


def x_adds_info(c, rows, events=()):
    """保存する意味があるか。公式の予定（rows）と保存済みの X の予定（events）に、この投稿の予定を
    足して統合したときに結果が変わるなら True（公式にまだない予定、空いている項目を補える予定）。
    何も変わらない予定（同じ予定の再告知など）は保存しない。x_events.json だけが変わるコミットを作らないため。
    判定は、その日の予定の写しで、投稿を足した場合と足さない場合を実際に統合して比べる。"""
    day = c["date"].isoformat()
    saved = [x_event_to_row(e) for e in events if e["date"] == day and e["post_id"] != c["post_id"]]

    def merged(extra):
        base = [dict(r) for r in rows if r["date"] == day]
        with contextlib.redirect_stdout(io.StringIO()):
            out = merge_post_rows(base, [dict(r) for r in saved] + extra)
        # x_urls は ID の引き継ぎ用の記録で、公式の予定にまとまった後の投稿では使わない。
        # 統合で空の media などが足されるだけの違いは変化とみなさない（空と項目なしを同じに扱う）
        return [{k: v for k, v in r.items() if k != "x_urls" and v not in ("", None)} for r in out]

    return merged([x_event_to_row(x_event(c))]) != merged([])


def load_x_events(path=X_EVENTS_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save_x_events(events, today, path=X_EVENTS_PATH):
    """終わった予定（過去の予定は schedule.csv から引き継ぐ）を除いて保存する。変化がなければ書き直さない。"""
    events = sorted((e for e in events if e["date"] >= today.isoformat()), key=lambda e: (e["date"], e["post_id"]))
    text = json.dumps(events, ensure_ascii=False, indent=1) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return
    except FileNotFoundError:
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def x_event(c):
    """保存する形にする（本文は含めない）。"""
    return {"date": c["date"].isoformat(), "title": c["title"], "venue": c["venue"],
            "open": c["times"].get("OPEN", ""), "start": c["times"].get("START", ""), "end": c["times"].get("END", ""),
            "time_note": c["time_note"], "members": c["members"], "names": c["names"],
            "url": c["url"], "post_id": c["post_id"], "posted": c["posted"], "media": c["media"],
            "ai": c.get("ai", False), "station": c.get("station", ""), **({"image": True} if c.get("image") else {})}


def x_event_to_row(e):
    d = date.fromisoformat(e["date"])
    return {**{k: e[k] for k in ("date", "open", "start", "end", "time_note", "title", "members", "venue", "url")},
            "weekday": "月火水木金土日"[d.weekday()], "category": X_CATEGORY, "names": e["names"],
            "media": e.get("media", ""), "ai": e.get("ai", False), "station": e.get("station", ""),
            "image": e.get("image", False)}


def x_usage_text(data):
    """X API の利用量（/2/usage/tweets の data）を 1 行にする。"""
    used = int(data.get("project_usage", 0))
    daily = data.get("daily_project_usage", {}).get("usage", [])
    today = int(daily[-1]["usage"]) if daily else 0
    usd = used * X_POST_PRICE
    return (f"X API 利用量: 今月 {used:,} 件（約 ${usd:.2f}・約 {usd * USD_JPY:.0f} 円、毎月 {data.get('cap_reset_day', '?')} 日に"
            f"リセット）／今日（UTC） {today:,} 件")


def print_x_usage(token):
    """X API の今月の利用量を実行ログに出す（想定外の費用に早く気づくため）。取れなくても更新は続ける。"""
    try:
        req = urllib.request.Request(f"{X_API_URL}/usage/tweets?days=1&usage.fields=daily_project_usage",
                                     headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as res:
            print(x_usage_text(json.load(res)["data"]))
    except Exception as e:  # noqa: BLE001 — 利用量は確認のためだけなので、失敗しても続ける
        print(f"  ! X API の利用量を取得できません: {e}")


def update_x_events(rows, today, recheck_days=None):
    """公式 X の新しい投稿から予定を読み取って x_events.json に足し、保存済みの予定を行データで返す。
    中止・欠席の告知は x_notices.json に足し、保存済みの告知と一緒に (予定の行, 告知, 会場の手がかり, AI で読んだ予定) で返す。

    実行ログには読み取った候補すべてを、公式サイト（カレンダー・お知らせ記事）に同じ予定があるかを付けて出す。
    予定一覧に入れるのは x_publishable の予定（◎ の予定。ルールで読んだ当日の告知は番組・発売日だけ）。
    recheck_days を指定すると、前回の続きではなくその日数分をさかのぼって読み直す（前回の続きの記録は変えない）。
    取得に失敗しても、保存済みの予定は返す。
    """
    events = load_x_events()
    notices = load_x_events(X_NOTICES_PATH)
    hints = []  # 今回読んだ投稿の「📍…」の行（取り込めていない可能性の判定用。保存しない）
    ai_reads = []  # 今回 AI で読んだ予定（出演メンバーの食い違いの判定用。保存しない）
    token = os.environ.get("X_BEARER_TOKEN")
    if not token:
        print("X: X_BEARER_TOKEN が未設定のため新しい投稿は確認しません")
    else:
        try:
            events = read_x_posts(token, rows, events, notices, recheck_days, hints, ai_reads)
        except Exception as e:  # noqa: BLE001 — 補助ソースなので失敗しても保存済みの予定で続行
            print(f"  ! X 取得失敗: {e}")
        print_x_usage(token)
    save_x_events(events, today)
    save_x_events(notices, today, X_NOTICES_PATH)
    return [x_event_to_row(e) for e in events if e["date"] >= today.isoformat()], notices, hints, ai_reads


def x_notice(tweet):
    """中止・欠席の告知なら、日付・予定名・欠席するメンバーなどを返す（告知でなければ None）。
    日付は本文の「6/27(土)」、なければ「本日」（投稿日）・「明日」。読めなければ date は空。"""
    lines = [ln for ln in x_lines(tweet) if ln]
    m = X_NOTICE_RE.match(lines[0]) if lines else None
    if not m:
        return None
    posted = x_posted(tweet)
    text = " ".join(lines[1:])
    d = X_DATE_RE.search(text)
    day = (infer_date(*d.groups()[:3], posted.date()) if d
           else posted.date() if "本日" in text
           else posted.date() + timedelta(days=1) if "明日" in text else None)
    names = re.findall(r"『\s*(.+?)\s*』", text)
    names += re.findall(r"「\s*([^「」]+?)\s*」", re.sub(r"『.+?』", "", text))
    names = [n for n in dict.fromkeys(n.strip() for n in names) if n and not n.startswith("#")]
    head, kind = m.group("head"), m.group("kind")
    sub = re.search(r"(\S+?)に(?:変|代)わり、?(\S+?)が出演", text)
    substitutes = [full for full, _, _ in MEMBERS if sub and full in sub.group(2)]
    if kind == "欠席":
        members = [full for full, _, _ in MEMBERS if full in head] or [
            full for full, _, _ in MEMBERS if full in text and full not in substitutes]
        # 卒業したメンバーなど MEMBERS にない名前は、1 行目の名前をそのまま使う
        label = ("・".join(last for full, last, _ in MEMBERS if full in members) or head) + "欠席"
        status = "absent"
    else:
        members = []
        status = "cancel" if head in X_FULL_CANCEL_HEADS else "partial"
        label = "中止" if status == "cancel" else f"{head}中止"
    return {"date": day.isoformat() if day else "", "status": status, "label": label, "names": names,
            "members": members, "substitutes": substitutes, "url": f"https://x.com/takanenofficial/status/{tweet['id']}",
            "post_id": tweet["id"], "posted": posted.isoformat(timespec="minutes")}


def apply_x_notices(rows, notices):
    """中止・欠席の告知を予定に反映する。予定名の先頭に【中止】【城月欠席】などを付け、
    個別メンバーの予定なら欠席するメンバーを外して代わりのメンバーを足す。
    告知の『』「」内の名前と予定名が一致する予定、なければその日の予定が 1 件だけのときにその予定に付ける。"""
    for n in sorted(notices, key=lambda n: n["posted"]):
        same_day = [r for r in rows if r["date"] == n["date"] and r["category"] != CATEGORY_LABELS["birth"]]
        if n.get("target"):  # AI で読んだ告知は、読んだときの予定（情報元か予定名が同じもの）に付ける
            t = n["target"]
            targets = [r for r in same_day if r["url"] == t["url"] or shares_phrase(r["title"], t["title"])][:1]
        else:
            targets = [r for r in same_day
                       if any(shares_phrase(r["title"], name, X_NOTICE_NAME_MIN) for name in n["names"])]
        if not targets and len(same_day) == 1 and not n.get("target"):
            targets = same_day
        if not targets:
            print(f"  ! {n['label']}の告知の予定が見つかりません: {n['date']} {' / '.join(n['names'])} {n['url']}")
            continue
        for r in targets:
            if n["status"] == "change":
                apply_x_change(r, n)
                continue
            prefix = f"【{n['label']}】"
            if not r["title"].startswith(prefix):
                r["title"] = prefix + r["title"]
                note_source(r, ["title"], n["url"])
            if n["status"] == "absent" and r["members"] != GROUP:
                names = [full for full, _, _ in MEMBERS
                         if (full in r["members"] and full not in n["members"]) or full in n["substitutes"]]
                r["members"] = "、".join(names) or GROUP
                note_source(r, ["members"], n["url"])
            print(f"  ⚠ {n['label']}: {r['date']} {r['title']}")


def apply_x_change(row, notice):
    """変更の告知の値で予定を書き換える。公式の値が変更前のままなら変更後の値にし、
    すでに変更後の値なら何もしない。どちらとも違えば公式が後から変わったとみなし、公式の値を使う。"""
    for c in notice["changes"]:
        field, now = c["field"], row[c["field"]]
        if normalize(now) == normalize(c["after"]):
            continue
        if normalize(now) == normalize(c["before"]):
            row[field] = c["after"]
            note_source(row, [field], notice["url"])
            print(f"  ⚠ {notice['label']}: {row['date']} {row['title']} {now or '未定'}→{c['after']}")
        else:
            print(f"  ! 公式の値が告知の後に変わったため反映しません: {row['date']} {row['title']} {field} {now}"
                  f"（告知: {c['before'] or '未定'}→{c['after']}）")


def similar(a, b, ratio=0.6):
    """読み違いを含めて同じ名前とみなせるか（片方がもう片方を含むか、文字の一致の割合が ratio 以上）。"""
    a, b = normalize(a), normalize(b)
    return bool(a and b) and (a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= ratio)


def same_image_event(a, b):
    """画像から読んだ 2 つの予定が同じイベントか（情報の一致具合で判断する）。日付は必須で、開始時刻・会場が両方にあれば
    一致（会場は近いこと）も必須。そのうえで番組名・イベント名が近いか、開始時刻と局・会場が一致すれば同じとみなす
    （同じ局・同じ会場の同じ時刻に別の予定はないため）。"""
    if a["date"] != b["date"] or a["start"] and b["start"] and a["start"] != b["start"]:
        return False
    if a.get("venue") and b.get("venue") and not similar(a["venue"], b["venue"]):
        return False  # 名前が似ていても会場が違えば別のイベント（同じ日のリリースイベントなど）
    if similar(a["title"], b["title"]):
        return True
    return bool(a["start"] and a["start"] == b["start"]
                and (similar(a.get("station", ""), b.get("station", "")) or similar(a.get("venue", ""), b.get("venue", ""))))


def image_candidates(tweet, image):
    """告知画像の一覧から読んだ予定を、extract_x_candidates と同じ形の候補にする。
    出演は名前がないのでグループ（全員）とし、category に「画像読み取り」を付ける（表示は「メンバー未記載」）。"""
    posted, text = x_posted(tweet), " ".join(x_lines(tweet))
    found = []
    for e in image.get("events", []):
        try:
            d = date.fromisoformat(e["date"])
        except ValueError:
            continue
        if not posted.date() <= d <= posted.date() + timedelta(days=120):
            print(f"  ! 画像の予定を不採用（日付が範囲外）: {e['date']} {e['title']} {tweet['id']}")
            continue
        # 番組かどうかは、その予定の局・番組名・会場で決める（会場があればライブ・イベント）。
        # 局があるのに種別が分からないとき（「岐阜放送」など）だけ、投稿の本文（「📻」など）で種別を決める
        venue = e.get("venue", "")
        media = "" if venue else (x_media(e["title"], f"{e['station']} {e['title']}", "")
                                  or (x_media(e["title"], text, "") if e["station"] else ""))
        found.append({**x_common(tweet), "members": GROUP, "names": [], "date": d, "title": e["title"], "venue": venue,
                      "times": {k: v for k, v in (("START", e["start"]), ("END", e["end"])) if v}, "time_note": "",
                      "today": False, "sure": True, "media": media, "station": e["station"] if media else "",
                      "image": True})
    return found


def x_publishable(c):
    """予定一覧に入れてよいか。AI で読んで検証を通った予定は、当日の告知（「このあと」「本日」）も入れる。
    ルールで読んだ当日の告知は、投稿全体の会場・メンバーを 1 件に付けてしまう（2026-11-17 の『カリメン』）ので、
    会場のない番組と雑誌などの発売日だけ入れ、ほかは AI の読み取りに任せる。"""
    if c["today"] and not c.get("ai"):
        return (bool(c.get("media")) or c.get("release", False)) and not c["venue"] and bool(c["title"])
    return c["sure"]


# ルールと AI の読み取りの比べ合わせ（AI をどこまで信用できるかの評価用。リポジトリの外に 1 投稿 1 行で足していく）
AI_COMPARE_PATH = (os.environ.get("AI_COMPARE_PATH")
                   or os.path.expanduser("~/.local/state/takaneko-fan/ai_compare.jsonl"))
AI_COMPARE_FIELDS = ("title", "venue", "start", "members")


def x_compare_item(c):
    """比べるための値（投稿の本文は含めない）。"""
    return {"date": c["date"].isoformat(), "title": c["title"], "venue": c["venue"],
            "start": re.sub(r"^0(?=\d:)", "", c["times"].get("START", "")), "members": c["members"]}


def x_compare_field(field, a, b):
    """1 項目の判定: 一致・食い違い・片方だけ・どちらもなし。"""
    if not a and not b:
        return "どちらもなし"
    if not a or not b:
        return "片方だけ"
    if field == "title":
        same = normalize(a) == normalize(b) or shares_phrase(a, b)
    elif field == "venue":
        same = normalize(a) == normalize(b) or x_same_venue(a, b)
    elif field == "members":
        same = set(a.split("、")) == set(b.split("、"))
    else:
        same = a == b
    return "一致" if same else "食い違い"


def x_compare(rule, ai):
    """ルールと AI の予定を、日付（同じ日に複数あれば予定名）で組にして、項目ごとに判定する。"""
    rule, ai = [x_compare_item(c) for c in rule], [x_compare_item(c) for c in ai]
    pairs, rest = [], list(ai)
    for r in rule:
        same_day = [a for a in rest if a["date"] == r["date"]]
        a = next((a for a in same_day if x_compare_field("title", r["title"], a["title"]) == "一致"),
                 same_day[0] if same_day else None)
        if a:
            rest.remove(a)
        pairs.append({"date": r["date"], "rule": r, "ai": a,
                      "fields": {f: x_compare_field(f, r[f], a[f]) for f in AI_COMPARE_FIELDS} if a else {}})
    pairs += [{"date": a["date"], "rule": None, "ai": a, "fields": {}} for a in rest]
    return pairs


def record_ai_compare(tweet, rule, ai, kind):
    """比べた結果を記録ファイルに 1 行足し、食い違いがあれば実行ログに出す。記録に失敗しても更新は止めない。"""
    pairs = x_compare(rule, ai)
    entry = {"checked": datetime.now(JST).isoformat(timespec="minutes"), "kind": kind, "post_id": tweet["id"],
             "url": f"https://x.com/takanenofficial/status/{tweet['id']}",
             "posted": x_posted(tweet).isoformat(timespec="minutes"), "pairs": pairs}
    diffs = [f"{p['date']} " + ("ルールのみ" if p["ai"] is None else "AI のみ" if p["rule"] is None else
                                "・".join(f"{f}:{v}" for f, v in p["fields"].items() if v in ("食い違い", "片方だけ")))
             for p in pairs if p["ai"] is None or p["rule"] is None
             or any(v in ("食い違い", "片方だけ") for v in p["fields"].values())]
    print(f"  比較（{kind}） {tweet['id']}: {len(pairs)} 件" + (f" 差分あり: {' / '.join(diffs)}" if diffs else " 一致"))
    try:
        os.makedirs(os.path.dirname(AI_COMPARE_PATH), exist_ok=True)
        with open(AI_COMPARE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"  ! 比較の記録に失敗: {e}")


def x_rule_extra(cands, ai, tweet):
    """AI の予定と組にならない、ルールで確かに読めた予定を返す（AI の取りこぼしの予備）。
    AI と組になるルールの予定は AI の値を使う。予定名が AI の予定と重なるものは、日付だけ違う同じ予定なので足さない。"""
    rule = [c for c in cands if x_publishable(c)]
    extra = []
    for p in x_compare(ai, rule):
        if p["rule"] is not None or p["ai"] is None:  # x_compare(左, 右) の左が AI、右がルール
            continue
        r = next(c for c in rule if x_compare_item(c) == p["ai"])
        if any(x_compare_field("title", a["title"], r["title"]) == "一致" for a in ai):
            continue
        print(f"  + AI が取りこぼした予定をルールの読み取りから足す: {p['date']} {r['title']} {tweet['id']}")
        extra.append(r)
    return extra


def read_x_with_llm(tweet, cands, provider, key, pending, tokens, ai_reads=None):
    """投稿の予定を AI の読み取りで返す（AI 主体。公式サイトの読み取りと同じ）。ルールの読み取り（cands）は、AI が使えないとき・
    AI の予定がなかったときの代わりと、AI が取りこぼした予定の予備（x_rule_extra）に使い、比べた結果を記録する（record_ai_compare）。"""
    if provider:
        try:
            ai = x_llm_candidates(tweet, provider, key, tokens)
        except Exception as e:  # noqa: BLE001 — 1 件の失敗で全体を止めない
            print(f"  ! AI 読み取り失敗: {tweet['id']} ({e})")
            ai = None
    else:
        ai = None
    if ai and ai_reads is not None:
        ai_reads += ai  # 出演メンバーの食い違いの判定用（find_member_conflicts。保存しない）
    rule = [c for c in cands if x_publishable(c)]
    if ai is not None:
        pending.pop(tweet["id"], None)
        if ai or rule:
            record_ai_compare(tweet, rule, ai, "比較" if rule else "AI のみ")
        if ai:
            return list(ai) + x_rule_extra(cands, ai, tweet)
        if rule:
            why = "AI の予定がすべて検証で外れた" if getattr(ai, "returned", 0) else "AI は予定なしと読んだ"
            print(f"  ! {why}ため、ルールの読み取りを使う: {tweet['id']}")
        return cands
    if provider:
        pending[tweet["id"]] = pending.get(tweet["id"], 0) + 1
        if pending[tweet["id"]] >= X_LLM_MAX_TRIES:
            print(f"  ! AI 読み取りを諦めました: {tweet['id']}")
            del pending[tweet["id"]]
    return cands


def read_x_posts(token, rows, events, notices, recheck_days, hints=None, ai_reads=None):
    state = {} if recheck_days else load_x_state()
    tweets, newest = fetch_x_posts(token, state.get("since_id"), recheck_days or X_FIRST_DAYS)
    print(f"X（@takanenofficial）: {len(tweets)} 件の{'投稿を読み直し' if recheck_days else '新しい投稿を確認'}")
    pending = dict(state.get("pending", {}))  # LLM の呼び出しに失敗した投稿 ID → 失敗回数
    retry = [i for i in pending if all(t["id"] != i for t in tweets)]
    if retry:
        again = fetch_x_tweets(token, retry)
        print(f"  AI 読み取りの再試行: {len(again)} 件")
        pending = {i: n for i, n in pending.items() if i not in retry or any(t["id"] == i for t in again)}
        tweets = again + tweets
    provider, key, _ = memo_provider()
    tokens = [0, 0]
    official = rows
    counts = {"◎": 0, "◎ 掲載済み": 0, "?": 0}
    for t in tweets:
        if hints is not None:
            hints += x_venue_hints(t)
        notice = x_notice(t)
        if notice:
            # 中止・欠席の告知は予定の告知として読まない（AI に読ませると中止の予定を新しく載せかねない）
            when = notice["date"] or "日付不明"
            print(f"  ⚠ {notice['label']} {when} {' / '.join(notice['names']) or '（予定名なし）'}  {t['id']}")
            if notice["date"]:
                notices[:] = [n for n in notices if n["post_id"] != notice["post_id"]] + [notice]
            pending.pop(t["id"], None)
            continue
        # この投稿から保存する予定。投稿を読み直したときは、保存済みのこの投稿の予定をまとめて置き換える
        # （1 つの投稿に同じ日の予定が複数あっても、すべて残すため）
        post_events, published = [], False
        for c in read_x_with_llm(t, extract_x_candidates(t), provider, key, pending, tokens, ai_reads):
            d = c["date"]
            listed_rows = x_listed_rows(c, official)
            listed = bool(listed_rows)
            time = "/".join(f"{k} {v}" for k, v in c["times"].items()) or c["time_note"]
            extra = "  ".join(s for s in (time, f"＠{c['venue']}" if c["venue"] else "") if s)
            publish = x_publishable(c)
            mark = ("◎（当日）" if publish and c["today"] else "◎" if publish
                    else "◎（ルールの当日の告知・AI に任せる）" if c["sure"] else "?（要確認・公開しない）")
            status = "公式に掲載済み" if listed else "公式に未掲載"
            print(f"  {mark} {d.isoformat()}({'月火水木金土日'[d.weekday()]}) {c['title']}  {extra}  [{status}]  {c['url']}")
            counts["◎" if c["sure"] or publish else "?"] += 1
            counts["◎ 掲載済み"] += (c["sure"] or publish) and listed
            published = published or publish
            if publish and not x_adds_info(c, official, events + post_events):
                print("    → 公式の予定に時刻・会場もそろっているため保存しない")
            elif publish:
                post_events.append(x_event(c))
        if published:
            events = [e for e in events if e["post_id"] != t["id"]] + post_events
        if provider and X_CHANGE_WORDS_RE.search(" ".join(x_lines(t))):
            try:
                change = x_change_read(t, rows + [x_event_to_row(e) for e in events], provider, key, tokens)
            except Exception as e:  # noqa: BLE001 — 1 件の失敗で全体を止めない。次回読み直す
                print(f"  ! 変更・中止の AI 読み取り失敗: {t['id']} ({e})")
                pending[t["id"]] = pending.get(t["id"], 0) + 1
                if pending[t["id"]] >= X_LLM_MAX_TRIES:
                    print(f"  ! AI 読み取りを諦めました: {t['id']}")
                    del pending[t["id"]]
            else:
                if change:
                    print(f"  ⚠ {change['label']}（AI） {change['date']} {change['target']['title']}  {t['id']}")
                    notices[:] = [n for n in notices if n["post_id"] != t["id"]] + [change]
    print(f"  → ◎ {counts['◎']} 件（うち公式に掲載済み {counts['◎ 掲載済み']} 件） / ? {counts['?']} 件")
    if any(tokens):
        print(f"  AI 読み取り: 入力 {tokens[0]:,} / 出力 {tokens[1]:,} トークン")
    if tweets:
        images, image_tokens = read_x_images(tweets, load_x_texts(), provider, key)
        if image_tokens[0]:
            print(f"  画像の読み取り: {len(images)} 件（入力 {image_tokens[0]:,} / 出力 {image_tokens[1]:,} トークン、"
                  f"約 {(image_tokens[0] * MEMO_PRICES.get(MEMO_MODELS['openai'], (0, 0, 0))[0] + image_tokens[1] * MEMO_PRICES.get(MEMO_MODELS['openai'], (0, 0, 0))[2]) / 1e6 * USD_JPY:.1f} 円）")
        save_x_texts(tweets, datetime.now(JST).date(), images=images)  # 参加メモの材料（リポジトリの外。公開しない）
        for t in tweets:
            if t["id"] not in images:
                continue
            post_events = []
            for c in image_candidates(t, images[t["id"]]):
                status = "公式に掲載済み" if x_listed_rows(c, official) else "公式に未掲載"
                time = "/".join(f"{k} {v}" for k, v in c["times"].items())
                print(f"  ◎（画像） {c['date'].isoformat()} {c['station']} {c['title']}  {time}  [{status}]  {c['url']}")
                if x_adds_info(c, official, events + post_events):
                    post_events.append(x_event(c))
                else:
                    print("    → 公式の予定などにすでにあるため保存しない")
            # 読み直したときは、この投稿の画像から読んだ予定をまとめて置き換える。ほかの投稿の画像に同じイベント（same_image_event）が
            # あれば、新しい投稿の読み取りだけ残す（同じ一覧の画像が何度も更新されるため。後から読み取った情報を最新とする）
            events = [e for e in events if not (e["post_id"] == t["id"] and e.get("image"))]
            for pe in post_events:
                same = [e for e in events if e.get("image") and same_image_event(e, pe)]
                if any(e["posted"] > pe["posted"] for e in same):
                    continue
                for e in same:
                    if e["title"] != pe["title"]:
                        print(f"  画像の予定を新しい投稿の読み取りに置き換え: {e['date']} {e['title']} → {pe['title']}")
                events = [e for e in events if e not in same] + [pe]
    if not recheck_days and newest and (newest != state.get("since_id") or pending != state.get("pending", {})):
        os.makedirs(os.path.dirname(X_STATE_PATH), exist_ok=True)
        with open(X_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"since_id": newest, "pending": pending}, f)
            f.write("\n")
    return events


def normalize(text):
    return re.sub(r"[\s✿『』「」【】()（）/／・&＆@＠:：、。!！-]", "", text).lower()


# どの予定にも付く語（グループ名、作品名、「リリース記念」など）。同じ予定かを比べる前に除く。
# 除かないと、同じ日の別の催し（リリースイベントと店舗のキャンペーンなど）が「リリース記念」や
# アルバム名だけで同じ予定とみなされてしまう
GENERIC_TITLE_RE = re.compile(
    r"高嶺のなでしこ|たかねこ"
    r"|(?:ニュー)?(?:\d+(?:st|nd|rd|th)\s*)?(?:アルバム|シングル|ALBUM|Album|SINGLE|Single)\s*[『「][^』」]*[』」]"
    r"|[『「][^』」]*[』」]\s*(?=(?:リリース|発売)記念)|(?:リリース|発売)記念|ニューアルバム")


def without_members(title):
    """予定名からメンバーの名前を除く（「SPACE MAKE✿城月・涼海・葉月」→「SPACE MAKE✿」）。"""
    return MEMBER_NAMES_RE.sub("", title)


def same_slot_key(row):
    """同じ予定が分かれていないかを見る手がかり（日付・メンバー・時刻）。グループ全員か時刻のない予定は None。
    各部の時刻まで同じ別の催しは考えにくいので、まとめ損ねの目安にする（予定はまとめない）。"""
    times = (row["open"], row["start"], row["time_note"])
    if row["members"] == GROUP or not any(times):
        return None
    return (row["date"], row["members"], *times)


def warn_duplicates(rows):
    """同じ日・同じメンバー・同じ時刻の予定が 2 件以上あれば、まとめ損ねた可能性として実行ログに出す。"""
    groups = {}
    for r in rows:
        key = same_slot_key(r)
        if key:
            groups.setdefault(key, []).append(r)
    for (day, *_), same in groups.items():
        if len(same) > 1:
            print(f"  ! 同じ予定が分かれている可能性: {day} " + " ／ ".join(r["title"] for r in same))


def event_phrase(text):
    """予定名から、どの予定にも付く語を除いた、その催しを表す部分。"""
    return GENERIC_TITLE_RE.sub(" ", text)


def shares_phrase(a, b, n=4):
    a, b = normalize(a), normalize(b)
    return any(a[i:i + n] in b for i in range(len(a) - n + 1))


TBD_VENUE_RE = re.compile(r"某所|後日|未定|調整中")


def venue_from_post(post):
    """記事タイトルの「… at 会場名 当日販売のお知らせ」や本文の「会場：…」から会場名を取り出す。"""
    title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
    candidates = []
    m = re.search(r"(?:^|[^A-Za-z])at\s*(.+)$", title)
    if m:
        candidates.append(re.split(r"\s*(?:当日|のお知らせ|お知らせ|開催|詳細|決定|変更|【|[(（])", m.group(1))[0])
    lines = html_to_lines(post["content"]["rendered"])
    for i, line in enumerate(lines):
        # 「【会場】…」「会場：…」と、「■会場」だけの見出し行（会場名は次の行）の形だけ
        # （「会場CD販売ブースにて…」「■会場限定抽選会」のような文・見出しは除く）
        m = re.match(r"^[◆■●・\s]*(?:[【\[<＜](?:会場|場所)[】\]>＞]|(?:会場|場所)\s*[:：]|(?<=[◆■●])(?:会場|場所)$)\s*(.*)$",
                     line)
        if m:
            candidates.append(m.group(1) or (lines[i + 1] if i + 1 < len(lines) else ""))
    for v in candidates:
        v = re.sub(r"\s+", " ", v).strip()
        if v and not TBD_VENUE_RE.search(v):
            return v
    return ""


def dated_posts(rows, posts):
    """タイトルが【M月D日(曜)】で始まる記事と、日付とイベント名が一致する予定の組（新しい記事から順に）。"""
    for post in sorted(posts, key=lambda p: p["date"], reverse=True):
        title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
        m = POST_DATE_RE.match(title)
        if not (title.startswith("【") and m):
            continue
        day = infer_date(*m.groups()[:3], date.fromisoformat(post["date"][:10])).isoformat()
        targets = [r for r in rows if r["date"] == day
                   # どのタイトルにも付く「高嶺のなでしこ」以外で共通の語句がある予定だけ
                   and shares_phrase(r["title"].replace("高嶺のなでしこ", ""), title.replace("高嶺のなでしこ", ""))]
        yield post, targets


# 会場の手がかり（取り込めていない可能性の判定用）。venue_from_post より広い形で探す:
# 「■会場」「▼会場」「【会場】…」「会場：…」「場所：…」「開催場所：…」。会場の語の後ろは、行の終わり・「：」・閉じかっこだけ
# （「■会場限定抽選会」「会場内は撮影禁止」のような見出し・文は含めない）
VENUE_HINT_RE = re.compile(r"^[◆■●▼▽◇◎・\s]*(?:[【\[<＜（(]\s*(?:会場|場所|開催場所)\s*[】\]>＞）)]\s*(.*)"
                           r"|(?:会場|場所|開催場所)\s*(?:[:：]\s*(.*))?)$")
MISSED_PATH = (os.environ.get("MISSED_PATH")
               or os.path.expanduser("~/.local/state/takaneko-fan/missed_info.json"))


def article_venue_hints(post):
    """記事のタイトル・本文から、会場らしき記載（値と、どこに書かれていたか）を返す。"""
    title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
    hints = []
    m = re.search(r"(?:^|[^A-Za-z])at\s*(.+)$", title)
    if m:
        hints.append((re.split(r"\s*(?:当日|のお知らせ|お知らせ|開催|詳細|決定|変更|【|[(（])", m.group(1))[0], "タイトルの「at …」"))
    lines = html_to_lines(post["content"]["rendered"])
    for i, line in enumerate(lines):
        m = VENUE_HINT_RE.match(line)
        if m:
            value = m.group(1) or m.group(2) or (lines[i + 1] if i + 1 < len(lines) else "")
            hints.append((value, f"「{line[:20]}」の記載"))
    return [(re.sub(r"\s+", " ", v).strip(), where) for v, where in hints]


def x_venue_hints(tweet):
    """公式 X の投稿の「📍…」の行を、直前の日付の行（「🗓️11月22日(日)」など）と組にして返す。"""
    posted = x_posted(tweet)
    day, hints = None, []
    for line in x_lines(tweet):
        m = X_DATE_RE.search(line)
        if m:
            day = infer_date(*m.groups()[:3], posted.date())
        elif line.startswith("📍") and day:
            hints.append({"date": day.isoformat(), "value": line.lstrip("📍").strip(),
                          "url": f"https://x.com/takanenofficial/status/{tweet['id']}",
                          "posted": posted.isoformat(timespec="minutes")})
    return hints


MEMBER_CONFLICTS_PATH = (os.environ.get("MEMBER_CONFLICTS_PATH")
                         or os.path.expanduser("~/.local/state/takaneko-fan/member_conflicts.json"))


def find_member_conflicts(rows, ai_reads, today):
    """公式 X の投稿を AI で読んだ出演メンバーに、まとめた予定の出演にいないメンバーがいるもの
    （公式の記事の後に公式 X だけで出演が変わった、または記事の誤りの可能性）を返す。予定は変えない。
    部ごとの出演（予定の出演の一部）は食い違いとしない。比べるのは、どちらも個別のメンバーが書かれた、これからの予定で、
    同じ予定が 1 件に決まるときだけ。"""
    out = []
    for c in ai_reads:
        day = c["date"].isoformat()
        if c["members"] == GROUP or day < today.isoformat():
            continue
        same = [r for r in x_listed_rows(c, rows) if r["url"] != c["url"]]
        if len(same) > 1:  # 番組「Colors」とアルバム名『A World in Our Colors』の予定のように、どの予定にも付く語だけで重なるものは除く
            same = [r for r in same if shares_phrase(event_phrase(c["title"]), event_phrase(r["title"]))]
        if len(same) != 1 or same[0]["members"] == GROUP:
            continue
        r = same[0]
        extra = [m for m in c["members"].split("、") if m not in r["members"].split("、")]
        if extra:
            out.append({"key": f"{day}|{r.get('event_url', r['url'])}|{c['url']}", "date": day, "title": r["title"],
                        "members": r["members"], "x_members": c["members"], "url": c["url"], "posted": c["posted"]})
    return out


MISSED_MEMBERS_PATH = (os.environ.get("MISSED_MEMBERS_PATH")
                       or os.path.expanduser("~/.local/state/takaneko-fan/missed_members.json"))
ABSENT_LINE_RE = re.compile(r"欠席|休止|実施はございません|出演いたしません|出演しません|参加いたしません|不参加")


def text_members(text):
    """本文に名前（フルネームか名字）が出てくる今のメンバー。欠席・休止を知らせる行は除く。"""
    lines = [ln for ln in text.splitlines() if not ABSENT_LINE_RE.search(ln)]
    flat = re.sub(r"\s+", "", "\n".join(lines))
    return [full for full, last, _ in MEMBERS if full in flat or last in flat]


def find_missed_members(rows, posts, today):
    """予定の情報元（イベントページ、または予定が 1 件だけの記事）に名前が出てくるのに、予定の出演に入っていないメンバー
    （出演の読み取りの取りこぼしの可能性）を返す。予定は変えない。出演が「グループ（全員）」の予定は比べない。"""
    texts = {p["link"]: official_post_text(p) for p in posts}
    per_url = {}
    for r in rows:
        per_url[r["url"]] = per_url.get(r["url"], 0) + 1
    out = []
    for r in rows:
        if r["date"] < today.isoformat() or r["members"] == GROUP:
            continue
        text = r.get("source_text") or (texts.get(r["url"]) if per_url[r["url"]] == 1 else "")
        if not text:
            continue
        missing = [m for m in text_members(text) if m not in r["members"].split("、")]
        if missing:
            out.append({"key": f"{r['date']}|{r.get('event_url', r['url'])}|{'、'.join(missing)}", "date": r["date"],
                        "title": r["title"], "members": r["members"], "missing": "、".join(missing), "url": r["url"]})
    return out


def find_missed_venues(rows, posts, x_hints, today):
    """会場が仮のままの予定のうち、同じ日の記事や公式 X に実際の会場らしき記載があるもの
    （公式は発表しているのに取り込めていない可能性）を返す。公式がまだ発表していないときは返さない。"""
    def real(value):
        return bool(value) and not TBD_VENUE_RE.search(value)

    missed = {}

    def add(r, label, url):
        key = f"{r['date']}|{r.get('event_url', r['url'])}"
        item = missed.setdefault(key, {"date": r["date"], "title": r["title"], "venue": r["venue"], "sources": []})
        if all(src["url"] != url for src in item["sources"]):
            item["sources"].append({"label": label, "url": url})

    def waiting(r):
        return (r["date"] >= today.isoformat() and r["category"] != CATEGORY_LABELS["birth"]
                and not media_of(r) and TBD_VENUE_RE.search(r["venue"]))

    for post, targets in dated_posts(rows, posts):
        targets = [r for r in targets if waiting(r)]
        if not targets:
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
        for value, where in article_venue_hints(post):
            if real(value):
                for r in targets:
                    add(r, f"記事「{title[:40]}」の{where}（{value[:30]}）", post["link"])
                break
    for h in x_hints:
        if not real(h["value"]):
            continue
        same_day = [r for r in rows if r["date"] == h["date"]]
        # 同じ日のほかの予定の会場なら、その予定の告知とみなす
        if any(r["venue"] and not TBD_VENUE_RE.search(r["venue"]) and x_same_venue(h["value"], r["venue"]) for r in same_day):
            continue
        for r in same_day:
            if waiting(r):
                posted = datetime.fromisoformat(h["posted"])
                add(r, f"公式 X {posted.month}/{posted.day} {posted:%H:%M} の投稿の「📍{h['value'][:30]}」", h["url"])
    out = []
    for key, item in missed.items():
        for src in item["sources"]:
            out.append({**{k: v for k, v in item.items() if k != "sources"}, "key": f"{key}|{src['url']}",
                        "label": src["label"], "url": src["url"]})
            print(f"  ! 会場を取り込めていない可能性: {item['date']} {item['title'][:30]}（{item['venue']}） ← {src['label']}")
    return out


# ---- 項目ごとの元の発表（最近の更新の「元の発表」に使う） ----

SOURCES_PATH = "sources.json"  # 予定ごとに、項目の値を決めた発表の URL（予定の情報元と同じものは書かない。公開する）


def note_source(row, keys, url):
    """予定の項目（venue・members など）の値を決めた発表を覚える。覚えていない項目は、予定の情報元（url）が元。"""
    if url:
        for key in keys:
            row.setdefault("sources", {})[key] = url


def write_sources(rows, today, path=SOURCES_PATH):
    """これからの予定の、項目ごとの元の発表を書き出す（{uid: {項目: URL}}）。情報元と同じものは省く。"""
    out = {}
    for r in rows:
        src = {k: v for k, v in sorted(r.get("sources", {}).items()) if v != r["url"]}
        if r["date"] >= today.isoformat() and r.get("uid") and src:
            out[r["uid"]] = src
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    return out


def fill_tbd_venues(rows, posts):
    """会場が「東京都内某所（詳細は後日発表）」の予定に、後から出た記事の会場名を入れる（新しい記事を優先）。"""
    for post, targets in dated_posts(rows, posts):
        targets = [r for r in targets if TBD_VENUE_RE.search(r["venue"])]
        venue = venue_from_post(post) if targets else ""
        for r in targets if venue else []:
            print(f"  会場を補完: {r['date']} {r['venue']} → {venue}")
            r["venue"] = venue
            r["venue_url"] = post["link"]  # 情報元（url）とは別の記事から補ったので出どころを残す
            note_source(r, ["venue"], post["link"])


def link_detail_posts(rows, posts):
    """公式カレンダーのイベントページが「詳細は後日発表」のままで、詳細がお知らせ記事で出ている予定は、
    情報元（url）をその記事にする（新しい記事を優先）。公式がイベントページを更新すれば元に戻る。
    カレンダーの UID・参加メモのキャッシュが変わらないよう、元のイベントページは event_url に残す。"""
    for post, targets in dated_posts(rows, posts):
        for r in targets:
            # イベントページの本文が「詳細は後日発表！」くらいしかない予定だけ（詳しい本文の一部に出てくる「後日発表」は除く）
            text = r.get("source_text", "")
            if "event_url" in r or "後日発表" not in text or len(text) > 100:
                continue
            print(f"  情報元を記事に変更: {r['date']} {r['title'][:40]} → {post['link']}")
            r["event_url"], r["url"] = r["url"], post["link"]
            if r.get("venue_url") == r["url"]:
                r["venue_url"] = ""  # 会場も同じ記事から補ったなら、情報元のリンクだけで足りる


def is_release(row):
    """「…2026年11月18日(水)リリース」のような発売日の行か。"""
    return row["title"].rstrip().endswith(("リリース", "発売"))


def release_listed(pr, r):
    """公式 X の雑誌などの発売日（pr）と、公式カレンダーの同じ雑誌の行（r。「オシグラフ vol.5✿橋本・日向端」）。
    カレンダーの行は「…発売」の形でなく、種類が「メディア」で時刻がないので、発売日の行どうしと同じく比べる。"""
    return (is_release(pr) and pr["category"] == X_CATEGORY and r["category"].split(" / ")[0] == CATEGORY_LABELS["media"]
            and not any(r[k] for k in ("open", "start", "end", "time_note")))


def replace_tbd_venue(dup, pr):
    """まとめる先の会場が「東京都内某所（詳細は後日発表）」のような仮の会場で、後の情報元に実際の会場があれば置き換える。"""
    if dup["venue"] and TBD_VENUE_RE.search(dup["venue"]) and pr["venue"] and not TBD_VENUE_RE.search(pr["venue"]):
        dup["venue"] = pr["venue"]
        note_source(dup, ["venue"], pr["url"])


CAMPAIGN_RE = re.compile(r"キャンペーン|レシート|ポスター|パネル展|パネル展示|特典配布|購入特典")


def is_campaign(row):
    """店舗のキャンペーン・特典の配布など、行く予定ではない行か（同じ日のイベントとまとめない）。"""
    return bool(CAMPAIGN_RE.search(row["title"]))


def same_event_strictly(a, b):
    """a（後の情報元）と b（まとめる先）が、確かに同じ催しと言えるか。会場が一致する、どの予定にも付く語を除いた
    予定名に 6 文字以上の共通部分がある、または b の予定名（除いた後 6 文字以上）が a の記事の本文にそのまま出てくる
    （「メンバーとオンライン個別お話し会」の記事の本文に「SPACE MAKE」とある、など）。"""
    venues = [v for v in (a["venue"], b["venue"]) if v and not TBD_VENUE_RE.search(v)]
    if len(venues) == 2 and x_same_venue(*venues):
        return True
    name = normalize(event_phrase(without_members(b["title"])))
    if len(name) >= 6 and name in normalize(event_phrase(a.get("post_text", ""))):
        return True
    return shares_phrase(event_phrase(a["title"].split("：")[-1]), event_phrase(b["title"]), 6)


def same_slot(a, b):
    """同じ日の 2 つの予定が、同じ開始時刻で、予定名が近い（similar）か局が同じか。会場が両方にあって違えば別。
    予定名の読み違い（告知画像の「ヒダミノ」→「ヒダノノ」「ヒダシマ」など）があっても同じ予定とみなす。
    同じ時刻でも、メンバーが分かれて別の局に出る番組や、収録の放送とイベントは、名前も局も違うので別のまま。
    局は表記の一致で比べる（similar では「CBCラジオ」と「RKBラジオ」が近いとされるため）。"""
    if not (a["start"] and a["start"] == b["start"]):
        return False
    if a.get("venue") and b.get("venue") and not similar(a["venue"], b["venue"]):
        return False
    station = normalize(a.get("station", ""))
    return similar(a["title"], b["title"]) or bool(station) and station == normalize(b.get("station", ""))


def oldest_post_first(post_rows, posts):
    """記事の予定を、日付順・同じ日なら元の記事の公開日の古い順に並べる（記事は新しい順に届く）。"""
    published = {p["link"]: p["date"] for p in posts}
    return sorted(post_rows, key=lambda r: (r["date"], published.get(r["url"], "")))


def same_post_other_group(a, b):
    """同じ記事から読んだ別の予定か。別の予定として残す。AI で読んだ記事は、記事の中の予定を AI がまとめ終えているので、
    同じ記事の予定どうしはまとめない（ラジオのまとめ記事の番組どうしが、本文に互いの名前があってまとまらないように）。
    ルールで読んだ記事は、担当メンバーの違う組（12/27 の SPACE MAKE: 昼の 5 人・夜の 3 人）だけ。"""
    if a["url"] != b["url"] or not a["category"] == b["category"] == POST_CATEGORY:
        return False
    if a.get("read_ai") and b.get("read_ai"):
        return True
    return GROUP not in (a["members"], b["members"]) and a["members"] != b["members"]


def merge_post_rows(rows, post_rows):
    """カレンダーと同じ予定は統合し、カレンダーにないものだけ追加する。"""
    added = []
    for pr in post_rows:
        # 発売日とその日のリリースイベントは別の予定として残す
        # 発売日の行・店舗のキャンペーンと、その日のイベントは別の予定として残す
        same_day = [r for r in rows + added if r["date"] == pr["date"]
                    and (is_release(r) == is_release(pr) or release_listed(pr, r))
                    and is_campaign(r) == is_campaign(pr) and not same_post_other_group(r, pr)]
        # 同じ予定の候補は 2 段階で探す。まず、どの予定にも付く語を除いた予定名・会場で（strict）。
        # なければ、除かずに比べる（loose。「個別特典会」と「個別イベント」のような言い換えを拾う）が、
        # 候補が 1 件に決まるときだけ使う。2 件以上なら取り違えないよう、まとめずに別の予定として残す
        strict = [r for r in same_day
                  if shares_phrase(event_phrase(pr["title"].split("：")[-1]) + pr["venue"], event_phrase(r["title"]) + r["venue"])
                  or shares_phrase(event_phrase(r["title"]), event_phrase(pr["title"]))]
        loose = strict or [r for r in same_day
                           if shares_phrase(pr["title"].split("：")[-1] + pr["venue"], r["title"] + r["venue"])
                           or shares_phrase(r["title"], pr["title"])]
        if not strict and len(loose) > 1:
            print(f"  ! 同じ予定か決まらないため、まとめずに残す（候補 {len(loose)} 件）: {pr['date']} {pr['title'][-40:]}")
            loose = []
        dups = [r for r in same_day
                if r in loose
                # 記事本文にカレンダーのタイトルがそのまま出てくる（例: SPACE MAKE）。予定名にメンバーの名前が
                # 付いていても（「SPACE MAKE✿城月・涼海・葉月」）比べられるよう、名前は除く
                or len(normalize(without_members(r["title"]))) >= 6
                and normalize(without_members(r["title"])) in normalize(pr.get("post_text", ""))
                # X の投稿の『』内の名前が予定名に含まれる（「個別握手会／東京都内某所」と
                # 「『A World in Our Colors』リリース記念個別イベント／大崎ブライトコアホール」）
                or any(shares_phrase(r["title"], n, X_NAME_MIN) for n in pr.get("names", []))
                or pr["category"] == X_CATEGORY and x_same_venue(pr["venue"], r["venue"])
                # X どうし（告知画像の読み直し）は、新しい読み取りを残す処理（read_x_posts）に任せる
                or not pr["category"] == r["category"] == X_CATEGORY and same_slot(pr, r)]
        if pr["category"] == X_CATEGORY and len(dups) > 1:
            # 取り違えないよう、統合先が 1 件に決まらない X の予定は追加も統合もしない
            print(f"  ! X の予定を統合せず（同じ日の候補が複数）: {pr['date']} {pr['title']} {pr['url']}")
            continue
        dup = dups[0] if dups else None
        if dup and pr["category"] == X_CATEGORY:
            # 公式の予定に置き換わっても X の予定の ID を引き継げるよう、元の投稿を残す
            dup.setdefault("x_urls", []).append(pr["url"])
            dup["media"] = dup.get("media") or pr["media"]
            if dup["category"] == POST_CATEGORY and not any(dup[k] for k in ("open", "start", "end", "time_note")):
                # お知らせ記事の予定に時刻がなければ、公式 X の時刻で埋める（1/3 の新春ライブ。公式のカレンダーに載れば置き換わる。
                # カレンダーの予定は、イベントページの時刻を優先するので埋めない）
                for key in ("open", "start", "end"):
                    if pr[key]:
                        dup[key] = pr[key]
                        note_source(dup, [key], pr["url"])
            if dup["category"] == X_CATEGORY:
                # 同じ予定を告知した別の投稿: 先の投稿で空いている項目を後の投稿で埋める
                for key in ("open", "start", "end", "time_note", "venue"):
                    if not dup[key] and pr[key]:
                        dup[key] = pr[key]
                        note_source(dup, [key], pr["url"])
                replace_tbd_venue(dup, pr)
                continue
        if dup:
            # 記事側に日別の担当メンバーがあればそちらを優先。ただし、確かに同じ催しのとき（会場か、
            # どの予定にも付く語を除いた予定名が一致）だけ。別の催しとまとめても出演を書き換えないように
            if dup["members"] == GROUP and pr["members"] != GROUP and same_event_strictly(pr, dup):
                dup["members"] = pr["members"]
                note_source(dup, ["members"], pr["url"])
            for key in ("venue", "time_note"):
                if not dup[key] and not (dup["open"] or dup["start"]) and pr[key]:
                    dup[key] = pr[key]
                    note_source(dup, [key], pr["url"])
            replace_tbd_venue(dup, pr)
            # 記事の統合順に左右されないよう、同じ会場ならより詳しい表記を採用
            if (pr["venue"] and dup["venue"] and len(pr["venue"]) > len(dup["venue"])
                    and normalize(dup["venue"]) in normalize(pr["venue"])):
                dup["venue"] = pr["venue"]  # 書き方を詳しくしただけなので、会場の元は書き換えない
            continue
        added.append(pr)
        print(f"  + 追加（{pr['category']}）: {pr['date']} {pr['title']} -> {pr['members']}")
    return rows + added


def add_media(rows):
    """番組の種別と AI 読み取りの印を category に足す。引き継いだ過去の予定にも効くよう、統合の後にまとめて行う。
    放送局も統合の後に予定名へ足す（同じ局の別の番組が、同じ予定として統合されないように）。"""
    for r in rows:
        if r.get("station"):
            r["title"] += f"（{r['station']}）"
        media = next((m for name, m in MEDIA_PROGRAMS.items() if name in r["title"]), r.get("media"))
        labels = (media, RELEASE_CATEGORY if is_release(r) else "", AI_CATEGORY if r.get("ai") else "",
                  IMAGE_CATEGORY if r.get("image") else "")
        for label in labels:
            if label and label not in r["category"].split(" / "):
                r["category"] += f" / {label}"


def media_of(row):
    """番組の種別（ラジオ・テレビ・配信）。番組でなければ空。"""
    return next((c for c in row["category"].split(" / ") if c in MEDIA_WORDS), "")


def media_prefix(row):
    """予定名の先頭に付ける【ラジオ】などの印。"""
    media = next((c for c in row["category"].split(" / ") if c in MEDIA_WORDS), "")
    return f"【{media}】" if media else ""


def time_key(*texts):
    """並べ替えの時刻。最初に見つかった時刻を 2 桁にそろえ（「9:30」が「20:30」の後ろにならないように）、なければ一番後ろ。"""
    for text in texts:
        m = re.search(r"(\d{1,2})[:：](\d{2})", text)
        if m:
            return f"{int(m.group(1)):02d}:{m.group(2)}"
    return "99:99"


def sort_rows(rows):
    rows.sort(key=lambda r: (r["date"], time_key(r["start"], r["open"], r["time_note"]), r["title"]))
    return rows


def time_label(row):
    perform = row.get("perform", "")
    label = event_time_label(row)
    if perform:
        perform = f"🎤 出演 {perform.replace('-', '〜')}"
        return f"{label} ／ {perform}" if label else perform
    return label


def event_time_label(row):
    if row["time_note"]:
        return row["time_note"]
    if row["start"] and row["open"]:
        return f"OPEN {row['open']} / START {row['start']}"
    if row["start"]:
        return f"{row['start']}〜{row['end']}" if row["end"] else row["start"]
    return row["open"] and f"OPEN {row['open']}"


def members_label(row):
    """出演の表示。画像の一覧から読んだ予定は名前がないので「メンバー未記載」とする。"""
    if row["members"] == GROUP and IMAGE_CATEGORY in row["category"].split(" / "):
        return IMAGE_MEMBERS_LABEL
    return row["members"]


def md_memo_links(line, links):
    """「（11/14 の投稿）」「（11/14 の公式 X で変更）」の投稿日を、根拠の投稿へのリンクにする。"""
    def link(m):
        url = links.get(m.group(1))
        return f"（[{m.group(1)} の{m.group(2)}]({url}){m.group(3)}）" if url else m.group(0)
    return re.sub(r"（(\d{1,2}/\d{1,2}(?: \d{1,2}:\d{2})?) の(投稿|公式 X)((?: ?で変更)?)）", link, line)


def md_escape(text):
    return text.replace("|", "｜").replace("\n", " ")


def md_time_label(row):
    """一覧の時間。出演時間は根拠の投稿へのリンクにする（その回の更新で出演時間を決めた予定だけ）。"""
    label = time_label(row) or ""
    note = row.get("time_note", "")
    if note and len(note.split(" ／ ")) > 3:  # 部が多い予定は最初と最後の部だけ（全部の部は CSV と Web 版に出す）
        segs = note.split(" ／ ")
        label = label.replace(note, " ／ ".join([segs[0], "…", segs[-1]]))
    if row.get("perform") and row.get("perform_url"):
        perform = f"🎤 出演 {row['perform'].replace('-', '〜')}"
        label = label.replace(perform, f"[{perform}]({row['perform_url']})")
    return label


def md_table(rows, show_members):
    head = "| 済 | 日付 | 時間 | タイトル | 会場 |" + (" 出演 |" if show_members else "")
    sep = "|:-:|---|---|---|---|" + ("---|" if show_members else "")
    lines = [head, sep]
    for r in rows:
        cells = [
            "✅" if r["done"] else "",
            f"{r['date']}({r['weekday']})",
            md_time_label(r),
            f"[{md_escape(media_prefix(r) + r['title'])}]({r['url']})",
            f"[{md_escape(r['venue'])}]({r['venue_url']})" if r.get("venue_url") else md_escape(r["venue"]),
        ]
        if show_members:
            cells.append(members_label(r))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def write_markdown(rows, path):
    group_rows = [r for r in rows if r["members"] == GROUP]
    out = [
        "# 高嶺のなでしこ メンバー別スケジュール一覧",
        "",
        f"- 取得元: {BASE_URL}/schedule/ （カレンダー）、{BASE_URL}/news/ （お知らせ記事）、公式X @takanenofficial （公式サイト未掲載の告知）",
        "- 掲載範囲: 過去の予定（✅ 済）と、取得した日から約1年先までの予定",
        f"- 件数: {len(rows)} 件（うち済 {sum(1 for r in rows if r['done'])} 件）",
        "",
        "「済」に ✅ が付いている予定は終了済みです。開始日より前の予定は前回までの取得結果を引き継いでいます。",
        "",
        "「グループ（全員）」はタイトル等に個別メンバーの記載がないイベントです。"
        "各メンバーの一覧にはグループ出演分も含めています。"
        "カテゴリが「お知らせ記事」の予定は、カレンダー未掲載でお知らせ記事にのみ書かれているものです。"
        "「公式X」は公式 X の告知から読み取った、公式サイトにまだ載っていない予定です。",
        "",
        "## 目次",
        "",
        f"- [{GROUP}](#{re.sub(r'[（）]', '', GROUP)})",
    ]
    out += [f"- [{full}](#{full})" for full, _, _ in MEMBERS]
    if any(r.get("memo") and not r["done"] for r in rows):
        out.append("- [参加メモ](#参加メモ)")
    out += ["- [全予定（日付順）](#全予定日付順)", "", f"## {GROUP}", "",
            md_table(group_rows, show_members=False) if group_rows else "予定なし", ""]
    for full, _, _ in MEMBERS:
        personal = [r for r in rows if full in r["members"]]
        mine = [r for r in rows if full in r["members"] or r["members"] == GROUP]
        out += [f"## {full}", "", f"個別 {len(personal)} 件 ／ グループ含む合計 {len(mine)} 件", ""]
        if personal:
            out += ["### 個別スケジュール", "", md_table(personal, show_members=False), ""]
        out += ["### 全スケジュール（グループ含む）", "",
                md_table(mine, show_members=False) if mine else "予定なし", ""]
    memo_rows = [r for r in rows if r.get("memo") and not r["done"]]
    if memo_rows:
        out += ["## 参加メモ", "", "これからの予定のうち、公式の案内がある予定の要点を AI でまとめたものです。", ""]
        for r in memo_rows:
            out += [f"### {r['date']}({r['weekday']}) [{md_escape(r['title'])}]({r['url']})", ""]
            memo_lines = [ln for ln in r["memo"].split("\n") if not ln.startswith(MEMO_LINKS_LABEL + ": ")]
            links = memo_links(r["memo"])
            out += [f"- {md_memo_links(ln, links)}" for ln in memo_lines[:-1]] + ["", f"> {memo_lines[-1]}", ""]
    out += ["## 全予定（日付順）", "", md_table(rows, show_members=True), ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))


def write_csv(rows, path):
    # perform（高嶺のなでしこの出演時間）は 2026-11-18 に最後に足した列
    fields = ["done", "date", "weekday", "open", "start", "end", "time_note", "title", "category", "members", "venue", "url", "venue_url", "memo", "uid", "perform"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(rows)


# ---- 申込・締切（お知らせ記事の「受付期間」などの見出しから読み取る） ----

# 「★12月6日(日)23:59までに…決済処理を行ってください」の言葉。日時は言葉より前の「…までに」から読む（次の行は読まない）
PAYMENT_ACTION = r"決済(?:処理|手続き)?を(?:行|完了|お済ませ)|お支払い(?:手続き)?を(?:行|完了|お済ませ)"
# (見出しの正規表現, 期間の開始の種別, 期間の終了の種別)。日時が 1 つだけなら開始の種別を使う。
DEADLINE_LABELS = [
    (r"\d回目受付|(?:受付|応募|抽選予約販売|先着販売|販売)期間", "受付開始", "受付締切"),
    (r"受付締め?切り?|申請締切|締切", "受付締切", None),
    (r"当落・?入金期間|抽選結果確認/入金期間", "当落発表", "入金締切"),
    (r"抽選結果(?:発表)?|当選連絡", "当落発表", None),
    (r"当選分お支払い?期限|支払期日|支払締め?切り?", "入金締切", None),
    (PAYMENT_ACTION, "入金締切", None),
    (r"チケット一般発売", "一般発売", None),
    (r"販売開始", "受付開始", None),
    (r"発券開始", "発券開始", None),  # 「※参加券の発券開始は 12/24（木）18:00頃 を予定しております。」
]
DEADLINE_LABEL_RE = re.compile("|".join(f"({p})" for p, _, _ in DEADLINE_LABELS))
DEADLINE_DT_RE = re.compile(
    r"(?:(\d{4})[年/]\s*)?(\d{1,2})[月/]\s*(\d{1,2})日?\s*(?:[(（][^)）]{1,6}[)）])?\s*"
    r"(?:(\d{1,2})(?:[:：]\s?(\d{2})|時(?:(\d{2})分)?))?"
)
DEADLINE_KINDS = ["受付開始", "受付締切", "当落発表", "入金締切", "一般発売", "発券開始"]
# 日時が言葉より前にある支払いの締切（「12月6日(日)23:59までに支払方法で…決済処理を行って」）。言葉より前の「…までに」を読む
PAYMENT_BEFORE_RE = re.compile(r"までに[^。]{0,40}$")
# 「◆1回目受付」のような回の見出し。見出し（「★『個別TikTok撮影会』」）が予定名の一部なら、回の方で区別する
ROUND_RE = re.compile(r"\d+(?:回目|次)受付")
# 見出しに使える短い行（【…】・■…・「バーチャル銀行振込」のような支払方法名）
HEADING_RE = re.compile(r"^(?:【([^】]{2,30})】|[■◆★✿]+\s*([^■◆✿。]{2,30}?)\s*[■◆✿]*|([^\s。、:：()（）]{2,15}))$")
# 受付の区分を表す見出しだけを使う（「〇その他ご注意」「指定席」のような見出しは使わない）
HEADING_WORDS_RE = re.compile(r"受付|先行|抽選|予約|販売|撮影会|お話し会|サイン会|握手会|振込|ペイ|カード|コンビニ|決済")
# 支払方法ごとの締切（「バーチャル銀行振込」の受付締め切りなど）は、販売期間の終わりと重なるので載せない
PAYMENT_RE = re.compile(r"振込|ペイ|カード|コンビニ|決済")
WARN_DAYS = 30  # 公開からこの日数以内の記事で、公開日より前の日付があれば記載ミスの可能性として知らせる
WARNINGS_PATH = (os.environ.get("WARNINGS_PATH")
                 or os.path.expanduser("~/.local/state/takaneko-fan/deadline_warnings.json"))


def find_deadline_dates(text, published):
    out = []
    for m in DEADLINE_DT_RE.finditer(text):
        y, mo, d, h, mi, mi2 = m.groups()
        if not (1 <= int(mo) <= 12 and 1 <= int(d) <= 31):
            continue
        hm = f"{int(h):02d}:{mi or mi2 or '00'}" if h is not None and int(h) <= 24 else ""
        out.append((infer_date(y, mo, d, published), hm))
    return out


def find_heading(lines, i, published):
    """i 行目の見出し行より前にある、受付の区分を表す見出し（FC先行受付・支払方法など）。"""
    for line in reversed(lines[max(0, i - 10):i]):
        if DEADLINE_LABEL_RE.search(line) or find_deadline_dates(line, published):
            continue
        m = HEADING_RE.match(line)
        # 記号のない短い行は「バーチャル銀行振込」のような支払方法名のときだけ見出しとみなす
        if m and not re.search(r"方法|リンク|URL|こちら|注意", line) and (
                PAYMENT_RE.search(line) if m.group(3) else HEADING_WORDS_RE.search(line)):
            return next(g for g in m.groups() if g).strip()
    return ""


def deadline_post_event(post):
    """申込・締切のイベント名（記事のタイトルから作る）。"""
    published = date.fromisoformat(post["date"][:10])
    title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
    # 「高嶺のなでしこ」はどの予定にも付くので省き、空白の違いで別の予定にならないよう揃える
    event = unicodedata.normalize("NFKC", clean_post_title(title))
    event = re.sub(r"\s*([『「』」])\s*", r"\1", event)
    event = re.sub(r"(?<=[^\x00-\x7f])at\s+", " at ", event)  # 「イベントat 会場」→「イベント at 会場」
    event = re.sub(r"^高嶺のなでしこ\s*", "", re.sub(r"\s+", " ", event).strip()) or event
    # 「【10月24日(土)】…」のような記事は、同じ名前の別の回と区別できるよう開催日を付ける
    m = POST_DATE_RE.match(title)
    if title.startswith("【") and m:
        held = infer_date(*m.groups()[:3], published)
        event = f"{held.month}/{held.day} {event}"
    return event


def extract_deadlines(post, skipped=None):
    """記事から申込・締切の予定（dict のリスト）を取り出す。
    記事の公開日より前の日付（2次受付の記事に残った1次受付の日程や記載ミス）は skipped に入れる。
    ただし終わりが公開日以降の期間は、受付期間の途中で公開された記事なので始まりも残す。"""
    published = date.fromisoformat(post["date"][:10])
    lines = [unicodedata.normalize("NFKC", ln) for ln in html_to_lines(post["content"]["rendered"])]
    event = deadline_post_event(post)
    found = []
    for i, line in enumerate(lines):
        m = DEADLINE_LABEL_RE.search(line)
        # 店舗の電話受付時間や会場での当日販売は対象外
        if not m or re.search(r"受付時間|当日|会場", line):
            continue
        pattern, first_kind, last_kind = DEADLINE_LABELS[m.lastindex - 1]
        text = line[m.end():]
        if pattern == PAYMENT_ACTION:
            text = line[:m.start()] if PAYMENT_BEFORE_RE.search(line[:m.start()]) else ""
        dates = find_deadline_dates(text, published)
        if not dates and i + 1 < len(lines) and pattern != PAYMENT_ACTION:
            text = lines[i + 1]
            dates = find_deadline_dates(text, published)
        if not dates:
            continue
        # 販売開始は LINE・オンラインでの販売開始だけ（イベント会場での販売は除く）
        if m.group(0) == "販売開始" and not re.search(r"LINE|オンライン|WEB|Web|web|ストア|サイト", text):
            continue
        heading = find_heading(lines, i, published)
        if PAYMENT_RE.search(heading) and pattern != PAYMENT_ACTION:
            continue
        detail = heading or m.group(0)
        if first_kind == "発券開始":  # 受付の区分の見出しではなく、何を発券するか
            detail = "参加券" if "参加券" in line else "チケット"
        if ROUND_RE.fullmatch(m.group(0)) and (not heading or normalize(heading) in normalize(event)):
            # 見出しが予定名の一部（2 つの撮影会の受付が同じ日時）なら、どの回の受付かで区別する
            detail = m.group(0)
        note = re.sub(r"^[\s:：>＞】\]★◆■]+", "", text).strip()
        if first_kind == "発券開始":
            note = re.sub(r"を予定.*$", "", re.sub(r"^は", "", note)).strip()
        pairs = [(dates[0], first_kind)]
        if last_kind and len(dates) > 1:
            pairs.append((dates[-1], last_kind))
        elif last_kind and re.search(r"^[^~〜～-]*まで", text):
            pairs = [(dates[0], last_kind)]  # 「〇月〇日 23:59まで」だけの期間は終わりの日時
        ongoing = len(pairs) > 1 and pairs[-1][0][0] >= published
        for (day, hm), kind in pairs:
            if day < published and not ongoing:
                if skipped is not None:
                    skipped.append({"published": published, "date": day.isoformat(), "time": hm, "kind": kind,
                                    "event": event, "note": note, "url": post["link"]})
                continue
            found.append({"date": day.isoformat(), "weekday": "月火水木金土日"[day.weekday()], "time": hm,
                          "kind": kind, "event": event, "detail": detail, "note": note, "url": post["link"]})
    return found


def ai_deadlines(post, result, skipped=None):
    """記事から AI が読んだ申込・締切を、extract_deadlines と同じ形にする。予定名はルールと同じく記事のタイトルから作る
    （予定との結び付けを今と変えないため）。公開日より前のものは、受付期間の途中で出た記事の始まりを除いて採らない。"""
    published = date.fromisoformat(post["date"][:10])
    posted = datetime.fromisoformat(post["date"]).replace(tzinfo=JST)
    text = official_post_text(post)
    event = deadline_post_event(post)
    items = [{k: (i.get(k) or "").strip() for k in ("kind", "date", "time", "event", "held", "detail", "note")}
             for i in result["items"]]
    ends = {(i["detail"], i["date"]) for i in items if i["kind"] in ("受付締切", "入金締切")}
    found = []
    for item in items:
        item["time"] = re.sub(r"^0(?=\d:)", "", item["time"])
        reason = x_deadline_reject(item, text, posted)
        ongoing = item["kind"] == "受付開始" and any(d == item["detail"] and day >= published.isoformat() for d, day in ends)
        if reason == "投稿日より前" and ongoing:
            reason = ""
        if not reason and item["date"] < published.isoformat() and not ongoing:
            reason = "投稿日より前"
        if reason == "投稿日より前":
            if skipped is not None:
                skipped.append({"published": published, "date": item["date"], "time": item["time"], "kind": item["kind"],
                                "event": event, "note": item["note"], "url": post["link"]})
            continue
        if reason:
            print(f"  ! 記事の申込・締切を不採用（{reason}）: {item['date']} {item['kind']} {post['link']}")
            continue
        day = date.fromisoformat(item["date"])
        found.append({"date": item["date"], "weekday": "月火水木金土日"[day.weekday()], "time": item["time"],
                      "kind": item["kind"], "event": event, "detail": item["detail"] or item["kind"],
                      "note": item["note"], "url": post["link"]})
    return found


def collect_deadlines(posts, end, today, warnings=None, reader=None):
    """全記事の申込・締切を、同じもの（種別・日時・イベントが同じ）をまとめて日付順に返す。
    最近の記事で公開日より前の日付として除外したもの（公式の記載ミスの可能性）は warnings に入れる。"""
    seen, rows, skipped = set(), [], []
    posted = {p["link"]: p["date"] for p in posts}
    for p in sorted(posts, key=lambda p: p["date"], reverse=True):  # 新しい記事の記載を優先
        result = reader.post_deadlines(p) if reader else None
        for r in (ai_deadlines(p, result, skipped) if result is not None else extract_deadlines(p, skipped)):
            key = (r["kind"], r["date"], r["time"], r["event"])
            if r["date"] < end.isoformat() and key not in seen:
                seen.add(key)
                rows.append(r)
    # 発券開始は 1 次・2 次の受付の記事のどれにも同じ日時で書かれるので、同じイベントのものは最初の記事の 1 件にする
    issue = [r for r in rows if r["kind"] == "発券開始"]
    for r in issue:
        if any(o is not r and o in rows and o["date"] == r["date"] and o["time"] == r["time"] and o["url"] != r["url"]
               and posted[o["url"]] < posted[r["url"]] and shares_phrase(deadline_event(o["event"]), deadline_event(r["event"]), 6)
               for o in issue):
            rows.remove(r)
    # 同じ発売が「販売期間 12/26(土)10:00〜」（受付開始）と「[チケット一般発売] 12/26(土)10:00〜」の 2 か所に書かれることがあるので、
    # 同じイベント・日時の一般発売があれば受付開始は除く（same_kind と同じく、どちらも「始まり」とみなす）
    general = {(r["date"], r["time"], r["event"]) for r in rows if r["kind"] == "一般発売"}
    rows = [r for r in rows if not (r["kind"] == "受付開始" and (r["date"], r["time"], r["event"]) in general)]
    rows.sort(key=lambda r: (r["date"], time_key(r["time"]), DEADLINE_KINDS.index(r["kind"]), r["event"]))
    if skipped:
        print(f"  記事の公開日より前の日付 {len(skipped)} 件を除外")
        # 最近の記事のものは公式の記載ミスかもしれないので内容も出す
        for w in skipped:
            if w["published"] >= today - timedelta(days=WARN_DAYS):
                print(f"  ! 記載ミスの可能性: {w['date']} {w['kind']} {w['event']}（{w['note'][:40]}）")
                if warnings is not None:
                    warnings.append({**w, "published": w["published"].isoformat()})
    return rows


# ---- 公式 X の申込・締切（記事に載らない他団体のイベントのチケット受付、追加販売など） ----

X_DEADLINES_PATH = "x_deadlines.json"  # 投稿ごとの読み取り結果（本文は含めない。投稿の記録がない環境でも使えるようリポジトリに置く）
X_DEADLINE_VERSION = 3  # 指示文を変えたら上げる（読み直す）
X_DEADLINE_MAX_CALLS = 20  # 1 回の更新で AI を呼ぶ上限
X_DEADLINE_DAYS = 120  # 投稿日からこの日数以内の投稿だけ読む
X_DEADLINE_WORDS_RE = re.compile(r"受付|販売|先行|抽選|締切|締め切り|予約|申し?込|発券")
X_DEADLINE_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の公式 X の投稿から、申込・締切（チケットや特典会の受付、抽選、先着販売、
追加販売、グッズの通信販売の期間など）を読み取る係です。投稿に書かれた日時だけを使い、推測しないでください。

- kind は「受付開始」「受付締切」「当落発表」「入金締切」「一般発売」「発券開始」のどれか。期間（「11/9 21:00〜12/9 23:59」）は受付開始と受付締切の 2 つにする。
  「〜11/23 23:59」のように終わりだけなら受付締切だけ。「抽選販売スタート」など、開始の日時が書かれていないものは入れない。
  一般発売は、投稿に「一般発売」「一般販売」と書かれているときだけ。「販売開始」「発売開始」などは受付開始にする。
  一般発売の期間（「11/7 10:00〜12/6 23:59」）も、始まりを一般発売、終わりを受付締切にする。
  発券開始は、チケット・参加券の発券（引き取り・分配・表示）の開始の日時が書かれているときだけ。detail は「チケット」か「参加券」。
- date は YYYY-MM-DD（年が書かれていなければ投稿日から決める）、time は HH:MM（なければ空）。
- event はイベント名（『』は付けない。グループ名は付けない）、held はイベントの開催日 YYYY-MM-DD（分からなければ空）。
- detail は受付の区分を短く（「抽選」「先着」「注釈付き指定席」「プラチナ会員先行」「グッズ受注販売」など）。
- note は投稿の中の日時の書き方をそのまま短く書き写す（例「11/9(月)21:00~12/9(水)23:59」）。
- 会場での当日販売・物販、会場で当日に行う抽選会・特典会の受付、イベントの開場・開演、CD や雑誌の発売日、配信中の販売は入れない。なければ空の配列。"""
X_DEADLINE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["kind", "date", "time", "event", "held", "detail", "note"],
        "properties": {"kind": {"type": "string", "enum": DEADLINE_KINDS},
                       **{k: {"type": "string"} for k in ("date", "time", "event", "held", "detail", "note")}}}}},
}


def x_deadline_reject(item, text, posted):
    """AI が読んだ申込・締切を使ってよいか。使えなければ理由を返す。"""
    try:
        day = date.fromisoformat(item["date"])
    except ValueError:
        return "日付が読めない"
    flat = re.sub(r"[^\S\n]+", "", unicodedata.normalize("NFKC", text))  # 改行は残す（前の行の数字とつながらないように）
    if not re.search(rf"(?<!\d){day.month}(?:月|/){day.day}(?!\d)", flat):
        return "日付が本文にない"
    if item["time"] and not re.search(rf"(?<!\d)0?{item['time'].replace(':', '[:：]')}", flat):
        return "時刻が本文にない"
    if day < posted.date() and item["kind"] not in ("受付締切", "入金締切"):
        return "投稿日より前"
    if not item["event"].strip():
        return "イベント名がない"
    return ""


def x_deadline_rows(today, provider=None, key=None, path=X_DEADLINES_PATH, texts=None):
    """公式 X の投稿から申込・締切を読む（受付・販売などの言葉と日付がある投稿だけ AI で読む）。
    結果は投稿ごとに path に保存し、本文が変わらなければ使い回す。投稿の記録がない環境では保存済みの結果だけを使う。"""
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        saved = {}
    texts = load_x_texts() if texts is None else texts
    if provider is None:
        provider, key, _ = memo_provider()
    calls, tokens = 0, [0, 0]
    if texts is not None:
        oldest = (today - timedelta(days=X_DEADLINE_DAYS)).isoformat()
        # 新しい投稿から読む（上限で読み切れないときも、これからの申込に関係する告知を先に入れる）
        for pid, v in sorted(texts.items(), key=lambda kv: kv[1]["posted"], reverse=True):
            notes = v.get("image", {}).get("notes", [])
            text = v["text"] + ("\n［画像から読み取り］\n" + "\n".join(notes) if notes else "")
            flat = unicodedata.normalize("NFKC", text)
            if v["posted"][:10] < oldest or not (X_DEADLINE_WORDS_RE.search(flat) and re.search(r"\d{1,2}(?:月|/)\d{1,2}", flat)):
                continue
            digest = hashlib.sha1(f"{X_DEADLINE_VERSION}|{MEMO_MODELS.get(provider, '')}|{text}".encode()).hexdigest()
            if saved.get(pid, {}).get("hash") == digest or not key or calls >= X_DEADLINE_MAX_CALLS:
                continue
            posted = datetime.fromisoformat(v["posted"])
            try:
                result, usage = x_llm_read(f"投稿日時: {v['posted']}\n本文:\n{text}", provider, key,
                                           X_DEADLINE_INSTRUCTION, X_DEADLINE_SCHEMA, "x_deadlines")
            except Exception as e:  # noqa: BLE001 — 次の回に読み直す
                print(f"  ! 公式 X の申込・締切の読み取り失敗: {pid} ({e})")
                continue
            calls += 1
            tokens = [tokens[0] + usage[0], tokens[1] + usage[1]]
            items = []
            for item in result["items"]:
                item = {k: (item.get(k) or "").strip() for k in ("kind", "date", "time", "event", "held", "detail", "note")}
                item["time"] = re.sub(r"^0(?=\d:)", "", item["time"])
                reason = x_deadline_reject(item, text, posted)
                if reason:
                    print(f"  ! 公式 X の申込・締切を不採用（{reason}）: {item['date']} {item['kind']} {item['event']} {pid}")
                    continue
                items.append(item)
            saved[pid] = {"hash": digest, "posted": v["posted"], "items": items}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(saved, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
    rows = []
    for pid, entry in saved.items():
        for item in entry["items"]:
            day = date.fromisoformat(item["date"])
            event = re.sub(r"^高嶺のなでしこ\s*", "", unicodedata.normalize("NFKC", item["event"]).strip("『』「」 "))
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", item["held"]):
                held = date.fromisoformat(item["held"])
                event = f"{held.month}/{held.day} {event}"
            rows.append({"date": item["date"], "weekday": "月火水木金土日"[day.weekday()], "time": item["time"],
                         "kind": item["kind"], "event": event, "detail": item["detail"], "note": item["note"],
                         "url": f"https://x.com/takanenofficial/status/{pid}"})
    if calls:
        print(f"  公式 X の申込・締切: {calls} 件の投稿を AI で読み取り（入力 {tokens[0]:,} / 出力 {tokens[1]:,} トークン）")
    return rows


def same_kind(a, b):
    """申込・締切の種別が同じか。受付開始と一般発売はどちらも「始まり」なので同じとみなす（記事と公式 X で書き方が揺れるため）。"""
    starts = ("受付開始", "一般発売")
    return a == b or a in starts and b in starts


def merge_x_deadlines(rows, x_rows):
    """記事の申込・締切に、公式 X の申込・締切を足す。同じ種別（受付開始と一般発売は同じとみなす）・日時で、開催日が同じかイベント名が重なるものは記事を優先する。"""
    def held(event):
        m = re.match(r"(\d{1,2}/\d{1,2}) ", event)
        return m.group(1) if m else ""

    out = list(rows)
    for x in sorted(x_rows, key=lambda r: r["url"]):
        same = [r for r in out if same_kind(r["kind"], x["kind"]) and r["date"] == x["date"] and r["time"] == x["time"]
                and (held(r["event"]) and held(r["event"]) == held(x["event"])
                     or shares_phrase(deadline_event(r["event"]), deadline_event(x["event"]), 6))]
        if not same:
            out.append(x)
    out.sort(key=lambda r: (r["date"], time_key(r["time"]), DEADLINE_KINDS.index(r["kind"]), r["event"]))
    return out


def write_deadline_warnings(warnings, path=WARNINGS_PATH):
    """記載ミスの可能性を notify.py --warnings 用に書き出す（毎回置き換える。リポジトリの外に置き、コミットしない）。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(warnings, f, ensure_ascii=False, indent=1)
        f.write("\n")


def deadline_event(event):
    """「11/20 ニューアルバム『…』発売記念オンラインサイン会」→「11/20 発売記念オンラインサイン会」。
    アルバム名などの共通部分だけを外し、何のイベントか分かる部分と会場は残す。"""
    # グループ名で始まる先頭の「…」は外して中身を残す（「「高嶺のなでしこ」年末大感謝祭」「「高嶺のなでしこ Live Tour -…-」開催記念」）。
    # 曲名など（「「花は誓いを忘れない」LINE MUSICキャンペーン」）のかっこは残す
    event = re.sub(r"^(\d{1,2}/\d{1,2}\s*)?「(高嶺のなでしこ[^「」]*)」\s*(?!『)", r"\1\2 ", event)
    event = re.sub(r"^(\d{1,2}/\d{1,2}\s*)?「(高嶺のなでしこ[^「」]*)」\s*", r"\1\2", event)
    text = re.sub(r"^(\d{1,2}/\d{1,2})?\s*(高嶺のなでしこ\s*)?(ニューアルバム\s*)?(『[^』]*』\s*)?", r"\1 ", event).strip()
    text = re.sub(r"\s+at\s+(.+)$", r"（\1）", text)  # 「… at 東京都内某所」→「…（東京都内某所）」
    wrapped = re.fullmatch(r"「([^「」]*)」", text)  # 全体を囲むかっこだけ外す
    return (wrapped.group(1) if wrapped else text) or event


def deadline_label(row):
    """何の期限か。「抽選の締切」「先着販売の開始」「オフィシャル先行受付の締切」「入金締切」など。"""
    kind, detail = row["kind"], row["detail"].strip("『』")
    start = kind == "受付開始"
    if kind in ("入金締切", "当落発表", "一般発売") or detail == "支払期日":
        return kind
    if kind == "発券開始":
        return f"{detail}の発券開始" if detail in ("参加券", "チケット") else kind
    if "先着" in detail:
        return "先着販売の開始" if start else "先着販売の締切"
    if "抽選" in detail:
        return "抽選の受付開始" if start else "抽選の締切"
    if "先行" in detail or ROUND_RE.fullmatch(detail):
        return f"{detail}の{'開始' if start else '締切'}"
    if "応募" in detail:
        return "応募の開始" if start else "応募の締切"
    if detail in ("", "販売期間", "販売開始"):
        return "販売開始" if start else "販売の締切"
    return f"{kind}（{detail}）"


def deadline_time_text(row):
    """時刻の表記。「21:00〜」「23:59まで」。締切の時刻が記事になければ「各部開始10分後まで」のような原文の表記。"""
    if row["time"]:
        return row["time"] + ("頃" if row["kind"] == "発券開始" and "頃" in row["note"]
                            else "〜" if row["kind"] in ("受付開始", "一般発売", "発券開始") else "まで" if "締切" in row["kind"] else "")
    if "締切" not in row["kind"]:
        return ""
    m = re.search(r"[~〜～]\s*([^~〜～]+)$", row["note"])
    text = re.sub(r"^.*?\d{1,2}日\s*[(（][^)）]*[)）]\s*", "", m.group(1)).strip() if m else ""
    # 時刻の言い方（「各部開始10分後まで」「11/11中」）だけを使う。「11/30(月)購入の方限定…」のような文は使わない
    return text if len(text) <= 20 and re.search(r"時|分|まで|迄|後|前|中|正午|\d{1,2}[:：]\d{2}", text) else ""


def add_deadline_labels(rows):
    """Web 版・リマインド・カレンダーで使う表示用の列を足す。"""
    for r in rows:
        r["label"], r["time_text"], r["event_short"] = deadline_label(r), deadline_time_text(r), deadline_event(r["event"])


def deadline_title(row):
    return f"【{row['label']}】{row['event_short']}"


def write_deadlines_markdown(rows, path):
    out = [
        "# 高嶺のなでしこ 申込・締切一覧",
        "",
        f"- 取得元: {BASE_URL}/news/ （お知らせ記事の「受付期間」「抽選結果」などの記載）、公式X @takanenofficial （記事にない受付・販売の告知。AI で読み取り）",
        f"- 件数: {len(rows)} 件（うち済 {sum(1 for r in rows if r['done'])} 件）",
        "",
        "お知らせ記事と公式 X の告知から自動で読み取ったものです。読み取りの誤りや記事に書かれていない受付（FC サイト・"
        "プレイガイドのみの告知など）もあるので、申し込む前に必ず情報元の記事・受付ページを確認してください。",
        "",
        "| 済 | 日付 | 時刻 | 内容 | イベント | 記事の記載 |",
        "|:-:|---|---|---|---|---|",
    ]
    for r in rows:
        out.append("| " + " | ".join([
            "✅" if r["done"] else "", f"{r['date']}({r['weekday']})", md_escape(r["time_text"]), r["label"],
            f"[{md_escape(r['event_short'])}]({r['url']})", md_escape(r["note"]),
        ]) + " |")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def write_deadlines_csv(rows, path):
    fields = ["done", "date", "weekday", "time", "kind", "event", "detail", "note", "url", "label", "time_text", "event_short"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# ---- 参加メモ（公式の案内を AI で要約。API キーがなければ作らない） ----

# .env に OPENAI_API_KEY があれば OpenAI、なければ GEMINI_API_KEY で Gemini を使う
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MEMO_MODELS = {"openai": "gpt-5.6-luna", "gemini": "gemini-3.1-flash-lite"}
# 100 万トークンあたりの料金（米ドル）: (入力, キャッシュされた入力, 出力)。値上げ・値下げがあれば直す
MEMO_PRICES = {"gpt-5.6-luna": (0.20, 0.02, 1.20), "gemini-3.1-flash-lite": (0.25, 0.025, 1.50)}
USD_JPY = 150  # 料金を円で表示するときの目安のレート
MEMO_PROMPT_VERSION = 5   # 指示文を変えたら上げる（全メモを作り直す）
MEMO_MAX_CALLS = 30       # 1 回の実行で AI を呼ぶ上限（不具合で大量に呼ばないため）
MEMO_SOURCE_LIMIT = 30000  # AI に渡す文章の上限（文字数）
# (キー, 表示名)。この順でメモに並べる
MEMO_FIELDS = [
    ("venue", "📍 会場"), ("flow", "🕙 当日の流れ"), ("parts", "👥 部とメンバー"),
    ("join", "🎫 参加方法・当日券"), ("price", "💴 料金"), ("payment", "💳 支払い"),
    ("items", "🎒 持ち物"), ("rules", "📸 ルール"), ("notes", "⚠️ 注意"), ("other", "ℹ️ その他"),
]
MEMO_FOOTER = "🤖 公式の案内を AI が要約したものです。必ず情報元で確認してください。"
MEMO_FOOTER_X = "🤖 公式の案内と公式 X の投稿を AI が要約したものです。必ず情報元で確認してください。"
MEMO_X_LABEL = "📣 公式 X の最新情報"
MEMO_LINKS_LABEL = "🔗 公式 X"  # 📣・変更・出演時間の根拠の投稿の URL（投稿ごとに 1 回。Web 版と md では各項目の投稿日をリンクにする）
PERFORM_LINK_LABEL = "出演時間"

# 参加メモの「📣 公式 X の最新情報」（公式の案内の要約に、公式 X の投稿にしかない情報を足す）
# 投稿の本文は公開しない。リポジトリの外（定期の更新を動かす VPS）にだけ保存する
X_TEXTS_PATH = (os.environ.get("X_TEXTS_PATH")
                or os.path.expanduser("~/.local/state/takaneko-fan/x_texts.json"))
X_TEXTS_KEEP_DAYS = 400  # 投稿日からこの日数を過ぎた本文は捨てる
X_MEMO_VERSION = 5  # 指示文や保存の形を変えたら上げる（📣 の項目を作り直す）
# 公式の記事・イベントページの版の記録（本文と、その版を初めて見た日時。値が出た日時を決めるのに使う。公開しない）
OFFICIAL_TEXTS_PATH = (os.environ.get("OFFICIAL_TEXTS_PATH")
                       or os.path.expanduser("~/.local/state/takaneko-fan/official_texts.json"))
X_SAME_TIME = timedelta(hours=1)
# 公式 X の投稿がどの予定についてか（候補の予定が 2 件以上ある投稿だけ AI で判断する。結果は投稿の一部を含むので公開しない）
X_LINKS_PATH = (os.environ.get("X_LINKS_PATH")
                or os.path.expanduser("~/.local/state/takaneko-fan/x_links.json"))
X_LINK_VERSION = 1  # 指示文を変えたら上げる（判断し直す）
X_LINK_MAX_CALLS = 20  # 1 回の更新で AI を呼ぶ上限
X_LINK_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の公式 X の投稿が、どの予定についての情報かを判断する係です。
投稿の本文と、候補の予定の一覧（番号付き）を渡します。
- 投稿がその予定について何か情報（告知・時刻・会場・チケット・物販・当日の案内など）を伝えていれば、その予定の番号を links に入れる。
- 1 つの投稿が複数の予定を扱っていれば、すべて入れる。part には、投稿のうちその予定について書かれた部分を短く書き写す（60 字程度まで）。
- 店舗のキャンペーン（レシート・パネル展など）とイベント（ミニライブ・握手会など）は別の予定として区別する。
- 同じアルバム名が出てくるだけ、同じ日付が出てくるだけの予定は入れない。どれにも当てはまらなければ空の配列。"""
X_LINK_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["links"],
    "properties": {"links": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["event", "part"],
        "properties": {"event": {"type": "integer"}, "part": {"type": "string"}}}}},
}  # 公式と公式 X の差がこれ以内なら同時とみなし、公式を採る
X_MEMO_MAX_CALLS = 30  # 1 回の更新で AI を呼ぶ上限
X_MEMO_MAX_POSTS = 10  # 1 つの予定に渡す投稿の数（新しいものから）
X_MEMO_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の予定の「参加メモ」に、公式 X の投稿の情報を補う係です。
すでにある参加メモ（公式サイトの案内の要約。ない場合もある）と、その予定に関係する公式 X の投稿（番号付き）を渡します。
参加する人が当日までに知っておくと役立つ事実を、公式 X の投稿から次の 2 種類で取り出してください。

- kind「変更」: 参加メモの項目に書かれた値と、投稿の内容が食い違うもの（時刻・会場・内容の変更、中止など）。
  field は参加メモの項目のキー（venue・flow など）、old は参加メモに書かれた食い違う部分を一字一句そのまま写したもの（短く。例「START 17:00」）、
  text は old を置き換える新しい内容（例「START 18:00」）。どちらが新しいかは判断しなくてよい（日時はプログラムが比べる）。
- kind「追加」: 参加メモに書かれていない情報（出演時刻・物販の時間・売り切れ・残りわずか・追加販売・当日の案内など）。field と old は空文字にする。

- 参加メモと予定の行（日付・開場・開演・終演・高嶺のなでしこの出演・会場）にすでに書かれていることは書かない。言い換えも書かない。
- 投稿に書かれた事実だけを使う（「［画像から読み取り］」の後は、告知画像から読み取った事実）。推測で補わない。投稿どうしで食い違う場合は、新しい投稿の内容を書く。
- 基準日より前に終わった受付・販売・締切は書かない。
- セットリスト、終演後のお礼やレポート、宣伝・挨拶・ハッシュタグ・URL は書かない。
- text は 1 項目 80 字程度まで。post は根拠にした投稿の番号。全体で 5 項目まで。書くことがなければ空の配列にする。"""
X_MEMO_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["kind", "field", "old", "text", "post"],
        "properties": {"kind": {"type": "string", "enum": ["追加", "変更"]}, "field": {"type": "string"},
                       "old": {"type": "string"}, "text": {"type": "string"}, "post": {"type": "integer"}}}}},
}
# 個人情報の取り扱い・問い合わせ先など、どのイベントにも付く定型文
MEMO_BOILERPLATE_RE = re.compile(
    r"個人情報|第三者|反社会|安全管理措置|お申込者様|当社|ドメイン設定|受信設定|お問い?合わせ|相談室|"
    r"^\[TEL\]|^\[受付時間\]|^https?://\S+$")
MEMO_INSTRUCTION = """\
あなたはアイドルグループ「高嶺のなでしこ」のイベントに参加するファン向けに、公式の案内文から
当日に必要なことを漏れなくまとめるアシスタントです。

規則:
- 案内文に書かれている事実だけを使う。書かれていないことは推測せず、その項目は空文字にする。
- 「記載なし」「未発表」「後日発表」「要確認」のように、書かれていないことを説明する文は書かない（空文字にする）。
- 日時・時刻・金額・枚数・締切は案内文の通りに正確に書く。
- 各項目は 80 文字程度まで（parts・rules・notes・join は 200 文字程度まで）。箇条書きにしたい場合は「／」で区切る。
- 案内文を長く引用せず、要点だけを自分の言葉でまとめる。同じ内容を複数の項目に書かない。
- parts は同じメンバー構成の部をまとめる（例:「1・3・5部（11:30/14:30/16:50）：城月・東山・日向端・松本」）。メンバーは姓だけでよい。
- URL は書かない。ただし外部イベントで主催者サイトを案内する場合だけ、そのトップページの URL を書く（takanenonadeshiko.jp は主催者サイトではない）。
- 個人情報の取り扱い、問い合わせ先、一般的な禁止事項の羅列は省く。参加者が特に気をつけるべき点だけを notes に書く。
- 出演時間・入場ルールなどが主催者のサイトにしか書かれていない外部イベントは、other に「詳細は主催者サイト（URL）で確認」と書く。
- 参加者の行動に関わる注意事項は省かない。受付時間と締切、本人確認、入場条件、持ち込みの制限、再発行や払い戻しの不可、配布終了の条件、待機や整列の決まりは、短さより優先して書く。
- 開催済みの販売や受付（締切が過ぎたもの）は書かなくてよい。
- 情報元どうしで内容が食い違う場合は、公開日が新しいお知らせ記事の内容を書く（後から出た情報が最新）。

項目:
- venue: 会場名と住所
- flow: 当日の時系列（販売開始・開場・開演・各部の開始など）
- parts: 部ごとのメンバーや時間
- join: 参加方法、参加券の入手方法、当日券・当日販売の有無と場所
- price: 料金（券種・商品と金額）
- payment: 支払い方法
- items: 持ち物（本人確認書類・スマホ・マスクなど）
- rules: 撮影・握手・トークなどのルール
- notes: 特に注意すること
- other: その他（オンラインのアプリ、主催者サイトの案内、商品の受け取り方法など）
"""


# API キーの .env の置き場所。リポジトリの .env がなければ、リポジトリの外のこのファイルを読む
# （clone やコンテナの作り直しのたびに作り直さなくて済み、コミットもされない。docs/operations.md）
CONFIG_ENV_PATH = os.path.expanduser("~/.config/takaneko-fan/.env")


def load_env(path=".env", fallback=CONFIG_ENV_PATH):
    """.env の KEY=VALUE を環境変数に読み込む（すでに設定されていれば上書きしない）。
    path がなければ fallback（~/.config/takaneko-fan/.env）を読む。どちらもなければ何もしない。"""
    for candidate in (path, fallback):
        try:
            with open(candidate, encoding="utf-8") as f:
                for line in f:
                    key, sep, value = line.strip().partition("=")
                    if sep and not key.startswith("#"):
                        os.environ.setdefault(key.strip(), value.strip())
            return
        except FileNotFoundError:
            continue


def post_title(post):
    return html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()


def related_posts(row, posts, rows=()):
    """予定に関係するお知らせ記事（情報元そのもの、または同じ日付・同じイベント名の記事）。
    rows（ほかの予定）を渡すと、情報元でない記事は、同じ日の対象の予定のうち一番よく一致する予定（post_match_score）にだけ
    結び付ける（「ニューアルバム『…』」のような共通の語だけで、同じ日の店舗のキャンペーンなどに混ざらないように）。"""
    found = [p for p in posts if p["link"] in (row["url"], row.get("venue_url")) or post_matches(row, p)]
    rivals = [r for r in rows if r is not row and r["date"] == row["date"] and memo_target(r)]
    found = [p for p in found if p["link"] in (row["url"], row.get("venue_url"))
             or not any(post_match_score(r, p) > post_match_score(row, p) for r in rivals if post_matches(r, p))]
    return sorted(found, key=lambda p: p["date"])


def post_match_score(row, p):
    """記事と予定の一致の度合い（情報元なら一番。ほかは名前の共通部分の長さ、同じなら名前に占める割合）。"""
    if p["link"] in (row["url"], row.get("venue_url")):
        return (10 ** 6, 1.0)
    a = normalize(row["title"].replace("高嶺のなでしこ", ""))
    b = normalize(post_title(p).replace("高嶺のなでしこ", ""))
    common = longest_common(a, b)
    return (common, 2 * common / max(len(a) + len(b), 1))


def longest_common(a, b):
    """最長の共通部分文字列の長さ。"""
    best, prev = 0, [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


def memo_target(row):
    """参加メモを付ける種類の予定か（発売日の行・番組・誕生日を除く。日付は見ない）。"""
    return not (row["category"].startswith("誕生日") or is_release(row) or media_of(row))


def post_matches(row, p):
    """情報元でない記事が、予定と同じ日付・同じイベント名の記事か。"""
    day = date.fromisoformat(row["date"])
    title = post_title(p)
    m = POST_DATE_RE.match(title)
    published = date.fromisoformat(p["date"][:10])
    if title.startswith("【") and m:
        # タイトルに開催日がある記事は、その日の予定の記事
        same_day = infer_date(*m.groups()[:3], published) == day
    else:
        # 本文に開催日が書かれている（「2026年11月18日(水)発売」のような発売日の記載は除く）
        same_day = re.search(rf"{day.year}年{day.month}月{day.day}日(?!\s*[(（][^)）]*[)）]\s*(発売|リリース))",
                             unicodedata.normalize("NFKC", html.unescape(p["content"]["rendered"])))
    return bool(same_day and shares_phrase(row["title"].replace("高嶺のなでしこ", ""), title.replace("高嶺のなでしこ", ""), n=5))


def memo_parts(row, posts, rows=()):
    """参加メモの材料（情報元ごとの {url, head, text, published}。published はお知らせ記事の公開日時、イベントページは None）。"""
    parts = []
    if row.get("source_text"):
        url = row.get("event_url", row["url"])
        parts.append({"url": url, "head": f"# イベントページ {url}", "text": row["source_text"], "published": None})
    for p in related_posts(row, posts, rows):
        lines = [unicodedata.normalize("NFKC", ln) for ln in html_to_lines(p["content"]["rendered"])]
        body = "\n".join(ln for ln in lines if not MEMO_BOILERPLATE_RE.search(ln))
        parts.append({"url": p["link"], "head": f"# お知らせ記事（{p['date'][:10]} 公開）{post_title(p)}\n{p['link']}",
                      "text": body, "published": datetime.fromisoformat(p["date"]).replace(tzinfo=JST)})
    return parts


def memo_source(row, posts, parts=None):
    """AI に渡す文章（詳細ページ＋関係する記事。定型文は除く）。"""
    parts = memo_parts(row, posts) if parts is None else parts
    return "\n\n".join(f"{p['head']}\n{p['text']}" for p in parts)[:MEMO_SOURCE_LIMIT]


# ---- 公式の情報元の版の記録（値が出た日時） ----

def load_official_texts(path=None):
    try:
        with open(path or OFFICIAL_TEXTS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_official_texts(store, today, path=None):
    """版の記録を保存する。最新の版は残し、それ以外は X_TEXTS_KEEP_DAYS を過ぎたら捨てる。"""
    path = path or OFFICIAL_TEXTS_PATH
    oldest = (today - timedelta(days=X_TEXTS_KEEP_DAYS)).isoformat()
    store = {url: [v for v in versions[:-1] if v["seen"][:10] >= oldest] + versions[-1:]
             for url, versions in store.items() if versions and versions[-1]["seen"][:10] >= oldest}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=1, sort_keys=True)


def record_official_versions(parts, store, now, first_seen=None):
    """情報元の本文が前回の版と違えば、新しい版として記録する。
    初めて記録する情報元は、お知らせ記事なら公開日時、イベントページなら first_seen（前に参加メモを作った日）を見た日時とする。
    足した版の数を返す。"""
    added = 0
    for p in parts:
        versions = store.setdefault(p["url"], [])
        if versions and versions[-1]["text"] == p["text"]:
            continue
        seen = now if versions else min(now, p["published"] or first_seen or now)
        versions.append({"seen": seen.isoformat(timespec="minutes"), "text": p["text"]})
        added += 1
    return added


def flat_text(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


VALUE_TOKEN_RE = re.compile(r"\d{1,2}[:：]\d{2}|\d{1,2}月\d{1,2}日|\d{1,2}/\d{1,2}|[\d,]+円")


def official_value_time(value, parts, store):
    """参加メモの値が公式の情報元に出た日時（その値を含む版が続いている、いちばん古い版を見た日時）。
    値がそのまま見つからなければ、値の中の時刻・日付・金額で探す。見つからなければ、情報元の今の版のいちばん新しい日時。"""
    def appeared(needles):
        times = []
        for p in parts:
            versions = store.get(p["url"], [])
            if not versions or not all(n in flat_text(versions[-1]["text"]) for n in needles):
                continue
            i = len(versions) - 1
            while i > 0 and all(n in flat_text(versions[i - 1]["text"]) for n in needles):
                i -= 1
            times.append(datetime.fromisoformat(versions[i]["seen"]))
        return min(times) if times else None
    found = appeared([flat_text(value)]) if flat_text(value) else None
    tokens = [flat_text(t) for t in VALUE_TOKEN_RE.findall(unicodedata.normalize("NFKC", value))]
    if found is None and tokens:
        found = appeared(tokens)
    if found is None:
        latest = [datetime.fromisoformat(store[p["url"]][-1]["seen"]) for p in parts if store.get(p["url"])]
        found = max(latest) if latest else None
    return found


def memo_prompt(row, source):
    return (f"イベント: {row['title']}\n日付: {row['date']}（{row['weekday']}）\n会場: {row['venue']}\n\n"
            f"--- 公式の案内 ---\n{source}")


# 今回の実行で AI に使ったトークン（モデルごとに [入力, うちキャッシュ, 出力]）。参加メモだけでなく、
# 公式 X・記事・ページ・画像の読み取り、結び付け、申込・締切も含めて、実行の最後に AI 利用料の概算を出す
AI_USAGE = {}


def post_json(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=180) as res:
        data = json.load(res)
    record_ai_usage(body.get("model") or url.split("/models/")[-1].split(":")[0], data)
    return data


def record_ai_usage(model, data):
    """AI の返事の使用量を AI_USAGE に足す（OpenAI の usage、Gemini の usageMetadata）。"""
    if "usage" in data:
        u = data["usage"]
        tokens = (u.get("prompt_tokens", 0), u.get("prompt_tokens_details", {}).get("cached_tokens", 0),
                  u.get("completion_tokens", 0))
    elif "usageMetadata" in data:
        u = data["usageMetadata"]
        tokens = (u.get("promptTokenCount", 0), u.get("cachedContentTokenCount", 0),
                  u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))
    else:
        return
    total = AI_USAGE.setdefault(model, [0, 0, 0])
    for i, n in enumerate(tokens):
        total[i] += n


def print_ai_cost(usage=None):
    """今回の実行の AI 利用料の概算（すべての AI の呼び出しの合計）を出す。"""
    usage = AI_USAGE if usage is None else usage
    if not any(sum(t) for t in usage.values()):
        print("AI 利用料: なし（今回は AI を呼んでいません）")
        return
    usd, unknown = 0.0, []
    for model, (inp, cached, out) in usage.items():
        price = MEMO_PRICES.get(model)
        if not price:
            unknown.append(model)
            continue
        usd += ((inp - cached) * price[0] + cached * price[1] + out * price[2]) / 1_000_000
    inp, out = sum(t[0] for t in usage.values()), sum(t[2] for t in usage.values())
    note = f"。{'・'.join(unknown)} の料金が MEMO_PRICES にないため含めていません" if unknown else ""
    print(f"AI 利用料（概算）: ${usd:.4f}（約 {usd * USD_JPY:.1f} 円、1 ドル {USD_JPY} 円で換算。"
          f"すべての AI の呼び出しの合計、入力 {inp:,} / 出力 {out:,} トークン{note}）")


def call_openai(model, key, row, source):
    """(メモの dict, (入力トークン, 出力トークン)) を返す。"""
    schema = {"type": "object", "additionalProperties": False,
              "properties": {k: {"type": "string"} for k, _ in MEMO_FIELDS},
              "required": [k for k, _ in MEMO_FIELDS]}
    data = post_json(OPENAI_URL, {
        "model": model,
        "messages": [{"role": "system", "content": MEMO_INSTRUCTION},
                     {"role": "user", "content": memo_prompt(row, source)}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "memo", "strict": True, "schema": schema}},
        "reasoning_effort": "low",
    }, {"Authorization": f"Bearer {key}"})
    usage = data.get("usage", {})
    memo = json.loads(data["choices"][0]["message"]["content"])
    cached = usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
    return memo, (usage.get("prompt_tokens", 0), cached, usage.get("completion_tokens", 0))


def call_gemini(model, key, row, source):
    """(メモの dict, (入力トークン, 出力トークン)) を返す。"""
    schema = {"type": "OBJECT", "properties": {k: {"type": "STRING"} for k, _ in MEMO_FIELDS},
              "required": [k for k, _ in MEMO_FIELDS]}
    data = post_json(GEMINI_URL.format(model=model), {
        "systemInstruction": {"parts": [{"text": MEMO_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": memo_prompt(row, source)}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json",
                             "responseSchema": schema},
    }, {"x-goog-api-key": key})
    usage = data.get("usageMetadata", {})
    memo = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
    return memo, (usage.get("promptTokenCount", 0), usage.get("cachedContentTokenCount", 0),
                  usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0))


# ---- 公式 X の投稿の AI 読み取り（AI 主体。ルールは AI が使えないときの代わりと比べ合わせ。使うかどうかはコードで判定する） ----

# 部ごとの時間の読み方（公式 X・お知らせ記事・イベントページで共通）
_PARTS_RULE = """- parts は部・時間帯ごとに 1 件ずつ入れます。time にはその部の時間を{src}の表記のまま（「1部 11:30-12:30」「①11:30~12:00」「1部 12:00 START」
  「第一部[OPEN/START] 15:00/16:00」）入れ、OPEN・START・開場・開演などの見出しも省きません。
  部ごとに種目や内容が違えば、time の後ろに添えます（「3部 13:40-14:40 個別TikTok撮影会」）。
  members にはその部に出るメンバーのフルネームを入れます（部ごとに書かれていなければ空）。部がなければ空の配列。"""
_PARTS_SCHEMA = {"type": "array", "items": {
    "type": "object", "additionalProperties": False, "required": ["time", "members"],
    "properties": {"time": {"type": "string"}, "members": {"type": "array", "items": {"type": "string"}}}}}

X_LLM_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の公式 X の投稿や公式サイトのお知らせ記事から、出演・開催の予定を取り出す係です。
投稿に書かれた事実だけを返してください。推測で補わないでください。

- 予定とは、これから行われるライブ・イベント・放送・配信の告知と、メンバーが表紙・誌面に載る雑誌・ムック・写真集の発売日です。
- お礼や報告、受付・チケットの告知、グッズの案内は予定ではありません。is_schedule を false にして events を空にします。
- 動画の公開（TAKANEKO TUBE などの定期の動画、MV、Dance Performance Video、プレミア公開）は予定ではありません。生配信・ライブ配信は予定です。
- Web の記事・インタビューの公開、CD やグッズの発売、店頭の企画は予定ではありません。
- 雑誌・ムック・写真集の発売日は release を true にし、title は誌名と号（「Ray 2月号」のように投稿の表記のまま。『』は含めない）、
  start・end・station・venue・media は空にします。members には載るメンバーを入れます。予定でないものは release を false にします。
  「発売スタート」「本日発売」のように、日付を書かずに発売したことを伝える投稿は when を today にします。
- 終わった配信・イベントの御礼やアーカイブの案内の投稿も予定ではありません。その配信・イベントを events に入れません。
- 「このあと20:00」のように、何の予告か書かれていない時刻は、どの予定の start にもしません。
- 同じ日・同じ会場（オンラインなら同じサービス）で行う催しは、1 つの予定にまとめます。1 部・2 部や時間帯ごとに出演メンバーが替わる、
  「個別2ショット撮影会」と「個別TikTok撮影会」のように種目が違う、といった場合も 1 つの予定にし、parts に部ごとの時間とメンバーを入れます。
  日付か会場が違えば別の予定にします。放送・配信の番組は、番組ごとに別の予定にします。
- title は投稿の表記のまま番組名やイベント名を抜き出し、『』や絵文字は含めません。部の番号（「1部」など）は title に入れません。
- when は tomorrow（「明日」など）、today（「本日」「このあと」など）、date（日付が書かれている）、unknown（分からない）のどれかです。
- date_text は when が date のとき、投稿に書かれた日付の表記をそのまま入れます。それ以外は空にします。
- open・start・end は、催しの開場・開演・終演（終了）の HH:MM です。書かれていなければ空にします。
  他の団体の主催で出演者が複数いる催しでも、催しの開場・開演・終演を入れます。高嶺のなでしこの出演時間（「🎤19:50~20:15」など）ではありません。
  部ごとに時間が違うときは open・start・end を空にし、parts に入れます。
{parts}
- station は放送局や配信サービスの名前、venue はイベントの会場です。書かれていなければ空にします。
- media はラジオ、テレビ、配信のどれかです。会場で行うイベントを配信する場合は空にします。
- オンラインのお話し会・サイン会・特典会など、メンバーと参加者が個別にやりとりする催しは配信ではありません。
  venue にそのサービス名（SPACE MAKE など）を入れ、media と station は空にします。
- members はその予定に出るメンバーのフルネームの配列です。全員が出る場合と、書かれていない場合は空にします。
- 1 つの投稿に複数の番組があれば、events に 1 件ずつ入れます。
- 日付の見出しの下に複数の予定が並ぶ場合は、それぞれの予定の date_text に、その見出しの日付の表記を入れます。""".replace("{parts}\n", _PARTS_RULE.format(src="投稿") + "\n")

X_LLM_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["is_schedule", "events"],
    "properties": {
        "is_schedule": {"type": "boolean"},
        "events": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["title", "when", "date_text", "open", "start", "end", "parts", "station", "venue", "media", "members",
                         "release"],
            "properties": {
                "title": {"type": "string"},
                "release": {"type": "boolean"},
                "when": {"type": "string", "enum": ["tomorrow", "today", "date", "unknown"]},
                "date_text": {"type": "string"},
                "open": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "parts": _PARTS_SCHEMA,
                "station": {"type": "string"},
                "venue": {"type": "string"},
                "media": {"type": "string", "enum": ["", *MEDIA_WORDS]},
                "members": {"type": "array", "items": {"type": "string"}},
            }}},
    }}


def gemini_schema(schema):
    """OpenAI 用の JSON Schema を Gemini の形にする。"""
    out = {k: v for k, v in schema.items() if k != "additionalProperties"}
    out["type"] = schema["type"].upper()
    if "properties" in schema:
        out["properties"] = {k: gemini_schema(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        out["items"] = gemini_schema(schema["items"])
    if "enum" in schema:  # Gemini は空文字の enum を受け付けない。値は x_llm_reject で確かめる
        del out["enum"]
    return out


def x_llm_read(text, provider, key, instruction=X_LLM_INSTRUCTION, schema=X_LLM_SCHEMA, name="x_events"):
    """(読み取った dict, (入力トークン, 出力トークン)) を返す。"""
    model = MEMO_MODELS[provider]
    if provider == "openai":
        data = post_json(OPENAI_URL, {
            "model": model,
            "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": text}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": name, "strict": True, "schema": schema}},
            "reasoning_effort": "low",
        }, {"Authorization": f"Bearer {key}"})
        usage = data.get("usage", {})
        return (json.loads(data["choices"][0]["message"]["content"]),
                (usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)))
    data = post_json(GEMINI_URL.format(model=model), {
        "systemInstruction": {"parts": [{"text": instruction}]},
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                             "responseSchema": gemini_schema(schema)},
    }, {"x-goog-api-key": key})
    usage = data.get("usageMetadata", {})
    return (json.loads(data["candidates"][0]["content"]["parts"][0]["text"]),
            (usage.get("promptTokenCount", 0),
             usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)))


def x_llm_day(event, text, posted):
    """予定の日付をコードで決める。LLM には日付の計算をさせない。決まらなければ None。"""
    published = posted.date()
    if event["when"] == "today":
        return published
    if event["when"] == "tomorrow":
        # 「#あしたのたかねこ」と同じく、深夜の投稿の「明日」は投稿日の当日
        return published + timedelta(days=0 if posted.hour < X_NIGHT_HOUR else 1)
    if event["when"] == "date" and event["date_text"] and normalize(event["date_text"]) in normalize(text):
        m = re.search(r"(?:(\d{4})[年/.])?(\d{1,2})(?:月\s*|/)(\d{1,2})", event["date_text"])
        return infer_date(*m.groups(), published) if m else None
    return None


def x_time_in_text(value, text):
    """HH:MM の時刻が本文に書かれているか。"""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
    # 前が「数字:」でなければよい（「1部：19:40」の全角のコロンの後の時刻も読む。「12:19:40」のような続きは読まない）
    return bool(m) and bool(re.search(rf"(?<!\d)(?<!\d:)0?{int(m.group(1))}:{m.group(2)}(?!\d)", text.replace("：", ":")))


def x_llm_reject(event, text, posted):
    """読み取った予定を使わない理由を返す。使ってよければ None。予定ごと捨てるのは、日付が決まらない・範囲外・
    予定名が本文にないときだけ。時刻・会場・放送局・メンバーは x_llm_fields で項目ごとに確かめ、本文になければその項目だけ空にする
    （公式サイトの読み取りと同じ。2026-12-30 までは 1 項目でも本文になければ予定ごと捨てていた）。"""
    if event.get("release"):
        return x_release_reject(event, text, posted)
    day = x_llm_day(event, text, posted)
    if day is None:
        return "日付が決まらない"
    # 当日の告知（「本日」「このあと」、当日の日付）も載せる。深夜の投稿の「明日」は投稿日の当日になる（x_llm_day）
    if not posted.date() <= day <= posted.date() + timedelta(days=366):
        return "日付が範囲外"
    if not x_title_in_text(event["title"], text):
        return "予定名が本文にない"
    return None


def x_title_in_text(title, text):
    """予定名が本文にあるか。そのまま含まれるか、どの予定にも付く語（グループ名など）を除いた部分が 6 文字（短ければ全体）続けて同じ。
    AI が「高嶺のなでしこ 年末大感謝祭 個別2ショット撮影会」のように見出しと種目をつないだ予定名も、本文の語と照らせるように。"""
    if not normalize(title):
        return False
    if normalize(title) in normalize(text):
        return True
    core = normalize(event_phrase(title))
    return bool(core) and shares_phrase(core, text, min(6, len(core)))


def x_llm_fields(event, text):
    """AI の予定の項目を本文と照らし、本文にない値を空にする。(項目, 空にした項目の名前のリスト) を返す。"""
    dropped = []
    times = {}
    for key, field in (("OPEN", "open"), ("START", "start"), ("END", "end")):
        value = re.sub(r"^0(?=\d:)", "", (event.get(field) or "").strip())
        if value and x_time_in_text(value, text):
            times[key] = value
        elif value:
            dropped.append(f"{field} {value}")
    note, part_members = ai_parts(event.get("parts") or [], text)
    if len(event.get("parts") or []) and not note:
        dropped.append("parts")
    venue, station = (event.get(k, "").strip() for k in ("venue", "station"))
    if venue and normalize(venue) not in normalize(text):
        dropped.append(f"venue {venue}")
        venue = ""
    if station and normalize(station) not in normalize(text):
        dropped.append(f"station {station}")
        station = ""
    media = event.get("media", "") if event.get("media", "") in MEDIA_WORDS else ""
    flat = text.replace(" ", "")
    names = [m for m in ai_members(event["members"] + part_members) if m in flat]
    if len(names) < len(set(ai_members(event["members"] + part_members))):
        dropped.append("members（本文にない名前）")
    members = "、".join(names) if 0 < len(names) < len(MEMBERS) else GROUP
    return {"times": times, "time_note": note, "venue": venue, "station": station, "media": media,
            "members": members}, dropped


def x_release_reject(event, text, posted):
    """雑誌などの発売日を公開しない理由を返す。場所がないので当日の告知（「本日発売」「発売スタート」）も載せる。"""
    day = x_llm_day(event, text, posted)
    if day is None:
        return "日付が決まらない"
    if not posted.date() <= day <= posted.date() + timedelta(days=366):
        return "日付が範囲外"
    if not event["title"] or normalize(event["title"]) not in normalize(text):
        return "予定名が本文にない"
    if any(event[k] for k in ("start", "end", "station", "venue", "media")):
        return "発売日に時刻・会場がある"
    names = [full for full, _, _ in MEMBERS]
    if not all(m in names and m in text.replace(" ", "") for m in event["members"]):
        return "メンバーが本文にない"
    return None


def x_llm_candidates(tweet, provider, key, tokens):
    """投稿を LLM で読み、検証を通った予定を extract_x_candidates と同じ形で返す。"""
    text = "\n".join(x_lines(tweet))
    posted = x_posted(tweet)
    result, usage = x_llm_read(text, provider, key)
    tokens[:] = [t + u for t, u in zip(tokens, usage)]
    if not result["is_schedule"]:
        return []
    found = []
    for event in result["events"]:
        reason = x_llm_reject(event, text, posted)
        if reason:
            print(f"  ! AI 読み取りを不採用（{reason}）: {event['title']} {tweet['id']}")
            continue
        common = x_common(tweet)
        if event.get("release"):
            # 発売日は、お知らせ記事の CD の発売日と同じ「『作品名』発売」の形にする（is_release で発売日の行とわかる）
            members = "、".join(event["members"]) if 0 < len(event["members"]) < len(MEMBERS) else GROUP
            found.append({**common, "members": members, "names": [event["title"]], "date": x_llm_day(event, text, posted),
                          "title": f"『{event['title']}』発売", "venue": "", "times": {}, "time_note": "",
                          "today": event["when"] == "today", "sure": True, "media": "", "station": "",
                          "release": True, "ai": True})
            continue
        # 投稿全体のメンバーと『』の名前は別の予定のものを含むので、この予定の分だけにする（メンバーは x_llm_fields）
        fields, dropped = x_llm_fields(event, text)
        if dropped:
            print(f"  ・ AI の値が本文にないため空にした: {' / '.join(dropped)}  {event['title']} {tweet['id']}")
        # 『』の名前が 1 つだけなら、どの予定にも使う（「『A World in Our Colors』リリースイベント」の告知の「個別握手会」を、
        # 公式の「…リリース記念個別特典イベント」と結び付ける。ルールの読み取りと同じ）。2 つ以上なら予定名と同じものだけ
        names = (common["names"] if len(common["names"]) == 1
                 else [n for n in common["names"] if normalize(n) == normalize(event["title"])])
        media = "" if fields["venue"] else fields["media"]
        found.append({**common, **fields, "names": names, "date": x_llm_day(event, text, posted),
                      "title": event["title"].strip(), "today": event["when"] == "today", "sure": True, "media": media,
                      "station": fields["station"] if media else "", "ai": True})
    found = AiEvents(found)
    found.returned = len(result["events"])
    return found


class AiEvents(list):
    """x_llm_candidates の結果。returned は AI が返した予定の数（検証で外す前）。"""
    returned = 0


# ---- 公式 X の変更・中止の告知の AI 読み取り（書き方が決まっていない告知。使うかどうかはコードで判定する） ----

# この語を含む投稿だけ AI に渡す（1 行目が決まった形の中止・欠席は x_notice のルールで読む）
X_CHANGE_WORDS_RE = re.compile(r"変更|中止|欠席|延期|見合わせ|振替|お休み|繰り上げ|繰り下げ")
# 根拠の一文にこの語があれば注意書き（「中止となる場合があります」「予定通り開催」「変更はございません」）とみなす
X_CHANGE_CAUTION_RE = re.compile(r"場合|可能性|予定通り|変更(?:は|が)?(?:ござい|ありま)せん|変更なく")
# 種類ごとに、根拠の一文に必要な語
X_CHANGE_TYPE_WORDS = {"change": r"変更|繰り上げ|繰り下げ", "cancel": r"中止|見合わせ", "partial_cancel": r"中止|見合わせ",
                       "absent": r"欠席|お休み", "postpone": r"延期"}
X_CHANGE_FIELDS = ("open", "start", "end", "time_note", "venue")
X_CHANGE_FIELD_LABELS = {"open": "時刻", "start": "時刻", "end": "時刻", "time_note": "時刻", "venue": "会場"}
X_PART_LABEL_RE = re.compile(r"第?([1-9一二三四五])部|([①-⑨])")  # 時間の注記の部の番号
FULLWIDTH_DIGITS = str.maketrans("１２３４５６７８９", "123456789")
X_CHANGE_DAYS = (1, 120)  # AI に渡す予定の一覧: 投稿日の前日から 120 日後まで

X_CHANGE_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の公式 X の投稿が、すでに発表されている予定の変更・中止・延期・欠席の告知かどうかを判断する係です。
投稿に書かれた事実だけを返してください。推測で補わないでください。

- type は次のどれかです。
  - change: 開場・開演・終了の時刻、出演時間、会場が変わった
  - cancel: 予定全体の中止、出演の見合わせ
  - partial_cancel: ミニライブだけ中止など、予定の一部の中止
  - absent: メンバーの欠席・お休み
  - postpone: 延期
  - caution: 「中止となる場合があります」「予定通り開催します」「変更はございません」のような注意書きや案内
  - other: それ以外。新しい予定の告知、販売・受付・チケット・グッズ・特典・物販の変更もここに入れます
- event は、下の「予定の一覧」のうち告知の対象の予定の番号です。分からなければ -1 にします。
- when は tomorrow（「明日」など）、today（「本日」など）、date（日付が書かれている）、unknown（分からない）のどれかです。
- date_text は when が date のとき、投稿に書かれた対象の予定の日付の表記をそのまま入れます。それ以外は空にします。
- part は partial_cancel のとき、中止になる内容（例: ミニライブ）を投稿の表記のまま入れます。それ以外は空にします。
- changes は type が change のとき、変わった項目ごとに field と変更後の値 after を入れます。field は open（開場）、start（開演・出演開始）、end（終了）、venue（会場）、time_note（部ごとの時間やタイムテーブルなど、ほかに当てはまらない時間）です。時刻は HH:MM にします。変わっていない項目は入れません。
- 予定の一覧の時刻が「1部 … ／ 2部 …」のように部ごとに書かれた予定は、一部の部だけが変わったときも open・start・end ではなく time_note を変えます。time_note の after には、変わらない部も一覧の書き方のまま残した、変更後の時間の全体を入れます。
- members は type が absent のとき、欠席するメンバーのフルネームの配列です。それ以外は空にします。
- evidence は、変更・中止・延期・欠席が書かれた一文を投稿からそのまま抜き出します。"""

X_CHANGE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["type", "event", "when", "date_text", "part", "changes", "members", "evidence"],
    "properties": {
        "type": {"type": "string",
                 "enum": ["change", "cancel", "partial_cancel", "absent", "postpone", "caution", "other"]},
        "event": {"type": "integer"},
        "when": {"type": "string", "enum": ["tomorrow", "today", "date", "unknown"]},
        "date_text": {"type": "string"},
        "part": {"type": "string"},
        "changes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["field", "after"],
            "properties": {"field": {"type": "string", "enum": list(X_CHANGE_FIELDS)}, "after": {"type": "string"}}}},
        "members": {"type": "array", "items": {"type": "string"}},
        "evidence": {"type": "string"},
    }}


def x_change_events(rows, posted):
    """AI に渡す予定の一覧（投稿日の前後の、誕生日以外の予定）。"""
    first = (posted.date() - timedelta(days=X_CHANGE_DAYS[0])).isoformat()
    last = (posted.date() + timedelta(days=X_CHANGE_DAYS[1])).isoformat()
    events = [r for r in rows if first <= r["date"] <= last and r["category"] != CATEGORY_LABELS["birth"]]
    return sorted(events, key=lambda r: (r["date"], r["title"]))


def x_change_prompt(text, posted, events):
    lines = [f"投稿日時: {posted:%Y-%m-%d %H:%M}（日本時間）", "", "投稿:", text, "", "予定の一覧:"]
    for i, r in enumerate(events):
        weekday = "月火水木金土日"[date.fromisoformat(r["date"]).weekday()]
        lines.append(f"[{i}] {r['date']}({weekday}) {' '.join(r['title'].split())} | 会場: {r['venue'] or '未定'}"
                     f" | 時刻: {time_label(r) or '未定'}"
                     + (" | 部ごとの時間あり（時刻の変更は time_note で返す）" if len(part_labels(r["time_note"])) >= 2 else ""))
    return "\n".join(lines)


def x_change_value(field, value):
    """時刻は「9:30」の形にそろえる（他の予定と同じ）。"""
    value = " ".join(value.split())
    return re.sub(r"^0(?=\d:)", "", value) if field in ("open", "start", "end") else value


def x_change_reject(result, text, posted, events):
    """AI の読み取りを使わない理由を返す。使ってよければ None。"""
    kind = result["type"]
    if kind not in X_CHANGE_TYPE_WORDS:
        return "注意書き" if kind == "caution" else "変更・中止の告知ではない"
    evidence = result["evidence"]
    if not evidence or normalize(evidence) not in normalize(text):
        return "根拠が本文にない"
    if X_CHANGE_CAUTION_RE.search(evidence) or not re.search(X_CHANGE_TYPE_WORDS[kind], evidence):
        return "根拠が告知の文ではない"
    day = x_llm_day(result, text, posted)
    i = result["event"]
    if not 0 <= i < len(events):
        same_day = [k for k, r in enumerate(events) if day and r["date"] == day.isoformat()]
        if len(same_day) != 1:
            return "予定が決まらない"
        result["event"] = i = same_day[0]
    event = events[i]
    if event["date"] < posted.date().isoformat():
        return "終わった予定"
    if day and day.isoformat() != event["date"]:
        return "日付が予定と違う"
    named = (shares_phrase(event["title"], text, X_NOTICE_NAME_MIN)
             or (event["venue"] and not TBD_VENUE_RE.search(event["venue"])
                 and normalize(event["venue"]) in normalize(text)))
    if not day and not named:
        return "予定名・会場・日付が本文にない"
    if kind == "change":
        if not result["changes"]:
            return "変更の内容がない"
        for c in result["changes"]:
            after = c["after"]
            if c["field"] not in X_CHANGE_FIELDS or not after:
                return "変更の項目が不正"
            if c["field"] in ("open", "start", "end") and not (
                    re.fullmatch(r"\d{1,2}:\d{2}", after) and x_time_in_text(after, text)):
                return "変更後の時刻が本文にない"
            if c["field"] == "venue" and normalize(after) not in normalize(text):
                return "変更後の会場が本文にない"
            if c["field"] == "time_note" and (len(after) > len(event["time_note"]) + 80 or not all(
                    x_time_in_text(t, text) or x_time_in_text(t, event["time_note"])  # 変わらない部の時間は予定のまま
                    for t in re.findall(r"\d{1,2}:\d{2}", after.replace("：", ":")))):
                return "変更後の時間が本文にない"
    if kind == "absent":
        names = [full for full, _, _ in MEMBERS]
        if not result["members"] or not all(m in names and m in text.replace(" ", "") for m in result["members"]):
            return "メンバーが本文にない"
    if kind == "partial_cancel" and (not result["part"] or normalize(result["part"]) not in normalize(text)):
        return "中止の内容が本文にない"
    return None


def part_labels(text):
    """時間の注記に書かれた部の番号（「1部」「第１部」「第一部」「①」→ "1"）。"""
    labels = set()
    for num, circled in X_PART_LABEL_RE.findall(text.translate(FULLWIDTH_DIGITS)):
        if circled:
            labels.add(str(ord(circled) - ord("①") + 1))
        else:
            labels.add(str("一二三四五".index(num) + 1) if num in "一二三四五" else num)
    return labels


def split_parts(note):
    """時間の注記を「 ／ 」で区切った部分。"""
    return [seg.strip() for seg in re.split(r"\s*／\s*", note) if seg.strip()]


def part_of(seg):
    """区切った部分の部の番号。部の番号がないか 2 つ以上あれば None。"""
    labels = part_labels(seg)
    return next(iter(labels)) if len(labels) == 1 else None


def restore_unchanged_parts(before, after, text):
    """変更後の時間の注記のうち、投稿に時刻が書かれていない部（「2部 現状予定通り」など）と、消えた部を、
    変更前の書き方に戻す。AI は変わらない部を書き換えたり落としたりすることがあるため。"""
    old = {part_of(seg): seg for seg in split_parts(before) if part_of(seg)}
    if len(old) < 2:
        return after
    segs = []
    for seg in split_parts(after):
        p = part_of(seg)
        times = re.findall(r"\d{1,2}:\d{2}", seg.replace("：", ":"))
        if p in old and not any(x_time_in_text(t, text) for t in times):
            seg = old[p]
        segs.append(seg)
    seen = {part_of(seg) for seg in segs}
    missing = [seg for p, seg in old.items() if p not in seen]
    if missing:  # 消えた部を足し、部の番号の順に並べる（番号のない部分は直前の部の後ろのまま）
        keys, key = [], 0
        for seg in segs + missing:
            key = int(part_of(seg) or key)
            keys.append(key)
        segs = [seg for _, seg in sorted(zip(keys, segs + missing), key=lambda x: x[0])]
    return " ／ ".join(segs)


def edit_part_times(seg, values):
    """部の時間の書き方を残したまま、開演（括弧の外の最初の時刻）・終了（括弧の外の 2 つ目の時刻）・
    開場（括弧の中の時刻。「優先エリア入場」など）を書き換える。書き換える場所がなければ None。"""
    mask = re.sub(r"[（(][^）)]*[）)]", lambda m: "\0" * len(m.group()), seg)
    times = list(re.finditer(r"\d{1,2}[:：]\d{2}", seg))
    main = [m for m in times if mask[m.start()] != "\0"]
    inner = [m for m in times if mask[m.start()] == "\0"]
    edits = []
    if "start" in values:
        if not main:
            return None
        edits.append((*main[0].span(), values["start"]))
    if "end" in values:
        if len(main) >= 2:
            edits.append((*main[1].span(), values["end"]))
        elif main:
            edits.append((main[0].end(), main[0].end(), f"〜{values['end']}"))
        else:
            return None
    if "open" in values:
        if not inner:
            return None
        edits.append((*inner[0].span(), values["open"]))
    for start, end, value in sorted(edits, reverse=True):
        seg = seg[:start] + value + seg[end:]
    return seg


def x_change_part_times(event, merged, text):
    """部ごとの時間がある予定で、AI が一部の部の時刻を開場・開演・終了として返したら、
    投稿に書かれた部（1 つだけのとき）の時間の注記を書き換える形に直す。直せなければそのまま返す。"""
    fields = [f for f in ("open", "start", "end") if f in merged]
    parts = part_labels(event["time_note"])
    if len(parts) < 2 or not fields:
        return merged
    rest = {f: v for f, v in merged.items() if f not in fields}
    if "time_note" in merged:
        return rest  # 時間の注記の全体も返していれば、そちらを使う
    target = part_labels(text) & parts
    if len(target) != 1:
        return merged
    segs = split_parts(event["time_note"])
    i = next((k for k, seg in enumerate(segs) if part_of(seg) in target), None)
    seg = edit_part_times(segs[i], {f: merged[f] for f in fields}) if i is not None else None
    if seg is None:
        return merged
    segs[i] = seg
    return {**rest, "time_note": " ／ ".join(segs)}


def x_change_drops_parts(event, field, after, post_id):
    """部ごとの時間が書かれた予定で、変更を書き込むと部の時間が崩れるなら True（その変更は反映しない）。
    time_note の変更で今ある部が消えるとき（変わった部だけを返した読み取り）と、
    一部の部の時刻を予定全体の開場・開演・終了として返した読み取りが当たる。"""
    parts = part_labels(event["time_note"])
    if field == "time_note":
        lost = parts - part_labels(after)
        if not lost:
            return False
        reason = f"{'・'.join(sorted(lost))}部の時間が消える"
    elif field in ("open", "start", "end") and len(parts) >= 2:
        reason = "部ごとの時間がある予定の開場・開演・終了"
    else:
        return False
    print(f"  ! 変更の告知を反映しません（{reason}）: {event['date']} {event['title']} {field} → {after}  {post_id}")
    return True


def x_change_read(tweet, rows, provider, key, tokens):
    """投稿を AI で読み、検証を通った変更・中止・延期・欠席の告知を x_notice と同じ形で返す（なければ None）。
    変更前の値は AI ではなく、読んだ時点の予定の値を記録する（公式カレンダーが追いついたかの判断に使う）。"""
    text = "\n".join(x_lines(tweet))
    posted = x_posted(tweet)
    events = x_change_events(rows, posted)
    result, usage = x_llm_read(x_change_prompt(text, posted, events), provider, key,
                               X_CHANGE_INSTRUCTION, X_CHANGE_SCHEMA, "x_change")
    tokens[:] = [t + u for t, u in zip(tokens, usage)]
    reason = x_change_reject(result, text, posted, events)
    if reason:
        if result["type"] not in ("caution", "other"):
            print(f"  ! 変更・中止の AI 読み取りを不採用（{reason}）: {result['type']} {tweet['id']}")
        return None
    event, kind = events[result["event"]], result["type"]
    status = {"partial_cancel": "partial", "postpone": "postpone"}.get(kind, kind)
    members = [m for m in result["members"]] if kind == "absent" else []
    # 同じ項目の変更（出演と物販の時間など）は 1 つにつなぎ、読んだ時点の予定と同じ値（変わっていない項目）は捨てる
    merged = {}
    for c in result["changes"] if kind == "change" else []:
        value = x_change_value(c["field"], c["after"])
        merged[c["field"]] = f"{merged[c['field']]} ／ {value}" if c["field"] == "time_note" and c["field"] in merged else value
    merged = x_change_part_times(event, merged, text)
    if "time_note" in merged:
        merged["time_note"] = restore_unchanged_parts(event["time_note"], merged["time_note"], text)
    changes = [{"field": f, "before": event[f], "after": v} for f, v in merged.items()
               if normalize(v) != normalize(event[f])]
    if any(x_change_drops_parts(event, c["field"], c["after"], tweet["id"]) for c in changes):
        return None  # 一部だけ反映すると、残りの項目と食い違う
    if kind == "change" and not changes:
        print(f"  変更の告知ですが、予定はすでに告知どおりです: {event['date']} {event['title']}  {tweet['id']}")
        return None
    label = {"cancel": "中止", "postpone": "延期", "partial": f"{result['part']}中止",
             "absent": "・".join(last for full, last, _ in MEMBERS if full in members) + "欠席",
             "change": "・".join(dict.fromkeys(X_CHANGE_FIELD_LABELS[c["field"]] for c in changes)) + "変更"}[status]
    return {"date": event["date"], "status": status, "label": label, "names": [], "members": members,
            "substitutes": [], "changes": changes,
            "target": {"date": event["date"], "title": event["title"], "url": event["url"]},
            "url": f"https://x.com/takanenofficial/status/{tweet['id']}", "post_id": tweet["id"],
            "posted": posted.isoformat(timespec="minutes"), "ai": True}


# ---- 公式サイトの AI 読み取り（お知らせ記事の予定・申込・締切、イベントページの時刻・出演・会場） ----
# 読み取りは AI を主にする（2026-12 に過去 1 年分で評価して決めた。docs/notes.md「読み取りを AI 主体にした件」）。
# 新しい書き方の記事のためにルールを足さない。ルールは、AI が使えない記事・ページの予備と、比べるための記録に使う。

POST_AI_PATH = "post_ai.json"  # 記事ごとの読み取り結果（AI の返事そのまま。本文が変わらなければ読み直さない）
PAGE_AI_PATH = "page_ai.json"  # イベントページごとの読み取り結果
POST_AI_MAX_CALLS = 120  # 1 回の実行で記事を読む上限（予定と申込・締切で 2 回ずつ）
PAGE_AI_MAX_CALLS = 60  # 1 回の実行でイベントページを読む上限
READ_COMPARE_PATH = (os.environ.get("READ_COMPARE_PATH")
                     or os.path.expanduser("~/.local/state/takaneko-fan/read_compare.jsonl"))
OFFICIAL_MEMBER_NAMES = "、".join(full for full, _, _ in MEMBERS)

_MEMBERS_RULE = f"""- members はその予定に出るメンバーのフルネームの配列です（{OFFICIAL_MEMBER_NAMES}）。メンバー全員が出る場合、出演が書かれていない場合、
  「（メンバー名）と週替わりメンバー」のように一部のメンバーしか分からない場合は空にします。
  部ごとにメンバーが書かれていれば、members は全部の部のメンバーを合わせたものにします。"""

ARTICLE_EVENT_INSTRUCTION = f"""あなたはアイドルグループ「高嶺のなでしこ」の公式サイトのお知らせ記事から、出演・開催の予定を取り出す係です。
記事に書かれた事実だけを返してください。推測で補わないでください。最初の行に記事の公開日、次に記事のタイトル、その後に本文を渡します。

- 予定とは、これから行われるライブ・イベント・特典会・撮影会・お話し会・サイン会・放送・配信・出演と、CD などの発売日です。
- チケットや特典会の販売・受付・抽選・締切、グッズの通信販売、お礼や報告、返金のお知らせは予定ではありません。
- 店舗でのパネル展・展示・映像の放映、サイン入りレシートやポスターなどの特典の配布など、メンバーが出ない店頭の企画は予定ではありません。
- 同じ日・同じ会場（オンラインなら同じサービス）で行う催しは、1 つの予定にまとめます。1 部・2 部や時間帯ごとに出演メンバーが替わる、
  時間帯が離れている、ライブとその後の特典会、「個別2ショット撮影会」と「個別TikTok撮影会」のように種目が違う、といった場合も
  1 つの予定にし、parts に部ごとの時間とメンバーを入れます。title は記事のタイトルにある催し全体の名前にします。
  日付か会場が違えば別の予定にします。放送・配信の番組は、番組ごとに別の予定にします。
- title は記事の表記のまま、催し・番組の名前を抜き出します。記事のタイトルの「開催決定」「のお知らせ」「✿」や、
  「2次受付のご案内」のような申込の案内は含めません。『』や絵文字は含めません。
- 発売日は、作品が発売される日だけを 1 件にし、title は「『作品名』発売」、会場とメンバーは空にします。
- date は YYYY-MM-DD。年が書かれていなければ、記事の公開日以降で最も近い日とします。
- open・start・end は HH:MM（開場・開演・終演または終了）。書かれていなければ空にします。部ごとに時間が違うときは空にし、parts に入れます。
{_PARTS_RULE.format(src="記事")}
- venue はイベントの会場、station は放送局や配信サービスの名前です。書かれていなければ空にします。
- media はラジオ、テレビ、配信のどれかです。会場で行うイベントを配信する場合は空にします。
- オンラインのお話し会・サイン会・特典会など、メンバーと参加者が個別にやりとりする催しは配信ではありません。
  venue にそのサービス名（SPACE MAKE など）を入れ、media と station は空にします。
{_MEMBERS_RULE}
- 記事の公開日より前の日付の予定は入れません。予定がなければ events を空にします。"""

ARTICLE_EVENT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["events"],
    "properties": {"events": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["title", "date", "open", "start", "end", "parts", "venue", "station", "media", "members"],
        "properties": {
            **{k: {"type": "string"} for k in ("title", "date", "open", "start", "end", "venue", "station")},
            "parts": _PARTS_SCHEMA,
            "media": {"type": "string", "enum": ["", *MEDIA_WORDS]},
            "members": {"type": "array", "items": {"type": "string"}},
        }}}},
}

ARTICLE_DEADLINE_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の公式サイトのお知らせ記事から、申込・締切（チケットや特典会の受付、抽選、
先着販売、追加販売、グッズの通信販売の期間など）を読み取る係です。記事に書かれた日時だけを使い、推測しないでください。
最初の行に記事の公開日、次に記事のタイトル、その後に本文を渡します。

- kind は「受付開始」「受付締切」「当落発表」「入金締切」「一般発売」「発券開始」のどれか。期間（「11/9 21:00〜12/9 23:59」）は受付開始と受付締切の 2 つにする。
  「〜11/23 23:59」のように終わりだけなら受付締切だけ。開始の日時が書かれていないものは入れない。
  一般発売は「一般発売」「一般販売」と書かれているときだけ。「販売開始」「発売開始」などは受付開始にする。
  一般発売の期間も、始まりを一般発売、終わりを受付締切にする。
  発券開始は、チケット・参加券の発券（引き取り・分配・表示）の開始の日時が書かれているときだけ。detail は「チケット」か「参加券」。
- 1 次受付・2 次受付、メンバーごとの販売開始のように、区分ごとに日時が違うものは区分ごとに分ける。
- 支払い方法（銀行振込・クレジットカード・楽天ペイなど）ごとの申込の締切は入れない。入金の締切は入金締切として入れる。
- date は YYYY-MM-DD（年が書かれていなければ記事の公開日から決める）、time は HH:MM（なければ空）。
- event はイベント名（『』は付けない。グループ名は付けない）、held はイベントの開催日 YYYY-MM-DD（分からなければ空）。
- detail は受付の区分を短く（「抽選」「先着」「1次受付」「プラチナ会員先行」「城月菜央」「グッズ受注販売」など）。
- note は記事の中の日時の書き方をそのまま短く書き写す（例「11/9(月)21:00~12/9(水)23:59」）。
- 会場での当日販売・物販、会場で当日に行う抽選会・特典会の受付、イベントの開場・開演、CD や雑誌の発売日、配信中の販売は入れない。なければ空の配列。"""

EVENT_PAGE_INSTRUCTION = f"""あなたはアイドルグループ「高嶺のなでしこ」の公式サイトのカレンダーの予定のページから、時刻・出演メンバー・会場を読む係です。
ページに書かれた事実だけを返してください。推測で補わないでください。最初の行に予定の日付と予定名、その後にページの本文を渡します。

- open・start・end は、その日付の催しの開場・開演・終演（終了）の HH:MM です。書かれていなければ空にします。
  他の団体の主催で出演者が複数いる催しでも、催しの開場・開演・終演を入れます（高嶺のなでしこの出演時間ではありません）。
  部ごとに時間が違うときは open・start・end を空にし、parts に入れます。
{_PARTS_RULE.format(src="ページ")}
- 販売・受付・入場の締切の時刻は入れません。
{_MEMBERS_RULE}
- venue は会場の名前です（住所は含めません）。書かれていなければ空にします。オンラインで行う場合は、そのサービス名にします。"""

EVENT_PAGE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["open", "start", "end", "parts", "venue", "members"],
    "properties": {
        **{k: {"type": "string"} for k in ("open", "start", "end", "venue")},
        "parts": _PARTS_SCHEMA,
        "members": {"type": "array", "items": {"type": "string"}},
    },
}


class OfficialReader:
    """公式サイトの記事・ページを AI で読み、結果を保存する。本文と指示文が前回と同じなら保存した結果を使う。
    キーがないとき・上限を超えたとき・失敗したときは None を返す（呼ぶ側はルールの結果を使う）。"""

    def __init__(self, provider=None, key=None, post_path=POST_AI_PATH, page_path=PAGE_AI_PATH):
        if provider is None:
            provider, key, _ = memo_provider()
        self.provider, self.key = provider, key
        self.model = MEMO_MODELS.get(provider, "")
        self.paths = {"post": post_path, "page": page_path}
        self.saved, self.kept = {}, {"post": {}, "page": {}}
        for kind, path in self.paths.items():
            try:
                with open(path, encoding="utf-8") as f:
                    self.saved[kind] = json.load(f)
            except FileNotFoundError:
                self.saved[kind] = {}
        self.calls = {"post": 0, "page": 0}
        self.limits = {"post": POST_AI_MAX_CALLS, "page": PAGE_AI_MAX_CALLS}
        self.tokens = [0, 0]
        self.compare = []  # ルールと食い違った項目（READ_COMPARE_PATH に残す）

    def read(self, kind, ident, text, instruction, schema, name):
        # 本文と指示文が同じなら使い回す。AI のモデルを変えたときだけ読み直す（キーがない環境では保存した結果を使う）
        digest = hashlib.sha1(f"{instruction}|{text}".encode()).hexdigest()
        entry = self.saved[kind].get(ident)
        if not (entry and entry["hash"] == digest and (not self.key or entry.get("model") == self.model)):
            entry = None
            if self.key and self.calls[kind] < self.limits[kind]:
                try:
                    result, usage = x_llm_read(text, self.provider, self.key, instruction, schema, name)
                    entry = {"hash": digest, "model": self.model, "result": result}
                    self.calls[kind] += 1
                    self.tokens = [t + u for t, u in zip(self.tokens, usage)]
                except Exception as e:  # noqa: BLE001 — 1 件の失敗で全体を止めない。次回読み直す
                    print(f"  ! AI の読み取り失敗: {ident} ({e})")
        if entry:
            self.kept[kind][ident] = entry
            return entry["result"]
        return None

    def post_events(self, post):
        return self.read("post", f"events|{post['link']}", official_post_text(post),
                         ARTICLE_EVENT_INSTRUCTION, ARTICLE_EVENT_SCHEMA, "article_events")

    def post_deadlines(self, post):
        return self.read("post", f"deadlines|{post['link']}", official_post_text(post),
                         ARTICLE_DEADLINE_INSTRUCTION, X_DEADLINE_SCHEMA, "article_deadlines")

    def page(self, ev, detail):
        return self.read("page", f"{ev['url']}#{ev['start'][:10]}", official_page_text(ev, detail),
                         EVENT_PAGE_INSTRUCTION, EVENT_PAGE_SCHEMA, "event_page")

    def note(self, where, field, rule, ai):
        """ルールと AI の値が食い違ったことを記録する（AI の値を採る）。"""
        if rule and rule != ai:
            self.compare.append({"where": where, "field": field, "rule": rule, "ai": ai})

    def save(self, now=None):
        """今回使った結果だけを残して保存し、費用と食い違いの件数を出す。"""
        for kind, path in self.paths.items():
            text = json.dumps(self.kept[kind], ensure_ascii=False, indent=1, sort_keys=True) + "\n"
            try:
                with open(path, encoding="utf-8") as f:
                    if f.read() == text:
                        continue
            except FileNotFoundError:
                pass
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        # 毎回の更新で同じ食い違いが出るので、前に記録したもの（場所・項目・両方の値が同じ）は足さない
        recorded = recorded_compares() if self.compare else set()
        new = [c for c in self.compare if compare_key(c) not in recorded]
        if new:
            try:
                os.makedirs(os.path.dirname(READ_COMPARE_PATH), exist_ok=True)
                stamp = (now or datetime.now(JST)).isoformat(timespec="minutes")
                with open(READ_COMPARE_PATH, "a", encoding="utf-8") as f:
                    for c in new:
                        f.write(json.dumps({"at": stamp, **c}, ensure_ascii=False) + "\n")
            except OSError as e:
                print(f"  ! 食い違いの記録を書けません: {e}")
        print(f"公式サイトの AI 読み取り: 記事 {self.calls['post']} 回・ページ {self.calls['page']} 回"
              f"（入力 {self.tokens[0]:,} / 出力 {self.tokens[1]:,} トークン）、"
              f"ルールとの食い違い {len(self.compare)} 件（うち新しく記録 {len(new)} 件）")


def compare_key(c):
    return json.dumps([c["where"], c["field"], c["rule"], c["ai"]], ensure_ascii=False)


def recorded_compares(path=None):
    """READ_COMPARE_PATH に記録済みの食い違い（compare_key の集合）。"""
    keys = set()
    try:
        with open(path or READ_COMPARE_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    keys.add(compare_key(json.loads(line)))
                except (ValueError, KeyError):
                    continue  # 壊れた行は飛ばす
    except OSError:
        pass
    return keys


def official_post_text(post):
    title = html.unescape(re.sub(r"<[^>]+>", "", post["title"]["rendered"])).strip()
    return "\n".join([f"公開日: {post['date'][:10]}", title, *html_to_lines(post["content"]["rendered"])])


def official_page_text(ev, detail):
    head = f"日付: {ev['start'][:10]} 予定名: {html.unescape(ev['title']).strip()}"
    return "\n".join([head] + [f"[{k}]\n" + "\n".join(v) for k, v in detail.items()])


CIRCLED_RE = re.compile(r"[①-⑳]")


def nfkc_text(text):
    """NFKC にそろえる。ただし丸数字（「①11:30」）は、数字とつながって時刻が変わらないよう、そのまま残す。"""
    return "".join(ch if CIRCLED_RE.fullmatch(ch) else unicodedata.normalize("NFKC", ch) for ch in text)


def ai_members(names):
    """AI が返したメンバーを、今のメンバーだけに絞る（卒業したメンバーの名前は外す）。"""
    return [full for full, _, _ in MEMBERS if full in names]


def ai_parts(parts, text):
    """部ごとの時間を「1部 11:00-12:00 個別2ショット撮影会（城月・橋本）」の形にして「 ／ 」でつなぐ。
    本文に時刻のない部は外す。部ごとのメンバーは名字にする（全員なら付けない）。"""
    kept, members = [], []
    for p in parts:
        t = re.sub(r"\s+", " ", nfkc_text(p["time"])).strip()
        times = re.findall(r"(?<!\d)\d{1,2}:\d{2}", t)
        if not times or not all(x_time_in_text(re.sub(r"^0(?=\d:)", "", x), text) for x in times):
            continue
        names = ai_members(p["members"])
        members += names
        label = "・".join(last for full, last, _ in MEMBERS if full in names) if 0 < len(names) < len(MEMBERS) else ""
        # 部の番号と時刻を除いた残り（種目など）。同じメンバー・同じ種目の部が続けばまとめる
        kind = re.sub(r"^\S*\d{1,2}:\d{2}\S*", "", re.sub(r"[（(][^）)]*[）)]", "", t)).strip()
        kept.append((t, label, kind))
    out, i = [], 0
    while i < len(kept):
        j = i
        while j + 1 < len(kept) and kept[j + 1][1:] == kept[i][1:]:
            j += 1
        t, label, _ = kept[i]
        if label and j - i >= 2:  # 同じメンバーの部が 3 つ以上続く: 「①11:30~12:00〜⑧15:50~16:20（…）」
            t = f"{t}〜{kept[j][0]}"
        else:
            j = i
        out.append(t + (f"（{label}）" if label else ""))
        i = j + 1
    return " ／ ".join(out), members


def ai_time(value, text):
    value = re.sub(r"^0(?=\d:)", "", (value or "").strip())
    return value if value and x_time_in_text(value, text) else ""


def members_text(names):
    names = ai_members(names)
    return "、".join(names) if 0 < len(names) < len(MEMBERS) else GROUP


def official_event_reject(event, text, published):
    """記事から AI が読んだ予定を使わない理由。使ってよければ None。"""
    try:
        day = date.fromisoformat(event["date"])
    except ValueError:
        return "日付が読めない"
    if not published <= day <= published + timedelta(days=400):
        return "日付が範囲外"
    flat = re.sub(r"[^\S\n]+", "", unicodedata.normalize("NFKC", text))  # 改行は残す（前の行の数字とつながらないように）
    if not re.search(rf"(?<!\d){day.month}(?:月|/|\.){day.day}(?!\d)", flat):
        return "日付が本文にない"
    if not event["title"].strip() or not shares_phrase(event["title"], text, 6 if len(normalize(event["title"])) >= 6 else len(normalize(event["title"]))):
        return "予定名が本文にない"
    return None


def ai_post_rows(post, result, rule_rows, reader=None):
    """記事から AI が読んだ予定を行データにする。AI の値が空で、同じ日のルールの予定が 1 件だけなら、その値で埋める。"""
    published = date.fromisoformat(post["date"][:10])
    text = nfkc_text(official_post_text(post))
    lines = html_to_lines(post["content"]["rendered"])
    rows = []
    for e in result["events"]:
        reason = official_event_reject(e, text, published)
        if reason:
            print(f"  ! 記事の AI 読み取りを不採用（{reason}）: {e['date']} {e['title']} {post['link']}")
            continue
        d = date.fromisoformat(e["date"])
        note, part_members = ai_parts(e["parts"], text)
        venue = e["venue"].strip() if normalize(e["venue"]) and normalize(e["venue"]) in normalize(text) else ""
        station = e["station"].strip() if normalize(e["station"]) and normalize(e["station"]) in normalize(text) else ""
        media = "" if venue else e["media"]
        row = {
            "date": d.isoformat(), "weekday": "月火水木金土日"[d.weekday()],
            "open": ai_time(e["open"], text), "start": ai_time(e["start"], text), "end": ai_time(e["end"], text),
            "time_note": note, "title": e["title"].strip(), "category": POST_CATEGORY,
            "members": members_text(e["members"] + part_members), "venue": venue, "url": post["link"],
            # 記事のタイトル（どの予定にも付く語を除く）も名前にし、公式カレンダーの予定と結び付けやすくする
            "post_text": " ".join(lines), "names": [e["title"].strip(), event_phrase(post_event_title(post_title(post)))],
            "media": media, "read_ai": True,
            "station": station if media else "",
        }
        if any(row[k] for k in ("open", "start", "end")):
            row["time_note"] = ""
        whole = post_event_title(post_title(post))
        if media or row["title"].endswith("発売"):
            pass  # 番組と発売日は、番組名・「『作品名』発売」のまま
        elif shares_phrase(row["title"], whole, 8):
            row["title"] = whole  # 記事のタイトルとほぼ同じなら、記事のタイトル（今の予定名・ID と変わらないように）
        elif normalize(row["title"]) not in normalize(whole):
            # 月ごとのスケジュールの記事などの予定は、ルールと同じく「記事のタイトル：予定名」にする
            # （「個別特典会」だけでは、公式カレンダーの「リリース記念個別イベント」と結び付かないため）
            row["title"] = f"{whole}：{row['title']}"
        same = [r for r in rule_rows if r["date"] == row["date"]]
        if len(same) == 1 and len([x for x in result["events"] if x["date"] == e["date"]]) == 1:
            rule = same[0]
            for k in ("venue", "open", "start", "end"):
                if not row[k] and rule[k] and not (k != "venue" and row["time_note"]):
                    row[k] = rule[k]
            if reader:
                for k in ("venue", "start", "members"):
                    reader.note(f"記事 {row['date']} {post['link']}", k, rule[k], row[k])
        rows.append(row)
    return rows


def official_post_rows(posts, start, end, reader=None):
    """お知らせ記事の予定。AI で読めた記事は AI の予定、読めなかった記事はルールの予定を使う。"""
    rows, fallback = [], 0
    for p in posts:
        rule_rows = [post_item_to_row(it) for it in extract_post_items(p)]
        result = reader.post_events(p) if reader else None
        if result is None:
            fallback += bool(rule_rows)
            got = rule_rows
        else:
            got = ai_post_rows(p, result, rule_rows, reader)
            if result["events"] and not got:
                got = rule_rows  # AI の予定が検証で全部外れた
        rows += [r for r in got if start.isoformat() <= r["date"] < end.isoformat()]
    if reader and fallback:
        print(f"  記事の予定: AI で読めなかった {fallback} 件の記事はルールで読んだ")
    return rows


def ai_page_fields(ev, detail, result, rule, reader=None):
    """イベントページから AI が読んだ時刻・出演・会場で、ルールの値を置き換える（AI の値が空ならルールのまま）。"""
    text = nfkc_text(official_page_text(ev, detail))
    out = dict(rule)
    times = {k: ai_time(result[k], text) for k in ("open", "start", "end")}
    note, part_members = ai_parts(result["parts"], text)
    where = f"ページ {rule['date']} {rule['url']}"
    if any(times.values()):
        if reader:
            reader.note(where, "start", rule["start"], times["start"])
        out.update(times)
        out["time_note"] = ""
    elif note:
        if reader:
            reader.note(where, "time_note", rule["time_note"], note)
        out.update({"open": "", "start": "", "end": "", "time_note": note})
    members = ai_members(result["members"] + part_members)
    if members:
        value = members_text(members)
        if reader:
            reader.note(where, "members", rule["members"], value)
        out["members"] = value
    venue = result["venue"].strip()
    if venue and normalize(venue) in normalize(text):
        if reader:
            reader.note(where, "venue", rule["venue"], venue)
        out["venue"] = venue
    return out


def memo_provider():
    """(名前, API キー, 呼び出し関数)。キーがなければ (None, "", None)。"""
    if os.environ.get("OPENAI_API_KEY"):
        return "openai", os.environ["OPENAI_API_KEY"], call_openai
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini", os.environ["GEMINI_API_KEY"], call_gemini
    return None, "", None


MEMO_EMPTY_RE = re.compile(r"^(詳細は?)?(後日発表|未発表|未定|記載なし|不明|要確認)")
MEMO_NOTE_RE = re.compile(r"記載なし|記載がない|記載されていない|明記されていない")


def clean_memo(memo):
    """AI の出力を整える（改行をまとめ、公式サイトの URL と「後日発表」だけの項目を除く）。"""
    out = {}
    for k, _ in MEMO_FIELDS:
        v = re.sub(r"\s*\n\s*", "／", (memo.get(k) or "").strip())
        v = re.sub(r"[（(]?\s*https?://(www\.)?takanenonadeshiko\.jp\S*?\s*[)）]?(?=[／\s]|$)", "", v).strip(" ／")
        # 「／」区切りの一部が「記載なし」などの説明なら、その部分だけ除く
        v = "／".join(x for x in v.split("／") if not MEMO_NOTE_RE.search(x))
        # URL を除いた結果「詳細は主催者サイト（URL）で確認」だけが残ったものも除く
        out[k] = "" if MEMO_EMPTY_RE.match(v) or ("URL" in v and "http" not in v) else v
    return out


def memo_text(memo, x_items=(), x_changes=(), x_sources=(), perform_source=None):
    """参加メモの文章。公式 X で変わった値を置き換え、公式の案内の項目の後に「📣 公式 X の最新情報」を置き、
    根拠の投稿の URL（「🔗 公式 X: 11/14 URL ／ …」）と注意書きを付ける。
    x_sources は [{label, url}]（📣・変更の項目の「（11/14 の投稿）」の 11/14 が label）、perform_source は出演時間の根拠の投稿。"""
    memo = apply_x_changes(memo, x_changes)
    lines = [f"{label}: {memo[k]}" for k, label in MEMO_FIELDS if memo.get(k)]
    if x_items:
        lines.append(f"{MEMO_X_LABEL}: {'／'.join(x_items)}")
    if not lines:
        return ""
    # 出演時間の根拠が 📣 と同じ投稿なら「10/23・出演時間 URL」と 1 回にまとめる
    same = perform_source and perform_source["url"] in {s["url"] for s in x_sources}
    links = [f"{s['label']}{'・' + PERFORM_LINK_LABEL if same and s['url'] == perform_source['url'] else ''} {s['url']}"
             for s in x_sources]
    if perform_source and not same:
        links.append(f"{PERFORM_LINK_LABEL} {perform_source['label']} {perform_source['url']}")
    if links:
        lines.append(f"{MEMO_LINKS_LABEL}: {' ／ '.join(links)}")
    return "\n".join(lines + [MEMO_FOOTER_X if x_items or x_changes else MEMO_FOOTER])


def memo_links(memo):
    """参加メモの「🔗 公式 X」の行を {label: URL} にする（md と Web 版で投稿日をリンクにするため）。"""
    for line in memo.split("\n"):
        if line.startswith(MEMO_LINKS_LABEL + ": "):
            return {label.strip(): m[1] for m in re.findall(r"(.+?)\s(https://\S+)(?:\s／\s|$)", line[len(MEMO_LINKS_LABEL) + 2:])
                    for label in m[0].split("・")}
    return {}


def apply_x_changes(memo, changes):
    """公式 X で変わった値（{field, old, text, posted}）を参加メモの項目に反映する。
    old がそのまま見つからなければ、その項目の最後に注記する。"""
    memo = dict(memo)
    for c in changes:
        value, note = memo.get(c["field"], ""), f"（{c['posted']} の公式 X で変更）"
        if c["old"] and c["old"] in value:
            memo[c["field"]] = value.replace(c["old"], c["text"] + note, 1)
        else:
            memo[c["field"]] = "／".join(x for x in (value, f"※{c['posted']} の公式 X で変更: {c['text']}") if x)
    return memo


# 告知画像の読み取り（タイムテーブル・フライヤー・スケジュール一覧）。本文にこの言葉がある投稿の画像だけを読む
X_IMAGE_POST_RE = re.compile(r"タイムテーブル|タイテ|TIME ?TABLE|出演時間|出演情報|きょうのたかねこ|あしたのたかねこ|"
                             r"Schedule|スケジュール|リリイベ情報|物販|グッズ|会場案内|詳細は画像", re.I)
X_IMAGE_MAX_POSTS = 10  # 1 回の更新で画像を読む投稿の上限
X_IMAGE_MAX_PHOTOS = 4
X_IMAGE_VERSION = 4  # 読み取る項目・保存の形・採り方を変えたら上げる（前の版で読んだ画像を読み直す）
X_IMAGE_INSTRUCTION = """あなたはアイドルグループ「高嶺のなでしこ」の公式 X の告知画像を読む係です。投稿の本文と画像を渡します。
画像に書かれた文字だけを読み、推測しないでください。顔写真からメンバーを推測しないでください。

- perform: 対バン・フェスなど複数のグループが出るイベントのタイムテーブルに書かれた「高嶺のなでしこ」の出演時間（ステージに立つ時間）。
  date は YYYY-MM-DD（年が書かれていなければ投稿日から決める）、start と end は HH:MM。
  単独公演・リリースイベントのミニライブや特典会の時間、ほかのグループの出演時間、物販の時間、イベント全体の開場・開演は入れない。なければ空の配列。
- events: ラジオ・テレビ・配信・イベントの出演予定を並べたスケジュール一覧に書かれた、高嶺のなでしこの出演予定のうち、本文に書かれていないもの。
  date は YYYY-MM-DD、start と end は HH:MM（なければ空）、title は番組名・イベント名（「」は付けない）。
  station はラジオ・テレビ・配信の番組の放送局や配信元、venue はライブ・イベントの会場（どちらも、なければ空）。
  タイムテーブルのほかのグループの出演、同じイベントの部ごとの時間や特典会、イベントのフライヤーの開催日は入れない。なければ空の配列。
- notes: 画像にあり本文にない、参加する人に役立つ高嶺のなでしこに関する事実（物販・特典会の時間と場所、当日券、リストバンド交換、料金、注意など）。
  1 項目 80 字程度まで、5 項目まで。ほかのグループだけに関することや、写真の説明は書かない。なければ空の配列。"""
X_IMAGE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["perform", "events", "notes"],
    "properties": {
        "events": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["date", "start", "end", "station", "venue", "title"],
            "properties": {k: {"type": "string"} for k in ("date", "start", "end", "station", "venue", "title")}}},
        "perform": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["date", "start", "end"],
            "properties": {"date": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"}}}},
        "notes": {"type": "array", "items": {"type": "string"}}},
}


def x_image_read(tweet, key):
    """投稿の画像を AI で読む（OpenAI のみ）。({perform, notes}, (入力, 出力トークン)) を返す。"""
    content = [{"type": "text", "text": f"投稿日時: {x_posted(tweet):%Y-%m-%d %H:%M}\n本文:\n" + "\n".join(x_lines(tweet))}]
    for url in tweet["photos"][:X_IMAGE_MAX_PHOTOS]:
        with urllib.request.urlopen(f"{url}?name=medium", timeout=30) as res:
            data = base64.b64encode(res.read()).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}", "detail": "high"}})
    data = post_json(OPENAI_URL, {
        "model": MEMO_MODELS["openai"],
        "messages": [{"role": "system", "content": X_IMAGE_INSTRUCTION}, {"role": "user", "content": content}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "x_image", "strict": True, "schema": X_IMAGE_SCHEMA}},
        "reasoning_effort": "low",
    }, {"Authorization": f"Bearer {key}"})
    usage = data.get("usage", {})
    return json.loads(data["choices"][0]["message"]["content"]), (usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))


def clean_perform(items):
    out = set()
    for p in items:
        m = [re.fullmatch(r"(\d{1,2})[:：](\d{2})", (p.get(k) or "").strip()) for k in ("start", "end")]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.get("date", "")) and m[0]:
            out.add((p["date"], "%d:%s" % (int(m[0][1]), m[0][2]), "%d:%s" % (int(m[1][1]), m[1][2]) if m[1] else ""))
    return out


def clean_image_events(items):
    """画像から読んだ予定を整える。{(日付, 開始, 予定名の比較用): 予定} を返す。"""
    out = {}
    for e in items:
        title = unicodedata.normalize("NFKC", e.get("title", "")).strip()
        wrapped = re.fullmatch(r"[「『]([^「『」』]*)[」』]", title)  # 全体を囲むかっこだけ外す
        title = (wrapped.group(1) if wrapped else title).strip()
        start = re.fullmatch(r"(\d{1,2})[:：](\d{2})", e.get("start", "").strip())
        end = re.fullmatch(r"(\d{1,2})[:：](\d{2})", e.get("end", "").strip())
        if not (re.fullmatch(r"\d{4}-\d{2}-\d{2}", e.get("date", "")) and title):
            continue
        event = {"date": e["date"], "start": "%d:%s" % (int(start[1]), start[2]) if start else "",
                 "end": "%d:%s" % (int(end[1]), end[2]) if end else "", "station": e.get("station", "").strip(),
                 "venue": e.get("venue", "").strip(), "title": title}
        out[(event["date"], event["start"], normalize(title))] = event
    return out


def read_x_images(tweets, texts, provider, key):
    """告知らしい投稿の画像を 2 回読む。出演時間は 2 回とも同じだったものだけ採る（小さな文字の読み違いを除くため）。
    {投稿 ID: {perform: [[date, start, end]], notes: [...]}} と、使ったトークンを返す。"""
    found, tokens = {}, [0, 0]
    if provider != "openai" or not key:
        return found, tokens
    # まだ読んでいない投稿と、前の版（X_IMAGE_VERSION より古い読み方）で読んだ投稿を読む
    targets = [t for t in tweets if t.get("photos") and X_IMAGE_POST_RE.search(unicodedata.normalize("NFKC", "\n".join(x_lines(t))))
               and (texts or {}).get(t["id"], {}).get("image", {"v": 0}).get("v", 1) < X_IMAGE_VERSION][:X_IMAGE_MAX_POSTS]
    for t in targets:
        try:
            (a, ua), (b, ub) = x_image_read(t, key), x_image_read(t, key)
        except Exception as e:  # noqa: BLE001 — 画像は補助的な情報なので、失敗しても続ける（次の回は読み直さない）
            print(f"  ! 画像の読み取り失敗: {t['id']} ({e})")
            continue
        tokens = [tokens[0] + ua[0] + ub[0], tokens[1] + ua[1] + ub[1]]
        perform, other = clean_perform(a["perform"]), clean_perform(b["perform"])
        if perform != other:
            print(f"  ! 画像の出演時間が 2 回の読み取りで食い違うため採らない: {t['id']} {sorted(perform)} / {sorted(other)}")
        notes = [re.sub(r"\s+", " ", n).strip() for n in a["notes"][:5] if n.strip()]
        # 予定は、2 回の読み取りで同じイベント（same_image_event）と判断できたものだけ採り、内容は後（2 回目）の読み取りを使う。
        # 番組名の小さな文字は読むたびに違うことがあるが、正しいかどうかは決められないので、最後に読み取った情報にする
        events_a = list(clean_image_events(a.get("events", [])).values())
        events_b = list(clean_image_events(b.get("events", [])).values())
        events = [e for e in events_b if any(same_image_event(e, x) for x in events_a)]
        missing = [e for e in events_a + events_b if not any(same_image_event(e, x) for x in (events_b if e in events_a else events_a))]
        if missing:
            print(f"  ! 画像の予定が 2 回の読み取りで食い違う（日付・時刻など）ものは採らない: {t['id']} "
                  f"{sorted(e['date'] + ' ' + e['title'] for e in missing)}")
        found[t["id"]] = {"v": X_IMAGE_VERSION, "perform": sorted(perform & other), "events": events, "notes": notes}
        print(f"  画像を読み取り: {t['id']}（出演時間 {len(perform & other)} 件、予定 {len(events)} 件、情報 {len(notes)} 件）")
    return found, tokens


def load_x_texts(path=None):
    """保存した公式 X の投稿の本文（投稿 ID → {posted, text}）。記録がない環境では None。"""
    try:
        with open(path or X_TEXTS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_x_texts(tweets, today, path=None, images=None):
    """読んだ投稿の本文（と画像から読み取った情報）を、リポジトリの外の記録に足す（参加メモの材料。公開しない）。
    古いものは捨てる。前に読んだ画像の情報は残す。"""
    path = path or X_TEXTS_PATH
    texts = load_x_texts(path) or {}
    for t in tweets:
        image = (images or {}).get(t["id"]) or texts.get(t["id"], {}).get("image")
        texts[t["id"]] = {"posted": x_posted(t).isoformat(timespec="minutes"), "text": "\n".join(x_lines(t)).strip(),
                          **({"image": image} if image else {})}
    oldest = (today - timedelta(days=X_TEXTS_KEEP_DAYS)).isoformat()
    texts = {k: v for k, v in texts.items() if v["posted"][:10] >= oldest}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(texts, f, ensure_ascii=False, indent=1, sort_keys=True)


X_EVENT_WORDS_RE = re.compile(r"ミニライブ|特典会|握手|サイン会|撮影会|チェキ|開演|開場|START|OPEN|出演")


def x_post_dated(row, v):
    """投稿が予定の日付のものか（日付が書かれている、当日の「本日」・前日の「明日」、画像の出演時間の日付）。"""
    day, posted = date.fromisoformat(row["date"]), datetime.fromisoformat(v["posted"])
    if posted.date() > day:
        return False
    flat = unicodedata.normalize("NFKC", v["text"])
    return bool(re.search(rf"(?<!\d){day.month}\s*(?:月\s*|/){day.day}(?!\d)", flat)
                or posted.date() == day and re.search(r"本日|きょうの|このあと", flat)
                or posted.date() + timedelta(days=1 if posted.hour >= X_NIGHT_HOUR else 0) == day
                and re.search(r"明日|あしたの", flat)
                or any(p[0] == row["date"] for p in v.get("image", {}).get("perform", [])))


def row_key(row):
    return f"{row['date']}|{row.get('event_url', row['url'])}"


def link_x_posts(rows, today, provider=None, key=None, path=None, texts=None):
    """候補の予定（その日付のこれからの予定）が 2 件以上ある公式 X の投稿について、どの予定についての投稿かを AI で判断する。
    {投稿 ID: {予定のキー: その予定について書かれた部分}} を返す（判断していない投稿は含めない。x_related_posts はルールで結び付ける）。
    結果は投稿の本文と候補が変わらなければ使い回す。投稿の記録がない環境（手元など）では空。"""
    texts = load_x_texts() if texts is None else texts
    if texts is None:
        return {}
    if provider is None:
        provider, key, _ = memo_provider()
    path = path or X_LINKS_PATH
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except FileNotFoundError:
        cache = {}
    candidates = [r for r in rows if r["date"] >= today.isoformat() and memo_target(r)]
    judged, kept, calls, tokens = {}, {}, 0, [0, 0]
    for pid, v in sorted(texts.items(), key=lambda kv: kv[1]["posted"]):
        cands = [r for r in candidates if x_post_dated(r, v)]
        if len(cands) < 2:
            continue
        lines = [f"[{i}] {r['date']} {r['title']}（会場: {r['venue'] or '未定'}／時刻: {time_label(r) or '未定'}）"
                 for i, r in enumerate(cands)]
        notes = v.get("image", {}).get("notes", [])
        text = (f"投稿日時: {v['posted']}\n本文:\n{v['text']}" + ("\n［画像から読み取り］\n" + "\n".join(notes) if notes else "")
                + "\n\n候補の予定:\n" + "\n".join(lines))
        digest = hashlib.sha1(f"{X_LINK_VERSION}|{MEMO_MODELS.get(provider, '')}|{text}".encode()).hexdigest()
        entry = cache.get(pid)
        if not (entry and entry["hash"] == digest):
            if not key or calls >= X_LINK_MAX_CALLS:
                continue  # 判断できなければルールで結び付ける
            try:
                result, usage = x_llm_read(text, provider, key, X_LINK_INSTRUCTION, X_LINK_SCHEMA, "x_link")
            except Exception as e:  # noqa: BLE001 — 失敗したらルールで結び付ける（次の回に判断し直す）
                print(f"  ! 投稿と予定の結び付けの AI 判断に失敗: {pid} ({e})")
                continue
            calls += 1
            tokens = [tokens[0] + usage[0], tokens[1] + usage[1]]
            links = {row_key(cands[x["event"]]): x["part"].strip() for x in result["links"] if 0 <= x["event"] < len(cands)}
            entry = {"hash": digest, "links": links}
        kept[pid] = entry
        judged[pid] = entry["links"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(kept, f, ensure_ascii=False, indent=1, sort_keys=True)
    print(f"公式 X の投稿と予定の結び付け（AI）: {len(judged)} 件（今回判断 {calls} 件、"
          f"入力 {tokens[0]:,} / 出力 {tokens[1]:,} トークン）")
    return judged


def x_related_posts(row, texts, judged=None):
    """予定に関係する公式 X の投稿（日付が書かれているか当日・前日の投稿で、予定名か会場が本文にあるもの。古い順）。
    店舗のキャンペーンだけの投稿（イベントの言葉がない）は、同じ店で開くイベントの投稿として扱わない。
    judged（link_x_posts の結果）にある投稿は、AI の判断に従い、その予定について書かれた部分を本文の後に付ける。"""
    day = date.fromisoformat(row["date"])
    name = normalize(event_phrase(row["title"]))
    venue = "" if TBD_VENUE_RE.search(row["venue"]) else normalize(re.split(r"[（(〒]", row["venue"])[0])
    found = []
    for pid, v in (texts or {}).items():
        text, posted = v["text"], datetime.fromisoformat(v["posted"])
        if posted.date() > day:
            continue
        notes = v.get("image", {}).get("notes", [])
        full = text + ("\n［画像から読み取り］\n" + "\n".join(notes) if notes else "")
        if judged and pid in judged:
            if row_key(row) in judged[pid]:
                part = judged[pid][row_key(row)]
                found.append((v["posted"], pid, full + (f"\n［この予定について書かれた部分］{part}" if part else "")))
            continue
        flat = unicodedata.normalize("NFKC", text)
        if CAMPAIGN_RE.search(flat) and not X_EVENT_WORDS_RE.search(flat):
            continue
        if x_post_dated(row, v) and x_names_row(row, flat, name, venue):
            found.append((v["posted"], pid, full))
    return sorted(found)[-X_MEMO_MAX_POSTS:]


def x_names_row(row, flat, name=None, venue=None):
    """投稿の本文に予定名（6 文字以上）か会場（4 文字以上、仮の会場を除く）があるか。"""
    name = normalize(event_phrase(row["title"])) if name is None else name
    if venue is None:
        venue = "" if TBD_VENUE_RE.search(row["venue"]) else normalize(re.split(r"[（(〒]", row["venue"])[0])
    return (len(name) >= 6 and (name in normalize(flat) or shares_phrase(event_phrase(row["title"]), flat, 6))
            or len(venue) >= 4 and venue in normalize(flat))


# 本文の「#高嶺のなでしこ 出演 19:50〜20:15」「🎤19:55~20:25」
PERFORM_TEXT_RE = re.compile(r"(?:高嶺のなでしこ|🎤)[^\n\d]{0,12}?(\d{1,2})[:：](\d{2})\s*[〜~～\-－]\s*(\d{1,2})[:：](\d{2})")
# 「🎤14:20~14:30」の次の行に時間だけが続く 2 回目以降の出演（「🎤14:20~14:30\n　18:30~19:00」）
PERFORM_MORE_RE = re.compile(r"\n[ \t]*(\d{1,2})[:：](\d{2})\s*[〜~～\-－]\s*(\d{1,2})[:：](\d{2})[ \t]*(?=\n|$)")
PERFORM_SEP = "、"  # 出演が 2 回以上あるときの区切り（「14:20-14:30、18:30-19:00」）


def join_slots(slots):
    """出演時間（「14:20-14:30」）を早い順に並べて 1 つの値にする。"""
    def minutes(slot):
        h, m = slot.split("-")[0].split(":")
        return int(h) * 60 + int(m)
    return PERFORM_SEP.join(sorted(set(slots), key=minutes))


def perform_from_text(text):
    """本文から高嶺のなでしこの出演時間を読む。「🎤」の行の次の行に時間だけが続けば、同じ日の 2 回目以降の出演とする。
    「🎤」の行が 2 つ以上あって時間が違えば（複数日・複数ステージ）読まない。"""
    text = unicodedata.normalize("NFKC", text)
    found = set()
    for m in PERFORM_TEXT_RE.finditer(text):
        slots = [m.groups()]
        pos = text.find("\n", m.end())
        while pos >= 0 and (more := PERFORM_MORE_RE.match(text, pos)):
            slots.append(more.groups())
            pos = more.end()
        found.add(join_slots(f"{int(a)}:{b}-{int(c)}:{d}" for a, b, c, d in slots))
    return found.pop() if len(found) == 1 else ""


def perform_target(row):
    return not (is_release(row) or media_of(row) or is_campaign(row) or row["category"].startswith("誕生日"))


def add_perform(rows, today, path="perform.json", judged=None):
    """これからの予定に、高嶺のなでしこの出演時間（row["perform"]、例「19:50-20:15」、2 回以上なら「14:20-14:30、18:30-19:00」）を付ける。
    材料は公式 X の投稿の本文と、告知画像から読み取った出演時間（新しい投稿を優先）。
    投稿の記録がない環境（手元など）では、前回の結果（perform.json）を使う。"""
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        saved = {}
    texts = load_x_texts()
    kept = {}
    future = [r for r in rows if r["date"] >= today.isoformat() and perform_target(r)]
    for r in future:
        cid = f"{r['date']}|{r.get('event_url', r['url'])}"
        if texts is None:
            entry = saved.get(cid)
        else:
            entry = None
            same_day = [x for x in future if x["date"] == r["date"]]
            for pid, v in sorted(texts.items(), key=lambda kv: kv[1]["posted"]):
                flat = unicodedata.normalize("NFKC", v["text"])
                image = ["%s-%s" % (p[1], p[2]) for p in v.get("image", {}).get("perform", [])
                         if p[0] == r["date"] and p[2]]  # 開始だけのもの（ミニライブの開始など）は採らない
                if judged and pid in judged:
                    named = row_key(r) in judged[pid]  # AI がこの予定についての投稿と判断したか
                else:
                    named = x_names_row(r, flat) or len(same_day) == 1 and not any(x_names_row(x, flat) for x in rows
                                                                                  if x is not r and x["date"] == r["date"])
                # 画像と本文の両方から読めたら、出演の回数が多い方を使う（画像の 2 回の読み取りで 1 回分を読み落とすことがあるため）
                found = [join_slots(image)] if image and named else []
                if any(post[1] == pid for post in x_related_posts(r, {pid: v}, judged)) and perform_from_text(v["text"]):
                    found.append(perform_from_text(v["text"]))
                if found:
                    entry = {"perform": max(found, key=lambda s: s.count(PERFORM_SEP)), "posted": v["posted"],
                             "url": f"https://x.com/takanenofficial/status/{pid}"}
        if entry:
            kept[cid] = entry
            r["perform"], r["perform_url"], r["perform_posted"] = entry["perform"], entry["url"], entry["posted"]
            note_source(r, ["perform"], entry["url"])
            if saved.get(cid, {}).get("perform") != entry["perform"]:
                print(f"  出演時間: {r['date']} {r['title'][:40]} → {entry['perform']}（{entry['url']}）")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(kept, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    print(f"出演時間: {len(kept)} 件")


def x_memo_items(row, memo, related, today, provider, key, value_time=lambda old: None):
    """公式 X の投稿から、参加メモにない情報（追加）と、参加メモの値と食い違う情報（変更）を取り出す。
    変更は、投稿が公式の値の出た日時（value_time）より X_SAME_TIME を超えて新しいときだけ採る（後から出た方が最新）。
    (追加: 「text（m/d の投稿）」のリスト, 変更: {field, old, text, posted} のリスト, 使ったトークン) を返す。"""
    memo = memo or {}
    official = "\n".join(f"{k}（{label}）: {memo[k]}" for k, label in MEMO_FIELDS if memo.get(k))
    blocks = [f"[{i}] {datetime.fromisoformat(posted):%Y-%m-%d %H:%M} の投稿\n{text}"
              for i, (posted, _, text) in enumerate(related)]
    times = "／".join(f"{label} {row[k]}" for k, label in (("open", "開場"), ("start", "開演"), ("end", "終演"),
                                                           ("perform", "高嶺のなでしこの出演"))
                     if row.get(k)) or row.get("time_note") or "未定"
    prompt = (f"基準日: {today.isoformat()}\n予定の行: {row['date']} {row['title']}（時刻: {times}／会場: {row['venue'] or '未定'}）\n\n"
              f"--- 参加メモ ---\n{official or '（なし）'}\n\n--- 公式 X の投稿 ---\n" + "\n\n".join(blocks))
    result, usage = x_llm_read(prompt, provider, key, X_MEMO_INSTRUCTION, X_MEMO_SCHEMA, "x_memo")
    labels = post_labels(related)
    items, changes, used = [], {}, {}
    for item in result["items"][:5]:
        text = re.sub(r"\s+", " ", item["text"]).strip().rstrip("。")
        if not text or not 0 <= item["post"] < len(related):
            continue
        posted = datetime.fromisoformat(related[item["post"]][0])
        day = labels[item["post"]]
        used[item["post"]] = day
        field, old = item.get("field", ""), (item.get("old") or "").strip()
        if item.get("kind") == "変更" and field in memo and old and flat_text(old) in flat_text(memo[field]):
            since = value_time(old)
            if since is not None and posted <= since + X_SAME_TIME:
                print(f"    公式の方が新しい（または同時）ため、公式 X の変更を採らない: {old} → {text}（{day} の投稿）")
                continue
            key_ = (field, flat_text(old))
            if key_ not in changes or changes[key_]["_posted"] < posted:  # 同じ値の変更は新しい投稿を採る
                changes[key_] = {"field": field, "old": old if old in memo[field] else "", "text": text,
                                 "posted": day, "_posted": posted}
        elif item.get("kind") == "変更":
            items.append(f"{text}（{day} の投稿で変更）")
        else:
            items.append(f"{text}（{day} の投稿）")
    sources = [{"label": labels[i], "url": f"https://x.com/takanenofficial/status/{related[i][1]}"} for i in sorted(used)]
    return items, [{k: v for k, v in c.items() if k != "_posted"} for c in changes.values()], sources, usage


def post_labels(related):
    """投稿の呼び方（「11/14」。同じ日の投稿が 2 つ以上あれば「11/14 21:00」）。"""
    times = [datetime.fromisoformat(posted) for posted, _, _ in related]
    days = [f"{t.month}/{t.day}" for t in times]
    return [f"{d} {t:%H:%M}" if days.count(d) > 1 else d for d, t in zip(days, times)]


def memo_official(r, source, entry, model, key, call, today, created, can_call, tokens):
    """公式の案内の要約（材料が変わったときだけ AI で作り直す）。前回の 📣 の項目は引き継ぐ。
    AI を呼んだときは entry["_called"] を立てる（呼んだ回数の数え上げ用）。"""
    digest = hashlib.sha1(f"{MEMO_PROMPT_VERSION}|{model}|{source}".encode()).hexdigest()
    if entry and entry.get("hash") == digest:
        return entry
    if not (key and can_call):
        return entry if entry and entry.get("hash") else None
    try:
        memo, usage = call(model, key, r, source)
        tokens[:] = [t + u for t, u in zip(tokens, usage)]
        created.append((r, "更新" if entry and entry.get("hash") else "新規"))
        print(f"  参加メモを作成: {r['date']} {r['title'][:40]}")
        time.sleep(1)
        return {**(entry or {}), "hash": digest, "model": model, "generated": today.isoformat(),
                "memo": clean_memo(memo), "_called": True}
    except Exception as e:  # noqa: BLE001 — メモは補助的な情報なので失敗しても続行（前回のメモを使う）
        print(f"  ! 参加メモの作成失敗: {r['date']} {r['title'][:40]} ({e})")
        return entry if entry and entry.get("hash") else None


def add_memos(rows, posts, today, cache_path="memos.json", judged=None):
    """これからの予定に参加メモ（row["memo"]）を付ける。材料の文章が変わっていなければ前回のメモを使う。
    今回 AI で作った予定を (row, "新規" または "更新") のリストで返す。"""
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except FileNotFoundError:
        cache = {}
    provider, key, call = memo_provider()
    model = MEMO_MODELS.get(provider, "")
    x_texts = load_x_texts()  # 記録がない環境（手元など）では None。そのときは保存済みの 📣 の項目を使う
    store, now, new_versions = load_official_texts(), datetime.now(JST), 0
    calls, x_calls, tokens, kept, created = 0, 0, [0, 0, 0], {}, []  # tokens: 入力・うちキャッシュ・出力
    for r in rows:
        if (r["date"] < today.isoformat() or r["category"].startswith("誕生日") or is_release(r)
                or media_of(r)):  # 発売日の行・番組は参加する予定ではない
            continue
        campaign = is_campaign(r)  # 店舗のキャンペーンは公式の要約だけ（📣 は日ごとの行に同じ内容が並ぶため付けない）
        cid = f"{r['date']}|{r.get('event_url', r['url'])}"
        entry = dict(cache[cid]) if cid in cache else None
        official = not r["category"].startswith(X_CATEGORY) and not r.get("ai")  # 公式 X だけの予定は 📣 の項目だけ
        parts = memo_parts(r, posts, rows) if official else []
        generated = entry and entry.get("hash") and datetime.fromisoformat(entry["generated"]).replace(tzinfo=JST)
        new_versions += record_official_versions(parts, store, now, generated or None)
        source = memo_source(r, posts, parts) if official else ""
        # 日時と会場くらいしか書かれていない、または「詳細は後日発表」だけの予定（見出しと URL の行は数えない）
        content = len(re.sub(r"(?m)^(#.*|https?://\S+)$", "", source).strip())
        if content < 80 or "後日発表" in source and content < 600:
            source = ""
        entry = memo_official(r, source, entry, model, key, call, today, created, calls < MEMO_MAX_CALLS, tokens) \
            if source else (entry if entry and not entry.get("hash") else None)
        if entry is not None and entry.get("_called"):
            calls += 1
            del entry["_called"]
        # 📣 公式 X の最新情報
        x_items, x_changes = (entry or {}).get("x_items", []), (entry or {}).get("x_changes", [])
        x_sources = (entry or {}).get("x_sources", [])
        if x_texts is not None:
            related = [] if campaign else x_related_posts(r, x_texts, judged)
            memo = clean_memo(entry["memo"]) if entry and entry.get("memo") else {}
            official_text = memo_text(memo)
            x_digest = hashlib.sha1(f"{X_MEMO_VERSION}|{model}|{official_text}|{r.get('perform', '')}|"
                                    f"{'|'.join(pid + text for _, pid, text in related)}".encode()).hexdigest()
            if not related:
                x_items, x_changes, x_sources = [], [], []
            elif (entry or {}).get("x_hash") != x_digest and key and x_calls < X_MEMO_MAX_CALLS:
                try:
                    x_items, x_changes, x_sources, usage = x_memo_items(
                        r, memo, related, today, provider, key, lambda old: official_value_time(old, parts, store))
                    x_calls += 1
                    tokens = [tokens[0] + usage[0], tokens[1], tokens[2] + usage[1]]
                    entry = {**(entry or {"hash": "", "model": model, "generated": today.isoformat(), "memo": {}}),
                             "x_hash": x_digest}
                    print(f"  参加メモに公式 X の最新情報: {r['date']} {r['title'][:40]}"
                          f"（追加 {len(x_items)} 項目、変更 {len(x_changes)} 項目）")
                except Exception as e:  # noqa: BLE001 — 失敗しても前回の 📣 の項目を使う
                    print(f"  ! 公式 X の最新情報の作成失敗: {r['date']} {r['title'][:40]} ({e})")
            if entry is None and (x_items or x_changes):
                entry = {"hash": "", "model": model, "generated": today.isoformat(), "memo": {}}
        if entry is not None:
            entry["x_items"] = x_items
            entry["x_changes"] = x_changes if entry.get("memo") else []
            entry["x_sources"] = x_sources
            if not entry.get("memo") and not x_items:
                continue
            kept[cid] = entry
            perform_source = None
            if r.get("perform_url"):  # Web 版で出演時間をリンクにするため、根拠の投稿を「出演時間」として並べる
                posted = datetime.fromisoformat(r["perform_posted"])
                perform_source = {"label": f"{posted.month}/{posted.day}", "url": r["perform_url"]}
            r["memo"] = memo_text(clean_memo(entry.get("memo") or {}), x_items, entry["x_changes"], x_sources, perform_source)
    save_official_texts(store, today)
    print(f"公式の版の記録: {len(store)} 情報元・{sum(len(v) for v in store.values())} 版（今回の新しい版 {new_versions} 件）")
    # 過去の予定のメモは CSV に残るので、キャッシュからは消す
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(kept, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    if not key:
        print("  （OPENAI_API_KEY・GEMINI_API_KEY がないため、参加メモは新しく作りません）")
    print(f"参加メモ: {len(kept)} 件（今回 {model or 'AI'} で作成 {calls} 件、公式 X の最新情報 {x_calls} 件、"
          f"入力 {tokens[0]:,}（うちキャッシュ {tokens[1]:,}）/ 出力 {tokens[2]:,} トークン）")
    return created


# ---- iCalendar（Mac / iPhone のカレンダー照会用） ----

DEFAULT_DURATION = timedelta(hours=2)  # 終了時刻の記載がない予定の長さ
TIME_RE = r"(\d{1,2})[:：](\d{2})"


def to_datetime(day, hm):
    h, m = (int(x) for x in re.match(TIME_RE, hm).groups())
    return datetime.combine(day, datetime.min.time()) + timedelta(hours=h, minutes=m)


def event_period(row):
    """(開始, 終了) を返す。時刻が分からなければ None（終日扱い）。"""
    day = date.fromisoformat(row["date"])
    if row["start"] or row["open"]:
        start = to_datetime(day, row["start"] or row["open"])
        end = to_datetime(day, row["end"]) if row["end"] else start + DEFAULT_DURATION
        return start, end if end > start else end + timedelta(days=1)
    note = row["time_note"]
    if not note:
        return None
    # 部ごとの時間: 最初の部の開始〜最後の部の終了
    ranges = re.findall(rf"{TIME_RE}\s*[-~〜～－]\s*{TIME_RE}", note)
    if ranges:
        start = to_datetime(day, "%s:%s" % ranges[0][:2])
        end = to_datetime(day, "%s:%s" % ranges[-1][2:])
        return start, end if end > start else end + timedelta(days=1)
    # 「1部 12:30 START（優先エリア入場12:10）」「[OPEN/START] 15:00/16:00」は START の時刻を使う
    note = re.sub(r"[（(][^）)]*[）)]", "", note)
    note = re.sub(rf"{TIME_RE}\s*/\s*({TIME_RE})", r"\3", note)
    times = re.findall(TIME_RE, note)
    if not times:
        return None
    return to_datetime(day, "%s:%s" % times[0]), to_datetime(day, "%s:%s" % times[-1]) + DEFAULT_DURATION


def ics_escape(text):
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r", "").replace("\n", "\\n"))


def ics_fold(line):
    """1 行 75 オクテット以内に折り返す（マルチバイト文字の途中では切らない）。"""
    out, cur = [], ""
    for ch in line:
        limit = 75 if not out else 74  # 継続行は先頭の空白 1 文字分短くする
        if len((cur + ch).encode("utf-8")) > limit:
            out.append(cur)
            cur = ""
        cur += ch
    out.append(cur)
    return "\r\n ".join(out)


def ics_summary(row):
    title = re.sub(r"\s+", " ", row["title"]).strip()
    notice = NOTICE_PREFIX_RE.match(title)
    title = title[notice.end():] if notice else title
    if row["members"] != GROUP:
        names = [last for full, last, _ in MEMBERS if full in row["members"]]
        if not all(n in title for n in names):
            title = f"【{'・'.join(names)}】{title}"
    title = media_prefix(row) + title
    return (notice.group(0) if notice else "") + title


def ics_description(row):
    lines = []
    if time_label(row):
        lines.append(f"時間: {time_label(row)}")
    lines += [f"出演: {members_label(row)}", f"カテゴリ: {row['category']}", f"情報元: {row['url']}"]
    if row.get("venue_url"):
        lines.append(f"会場の情報元: {row['venue_url']}")
    if row.get("memo"):
        lines += ["", "【参加メモ】", row["memo"]]
    return "\n".join(lines)


DEADLINE_DURATION = timedelta(minutes=30)  # 申込・締切の予定の長さ


def ics_period_lines(period, day):
    if period:
        return [f"DTSTART;TZID=Asia/Tokyo:{period[0]:%Y%m%dT%H%M%S}",
                f"DTEND;TZID=Asia/Tokyo:{period[1]:%Y%m%dT%H%M%S}"]
    return [f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}"]


def write_calendar(path, name, events):
    """events は VEVENT の中身（BEGIN/END・DTSTAMP 以外）の行リストのリスト。
    name が None なら照会用のカレンダー名・更新間隔を付けない（1 件ずつ取り込む用）。
    DTSTAMP 以外が前回と同じなら書き直さない（実行時刻だけの差分を出さないため）。書き直したら True。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//takaneko-data//fetch_schedule.py//JA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    if name:
        out += [f"X-WR-CALNAME:{name}",
                "X-WR-TIMEZONE:Asia/Tokyo",
                "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
                "X-PUBLISHED-TTL:PT6H"]
    out += [
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Tokyo",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0900",
        "TZOFFSETTO:+0900",
        "TZNAME:JST",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]
    for ev in events:
        out += ["BEGIN:VEVENT", ev[0], f"DTSTAMP:{stamp}", *ev[1:], "END:VEVENT"]
    out.append("END:VCALENDAR")
    text = "".join(ics_fold(line) + "\r\n" for line in out)

    def without_stamp(s):
        return [line for line in s.split("\r\n") if not line.startswith("DTSTAMP:")]
    try:
        with open(path, encoding="utf-8", newline="") as f:
            if without_stamp(f.read()) == without_stamp(text):
                return False
    except FileNotFoundError:
        pass
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return True


def same_event(a, b):
    """同じ日の 2 つの予定が、情報元は違っても同じ予定に見えるか（タイトルか会場が近い）。"""
    return (shares_phrase(a["title"], b["title"])
            or bool(a["venue"] and b["venue"]) and normalize(a["venue"]) == normalize(b["venue"]))


def assign_uids(rows, prev_rows=()):
    """予定ごとの ID（iCalendar の UID・Web 版の「行く」の印・1 件ずつの .ics のファイル名）を r["uid"] に入れる。

    ID は日付と情報元から作るが、情報元が変わった予定（公式 X → 公式カレンダーなど）は
    前回の schedule.csv の ID を引き継ぐ。カレンダーの予定が作り直されたり「行く」の印が外れたりしないように。"""
    seen = set()
    for r in rows:
        if r.get("uid"):  # 前回の CSV から引き継いだ過去の予定
            seen.add(r["uid"])
    for r in rows:
        if r.get("uid"):
            continue
        uid = hashlib.sha1(f"{r['date']}|{r.get('event_url', r['url'])}".encode()).hexdigest()[:16]
        while uid in seen:  # 同じ日・同じ情報元の予定が複数ある場合
            uid = hashlib.sha1((uid + r["title"]).encode()).hexdigest()[:16]
        seen.add(uid)
        r["uid"] = uid

    # 前回なかった ID の予定に、前回あって今回消えた同じ日の予定の ID を引き継ぐ。
    # 取り違えないよう、どちらから見ても候補が 1 件だけのときに限る。
    prev_uids = {p["uid"] for p in prev_rows if p.get("uid")}
    new_rows = [r for r in rows if r["uid"] not in prev_uids]
    gone = [p for p in prev_rows if p.get("uid") and p["uid"] not in seen]
    def inherits(p, r):
        # 公式の予定にまとまった X の予定は、予定名・会場が違っても元の投稿で同じ予定と分かる
        return p["date"] == r["date"] and (same_event(p, r) or p["url"] in r.get("x_urls", ()))

    for r in new_rows:
        cands = [p for p in gone if inherits(p, r)]
        if not cands:
            continue
        rivals = [x for x in new_rows if inherits(cands[0], x)]
        if len(cands) > 1 or len(rivals) > 1:
            print(f"  ! ID を引き継がず（候補が複数）: {r['date']} {r['title']}")
            continue
        p = cands[0]
        print(f"  = ID を引き継ぎ: {r['date']} {r['title']}（{p['url']} → {r['url']}）")
        r["uid"] = p["uid"]
        gone.remove(p)


def ics_event(r, suffix="takaneko-data"):
    ev = [f"UID:{r['uid']}@{suffix}", *ics_period_lines(event_period(r), date.fromisoformat(r["date"])),
          f"SUMMARY:{ics_escape(ics_summary(r))}"]
    if r["venue"]:
        ev.append(f"LOCATION:{ics_escape(r['venue'])}")
    ev += [f"DESCRIPTION:{ics_escape(ics_description(r))}",
           f"URL:{r['url']}",
           "STATUS:" + ("CANCELLED" if r["title"].startswith(("【中止】", "【延期】"))
                        else "CONFIRMED"),
           "TRANSP:TRANSPARENT"]  # 個人の予定の「空き時間」を塞がない
    return ev


def write_ics(rows, path):
    return write_calendar(path, "高嶺のなでしこ", [ics_event(r) for r in rows])


def write_event_files(rows, folder):
    """これからの予定を 1 件ずつ folder/<uid>.ics に書き出す（Web 版の「カレンダーに追加」用）。
    照会カレンダーと同じ予定として扱われないよう UID を変え、終わった・消えた予定のファイルは消す。
    書き直した・消したファイルの数を返す。"""
    os.makedirs(folder, exist_ok=True)
    keep, changed = set(), 0
    for r in rows:
        if r["done"]:
            continue
        name = f"{r['uid']}.ics"
        keep.add(name)
        changed += write_calendar(os.path.join(folder, name), None, [ics_event(r, "takaneko-data-mine")])
    for name in os.listdir(folder):
        if name.endswith(".ics") and name not in keep:
            os.remove(os.path.join(folder, name))
            changed += 1
    return changed


def write_deadlines_ics(rows, path):
    events = []
    for r in rows:
        key = f"{r['kind']}|{r['date']}|{r['time']}|{r['event']}"
        uid = hashlib.sha1(key.encode()).hexdigest()[:16]
        day = date.fromisoformat(r["date"])
        period = None
        if r["time"]:
            t = to_datetime(day, r["time"])
            # 締切は締切時刻で終わるように、それ以外はその時刻から始まるように置く
            period = (t - DEADLINE_DURATION, t) if r["kind"].endswith("締切") else (t, t + DEADLINE_DURATION)
        desc = [f"種別: {r['kind']}", f"イベント: {r['event']}"]
        if r["detail"]:
            desc.append(f"区分: {r['detail']}")
        desc += [f"記事の記載: {r['note']}", f"情報元: {r['url']}",
                 "※お知らせ記事から自動で読み取った情報です。申し込む前に必ず受付ページを確認してください。"]
        events.append([f"UID:{uid}@takaneko-data-deadlines", *ics_period_lines(period, day),
                       f"SUMMARY:{ics_escape(deadline_title(r))}",
                       f"DESCRIPTION:{ics_escape(chr(10).join(desc))}",
                       f"URL:{r['url']}", "STATUS:CONFIRMED", "TRANSP:TRANSPARENT"])
    return write_calendar(path, "高嶺のなでしこ 申込・締切", events)


def load_prev_rows(path):
    """前回出力した CSV の予定を読み込む（初回は空）。"""
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


# ---- 安全策（取得失敗で予定を消したまま出力しないため） ----

DROP_RATIO = 0.3  # 前回あった予定のうち、この割合以上が消えたら止める
DROP_MIN = 5      # ただし消えた件数がこれ未満なら止めない


def check_drop(prev_rows, rows, start, end, n_events):
    """取得結果が前回より不自然に少なければ、理由を返す（問題なければ None）。"""
    if n_events == 0:
        return "公式カレンダーから 1 件も取得できませんでした"
    prev = [r for r in prev_rows if start.isoformat() <= r["date"] < end.isoformat()]
    keys = {(r["date"], u) for r in rows for u in (r["url"], r.get("event_url"), *r.get("x_urls", ()))}
    removed = [r for r in prev if (r["date"], r["url"]) not in keys]
    if len(removed) >= DROP_MIN and len(removed) >= len(prev) * DROP_RATIO:
        lines = [f"  - {r['date']} {r['title']}" for r in removed]
        return (f"前回あった予定 {len(prev)} 件のうち {len(removed)} 件が見つかりません\n" + "\n".join(lines))
    return None


def row_label(r):
    note = f" ［{r['category']}］" if r["category"].startswith(("お知らせ記事", X_CATEGORY)) else ""
    title = re.sub(r"\s+", " ", r["title"]).strip()
    return f"{r['date']}({r['weekday']}) {title}{note}"


def print_changes(prev_rows, rows, memo_created):
    """前回の CSV になかった予定と、今回 AI で参加メモを作った予定を最後にまとめて表示する。"""
    prev_uids = {r["uid"] for r in prev_rows if r.get("uid")}
    added = [r for r in rows if r["uid"] not in prev_uids]
    print("\n=== 今回の変更 ===")
    print(f"追加された予定: {len(added)} 件")
    for r in added:
        print(f"  + {row_label(r)}")
    print(f"参加メモを作成した予定: {len(memo_created)} 件")
    for r, kind in memo_created:
        print(f"  ✎ {row_label(r)}（{kind}）")


# 全体の更新で取った公式サイトの内容（カレンダーの予定とイベントページ、お知らせ記事）。
# 「公式 X だけ」の更新（--x-only）は公式サイトにアクセスせず、これを使って全体の更新と同じ処理を通す。記事の本文を含むので公開しない
OFFICIAL_SNAPSHOT_PATH = (os.environ.get("OFFICIAL_SNAPSHOT_PATH")
                          or os.path.expanduser("~/.local/state/takaneko-fan/official_snapshot.json"))
OFFICIAL_SNAPSHOT_MAX_AGE = timedelta(hours=24)  # これより古い内容では「公式 X だけ」の更新をしない


def save_official_snapshot(events_count, rows, posts, path=None):
    path = path or OFFICIAL_SNAPSHOT_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"taken": datetime.now(JST).isoformat(timespec="minutes"), "events_count": events_count,
                   "rows": rows, "posts": posts}, f, ensure_ascii=False)
    print(f"公式サイトの内容を保存（公式 X だけの更新で使う）: イベント {events_count} 件・お知らせ記事 {len(posts)} 件"
          f"（{os.path.getsize(path) // 1024:,} KB）")


def load_official_snapshot(now, path=None):
    """保存した公式サイトの内容。なければ、または OFFICIAL_SNAPSHOT_MAX_AGE より古ければ None。"""
    try:
        with open(path or OFFICIAL_SNAPSHOT_PATH, encoding="utf-8") as f:
            snapshot = json.load(f)
    except FileNotFoundError:
        return None
    if now - datetime.fromisoformat(snapshot["taken"]) > OFFICIAL_SNAPSHOT_MAX_AGE:
        return None
    return snapshot


def main():
    today = datetime.now(JST).date()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", type=date.fromisoformat, default=today, help="開始日 (YYYY-MM-DD)")
    parser.add_argument("--end", type=date.fromisoformat, default=today + timedelta(days=366),
                        help="終了日・この日を含まない (YYYY-MM-DD)")
    parser.add_argument("--no-detail", action="store_true", help="詳細ページを取得しない（時間・会場なし）")
    parser.add_argument("--post-days", type=int, default=365,
                        help="何日前までのお知らせ記事を確認するか")
    parser.add_argument("--md", default="schedule.md")
    parser.add_argument("--csv", default="schedule.csv")
    parser.add_argument("--ics", default="schedule.ics")
    parser.add_argument("--deadlines", default="deadlines",
                        help="申込・締切の出力先（拡張子なし。.md / .csv / .ics を出力）")
    parser.add_argument("--force", action="store_true",
                        help="予定が大きく減っていても出力する（安全策のチェックを飛ばす）")
    parser.add_argument("--no-memo", action="store_true", help="参加メモを作らない（前回のメモも付けない）")
    parser.add_argument("--x-only", action="store_true",
                        help="公式サイトにアクセスせず、前回の全体の更新で取った内容と公式 X の新しい投稿で更新する")
    parser.add_argument("--x-recheck", type=int, metavar="DAYS",
                        help="公式 X を DAYS 日前から読み直す（読み取った予定は保存する。前回の続きの記録は変えない）")
    args = parser.parse_args()
    load_env()
    reader = OfficialReader()  # 公式サイトの記事・ページの AI 読み取り（キーがなければ保存した結果だけ使う）

    snapshot = None
    if args.x_only:
        snapshot = load_official_snapshot(datetime.now(JST))
        if snapshot is None:
            print("公式 X だけの更新: 前回の全体の更新で取った公式サイトの内容がない（または古い）ため、何もしません")
            return
        print(f"公式 X だけの更新: 公式サイトは {snapshot['taken']} に取った内容を使う")
        events_count = snapshot["events_count"]
        rows = [r for r in snapshot["rows"] if args.start.isoformat() <= r["date"] < args.end.isoformat()]
        posts = snapshot["posts"]
    else:
        # API は開始日当日のイベントを含めないため 1 日前から取得して絞り込む
        events = [ev for ev in fetch_events(args.start - timedelta(days=1), args.end)
                  if args.start.isoformat() <= ev["start"][:10] < args.end.isoformat()]
        events_count = len(events)
        print(f"{events_count} 件のイベントを取得")
        rows = build_rows(events, with_detail=not args.no_detail, reader=reader)
        posts = fetch_posts(args.start - timedelta(days=args.post_days))
        print(f"{len(posts)} 件のお知らせ記事を確認")
    calendar_rows = json.loads(json.dumps(rows, ensure_ascii=False))  # 保存用（統合で書き換わる前の写し）
    post_rows = official_post_rows(posts, args.start, args.end, reader)
    # 同じ予定が複数記事に書かれている場合があるので、古い記事→新しい記事の順で統合（最初の記事の予定名・情報元を残す）
    rows = merge_post_rows(rows, oldest_post_first(post_rows, posts))
    # 仮の会場は、公式 X の会場より先にお知らせ記事の会場で埋める（記事へのリンクを会場の情報元に残すため）
    fill_tbd_venues(rows, posts)
    # 公式 X の予定は古い投稿から順に統合する（ID の元になる情報元が、後の投稿で変わらないように）
    x_rows, x_notices, x_hints, x_ai_reads = update_x_events(rows, today, args.x_recheck)
    x_rows = [r for r in x_rows if args.start.isoformat() <= r["date"] < args.end.isoformat()]
    rows = merge_post_rows(rows, sorted(x_rows, key=lambda r: (r["date"], int(r["url"].rsplit("/", 1)[1]))))
    fill_tbd_venues(rows, posts)
    link_detail_posts(rows, posts)
    apply_x_notices(rows, x_notices)
    warn_duplicates(rows)
    write_deadline_warnings(find_missed_venues(rows, posts, x_hints, today), MISSED_PATH)
    write_deadline_warnings(find_member_conflicts(rows, x_ai_reads, today), MEMBER_CONFLICTS_PATH)
    write_deadline_warnings(find_missed_members(rows, posts, today), MISSED_MEMBERS_PATH)
    prev = load_prev_rows(args.csv)
    problem = None if args.force else check_drop(prev, rows, args.start, args.end, events_count)
    if problem:
        raise SystemExit(f"中止: {problem}\n"
                         "ファイルは書き換えていません。取得に問題がなければ --force を付けて実行してください。")
    past = [r for r in prev if r["date"] < args.start.isoformat()]
    print(f"{len(past)} 件の過去の予定を引き継ぎ")
    rows = sort_rows(past + rows)
    add_media(rows)
    # 候補が 2 件以上ある投稿は、どの予定についてかを AI で判断する（--no-memo のときは AI を呼ばず、前回の判断だけ使う）
    judged = link_x_posts(rows, today, *(("", "") if args.no_memo else ()))
    add_perform(rows, today, judged=judged)
    memo_created = []
    if not args.no_memo:
        memo_created = add_memos(rows, posts, today, judged=judged)
    for r in rows:
        r["done"] = "済" if r["date"] < today.isoformat() else ""
    assign_uids(rows, prev)
    write_sources(rows, today)
    write_markdown(rows, args.md)
    write_csv(rows, args.csv)
    ics_note = "" if write_ics(rows, args.ics) else "（予定に変更なし・書き直さず）"
    print(f"出力: {args.md}, {args.csv}, {args.ics}{ics_note}")
    events_dir = os.path.join(os.path.dirname(args.ics), "events")
    n = write_event_files(rows, events_dir)
    print(f"1 件ずつの .ics: {events_dir}/（{n} 件を更新）")

    warnings = []
    deadlines = collect_deadlines(posts, args.end, today, warnings, reader)
    if not args.x_only:  # 公式 X だけの更新では、前回の全体の更新の結果を消さない
        reader.save()
    # 公式 X だけで告知される申込・締切（--no-memo のときは AI を呼ばず、保存済みの結果だけ使う）
    deadlines = merge_x_deadlines(deadlines, [r for r in x_deadline_rows(today, *(("", "") if args.no_memo else ()))
                                              if r["date"] < args.end.isoformat()])
    write_deadline_warnings(warnings)
    add_deadline_labels(deadlines)
    for r in deadlines:
        r["done"] = "済" if r["date"] < today.isoformat() else ""
    base = args.deadlines
    write_deadlines_markdown(deadlines, f"{base}.md")
    write_deadlines_csv(deadlines, f"{base}.csv")
    ics_note = "" if write_deadlines_ics(deadlines, f"{base}.ics") else "（変更なし・書き直さず）"
    print(f"{len(deadlines)} 件の申込・締切 → 出力: {base}.md, {base}.csv, {base}.ics{ics_note}")
    print_ai_cost()
    print_changes(prev, rows, memo_created)
    if snapshot is None and not args.no_detail:
        # 「公式 X だけ」の更新で使う。安全策（check_drop）を通った内容だけを保存する
        save_official_snapshot(events_count, calendar_rows, posts)


if __name__ == "__main__":
    main()
