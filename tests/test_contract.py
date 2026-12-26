"""Whether the tools of a connected server are the ones that this app knows (contract.py)."""

import copy
import unittest

from uncheval.contract import NEIGHBOURS, RESOLVES, signature, unfit, written
from uncheval.mcp_bridge import ToolInfo
from uncheval.tool_policy import KNOWN, READ, risk_of

from .fakes.connection import SCRIPT
from .fakes.tools import DEFINITIONS

CHANGING = [name for name in NEIGHBOURS if risk_of(name) != READ]


def server(name, change):
    """All tools as they should be, but one, whose list of arguments is `change`d."""
    schema = copy.deepcopy(DEFINITIONS[name].schema)
    change(schema)
    return {**DEFINITIONS, name: ToolInfo(name, "", schema)}


class ContractTest(unittest.TestCase):
    def test_the_stand_in_is_what_the_app_expects(self):
        self.assertEqual({name: signature(info.schema) for name, info in DEFINITIONS.items()}, {name: written(text) for name, text in NEIGHBOURS.items()})
        self.assertEqual(unfit(DEFINITIONS, "0.2.0"), {})
        self.assertEqual([name for name in (*NEIGHBOURS, *RESOLVES) if name not in KNOWN], [])

    def test_every_other_argument_switches_a_change_off(self):
        def without(key):
            return lambda s: (s["properties"].pop(key), s["required"].remove(key) if key in s["required"] else None)

        def other_kind(key):
            return lambda s: s["properties"].update({key: {"type": "array", "items": {"type": "integer"}}})

        def other_default(key):
            return lambda s: s["properties"][key].update({"default": "something else"})

        def other_need(key):
            return lambda s: s["required"].remove(key) if key in s["required"] else s["required"].append(key)

        self.assertGreater(len(CHANGING), 15)
        for name in CHANGING:
            required = DEFINITIONS[name].schema["required"]
            cases = [("replace", lambda s: s["properties"].update({"replace": {"type": "boolean", "default": False}}))]
            for key in DEFINITIONS[name].schema["properties"]:
                cases += [(key, without(key)), (key, other_kind(key)), (key, other_need(key)), *([] if key in required else [(key, other_default(key))])]
            for key, change in cases:
                reasons = unfit(server(name, change), "0.2.0")
                self.assertEqual(list(reasons), [name], key)
                self.assertIn(key, reasons[name])
                self.assertIn("使えません", reasons[name])

    def test_another_choice_counts_as_another_kind(self):
        for change in (lambda values: values.append("ripple"), lambda values: values.remove("lock")):
            self.assertEqual(list(unfit(server("timeline_manage_track", lambda s, c=change: c(s["properties"]["action"]["enum"])), "0.2.0")), ["timeline_manage_track"])

    def test_the_order_and_the_words_do_not_matter(self):
        def reorder(schema):
            schema["properties"] = dict(reversed(schema["properties"].items()))
            for part in schema["properties"].values():
                part["description"], part["title"] = "別の説明", "別の題"

        for name in CHANGING:
            self.assertEqual(unfit(server(name, reorder), "0.2.0"), {}, name)

    def test_reading_stays_on(self):
        for name in set(NEIGHBOURS) - set(CHANGING):
            self.assertEqual(unfit(server(name, lambda s: s["properties"].update({"more": {"type": "string"}})), "0.2.0"), {}, name)

    def test_tools_that_nobody_knows(self):
        schema = {"type": "object", "properties": {}}
        tools = {name: ToolInfo(name, "", schema, read_only=hint) for name, hint in (("edit_everything", None), ("look_at_something", True), ("run_script_unsafe", None))}
        self.assertEqual(list(unfit(tools, "9")), ["edit_everything"], "one that only reads may stay, and one that is never offered needs no reason")

    def test_an_old_server_trims_in_another_way(self):
        """Version 0.1 took the same arguments, but let the ends of linked clips jump to the same frame."""
        for version, off in (("0.1.0", ["edit_trim_clip"]), ("0.1", ["edit_trim_clip"]), ("0.2.0", []), ("0.10", []), ("1.0", []), ("", [])):
            reasons = unfit(DEFINITIONS, version)
            self.assertEqual(list(reasons), off, version)
            self.assertTrue(all(version in reason for reason in reasons.values()))

    def test_strange_lists_do_no_harm(self):
        for schema in ({}, {"properties": None}, {"properties": {"item_id": True}}, {"properties": {"item_id": {}}, "required": None}):
            self.assertEqual(list(unfit({"edit_move_clip": ToolInfo("edit_move_clip", "", schema)}, "0.2.0")), ["edit_move_clip"], schema)

    def test_the_server_of_resolve_may_take_more(self):
        """Without scripts nothing works, so a newer Resolve must not be refused for what this app never sends."""
        def script(change):
            schema = copy.deepcopy(SCRIPT)
            change(schema)
            return list(unfit({"run_script": ToolInfo("run_script", "", schema)}, "21.2"))

        self.assertEqual(script(lambda s: None), [])
        self.assertEqual(script(lambda s: s["properties"].update({"mode": {"type": "string"}, "timeout": {"type": "integer", "default": 30}})), [])
        for change in (
            lambda s: s["properties"].pop("timeout"),
            lambda s: s["properties"].update({"script": {"type": "array", "items": {"type": "string"}}}),
            lambda s: (s["properties"].update({"mode": {"type": "string"}}), s["required"].append("mode")),
        ):
            self.assertEqual(script(change), ["run_script"])


if __name__ == "__main__":
    unittest.main()
