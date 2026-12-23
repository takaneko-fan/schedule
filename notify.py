#!/usr/bin/env python3
"""予定の更新を ntfy で通知する（run_update.sh が push の後に実行する）。

2 つのコミットの schedule.csv / deadlines.csv を比べ、これからの予定の追加・内容の変更・削除と、
申込・締切の追加を 1 件の通知にまとめる。「済」が付いただけの変更は通知しない。
トピック名は環境変数か .env の NTFY_TOPIC。未設定なら何も送らない。

--record を付けると、最後のコミットと作業中の CSV を比べ、変化を Web 版の「最近の更新」の記録（updates.json）に足す
（run_update.sh がコミットの前に実行する）。

--warnings を付けると、代わりに fetch_schedule.py が書き出した申込・締切の記載ミスの可能性を知らせる
（run_update.sh が予定に変化がない回も毎回実行する。送った項目は WARNED_PATH に記録し、二重に送らない）。

使い方: python3 notify.py [--dry-run] [--today YYYY-MM-DD] [前のコミット] [後のコミット]
        python3 notify.py --record [--dry-run]
        python3 notify.py --warnings [--dry-run]
"""

import argparse
import csv
import io
import json
import os
import re
import subprocess
from datetime import date, datetime, timedelta

from fetch_schedule import (GROUP, IMAGE_MEMBERS_LABEL, JST, MEMBER_CONFLICTS_PATH, MEMBERS, MISSED_MEMBERS_PATH, MISSED_PATH, NOTICE_PREFIX_RE, TBD_VENUE_RE, WARN_DAYS, WARNINGS_PATH, deadline_event, load_env,
                            media_prefix, members_label, normalize, same_kind, same_slot_key, shares_phrase, time_label)

NTFY_URL = "https://ntfy.sh/"
SITE_URL = "https://takaneko-fan.github.io/schedule/"
TITLE = "高嶺のなでしこ 更新"
IMPORTANT_TITLE = "高嶺のなでしこ 予定の変更あり"  # 日時・会場・出演の変更や削除があるとき
IMPORTANT_PRIORITY = 4  # ntfy の優先度（3 が通常）
MAX_IMPORTANT = 5  # 本文に出す重要な変更の数
MAX_DECIDED = 3  # 本文に出す決定・追記の数
TIME_IN_NOTE_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}")
TIME_FIELDS = ("open", "start", "end", "time_note")
NOTIFY_IGNORE_COLUMNS = {"done"}  # ここに入れた列だけの変更は通知しない
MAX_LABELS = 3  # 本文に出す予定名の数。残りは「ほか○件」にまとめる
MAX_LABEL_LENGTH = 40  # スマホの通知の一覧で 2 行ほど。Watch でもスクロールすれば読める
MAX_CHANGE_NOTES = 2  # 「変更」の予定名の後に添える、変わった項目の数
WARNINGS_TITLE = "高嶺のなでしこ 記載ミスの可能性"
MISSED_TITLE = "高嶺のなでしこ 会場を取り込めていない可能性"
CONFLICTS_TITLE = "高嶺のなでしこ 出演メンバーの食い違いの可能性"
MISSED_MEMBERS_TITLE = "高嶺のなでしこ 出演を取り込めていない可能性"
UPDATES_PATH = "updates.json"  # Web 版の「最近の更新」（公開する。予定の情報だけを書く）
UPDATES_DAYS = 7  # この日数より古い記録は捨てる
SOURCES_PATH = "sources.json"  # fetch_schedule.py が書く、予定の項目ごとの元の発表
WORKTREE = "作業中"  # read_csv でコミットの代わりに使うと、作業中のファイルを読む
WARNED_PATH = os.environ.get("WARNED_PATH") or os.path.expanduser("~/.local/state/takaneko-fan/warned.json")


def read_csv(rev, path):
    """コミット時点の CSV を (見出し, 行のリスト) で返す。ファイルがなければ None。"""
    if rev == WORKTREE:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8-sig", newline="") as f:
            text = f.read()
    else:
        result = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True)
        if result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    rows = list(reader)
    return reader.fieldnames, rows


READING_SWITCH_PATH = "page_ai.json"  # これが初めてできた回が、公式サイトの読み取りを AI 主体に切り替えた回


def has_file(rev, path):
    if rev == WORKTREE:
        return os.path.exists(path)
    return subprocess.run(["git", "cat-file", "-e", f"{rev}:{path}"], capture_output=True).returncode == 0


def switched_reading(old_rev, new_rev):
    """公式サイトの読み取りを AI 主体に切り替えた回か（多くの予定の表示が一度に変わるので、通知を 1 通のまとめにする）。"""
    return not has_file(old_rev, READING_SWITCH_PATH) and has_file(new_rev, READING_SWITCH_PATH)


def switch_message(added, updated, removed):
    return (f"公式サイトの読み取りの方法を変えたため、これからの予定 {len(updated)} 件の表示が変わりました"
            f"（部ごとの出演・会場・時刻など）。" + (f"新しい予定 {len(added)} 件・" if added else "")
            + (f"なくなった予定 {len(removed)} 件。" if removed else "") + "詳しくは Web 版で確かめてください")


def read_pair(old_rev, new_rev, path):
    """前後の行を返す。比べられない（ファイルがない・列が変わった）ときは None。"""
    old, new = read_csv(old_rev, path), read_csv(new_rev, path)
    if old is None or new is None or old[0] != new[0]:
        print(f"{path}: 列が変わったかファイルがないため比較しません")
        return None
    return old[1], new[1]


def content(row):
    """通知の判定に使う列の値。"""
    return tuple(v for k, v in row.items() if k not in NOTIFY_IGNORE_COLUMNS)


def shorter_venue_only(old, new):
    """変わったのが会場の書き方だけで、短くなっただけか（「…（HULIC HALL TOKYO）」→「…」）。通知にも最近の更新にも出さない。"""
    changed = {k for k in new if k not in NOTIFY_IGNORE_COLUMNS and old.get(k) != new[k]}
    a, b = normalize(old["venue"]), normalize(new["venue"])
    return changed == {"venue"} and bool(b) and b != a and b in a


def same_place(a, b):
    """同じ日・同じ会場か。同じ ID で予定名がまったく違っても（公式 X の「緊急開催」→記事の「新春ライブ2027〜重大発表〜」）、
    同じ予定の変更とみなす。会場のない予定（番組など）は予定名で判断する。"""
    return a["date"] == b["date"] and bool(normalize(a["venue"])) and normalize(a["venue"]) == normalize(b["venue"])


def diff_schedule(old_rows, new_rows, today):
    """(追加, 変更の (前, 後) の組, 削除) を返す。
    ID は日付と情報元から作るので、日付や情報元が変わると削除と追加に見え、同じ記事・同じ日の予定が複数あると
    並びの変化で ID が入れ替わることもある。予定名が違う同じ ID は、同じ日・同じ会場でなければ別の予定とし、削除と追加のうち
    同じ情報元か同じ日付で予定名の近い組を、同じ予定の変更として扱う。
    記事とカレンダーで分かれていた同じ予定がまとまって消えた方は、削除に入れない。"""
    old = {r["uid"]: r for r in old_rows}
    new = {r["uid"]: r for r in new_rows}
    same = {uid for uid in old.keys() & new.keys() if shares_phrase(old[uid]["title"], new[uid]["title"])
            or old[uid]["title"] == new[uid]["title"] or same_place(old[uid], new[uid])}
    added = [r for uid, r in new.items() if uid not in same and r["date"] >= today]
    updated = [(old[uid], r) for uid, r in new.items() if uid in same and content(r) != content(old[uid]) and r["date"] >= today
               and not shorter_venue_only(old[uid], r)]
    removed = [r for uid, r in old.items() if uid not in same and r["date"] >= today]
    for gone in list(removed):
        moved = next((r for r in added if (r["url"] == gone["url"] or r["date"] == gone["date"])
                      and shares_phrase(r["title"], gone["title"])), None)
        if moved:
            removed.remove(gone)
            added.remove(moved)
            updated.append((gone, moved))
    # 分かれていた同じ予定がまとまって消えた方（同じ日・同じメンバー・同じ時刻の予定が残っている）は、削除として知らせない
    kept = {same_slot_key(r) for r in new_rows} - {None}
    removed = [r for r in removed if same_slot_key(r) not in kept]
    return added, updated, removed


def member_names(row):
    if members_label(row) == IMAGE_MEMBERS_LABEL:
        return IMAGE_MEMBERS_LABEL
    if row["members"] == GROUP:
        return "全員"
    return "・".join(last for full, last, _ in MEMBERS if full in row["members"]) or row["members"]


def classify(old, new):
    """変更を (区分, 種類, 変更前, 変更後) のリストにする。区分は important（見逃すと困る変更）か
    decided（未定だったものが決まった・表記が詳しくなった）。どちらでもない変更（メモ・URL など）は含めない。"""
    out = []
    # 公式 X の中止・欠席の告知で予定名の先頭に付いた【中止】【城月欠席】など
    before, after = NOTICE_PREFIX_RE.match(old["title"]), NOTICE_PREFIX_RE.match(new["title"])
    if after and (not before or before.group(1) != after.group(1)):
        out.append(("important", after.group(1), "", ""))
    if old["date"] != new["date"]:
        out.append(("important", "日付変更", month_day(old["date"]), month_day(new["date"])))
    changed = [f for f in TIME_FIELDS if old[f] != new[f]]
    if changed == ["time_note"] and old["time_note"] and set(TIME_IN_NOTE_RE.findall(old["time_note"])) <= set(
            TIME_IN_NOTE_RE.findall(new["time_note"])):
        # 部制の時間の書き方が変わった・部ごとのメンバーが付いただけ（書かれていた時刻はすべて残っている）
        out.append(("decided", "時刻の追記", time_label(old), time_label(new)))
    elif changed:
        # すでに書かれていた時刻が変わった・消えたなら変更、空だった欄が埋まっただけなら決定
        important = any(old[f] for f in changed)
        out.append(("important" if important else "decided", "時刻変更" if important else "時刻決定",
                    time_label(old) or "未定", time_label(new) or "未定"))
    # 高嶺のなでしこの出演時間（他団体のイベントのタイムテーブルなど。2026-11-18 より前の CSV には列がない）
    a, b = old.get("perform", ""), new.get("perform", "")
    if a != b and b:
        out.append(("important" if a else "decided", "出演時間変更" if a else "出演時間決定",
                    a.replace("-", "〜"), b.replace("-", "〜")))
    # 「東京都内某所（詳細は後日発表）」のような仮の会場は、未定と同じに扱う
    a = "" if TBD_VENUE_RE.search(old["venue"]) else normalize(old["venue"])
    b = normalize(new["venue"])
    if a != b and b:
        if not a:
            out.append(("decided", "会場決定", "", new["venue"]))
        elif b in a:
            pass  # 「ヒューリックホール東京（HULIC HALL TOKYO）」→「ヒューリックホール東京」のように短くなっただけ。知らせない
        elif a in b:  # 「ららぽーと立川立飛」→「ららぽーと立川立飛2F イベント広場」のような追記
            out.append(("decided", "会場の追記", old["venue"], new["venue"]))
        elif shares_phrase(old["venue"], new["venue"], 6):  # 「Spotify O-EAST(Shibuya O-EAST)」→「渋谷Spotify O-EAST」
            out.append(("decided", "会場の表記", old["venue"], new["venue"]))
        else:
            out.append(("important", "会場変更", old["venue"], new["venue"]))
    if old["members"] != new["members"]:
        if old["members"] == GROUP:
            out.append(("decided", "出演決定", "", member_names(new)))
        else:
            out.append(("important", "出演変更", member_names(old), member_names(new)))
    return out


def diff_deadlines(old_rows, new_rows, today):
    """追加された行を返す。ID がないので内容が変わった行も追加になる。
    行が消えるのは古い記事が取得範囲から外れたときもあるので、削除は見ない。"""
    old = {content(r) for r in old_rows}
    return [r for r in new_rows if content(r) not in old and r["date"] >= today]


def short_title(title):
    """Watch でも読めるよう、グループ名・先頭の日付・アルバムの告知部分を省く。"""
    full = NOTICE_PREFIX_RE.sub("", " ".join(title.split()))  # 改行や U+2028 を空白にし、【中止】などは通知の種類で書く
    text = re.sub(r"^(高嶺のなでしこ\s*)?(\d{1,2}/\d{1,2}\s*)?", "", full)
    text = text.rsplit(" at ", 1)[1] if " at " in text else re.sub(r"^.*?(リリース|発売)記念", "", text)
    text = re.sub(r"^[「『]高嶺のなでしこ[」』]\s*", "", text)  # 「高嶺のなでしこ」年末大感謝祭 → 年末大感謝祭
    text = re.sub(r"^.+?\s*presents\s*(?=[『「])", "", text, flags=re.I)  # 主催者名は省き、『』の公演名を残す
    text = re.sub(r"\s*([『「])\s*", r"\1", text)  # 2026 『 DRAMATIC POP DX 』 → 2026『DRAMATIC POP DX』
    text = re.sub(r"\s*([』」])\s*", r"\1", text)
    text = text.strip() or full
    return cut(text, MAX_LABEL_LENGTH)


def cut(text, limit):
    """limit 文字に収まるよう「…」で切る。なるべくかっこ・区切りの後で切り、語の途中で切らない。"""
    if len(text) <= limit:
        return text
    head = text[:limit - 1]
    ends = [m.end() for m in re.finditer(r"[』」）)・、。！!]|\s|(?=[『「（(])", head)]
    end = max((e for e in ends if e >= limit // 2), default=limit - 1)
    return head[:end].rstrip() + "…"


def month_day(iso_date):
    _, month, day = iso_date.split("-")
    return f"{int(month)}/{int(day)}"


def name(row):
    return f"{media_prefix(row)}{short_title(row['title'])}"


def clip(text, limit=30):
    """部制の時間などの長い値を、Watch でも読める長さにする。"""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def memo_items(memo):
    """参加メモを {項目名: 値} にする（「📣 公式 X の最新情報: …」→ {"公式 X の最新情報": "…"}）。"""
    items = {}
    for line in memo.splitlines():
        m = re.match(r"^\S+ ([^:：]{1,20})[:：]\s*(.*)$", line)
        if m:
            items[m.group(1)] = m.group(2)
    return items


CHANGE_NOTE_NAMES = {"公式 X の最新情報": "公式 X の情報", "公式 X": "公式 X の投稿"}


def change_notes(old, new):
    """通知の区分に入らない変更（参加メモなど）で、変わった項目の名前。「変更」の予定名の後に添える。"""
    notes = []
    if NOTICE_PREFIX_RE.sub("", old["title"]) != NOTICE_PREFIX_RE.sub("", new["title"]):
        notes.append("予定名")
    a, b = memo_items(old["memo"]), memo_items(new["memo"])
    memo = [k for k in dict.fromkeys([*a, *b]) if a.get(k) != b.get(k)]
    if len(memo) > 1 and "公式 X" in memo:
        memo.remove("公式 X")  # 根拠の投稿の URL は、内容と一緒に変わる
    notes += [CHANGE_NOTE_NAMES.get(k, k) for k in memo]
    if not memo and old["memo"] != new["memo"]:
        notes.append("参加メモ")
    if old["url"] != new["url"] or old.get("venue_url") != new.get("venue_url"):
        notes.append("リンク")
    if not notes:
        return ""
    return "・".join(notes[:MAX_CHANGE_NOTES]) + ("など" if len(notes) > MAX_CHANGE_NOTES else "")


def capped(lines, limit):
    lines = list(dict.fromkeys(lines))
    return lines[:limit] + ([f"ほか{len(lines) - limit}件"] if len(lines) > limit else [])


def build_message(added, updated, removed, deadlines):
    """(通知の本文, 重要な変更があるか) を返す。通知するものがなければ (None, False)。
    重要な変更（日時・会場・出演の変更と削除）と決定・追記は 1 件ずつ書き、それ以外は件数と予定名だけにする。"""
    important, decided, others = [], [], []
    for old, new in updated:
        changes = classify(old, new)
        for level, kind, before, after in changes:
            when = "" if kind == "日付変更" else f"{month_day(new['date'])} "
            if level == "important":
                change = f" {clip(before)}→{clip(after)}" if before or after else ""
                important.append(f"⚠️ {kind} {when}{name(new)}{change}")
            else:
                decided.append(f"✅ {kind} {when}{name(new)} {clip(after)}")
        if not changes:
            others.append((new, change_notes(old, new)))
    important += [f"⚠️ 削除 {month_day(r['date'])} {name(r)}" for r in removed]
    counts = [("新規", added), ("変更", others), ("申込", deadlines)]
    summary = "・".join(f"{label} {len(rows)}件" for label, rows in counts if rows)
    if not (important or decided or summary):
        return None, False
    labels = [f"{month_day(r['date'])} {name(r)}" for r in added]
    labels += [f"{month_day(r['date'])} {name(r)}" + (f"（{note}）" if note else "") for r, note in others]
    labels += [f"{month_day(r['date'])} {r['kind']} {short_title(r['event'])}" for r in deadlines]
    lines = capped(important, MAX_IMPORTANT) + capped(decided, MAX_DECIDED)
    if summary:
        lines += [summary, *capped(labels, MAX_LABELS)]
    return "\n".join(lines), bool(important)


def change_fields(kind, old, new):
    """変化の種類（classify の kind）から、変わった項目を返す（元の発表を探すのに使う）。"""
    if kind == "日付変更":
        return ["date"]
    if kind.startswith("時刻"):
        return [f for f in TIME_FIELDS if old[f] != new[f]]
    if kind.startswith("出演時間"):
        return ["perform"]
    if kind.startswith("会場"):
        return ["venue"]
    if kind.startswith("出演"):
        return ["members"]
    return ["title"]  # 中止・欠席・延期などの印


def source_of(row, fields, sources):
    """項目の値を決めた発表の URL。覚えていなければ、会場は会場の情報元、ほかは予定の情報元。"""
    known = sources.get(row["uid"], {})
    for f in fields:
        if known.get(f):
            return known[f]
    if "venue" in fields and row.get("venue_url"):
        return row["venue_url"]
    return row["url"]


def update_items(added, updated, removed, deadlines, sources=None):
    """Web 版の「最近の更新」の項目。区分と言葉は通知（build_message）と同じにする。参加メモなどだけの変更は入れない。
    level: important（⚠️）・decided（✅）・added（新規）・deadline（申込）。uid は飛び先の予定（削除はなし）。
    source は変化の元の発表（sources は fetch_schedule.py の sources.json。削除にはない）。"""
    sources = sources or {}

    def item(level, kind, row, change, uid=None, source=""):
        return {"level": level, "kind": kind, "date": row["date"], "title": short_title(row["title"]),
                "change": change, "uid": row["uid"] if uid is None else uid, "source": source}

    items = []
    for old, new in updated:
        for level, kind, before, after in classify(old, new):
            if kind == "日付変更":
                change = f"{before} → {after}"
            elif level == "important":
                change = f"{clip(before, 40)} → {clip(after, 40)}" if before or after else ""
            else:
                change = clip(after, 40)
            items.append(item(level, kind, new, change, source=source_of(new, change_fields(kind, old, new), sources)))
    items += [item("important", "削除", r, "一覧から消えました", "") for r in removed]
    items += [item("added", "新規", r, " ・ ".join(x for x in (clip(time_label(r), 40), r["venue"] and clip(r["venue"], 30)) if x),
                   source=r["url"]) for r in added]
    for d in deadlines:
        when = f"{with_weekday(d['date'])} {d.get('time_text') or d['time']}".strip()
        event = " ".join(re.sub(r"^\d{1,2}/\d{1,2}\s*", "", deadline_event(d["event"])).split())
        items.append({"level": "deadline", "kind": "申込", "date": d["date"], "title": clip(event, MAX_LABEL_LENGTH),
                      "change": f"{d.get('label') or d['kind']} {when}", "source": d["url"],
                      "deadline": {k: d[k] for k in ("date", "time", "kind", "event", "url")}})
    return items


def same_deadline(a, b):
    """同じ申込・締切か。AI の読み直しや記事と公式 X の書き方の違いで行が変わっても、同じものを何度も記録しないように
    （日時が同じで、元の記事・投稿が同じか、種別が同じ（受付開始と一般発売は同じ）でイベント名が 6 文字以上重なる）。"""
    return (a["date"] == b["date"] and a["time"] == b["time"]
            and (a["url"] == b["url"] or same_kind(a["kind"], b["kind"])
                 and shares_phrase(deadline_event(a["event"]), deadline_event(b["event"]), 6)))


def record_updates(today, now, path=UPDATES_PATH, dry_run=False):
    """最後のコミットと作業中の CSV を比べ、変化があれば記録に足す。古い記録はこのときだけ捨てる
    （変化のない回に記録のファイルだけが変わってコミットされないように）。足した項目の数を返す。"""
    if switched_reading("HEAD", WORKTREE):
        print("最近の更新: 公式サイトの読み取りの方法を変えた回のため、表示の変化は記録しません")
        return 0
    schedule = read_pair("HEAD", WORKTREE, "schedule.csv")
    deadlines = read_pair("HEAD", WORKTREE, "deadlines.csv")
    items = update_items(*(diff_schedule(*schedule, today) if schedule else ([], [], [])),
                         diff_deadlines(*deadlines, today) if deadlines else [], load_json(SOURCES_PATH, {}))
    oldest = (date.fromisoformat(today) - timedelta(days=UPDATES_DAYS)).isoformat()
    records = [r for r in load_json(path, []) if r["at"][:10] >= oldest]
    known = [i["deadline"] for r in records for i in r["items"] if "deadline" in i]
    items = [i for i in items if "deadline" not in i or not any(same_deadline(i["deadline"], k) for k in known)]
    if not items:
        print("最近の更新: 記録する変化なし")
        return 0
    if dry_run:
        print(f"最近の更新（記録しない）: {json.dumps(items, ensure_ascii=False, indent=1)}")
        return len(items)
    records.insert(0, {"at": now, "items": items})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"最近の更新: {len(items)} 件を記録しました")
    return len(items)


def warning_key(w):
    return "|".join(w[k] for k in ("url", "date", "time", "kind", "event"))


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def with_weekday(iso_date):
    return f"{month_day(iso_date)}({'月火水木金土日'[date.fromisoformat(iso_date).weekday()]})"


def build_warning_message(warnings):
    """記事ごとに、除外した日付を並べる。"""
    lines = []
    for url in dict.fromkeys(w["url"] for w in warnings):
        items = [w for w in warnings if w["url"] == url]
        lines.append(deadline_event(items[0]["event"]))
        lines += [f"・{w['kind']} {with_weekday(w['date'])} {w['time']}".rstrip()
                  + f" ← 記事の公開日（{month_day(w['published'])}）より前" for w in items]
    lines.append("公式の記事・受付ページで日付を確かめてください")
    return "\n".join(lines)


def build_missed_message(items):
    """予定ごとに、会場らしき記載のある記事・投稿を並べる。"""
    lines = []
    for key in dict.fromkeys(m["key"].rsplit("|", 1)[0] for m in items):
        group = [m for m in items if m["key"].startswith(key + "|")]
        lines.append(f"{month_day(group[0]['date'])} {short_title(group[0]['title'])}（会場: {group[0]['venue']} のまま）")
        lines += [f"・{m['label']}" for m in group]
    lines.append("公式の記事・投稿で会場を確かめてください")
    return "\n".join(lines)


def build_conflict_message(items):
    """予定ごとに、予定の出演と、公式 X の投稿で読んだ出演を並べる。"""
    lines = []
    for c in items:
        posted = datetime.fromisoformat(c["posted"])
        lines.append(f"{month_day(c['date'])} {short_title(c['title'])}")
        lines.append(f"・予定: {c['members']}")
        lines.append(f"・公式 X {posted.month}/{posted.day} {posted:%H:%M}: {c['x_members']}")
    lines.append("公式の記事・投稿で出演を確かめてください（予定は変えていません）")
    return "\n".join(lines)


def build_missed_members_message(items):
    """予定ごとに、予定の出演と、情報元に名前があるのに出演に入っていないメンバーを並べる。"""
    lines = []
    for m in items:
        lines.append(f"{month_day(m['date'])} {short_title(m['title'])}")
        lines.append(f"・予定: {m['members']}")
        lines.append(f"・情報元に名前があるメンバー: {m['missing']}")
    lines.append("公式の記事・ページで出演を確かめてください（予定は変えていません）")
    return "\n".join(lines)


def notify_warnings(dry_run, today):
    """まだ知らせていない、申込・締切の記載ミスの可能性、会場を取り込めていない可能性、出演メンバーの食い違いの可能性を、
    それぞれ 1 件の通知で送る。"""
    sent = load_json(WARNED_PATH, {})  # 項目 → 記録の日付（記事の公開日、または予定の日付）
    kinds = [
        ("記載ミスの可能性", load_json(WARNINGS_PATH, []), warning_key, build_warning_message, WARNINGS_TITLE,
         lambda w: w["published"]),
        ("会場を取り込めていない可能性", load_json(MISSED_PATH, []), lambda m: m["key"], build_missed_message, MISSED_TITLE,
         lambda m: m["date"]),
        ("出演メンバーの食い違いの可能性", load_json(MEMBER_CONFLICTS_PATH, []), lambda m: m["key"], build_conflict_message,
         CONFLICTS_TITLE, lambda m: m["date"]),
        ("出演を取り込めていない可能性", load_json(MISSED_MEMBERS_PATH, []), lambda m: m["key"], build_missed_members_message,
         MISSED_MEMBERS_TITLE, lambda m: m["date"]),
    ]
    recorded = {}
    for label, items, key, build, title, stamp in kinds:
        new = [w for w in items if key(w) not in sent]
        if not new:
            print(f"{label}: 新しいものはありません")
            continue
        message = build(new)
        urls = {w["url"] for w in new}
        if dry_run:
            print(f"[{title}]\n{message}")
            continue
        if not os.environ.get("NTFY_TOPIC"):
            print(f"NTFY_TOPIC が未設定のため{label}を通知しません")
            continue
        send(os.environ["NTFY_TOPIC"], message, title, urls.pop() if len(urls) == 1 else SITE_URL)
        recorded |= {key(w): stamp(w) for w in new}
        print(f"{label}を通知しました（{len(new)} 件）")
    if not recorded:
        return
    # 記録の日付から WARN_DAYS 日を過ぎたものは捨てる（記載ミスは記事の公開日、会場は予定の日付）。
    # 記事の取得に失敗して警告が空になった回に捨てると、次の回に同じものを送り直してしまうので、今の警告では判断しない
    cutoff = (date.fromisoformat(today) - timedelta(days=WARN_DAYS + 1)).isoformat()
    sent = {k: p for k, p in sent.items() if p >= cutoff} | recorded
    os.makedirs(os.path.dirname(WARNED_PATH), exist_ok=True)
    with open(WARNED_PATH, "w", encoding="utf-8") as f:
        json.dump(sent, f, ensure_ascii=False, indent=1)


def send(topic, message, title=TITLE, click=SITE_URL, priority=None):
    payload = {"topic": topic, "title": title, "message": message, "click": click}
    if priority:
        payload["priority"] = priority
    body = json.dumps(payload, ensure_ascii=False)
    # ntfy.sh は IPv6 を /64 単位で数えるので、同じネットワークの他の利用者と 1 日の上限を共有してしまう。IPv4 で送る
    result = subprocess.run(["curl", "-4", "-sS", "--fail-with-body", "--max-time", "15", "--data-binary", "@-", NTFY_URL],
                            input=body.encode(), capture_output=True)
    if result.returncode != 0:  # 本文に ntfy のエラーコードが入っている。トピック名は含まれない
        raise SystemExit(f"送信に失敗しました: {result.stdout.decode()} {result.stderr.decode()}".strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("old", nargs="?", default="HEAD~1", help="前のコミット（既定: HEAD~1）")
    parser.add_argument("new", nargs="?", default="HEAD", help="後のコミット（既定: HEAD）")
    parser.add_argument("--dry-run", action="store_true", help="送らずに本文を表示する")
    parser.add_argument("--today", default=datetime.now(JST).date().isoformat(), help="これより前の日付を除く（既定: 今日）")
    parser.add_argument("--warnings", action="store_true", help="申込・締切の記載ミスの可能性を知らせる")
    parser.add_argument("--record", action="store_true", help="作業中の CSV の変化を Web 版の「最近の更新」に記録する")
    args = parser.parse_args()

    if args.record:
        record_updates(args.today, datetime.now(JST).strftime("%Y-%m-%dT%H:%M"), dry_run=args.dry_run)
        return
    load_env()
    if args.warnings:
        notify_warnings(args.dry_run, args.today)
        return
    schedule = read_pair(args.old, args.new, "schedule.csv")
    deadlines = read_pair(args.old, args.new, "deadlines.csv")
    changes = diff_schedule(*schedule, args.today) if schedule else ([], [], [])
    message, important = build_message(*changes, diff_deadlines(*deadlines, args.today) if deadlines else [])
    if switched_reading(args.old, args.new) and message is not None:
        message, important = switch_message(*changes), False
    title = IMPORTANT_TITLE if important else TITLE
    if message is None:
        print("通知する変更なし")
    elif args.dry_run:
        print(f"[{title}]\n{message}")
    elif not os.environ.get("NTFY_TOPIC"):
        print("NTFY_TOPIC が未設定のため通知しません")
    else:
        send(os.environ["NTFY_TOPIC"], message, title, priority=IMPORTANT_PRIORITY if important else None)
        print("通知を送りました（重要な変更あり）" if important else "通知を送りました")


if __name__ == "__main__":
    main()
