"""A stdio MCP server that misbehaves on request, for the connection tests."""

from __future__ import annotations

import os
import sys
import time

if os.environ.get("CHAOS") == "silent":  # starts, but never answers
    time.sleep(3600)
if os.environ.get("CHAOS") == "crash":
    print("ImportError: No module named 'fusionscript'", file=sys.stderr, flush=True)
    sys.exit(1)

from mcp.server.mcpserver import MCPServer  # noqa: E402

server = MCPServer("chaos", version="1")


def note(name: str) -> None:
    """Leaves a trace of the work, so that a test can count how often it was done."""
    if path := os.environ.get("CHAOS_DIARY"):
        with open(path, "a", encoding="ascii") as diary:
            diary.write(f"{name}\n")


@server.tool()
def pid() -> dict:
    """Process id."""
    return {"ok": True, "pid": os.getpid()}


@server.tool()
def boom() -> dict:
    """Raises an exception."""
    raise RuntimeError("Resolve refused the operation")


@server.tool()
def refuse(name: str) -> dict:
    """Answers with ok = false."""
    return {"ok": False, "error": f"Timeline '{name}' already exists."}


@server.tool()
def hang() -> dict:
    """Never returns."""
    note("hang")
    time.sleep(3600)
    return {}


@server.tool()
def die() -> dict:
    """Ends the server process."""
    note("die")
    os._exit(3)


server.run(transport="stdio")
