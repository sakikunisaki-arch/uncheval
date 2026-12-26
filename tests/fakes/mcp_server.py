"""A stdio MCP server with the bundled server's `run_script` and the sibling's chat tools.

    python -m tests.fakes.mcp_server            the demo project (FAKE_FPS / FAKE_SIZE change it)

Used by the end-to-end tests and for looking at the interface without DaVinci Resolve. Names of tools in
FAKE_DIE (does its work, then the process ends without an answer) and FAKE_OTHER (takes one argument more)
make it misbehave. FAKE_DIARY is a file for the names of the calls that arrive, scripts not counted.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .connection import SCRIPT
from .fake_resolve import demo
from .scripting import run_script
from .tools import sibling_tools


async def main() -> None:
    width, _, height = os.environ.get("FAKE_SIZE", "3840x2160").partition("x")
    resolve = demo(os.environ.get("FAKE_FPS", "24"), (int(width), int(height)))
    delay, diary = float(os.environ.get("FAKE_DELAY", "0.05")), os.environ.get("FAKE_DIARY")
    dying, other = (os.environ.get(name, "").split(",") for name in ("FAKE_DIE", "FAKE_OTHER"))
    tools = sibling_tools(resolve)
    for name in filter(None, other):
        tools[name][0].schema["properties"]["replace"] = {"type": "boolean", "default": False}
    listing = [types.Tool(name=i.name, description=i.description, input_schema=i.schema) for i, _ in tools.values()]
    listing.append(types.Tool(name="run_script", description="Execute a sandboxed Python script.", input_schema=SCRIPT))

    async def list_tools(ctx, params):  # noqa: ARG001
        return types.ListToolsResult(tools=listing)

    async def call_tool(ctx, params):  # noqa: ARG001
        await asyncio.sleep(delay)
        arguments = params.arguments or {}
        if diary and params.name != "run_script":
            with open(diary, "a", encoding="ascii") as book:
                book.write(f"{params.name}\n")
        answer = run_script(resolve, arguments["script"]) if params.name == "run_script" else tools[params.name][1](**arguments)
        if params.name in dying:
            os._exit(3)
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(answer, ensure_ascii=False))])

    server = Server("fake-resolve", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
