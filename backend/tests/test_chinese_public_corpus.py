"""中文公开语料导入脚本的边界测试。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from scripts.import_chinese_public_corpus import ALLOWED_SOURCE_URLS, PUBLIC_SOURCES, _fetch  # noqa: E402


class ChinesePublicCorpusTest(unittest.TestCase):
    def test_sources_are_fixed_and_unique(self) -> None:
        self.assertEqual(len(PUBLIC_SOURCES), len(ALLOWED_SOURCE_URLS))
        self.assertTrue(all(url.startswith("https://docs.python.org/zh-cn/") for url in ALLOWED_SOURCE_URLS))

    def test_fetch_rejects_unapproved_url_before_network(self) -> None:
        with self.assertRaises(ValueError):
            _fetch("https://example.com/not-approved")

    def test_gold_set_has_unique_cases_and_no_empty_queries(self) -> None:
        from scripts.import_rag_gold_set import read_fixture
        with TemporaryDirectory() as folder:
            path = Path(folder) / "fixture.json"
            cases = [dict(case_id=key, query="缺少" + key, tags=["no-answer"]) for key in ("甲", "乙")]
            path.write_text(json.dumps({"cases": cases}))
            self.assertEqual(read_fixture(path)["cases"], cases)
            for broken in ([cases[0], cases[0]], [dict(cases[0], query=" ")]):
                path.write_text(json.dumps({"cases": broken}))
                with self.assertRaises(SystemExit):
                    read_fixture(path)


if __name__ == "__main__":
    unittest.main()
