"""What people are told about saving, wherever they read it."""

import re
import unittest
from pathlib import Path

from uncheval.prompts import CHAT_RULES

ROOT = Path(__file__).resolve().parents[1]
TRUE = "ライブ保存」が有効だと自動保存されます"  # with the bracket of its name in the README, without it in short lines


class WordingCase(unittest.TestCase):
    def texts(self):
        files = [ROOT / "README.md", *(p for kind in ("*.py", "*.js", "*.html") for p in (ROOT / "src").rglob(kind))]
        self.assertGreater(len(files), 30)
        return {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in files}


class SavingTest(WordingCase):
    """With Live Save turned on, Resolve saves every change by itself. The app cannot see whether it is on."""

    def test_nobody_is_told_that_nothing_is_saved(self):
        for name, text in self.texts().items():
            for line in text.replace("チャットの会話は保存しません", "").splitlines():
                self.assertNotRegex(line, r"保存[はをも]?(しません|していません|しない|されません|していない(?!、とは))", name)

    def test_where_it_is_said(self):
        texts = self.texts()
        for name in ("README.md", "src/uncheval/builder.py", "src/uncheval/static/build.js"):
            self.assertRegex(texts[name], TRUE.replace("」", "」?"), name)
        self.assertRegex(CHAT_RULES, TRUE.replace("」", "」?"))
        self.assertEqual(len(re.findall(r"^\d\. ", CHAT_RULES, re.M)), 8)


class TermsTest(WordingCase):
    """What the people who edit with it call things."""

    def test_terms(self):
        for name, text in self.texts().items():
            for unclear in ("隣の", "隣に", "整数", "小数"):
                self.assertNotIn(unclear, text, name)
