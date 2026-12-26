"""Connections to real child processes that misbehave."""

import asyncio
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from resolve_ai_studio.mcp_bridge import MCPConnection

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
    def connection(self, chaos="", timeout=25.0):
        return MCPConnection("test", SERVER[0], SERVER[1:], {"CHAOS": chaos, "PYTHONPATH": os.getcwd()}, connect_timeout=timeout)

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
        self.assertEqual((answer.ok, answer.uncertain, c.state, c.ready), (False, True, "failed", False))
        self.assertTrue(await c.start(), "it must be possible to start again")
        await c.stop()

    async def test_a_call_that_hangs_is_given_up_and_the_server_replaced(self):
        c = self.connection()
        await c.start()
        old = (await c.call("pid")).data["pid"]
        answer = await c.call("hang", timeout=1)
        self.assertEqual((answer.ok, answer.uncertain), (False, True))
        await c._restart
        self.assertTrue((await c.call("pid")).ok)
        self.assertFalse(alive(old))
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
        c = MCPConnection("test", str(Path(self.home) / "server.exe"))
        self.assertFalse(await c.start())
        self.assertIn("見つかりません", c.error)


if __name__ == "__main__":
    unittest.main()
