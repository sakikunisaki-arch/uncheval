"""What the chat says beforehand, against the code of davinci-resolve-mcp itself on the in-memory Resolve.

The other tests act through an imitation of that server. These tell when the server trims, moves,
places or deletes in another way than the forecast expects. They need its folder next to this one.
"""

import asyncio
import importlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from uncheval.llm import estimate_tokens
from uncheval.mcp_bridge import ToolInfo
from uncheval.studio_tools import TOOLS as STUDIO
from uncheval.tool_policy import COMPACT, KNOWN, as_offered, definition, simplify

from . import test_changes, test_placing
from .fakes.tools import DEFINITIONS

SOURCE = Path(os.environ.get("DAVINCI_RESOLVE_MCP_SRC") or Path(__file__).resolve().parents[2] / "davinci-resolve-mcp" / "src")


def server():
    """Its module, without leaving anything behind in its folder."""
    with mock.patch.object(sys, "path", [str(SOURCE), *sys.path]), mock.patch.object(sys, "dont_write_bytecode", True), mock.patch("logging.basicConfig"):
        return importlib.import_module("davinci_resolve_mcp.server")


def ask(resolve, name, args):
    module = server()
    with mock.patch.object(module.client, "_resolve", resolve), mock.patch("time.sleep"):  # nothing has to settle here
        return getattr(module, name)(**args)


next_to_this = unittest.skipUnless((SOURCE / "davinci_resolve_mcp").is_dir(), "davinci-resolve-mcp is not next to this folder")


@next_to_this
class SiblingTest(test_changes.ForecastTest):
    def act(self, name, args):
        return ask(self.resolve, name, args)


class Through:
    """The same from the question in the chat to the card afterwards."""

    def studio(self, *args, **more):
        super().studio(*args, **more)
        for name, (info, _) in self.connection.handlers.items():
            if name in DEFINITIONS:
                self.connection.handlers[name] = (info, self.through(name))

    def through(self, tool):
        return lambda **given: ask(self.resolve, tool, given)


@next_to_this
class SiblingChatTest(Through, test_changes.ChatTest):
    pass


@next_to_this
class SiblingPlaceTest(Through, test_placing.PlaceTest):
    pass


@next_to_this
class SiblingRateTest(Through, test_placing.RateTest):
    pass


@next_to_this
class SiblingMeanwhileTest(Through, test_placing.MeanwhileTest):
    pass


def takes(schema) -> dict[str, tuple]:
    """The arguments of a tool: what kind each one is, and whether it has to be there."""
    plain = simplify(schema)
    return {key: (part.get("type"), part.get("enum"), key in plain.get("required", [])) for key, part in plain["properties"].items()}


@next_to_this
class ToolListTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tools = {tool.name: ToolInfo(tool.name, tool.description.strip(), tool.input_schema) for tool in asyncio.run(server().mcp.list_tools())}

    def test_the_stand_in_takes_what_the_server_takes(self):
        for name, info in DEFINITIONS.items():
            with self.subTest(name):
                self.assertEqual(takes(info.schema), takes(self.tools[name].schema))

    def test_every_tool_is_classified(self):
        self.assertEqual([name for name in self.tools if name not in KNOWN], [])

    def test_the_short_list_fits_a_small_context(self):
        size = sum(estimate_tokens(definition(as_offered(tool))) for name, tool in {**self.tools, **STUDIO}.items() if name in COMPACT)
        self.assertLess(size, 4700, "8192 tokens is what a server gives a model unless it is told otherwise")

    def test_what_a_model_reads_about_linked_clips(self):
        """The server deletes only what is named and says so. This app takes linked clips along."""
        text = json.dumps(definition(as_offered(self.tools["edit_delete_clips"])), ensure_ascii=False)
        self.assertIn("一緒に消える", text)
        self.assertNotIn("linked sound stays", text)


if __name__ == "__main__":
    unittest.main()
