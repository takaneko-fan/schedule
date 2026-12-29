"""運用の確認（2026-12-29）で直した点のテスト: AI 利用料をすべての呼び出しで数える、同じ食い違いを記録し直さない。

AI の返事は偽物で、通信しない。
実行: python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

import fetch_schedule as fs  # noqa: E402


def output(func, *args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        func(*args)
    return buf.getvalue()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class AiCostTest(unittest.TestCase):
    def setUp(self):
        fs.AI_USAGE.clear()
        self.addCleanup(fs.AI_USAGE.clear)

    def post(self, url, body, reply):
        with mock.patch.object(fs.urllib.request, "urlopen", return_value=FakeResponse(json.dumps(reply).encode())):
            return fs.post_json(url, body, {})

    def test_counts_every_call(self):
        """参加メモ以外（公式 X・記事・画像の読み取りなど）も、post_json を通る呼び出しはすべて数える。"""
        self.post(fs.OPENAI_URL, {"model": "gpt-5.6-luna"},
                  {"usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                             "prompt_tokens_details": {"cached_tokens": 200}}})
        self.post(fs.OPENAI_URL, {"model": "gpt-5.6-luna"}, {"usage": {"prompt_tokens": 500, "completion_tokens": 50}})
        self.post(fs.GEMINI_URL.format(model="gemini-3.1-flash-lite"), {"contents": []},
                  {"usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 30, "thoughtsTokenCount": 10}})
        self.assertEqual(fs.AI_USAGE, {"gpt-5.6-luna": [1500, 200, 150], "gemini-3.1-flash-lite": [400, 0, 40]})
        # (1300×0.20 + 200×0.02 + 150×1.20 + 400×0.25 + 40×1.50) / 100 万 = $0.000604
        text = output(fs.print_ai_cost)
        self.assertIn("$0.0006", text)
        self.assertIn("入力 1,900 / 出力 190 トークン", text)

    def test_no_call_and_unknown_model(self):
        self.assertIn("なし", output(fs.print_ai_cost))
        text = output(fs.print_ai_cost, {"gpt-9": [100, 0, 10]})
        self.assertIn("gpt-9 の料金が MEMO_PRICES にない", text)

    def test_other_reply_is_ignored(self):
        """使用量のない返事（AI 以外）は数えない。"""
        self.post("https://example.invalid/api", {}, {"ok": True})
        self.assertEqual(fs.AI_USAGE, {})


class ReadCompareTest(unittest.TestCase):
    def save(self, compares, path):
        folder = os.path.dirname(path)
        reader = fs.OfficialReader(provider="openai", key="", post_path=os.path.join(folder, "post_ai.json"),
                                   page_path=os.path.join(folder, "page_ai.json"))
        reader.compare = list(compares)
        with mock.patch.object(fs, "READ_COMPARE_PATH", path):
            return output(reader.save)

    def test_same_compare_is_recorded_once(self):
        """毎回の更新で同じ食い違いが出ても、記録は 1 回だけ（新しい食い違いだけ足す）。"""
        a = {"where": "記事 2026-08-08 https://example.invalid/a", "field": "venue", "rule": "TFTホール1000",
             "ai": "東京：TFTホール1000"}
        b = {"where": "記事 2026-11-18 https://example.invalid/b", "field": "members", "rule": "涼海すう", "ai": "グループ（全員）"}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "read_compare.jsonl")
            self.assertIn("ルールとの食い違い 1 件（うち新しく記録 1 件）", self.save([a], path))
            self.assertIn("ルールとの食い違い 2 件（うち新しく記録 1 件）", self.save([a, b], path))
            self.save([a, b], path)
            with open(path, encoding="utf-8") as f:
                lines = [json.loads(line) for line in f]
        self.assertEqual([(c["field"], c["ai"]) for c in lines], [("venue", "東京：TFTホール1000"), ("members", "グループ（全員）")])

    def test_changed_value_is_recorded(self):
        """同じ場所・項目でも、値が変われば新しい食い違いとして足す。壊れた行は飛ばす。"""
        a = {"where": "ページ x", "field": "start", "rule": "18:00", "ai": "18:30"}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "read_compare.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{壊れた行\n" + json.dumps({"at": "2026-12-28T09:17", **a}, ensure_ascii=False) + "\n")
            self.assertIn("うち新しく記録 1 件", self.save([dict(a, ai="19:00")], path))


if __name__ == "__main__":
    unittest.main()
