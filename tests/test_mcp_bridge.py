"""Connections to real child processes that misbehave."""

import asyncio
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import anyio
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, TextContent
from mcp_types.jsonrpc import CONNECTION_CLOSED, INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, PARSE_ERROR, REQUEST_TIMEOUT

from uncheval.config import Program
from uncheval.mcp_bridge import MCPConnection

from .helpers import HomeCase

SERVER = [sys.executable, "-m", "tests.fakes.chaos_server"]


def alive(pid: int) -> bool:
    if sys.platform == "win32":
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, errors="replace").stdout
        return str(pid) in listing
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class BridgeTest(HomeCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.diary = Path(self.home, "diary.txt")

    def connection(self, chaos="", timeout=25.0, **more):
        env = {"CHAOS": chaos, "PYTHONPATH": os.getcwd(), "CHAOS_DIARY": str(self.diary)}
        return MCPConnection("test", lambda: Program(SERVER[0], SERVER[1:], env), connect_timeout=timeout, **more)

    def done(self):
        """What the server was told to do, over all its processes."""
        return self.diary.read_text().split() if self.diary.exists() else []

    async def test_answers_errors_and_reconnecting(self):
        c = self.connection()
        self.assertTrue(await c.start(), c.error)
        raised, refused = await c.call("boom"), await c.call("refuse", {"name": "本編"})
        self.assertEqual((raised.ok, refused.ok), (False, False))
        self.assertIn("boom", raised.error)
        self.assertIn("already exists", refused.error)
        first = (await c.call("pid")).data["pid"]
        self.assertTrue(await c.start())  # reconnecting used to end in CancelledError
        second = (await c.call("pid")).data["pid"]
        self.assertNotEqual(first, second)
        await c.stop()
        self.assertEqual((c.state, alive(first), alive(second)), ("off", False, False))
        self.assertFalse((await c.call("pid")).ok)

    async def test_a_server_that_dies_is_noticed(self):
        c = self.connection()
        await c.start()
        answer = await c.call("die")
        for _ in range(50):
            if c.state == "failed":
                break
            await asyncio.sleep(0.05)
        self.assertEqual((answer.ok, answer.uncertain, answer.sent, c.state, c.ready), (False, True, True, "failed", False))
        self.assertIn("切れました", answer.error)
        later = await c.call("die")
        self.assertEqual((later.ok, later.uncertain, later.sent), (False, False, False), "nobody was there to be told")
        self.assertTrue(await c.start(), "it must be possible to start again")
        self.assertTrue((await c.call("pid")).ok)
        self.assertEqual(self.done(), ["die"], "a new connection does not repeat what was sent before")
        await c.stop()

    async def test_a_call_that_hangs_is_given_up_and_the_server_replaced(self):
        c = self.connection()
        await c.start()
        old = (await c.call("pid")).data["pid"]
        answer = await c.call("hang", timeout=1)
        self.assertEqual((answer.ok, answer.uncertain, c.ready), (False, True, False), "nothing more goes to this server")
        self.assertIn("応答がありません", answer.error)
        self.assertFalse((await c.call("pid")).sent)
        self.assertTrue(await c.reach(20))
        self.assertTrue((await c.call("pid")).ok)
        self.assertFalse(alive(old))
        self.assertEqual(self.done(), ["hang"])
        await c.stop()

    async def test_what_the_server_refuses_itself_has_not_been_done(self):
        c = self.connection()
        await c.start()
        for name, arguments in (("no_such_tool", {}), ("refuse", {}), ("refuse", {"name": ["not", "a", "text"]})):
            answer = await c.call(name, arguments)
            self.assertEqual((answer.ok, answer.uncertain, answer.sent), (False, False, True), answer)
            self.assertTrue(answer.error)
        await c.stop()

    async def test_only_a_refusal_proves_that_nothing_was_done(self):
        """Everything else can come after the work, also an answer that the client does not like."""
        refusals = [MCPError(code, "no") for code in (METHOD_NOT_FOUND, INVALID_PARAMS, INVALID_REQUEST)]
        others = [MCPError(code, "no") for code in (INTERNAL_ERROR, PARSE_ERROR, REQUEST_TIMEOUT, CONNECTION_CLOSED, 1)]
        others += [RuntimeError("Invalid structured content returned by tool"), anyio.ClosedResourceError(), anyio.BrokenResourceError(), OSError("pipe")]
        c = self.connection()
        for error in (*refusals, *others):
            c.state, c._session = "ready", mock.Mock(call_tool=mock.AsyncMock(side_effect=error))
            answer = await c.call("edit", {"a": 1})
            self.assertEqual((answer.ok, answer.sent, answer.uncertain), (False, True, error in others), repr(error))
            self.assertRegex(answer.error, "[ぁ-ん]")
            c._session.call_tool.assert_awaited_once_with("edit", {"a": 1})

    async def test_a_script_that_was_stopped_half_way(self):
        """The server of Resolve gives up on a script after a while and says so. By then some of it has been done."""
        c = self.connection()
        for name, text, open_ in (("run_script", "Script timed out after 60 seconds", True), ("run_script", "NameError: x", False), ("other", "timed out", False)):
            answer = CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
            c.state, c._session = "ready", mock.Mock(call_tool=mock.AsyncMock(return_value=answer))
            self.assertEqual((await c.call(name)).uncertain, open_, (name, text))

    async def test_uncertain_flag_survives_structured_and_text_responses(self):
        c = self.connection()
        data = {"ok": False, "error": "readback failed", "uncertain": True}
        for content in ([], [TextContent(type="text", text="readback failed")]):
            raw = CallToolResult(content=content, structured_content=data)
            c.state, c._session = "ready", mock.Mock(call_tool=mock.AsyncMock(return_value=raw))
            answer = await c.call("edit_move_clip")
            self.assertEqual((answer.ok, answer.uncertain, answer.sent), (False, True, True))
            self.assertEqual(answer.error, "readback failed")
            c._session.call_tool.assert_awaited_once()

    async def test_nothing_to_start(self):
        """Without a program there is no process, no error, and one word about it, however often somebody looks."""
        told = []
        c = MCPConnection("test", lambda: Program(missing="見つかりません。"), on_change=lambda: told.append(c.state))
        for _ in range(3):
            self.assertFalse(await c.start())
        self.assertFalse(await c.reach(5))
        self.assertEqual((c.state, c.error, c.problem, told), ("absent", "見つかりません。", "見つかりません。", ["absent"]))
        self.assertEqual((await c.call("pid")).sent, False)

    async def test_a_server_that_is_put_there_later(self):
        found = [Program(missing="見つかりません。")]
        c = MCPConnection("test", lambda: found[-1])
        await c.start()
        found.append(Program(SERVER[0], SERVER[1:], {"PYTHONPATH": os.getcwd()}))
        self.assertTrue(await c.reach(25), c.error)
        await c.stop()

    async def test_nobody_waits_long_for_a_server_that_hangs(self):
        c = self.connection("silent", timeout=20)
        started = time.monotonic()
        self.assertFalse(await c.reach(0.5))
        self.assertFalse(await c.reach(0.5))
        self.assertEqual(c.state, "connecting", "the first try goes on")
        self.assertIn("途中", c.problem)
        await c.stop()
        self.assertLess(time.monotonic() - started, 9, "closing the app does not wait for the end of the try")
        self.assertFalse(await c.start(), "it has been given up for good")
        self.assertEqual(c.state, "off")

    async def test_a_working_connection_is_left_alone(self):
        """Several parts of the app may find it missing at the same time."""
        c = self.connection()
        await asyncio.gather(c.start(again=False), c.reach(25), c.start(again=False))
        first = (await c.call("pid")).data["pid"]
        await asyncio.gather(c.start(again=False), c.reach(25))
        self.assertEqual((await c.call("pid")).data["pid"], first)
        await c.stop()

    async def test_the_tools_are_compared_when_the_connection_is_made(self):
        seen = []
        c = self.connection(check=lambda tools, version: seen.append((sorted(tools), version)) or {"boom": "使えません。"})
        await c.start()
        self.assertEqual((len(seen), "boom" in seen[0][0], seen[0][1], c.unfit), (1, True, "1", {"boom": "使えません。"}))
        await c.start()
        self.assertEqual(len(seen), 2, "it may be another version by now")
        await c.stop()

    async def test_a_server_that_never_answers(self):
        c = self.connection("silent", timeout=1.5)
        started = time.monotonic()
        self.assertFalse(await c.start())
        self.assertLess(time.monotonic() - started, 14)
        self.assertIn("応答がありません", c.error)

    async def test_the_reason_of_a_crash_is_shown(self):
        c = self.connection("crash")
        self.assertFalse(await c.start())
        self.assertIn("fusionscript", c.error)

    async def test_a_program_that_does_not_exist(self):
        c = MCPConnection("test", lambda: Program(str(Path(self.home) / "server.exe")))
        self.assertFalse(await c.start())
        self.assertIn("見つかりません", c.error)


if __name__ == "__main__":
    unittest.main()
