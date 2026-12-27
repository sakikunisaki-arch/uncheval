"""What the chat says beforehand, against the code of UnCheval-DaVinci-MCP-Server itself on the in-memory Resolve.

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

from uncheval.config import AppConfig
from uncheval.contract import NEIGHBOURS, signature, unfit, written
from uncheval.llm import estimate_tokens
from uncheval.mcp_bridge import ToolInfo
from uncheval.studio_tools import TOOLS as STUDIO
from uncheval.tool_policy import COMPACT, KNOWN, as_offered, definition

from . import test_changes, test_placing
from .fakes.tools import DEFINITIONS

SOURCE = Path(os.environ.get("UNCHEVAL_DAVINCI_MCP_SERVER_SRC") or Path(__file__).resolve().parents[2] / "UnCheval-DaVinci-MCP-Server" / "src")


def server():
    """Its module, without leaving anything behind in its folder."""
    env = AppConfig(mcp_command="test-server").tools_program().env
    with mock.patch.dict(os.environ, env), mock.patch.object(sys, "path", [str(SOURCE), *sys.path]), mock.patch.object(sys, "dont_write_bytecode", True), mock.patch("logging.basicConfig"):
        return importlib.import_module("uncheval_davinci_mcp_server.server")


def ask(resolve, name, args):
    module = server()
    with mock.patch.object(module.client, "_resolve", resolve), mock.patch("time.sleep"):  # nothing has to settle here
        return getattr(module, name)(**args)


next_to_this = unittest.skipUnless((SOURCE / "uncheval_davinci_mcp_server").is_dir(), "UnCheval-DaVinci-MCP-Server is not next to this folder")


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
    async def test_chat_moves_to_empty_v2_and_back(self):
        self.full(fps="29.97")
        timeline = self.resolve.open.current
        timeline.AddTrack("video")
        shot = self.item()
        original = list(timeline.video[0])
        for destination in (2, 1):
            self.fake.replies = [self.call("edit_move_clip", item_id=shot.uid, track_index=destination, move_linked=False), "完了"]
            _, result = await self.answer()
            self.assertEqual(result["state"], "done", result)
            self.assertIn(shot, timeline.video[destination - 1])
        self.assertEqual(timeline.video, [original, []])
        self.assertEqual(self.ran(), ["edit_move_clip", "edit_move_clip"])

    async def test_lost_reply_after_trim_stops_the_chat_from_trimming_twice(self):
        self.full(mode="auto")
        shot = self.item()
        end, trim = shot.end, shot.SetRightOffset

        def disconnect(*args):
            trim(*args)
            raise ConnectionError("lost reply")

        shot.SetRightOffset = disconnect
        await self.assert_single_trim(shot, end)

    async def test_failed_resolve_readback_stops_the_chat_from_trimming_twice(self):
        self.full(mode="auto")
        shot = self.item()
        end, trim = shot.end, shot.SetRightOffset

        def lose_readback(*args):
            done = trim(*args)
            shot.timeline.GetItemListInTrack = lambda kind, index: None
            shot.timeline.GetUniqueId = lambda: None
            return done

        shot.SetRightOffset = lose_readback
        await self.assert_single_trim(shot, end)

    async def assert_single_trim(self, shot, end):
        call = self.call("edit_trim_clip", item_id=shot.uid, trim_end_frames=2)
        self.fake.replies = [call, call, "確認してください。"]
        await self.say("末尾を削って")
        self.assertEqual(self.ran(), ["edit_trim_clip"])
        self.assertEqual(shot.end, end - 2)
        first, second = self.entries("tool")
        self.assertEqual((first["state"], second["state"]), ("uncertain", "skipped"))
        self.assertIn("実行済みの可能性", first["summary"])


@next_to_this
class SiblingPlaceTest(Through, test_placing.PlaceTest):
    pass


@next_to_this
class SiblingRateTest(Through, test_placing.RateTest):
    pass


@next_to_this
class SiblingMeanwhileTest(Through, test_placing.MeanwhileTest):
    pass


@next_to_this
class ToolListTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tools = {tool.name: ToolInfo(tool.name, tool.description.strip(), tool.input_schema) for tool in asyncio.run(server().mcp.list_tools())}

    def test_the_table_and_the_stand_in_take_what_the_server_takes(self):
        self.assertEqual((set(self.tools), set(DEFINITIONS)), (set(NEIGHBOURS), set(NEIGHBOURS)))
        for name, info in self.tools.items():
            with self.subTest(name):
                self.assertEqual((written(NEIGHBOURS[name]), signature(DEFINITIONS[name].schema)), (signature(info.schema),) * 2)
        self.assertEqual(unfit(self.tools, server().__version__), {})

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
