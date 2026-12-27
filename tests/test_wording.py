"""What people are told about saving, wherever they read it."""

import re
import unittest
from pathlib import Path

from uncheval.english import ENGLISH
from uncheval.prompts import CHAT_RULES

ROOT = Path(__file__).resolve().parents[1]
TRUE = "ライブ保存」が有効だと自動保存されます"  # with the bracket of its name in the README, without it in short lines


class WordingCase(unittest.TestCase):
    def texts(self):
        files = [ROOT / "README.md", ROOT / "README.ja.md", *(p for kind in ("*.py", "*.js", "*.html") for p in (ROOT / "src").rglob(kind))]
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
        for name in ("README.ja.md", "src/uncheval/builder.py", "src/uncheval/static/build.js"):
            self.assertRegex(texts[name], TRUE.replace("」", "」?"), name)
        self.assertRegex(CHAT_RULES, TRUE.replace("」", "」?"))
        self.assertIn('If "Live Save" is on in Resolve, changes are saved automatically.', texts["README.md"])
        self.assertEqual(len(re.findall(r"^\d\. ", CHAT_RULES, re.M)), 8)


class TermsTest(WordingCase):
    """What the people who edit with it call things."""

    def test_terms(self):
        for name, text in self.texts().items():
            for unclear in ("隣の", "隣に", "整数", "小数"):
                self.assertNotIn(unclear, text, name)


class ReadmeTest(WordingCase):
    """The English README and the Japanese one tell the same."""

    def test_same_parts(self):
        texts = self.texts()
        shapes = [[re.match(r"#+|\||```|\d\.|- ", line).group() for line in texts[name].splitlines() if re.match(r"#+ |\||```|\d\. |- ", line)] for name in ("README.md", "README.ja.md")]
        self.assertEqual(*shapes)

    def test_buttons_are_named_as_in_the_window(self):
        shown = " ".join([*ENGLISH.values(), (ROOT / "src/uncheval/static/english.js").read_text(encoding="utf-8").replace('\\"', '"')])
        text = re.sub(r"```.*?```", "", self.texts()["README.md"].split("## For developers")[0], flags=re.S)
        for name in ("Make a draft", "Send to Resolve", "Judge", "Fit length", "Spoken language", "Detect automatically", "Notes for the model", "More actions",
                     "Compare with a finished edit", "Export as CSV", "Clear all", "Delete the unfinished one", "Settings against dropping too much", "Reconnect",
                     "Where the servers are", "Save and check the connection", "Transcribe the audio and use it", "Do not run", "Description by the server",
                     "Connection to Resolve", "System prompt", "Audio crossfade", "Fade out at the end", "The outline made from this summary", "Other projects",
                     "This may already have been carried out", "Not available right now"):
            self.assertIn(name, shown)
            self.assertIn(name, text)

    def test_start_files_can_be_read_everywhere(self):
        for name in ("start_win.bat", "start_mac.command"):
            self.assertTrue((ROOT / name).read_bytes().isascii(), name)
