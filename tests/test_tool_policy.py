import json
import unittest

from uncheval.llm import estimate_tokens
from uncheval.mcp_bridge import ToolInfo
from uncheval.studio_tools import TOOLS as STUDIO
from uncheval.tool_policy import (
    ALWAYS_ASKED, BLOCKED, COMPACT, DANGER, EDIT, KNOWN, PLACING, READ, VIEW, NameBook, as_offered, compact, definition, explain, needs_approval, read_arguments, risk_of, verb_of,
)  # fmt: skip

from .fakes.tools import DEFINITIONS


class RiskTest(unittest.TestCase):
    def test_every_tool_is_classified(self):
        self.assertEqual([n for n in {**DEFINITIONS, **STUDIO} if n not in KNOWN], [])
        self.assertLessEqual(COMPACT, set(DEFINITIONS) | set(STUDIO))

    def test_unknown_tools_need_approval(self):
        unknown = ToolInfo("format_disk", "", {})
        self.assertEqual(risk_of("format_disk", None, unknown), DANGER)
        self.assertEqual(risk_of("look", None, ToolInfo("look", "", {}, read_only=True)), READ)
        self.assertEqual(risk_of("odd", None, ToolInfo("odd", "", {}, read_only=True, destructive=True)), DANGER)
        self.assertIn("run_script_unsafe", BLOCKED)

    def test_marker_and_track_actions(self):
        self.assertEqual([risk_of("edit_markers", {"action": a}) for a in ("list", "add", "delete")], [READ, EDIT, DANGER])
        self.assertEqual(risk_of("timeline_manage_track", {"action": "delete"}), DANGER)

    def test_when_to_ask(self):
        table = {"auto": [False, False, False, True], "destructive": [False, False, True, True], "always": [False, True, True, True]}
        for mode, expected in table.items():
            self.assertEqual([needs_approval("x", r, mode) for r in (READ, VIEW, EDIT, DANGER)], expected, mode)

    def test_what_no_setting_can_leave_unasked(self):
        """Whatever puts a clip on a timeline. In the short list, so that nobody has to look for it."""
        self.assertEqual(ALWAYS_ASKED, {"edit_add_clips", "edit_move_clip", "timeline_create", "studio_build_timeline"})
        self.assertLess(PLACING, ALWAYS_ASKED)
        for mode in ("auto", "destructive", "always", "", "something else"):
            self.assertEqual({name for name in ALWAYS_ASKED if not needs_approval(name, risk_of(name), mode)}, set(), mode)


class ArgumentsTest(unittest.TestCase):
    schema = DEFINITIONS["edit_delete_clips"].schema

    def test_broken_arguments_never_run(self):
        for raw in ('{"item_ids": ["a", "b', '["a"]', '{"items": ["a"]}', '{"item_ids": 5.5, "ripple": "maybe"}', "null"):
            value, problem = read_arguments(raw, self.schema)
            self.assertIsNone(value, raw)
            self.assertIn("実行していません", problem, raw)

    def test_harmless_slips_are_corrected(self):
        self.assertEqual(read_arguments('{"item_ids": "a", "ripple": "true", "delete_all_gaps": null}', self.schema)[0], {"item_ids": ["a"], "ripple": True})
        self.assertEqual(read_arguments(json.dumps('{"item_ids": ["a"]}'), self.schema)[0], {"item_ids": ["a"]})
        self.assertEqual(read_arguments("", DEFINITIONS["resolve_get_status"].schema)[0], {})

    def test_missing_arguments_are_named(self):
        self.assertIn("name", read_arguments("{}", DEFINITIONS["timeline_switch"].schema)[1])


class DefinitionTest(unittest.TestCase):
    def test_units_reach_the_model(self):
        f = definition(DEFINITIONS["edit_trim_clip"])["function"]
        self.assertIn("Seconds", f["parameters"]["properties"]["trim_start_sec"]["description"])
        self.assertNotIn("Args", f["description"])
        self.assertNotIn("anyOf", json.dumps(f))

    def test_the_short_list_fits_a_small_context(self):
        """What this app itself says about its tools. test_sibling.py adds the descriptions of the server."""
        size = sum(estimate_tokens(definition(as_offered(t))) for n, t in {**DEFINITIONS, **STUDIO}.items() if n in COMPACT)
        self.assertLess(size, 3600)

    def test_what_a_model_reads_about_linked_clips(self):
        """The server deletes only what is named. This app takes linked clips along."""
        f = definition(as_offered(DEFINITIONS["edit_delete_clips"]))["function"]
        self.assertIn("一緒に消える", f["description"])
        self.assertEqual(f["parameters"]["properties"]["with_linked"]["default"], True)


class ExplainTest(unittest.TestCase):
    def test_ids_are_shown_as_names(self):
        book = NameBook()
        uid = "0a1b2c3d-0000-4000-8000-000000000001"
        book.learn({"tracks": [{"items": [{"item_id": uid, "name": "灯台.mxf", "start_sec": 4.0, "duration_sec": 2.5, "track_index": 1}]}]})
        shown = explain("edit_delete_clips", {"item_ids": [uid], "ripple": True}, book)
        self.assertEqual(shown["rows"][0]["value"], "灯台.mxf（先頭から 4.00 秒、長さ 2.50 秒、トラック 1）")
        self.assertIn("後ろがすべて前へ詰まります。", " ".join(shown["warnings"]))
        self.assertTrue(any("名前を確認できません" in w for w in explain("edit_delete_clips", {"item_ids": [uid]}, NameBook())["warnings"]))

    def test_nothing_is_cut_from_the_card(self):
        script = "\n".join(f"line {n}" for n in range(2000))
        shown = explain("run_script_unsafe", {"script": script}, NameBook())
        self.assertTrue(shown["rows"][0]["value"].endswith("line 1999"))
        many = explain("edit_delete_clips", {"item_ids": [f"0000000{n:03}-aaaa-bbbb" for n in range(60)]}, NameBook())
        self.assertEqual(len(many["rows"][0]["value"].splitlines()), 60)

    def test_the_button_says_what_happens(self):
        verbs = {name: verb_of(name) for name in KNOWN}
        self.assertEqual([verbs[n] for n in ("edit_delete_clips", "mediapool_move_clips", "mediapool_import_media", "studio_build_timeline")], ["削除する", "移動する", "読み込む", "作成する"])
        self.assertEqual(verb_of("wipe_everything"), "実行する")


class CompactTest(unittest.TestCase):
    def test_large_results_stay_valid_and_say_what_is_missing(self):
        data = {"ok": True, "clips": [{"clip_id": f"id{i:04d}", "name": f"clip_{i:04d}.mxf", "path": "X:/" + "a" * 60} for i in range(300)]}
        for limit in (300, 800, 3000, 100_000):
            text = compact(data, limit)
            self.assertLessEqual(estimate_tokens(text), limit)
            value = json.loads(text)
            if limit < 100_000:
                self.assertIn("省略", json.dumps(value, ensure_ascii=False))

    def test_a_long_text_is_only_cut_when_it_does_not_fit(self):
        long = "\n".join(f"{n}|これは {n} 行目の発話です。" for n in range(1, 200))
        self.assertEqual(json.loads(compact({"lines": long}, 100_000))["lines"], long)
        cut = json.loads(compact({"lines": long}, 500))["lines"]
        self.assertIn(f"全 {len(long)} 文字", cut)


if __name__ == "__main__":
    unittest.main()
