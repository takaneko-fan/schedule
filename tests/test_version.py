"""バージョンの表記（Web 版のフッター・機能仕様書・CHANGELOG.md）がそろっているかのテスト。

実行: python3 -m unittest discover -s tests
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))

import no_network  # noqa: E402,F401 — テストから外部に通信しない

ROOT = os.path.join(os.path.dirname(__file__), "..")


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class VersionTest(unittest.TestCase):
    def test_web_footer_matches_changelog(self):
        """Web 版のフッターのバージョンは、CHANGELOG.md の最新の節と同じ。"""
        footer = re.search(r'<a class="version"[^>]*>(v\d+\.\d+\.\d+)</a>', read("index.html")).group(1)
        latest = re.search(r"^## (v\d+\.\d+\.\d+)", read("CHANGELOG.md"), re.M).group(1)
        self.assertEqual(footer, latest)

    def test_spec_matches_changelog(self):
        """機能仕様書の「対応するバージョン」は、CHANGELOG.md の最新の節と同じ。"""
        spec = re.search(r"\| 対応するバージョン \| (v\d+\.\d+\.\d+)", read("docs/spec.md")).group(1)
        latest = re.search(r"^## (v\d+\.\d+\.\d+)", read("CHANGELOG.md"), re.M).group(1)
        self.assertEqual(spec, latest)


if __name__ == "__main__":
    unittest.main()
