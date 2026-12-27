"""English and Japanese: every text has both, and nothing that a job stores depends on the language."""

import ast
import json
import re
import string
import unittest
from pathlib import Path
from unittest import mock

from uncheval import config, prompts, prompts_english, sorting, transcript
from uncheval.config import load_config
from uncheval.english import ENGLISH
from uncheval.hearing import SPEECH, usual_speech
from uncheval.i18n import keep_language, language, meant, set_language, tr, tr_all
from uncheval.jobs import Jobs
from uncheval.transcript import Line, build_lines, line_for_model, short

from .helpers import INTERVIEW, PROGRAMME, HomeCase, StudioCase
from .test_transcript import clip

SRC = Path(config.__file__).parent
JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff（）、。「」％［］]")
#: Not shown: the words of the data (SPEECH, LANGUAGES), and patterns that look at Japanese text.
PATTERNS = {"i18n.py": {"日本語"}, "hearing.py": {"日本語", "中文"}, "transcript.py": {r"[。！？!?.।؟۔][\"'”’»)]*$", r"[、,，]$|(?:です|ます|した|ません|ですね|ますね|けど|から|ので)$"},
            "jobs.py": {r"(\d+)\s*(?:行目|番目の行|行)(?![数動為])"}, "tool_policy.py": {"[をへ]", "…ほか"}}  # fmt: skip


def fields(text):
    """The numbers of the values in a text. A choice between two words is fine in English only."""
    return {int(name) for _, name, _, _ in string.Formatter().parse(text) if name is not None}


def inside(tree, name):
    """Everything in one function. verb_of makes verbs for buttons, which only Japanese needs."""
    return {id(n) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == name for n in ast.walk(f)}


COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
PATTERN = re.compile(r"/(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*")
QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')


def page_texts(source):
    """The texts of a script: those in t("…") and t`…`, and all others. Comments and patterns are passed over."""
    keys, others = [], []

    def template(at):
        """From behind the opening mark to behind the closing one."""
        text, n = "", 0
        while source[at] != "`":
            if source.startswith("${", at):
                text, n, at = text + f"{{{n}}}", n + 1, code(at + 2, "}")
            elif source[at] == "\\":
                text, at = text + source[at : at + 2].replace("\\n", "\n"), at + 2
            else:
                text, at = text + source[at], at + 1
        return text, at + 1

    def code(at, end=""):
        before = "("  # the last character that was not a space: behind a value, "/" divides
        while at < len(source) and source[at] != end:
            marked = re.search(r"(?<![\w$.])t\(?$", source[max(0, at - 3) : at])
            if comment := COMMENT.match(source, at):
                at = comment.end()
            elif source[at] == "/" and before in "(,=:[!&|?{;>" and (pattern := PATTERN.match(source, at)):
                at, before = pattern.end(), "/"
            elif source[at] == "`":
                text, at = template(at + 1)
                (keys if marked else others).append(text)
                before = "`"
            elif source[at] == '"':
                found = QUOTED.match(source, at)
                (keys if marked and source[at - 1] == "(" else others).append(json.loads(found[0]))
                at, before = found.end(), '"'
            elif source[at] == "{":
                at, before = code(at + 1, "}"), "}"
            else:
                before = before if source[at].isspace() else source[at]
                at += 1
        return at + 1

    code(0)
    return keys, others


class CatalogueTest(unittest.TestCase):
    def check(self, name, key, english):
        self.assertIn(key, english, name)
        self.assertNotRegex(english[key], JAPANESE, name)
        self.assertLessEqual(fields(english[key]), fields(key), key)

    def test_every_text_of_the_program_has_english(self):
        said = {name: getattr(prompts, name) for name in vars(prompts_english) if name.isupper()}
        count = 0
        for path in SRC.glob("*.py"):
            if path.name in ("english.py", "prompts_english.py"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            comments = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
            verbs = inside(tree, "verb_of")
            comments |= verbs
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr) and id(node) not in verbs:
                    self.assertNotRegex("".join(v.value for v in node.values if isinstance(v, ast.Constant)), JAPANESE, f"{path.name}:{node.lineno}")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in comments and JAPANESE.search(node.value):
                    if node.value not in PATTERNS.get(path.name, ()) and node.value not in said.values():
                        self.check(f"{path.name}:{node.lineno}", node.value, ENGLISH)
                        count += 1
        self.assertGreater(count, 700)

    def test_texts_inside_of_functions_are_translated(self):
        """A text that a function gives back as it is would stay Japanese. Words that are stored, or compared with, are meant to."""
        stored = {*prompts.ROLES, *prompts.STAGES, *prompts.SPOKEN_REASONS, prompts.NO_PICTURE, "記号だけ", "同じ文字の連続", "同じ文の繰り返し", "速すぎる発話"}
        for path in SRC.glob("*.py"):
            if path.name in ("english.py", "prompts_english.py", "hearing_worker.py"):  # hearing.py translates what the worker says
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            done = {id(c) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "tr" for a in n.args[:1] for c in ast.walk(a)}
            done |= {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)} | inside(tree, "verb_of")
            for function in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
                for node in ast.walk(function):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in done and JAPANESE.search(node.value):
                        self.assertIn(node.value, stored | PATTERNS.get(path.name, set()) | {"読み取れませんでした。"}, f"{path.name}:{node.lineno}")

    def test_every_text_of_the_page_has_english(self):
        lines = (SRC / "static/english.js").read_text(encoding="utf-8").splitlines()
        english = json.loads("{" + "".join(line for line in lines if line.startswith('  "')).rstrip(",") + "}")
        used = set()
        for path in (SRC / "static").glob("*.js"):
            if path.name == "english.js":
                continue
            keys, others = page_texts(path.read_text(encoding="utf-8"))
            for key in keys:
                self.check(path.name, key, english)
            used |= set(keys)
            self.assertEqual({text for text in others if JAPANESE.search(text)} - {*prompts.ROLES, "なし", "Language / 言語"}, set(), path.name)
        self.assertGreater(len(used), 400)
        self.assertEqual({k for k in english if k not in used} - {*prompts.ROLES, *prompts.SPOKEN_REASONS, prompts.NO_PICTURE}, set(), "nobody shows these")
        self.assertNotRegex((SRC / "static/index.html").read_text(encoding="utf-8"), JAPANESE)

    def test_the_instructions_speak_of_the_words_that_the_model_sees(self):
        lines = [Line(3, 0, 50, kind="silence"), Line(4, 50, 90, "x", unreliable="記号だけ", similar_to=9)]
        self.addCleanup(set_language, "ja")
        set_language("en")
        silent, unclear = (line_for_model(line, clip()) for line in lines)
        self.assertEqual((silent, unclear), ("3|0:00|2.0s|(no speech)", "4|0:02|1.6s|x [unclear audio, similar to 9]"))
        for name, words in (("SORT", ["(no speech)", "unclear audio", *(ENGLISH[w] for w in (*prompts.STAGES, *prompts.SPOKEN_REASONS))]), ("DIGEST_SCAN", ["unclear audio"]), ("DIGEST_COMPOSE", [ENGLISH[w] for w in prompts.ROLES if w != "題名"])):
            for word in words:
                self.assertIn(word, prompts.say(name), name)
        self.assertIn(ENGLISH["守ること"], ENGLISH["ユーザーの追加指示（上の「守ること」と食い違う場合は、上を優先する）:\n{0}"])
        self.assertEqual({n for n in vars(prompts_english) if n.isupper()}, {n for n, v in vars(prompts).items() if n.isupper() and isinstance(v, str) and len(v) > 20})


class SwitchTest(HomeCase):
    def test_values_and_words(self):
        self.assertEqual(tr("カット {0}", 1), "カット 1")
        with mock.patch.dict(ENGLISH, {"{0} 個##x": "{0} {0:item|items}", "{0:+d} 差": "{0:+d} off"}):
            self.assertEqual((tr("{0} 個##x", 1), tr("{0:+d} 差", 2)), ("1 個", "+2 差"))
            set_language("en")
            self.assertEqual([tr("{0} 個##x", n) for n in (0, 1, "1", 2)], ["0 items", "1 item", "1 item", "2 items"])
            self.assertEqual(tr("{0:+d} 差", 2), "+2 off")
        self.assertEqual(tr("訳のない文"), "訳のない文")
        self.assertEqual(tr_all({"enum": ["導入", "画"], "n": 1}), {"enum": ["Opening", "Picture"], "n": 1})

    def test_the_words_of_the_model_are_understood_in_both(self):
        self.assertEqual([meant(w, prompts.ROLES) for w in ("導入", "Opening", " ending ", "x", None, 3)], ["導入", "導入", "締め", "", "", ""])
        answer = {"items": [{"from": 1, "stage": "Drop", "reason": "Retake", "confidence": 90}, {"from": 2, "stage": "外す候補", "reason": "重複", "confidence": 90}, {"from": 3, "stage": "keep", "reason": "None"}]}
        found = sorting.read_verdicts(answer, 1, 3)
        self.assertEqual([(v.stage, v.reason) for v in found.values()], [("drop", "言い直し"), ("drop", "重複"), ("keep", "なし")])

    def test_a_new_user_gets_english(self):
        self.assertEqual((load_config().config.language, config.language_of_settings()), ("en", "en"))
        set_language("en")
        self.assertEqual(usual_speech(), "auto")

    def test_settings_from_before_stay_japanese(self):
        path = config.config_file()
        for text, wanted in (("{}", "ja"), ('{"language": "en"}', "en"), ('{"language": "ja"}', "ja"), ('{"language": "xx"}', "ja"), ('{"temperature": 0.5, "language": "en", ', "en"), ("{broken", "ja")):
            path.write_text(text, encoding="utf-8")
            self.assertEqual((config.language_of_settings(), load_config().config.language), (wanted, wanted), text)


class SpeechTest(unittest.TestCase):
    """Other languages than Japanese, in the transcript."""

    def lines(self, *segments):
        return build_lines(clip(), list(segments))

    def words(self, start, text, step=0.4):
        return [start, start + step * len(text.split()), text, [[start + step * i, start + step * (i + 1) - 0.05, f" {w}"] for i, w in enumerate(text.split())]]

    def test_ordinary_sentences_are_not_taken_for_noise(self):
        text = "the lighthouse on the island has been shining for more than a hundred years and the people there still take care of it"
        for sentence, wanted in ((text, ""), ("no no no no no no no", "同じ文字の連続"), ("Thank you. Thank you. Thank you. Thank you.", "同じ文字の連続"), ("hahahahahahaha", "同じ文字の連続"), ("あああああああああああ", "同じ文字の連続")):
            line = Line(1, 0, 25 * 60, sentence)
            transcript._mark_unreliable([line], clip())
            self.assertEqual(line.unreliable, wanted, sentence)

    def test_sentences_end_at_a_point_but_not_at_mr(self):
        for word, ends in (("go.", True), ('go."', True), ("Mr.", False), ("J.", False), ("です。", True), ("why?", True), ("है।", True), ("No.", True)):
            self.assertEqual(transcript._ends_sentence(word), ends, word)

    def test_a_long_passage_is_cut_before_a_joint(self):
        lines = [x for x in self.lines(self.words(1, "we walked down to the harbor every single morning and nobody ever asked us what we were doing there")) if x.kind == "speech"]
        self.assertEqual(lines[1].text.split()[0], "and", [x.text for x in lines])

    def test_overlapping_speakers_keep_a_space_between_them(self):
        lines = self.lines([1.0, 5.0, " One two three four.", []], [2.0, 4.0, " Yes.", []])
        self.assertEqual([x.text for x in lines if x.kind == "speech"], ["One two three four. Yes."])

    def test_texts_are_cut_between_words(self):
        self.assertEqual(short("あ" * 90, 60), "あ" * 60)
        text = "word " * 60
        self.assertEqual((short(text, 60), short("short one", 60)), (("word " * 30).strip(), "short one"))
        self.assertEqual(len(short("x" * 400, 60)), 150)

    def test_line_numbers_become_timecodes(self):
        source = mock.Mock(tc=lambda frame: f"T{frame}")
        lines = [Line(n, n * 10, n * 10 + 5) for n in range(1, 13)]
        for text, wanted in (("said again in line 12", "said again in T120"), ("Lines 3-4 repeat it", "T30-T40 repeat it"), ("lines 1 and 2", "T10 and T20"), ("line 99", "99"), ("12 行目で", "T120 で"), ("online 3", "online 3")):
            self.assertEqual(Jobs._with_timecodes(text, lines, source), wanted)


class EnglishTest(StudioCase):
    """The way through the app in English. What comes from the material and from the scripted model is Japanese."""

    def setUp(self):
        super().setUp()
        self.studio()
        self.config.language = "en"
        set_language("en")

    async def test_a_digest(self):
        view = await self.finished_job("digest", seconds=30, speech="auto")
        self.assertEqual((view["state"], view["warnings"], self.hearing.speech, view["spoken"]), ("ready", [], ["auto"], "en"))
        self.assertLessEqual({c["role"] for c in view["cuts"]}, set(prompts.ROLES), "stored as ever")
        first = self.fake.requests[0]
        self.assertTrue(first["messages"][0]["content"].startswith(prompts_english.DIGEST_OUTLINE[:60]))
        self.assertIn('"Opening"', json.dumps(first["response_format"]))
        self.assertNotIn("導入", json.dumps(self.fake.requests, ensure_ascii=False))
        preview = await self.jobs.preview(view["id"])
        done = await self.jobs.build(view["id"], preview["ticket"])
        self.assertTrue(done["build"]["ok"])
        self.assertEqual([c["label"] for c in done["build"]["checks"]][:3], ["Settings", "Number of cuts", "Gaps and overlaps"])
        self.assertNotRegex(json.dumps([preview["changes"], preview["keeps"], done["build"]["checks"]], ensure_ascii=False).replace(view["clip"]["name"], "").replace("島の灯台_PGM", ""), JAPANESE)

    async def test_sorting(self):
        view = await self.finished_job("sort", INTERVIEW)
        self.assertLessEqual({b["reason"] for b in view["blocks"]}, {*prompts.SPOKEN_REASONS, prompts.NO_PICTURE})
        self.assertIn("drop", {b["stage"] for b in view["blocks"]})
        notes = {b["note"] for b in view["blocks"]} - {""}
        self.assertTrue(notes)
        self.assertNotRegex(" ".join(notes), JAPANESE)
        _, table = self.jobs.export(view["id"])
        self.assertTrue(table.startswith("\ufeffGroup,Decided by,"))
        self.assertRegex(table, r"\r\nDrop,AI,Drop,.*,Retake,")

    async def test_a_running_job_keeps_its_language(self):
        keep_language("ja")
        self.assertEqual(language(), "ja")
        job = await self.jobs.create("sort", (await self.clip(PROGRAMME)).id, {})
        self.jobs.start(job["id"])
        set_language("en")
        await self.jobs._tasks[job["id"]]
        self.assertIn("判定する行", json.dumps(self.fake.requests[0], ensure_ascii=False))

    async def test_the_language_that_is_spoken(self):
        self.assertEqual(self.jobs._params("sort", {"speech": "fr"})["speech"], "fr")
        with self.assertRaisesRegex(Exception, "cannot be chosen"):
            self.jobs._params("sort", {"speech": "xx"})
        path = (await self.clip()).path
        self.assertEqual(self.jobs._params("sort", {})["speech"], "ja", "jobs from before")
        heard = await self.hearing.listen(path, keep=True, speech="de")
        self.assertIsNone(self.hearing.known(path, "auto"))
        self.assertIs(self.hearing.known_in_any(path), heard, "the chat takes what is there")
        self.assertEqual(list(SPEECH)[:2], ["auto", "ja"])


if __name__ == "__main__":
    unittest.main()
