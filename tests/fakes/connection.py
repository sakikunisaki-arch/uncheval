"""An MCP connection without a process: tools answer from the in-memory Resolve."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from mcp_types import CallToolResult, TextContent

from uncheval.contract import unfit
from uncheval.mcp_bridge import ToolInfo, ToolResult, read_result

from .fake_resolve import Resolve
from .scripting import run_script


SCRIPT = {"type": "object", "properties": {"script": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["script"]}


class FakeConnection:
    def __init__(self, resolve: Resolve | None = None, tools: dict[str, tuple[ToolInfo, Callable[..., Any]]] | None = None) -> None:
        self.resolve, self.label, self.error, self.state = resolve, "fake", "", "ready"
        self.server_version = "0.2.0"
        self.handlers = dict(tools or {})
        self.tries, self.next_state = 0, ""
        #: What has really been sent.
        self.calls: list[tuple[str, dict[str, Any]]] = []
        #: Runs before a script, to imitate the user doing something in between.
        self.before_script: Callable[[str], ToolResult | None] | None = None
        if resolve is not None:
            self.handlers["run_script"] = (ToolInfo("run_script", "Run a script", SCRIPT), self._script)

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    @property
    def problem(self) -> str:
        return "" if self.ready else self.error or "サーバーに接続していません。"

    @property
    def tools(self) -> dict[str, ToolInfo]:
        return {name: info for name, (info, _) in self.handlers.items()}

    @property
    def unfit(self) -> dict[str, str]:
        return unfit(self.tools, self.server_version)

    async def reach(self, patience: float) -> bool:  # noqa: ARG002
        """Another try to connect, which works when a test says so."""
        self.tries += 1
        self.state = self.next_state or self.state
        return self.ready

    def _script(self, script: str, timeout: int = 10) -> Any:
        return run_script(self.resolve, script)

    async def call(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = 90) -> ToolResult:
        if not self.ready:
            return ToolResult(False, error=self.problem, sent=False)
        self.calls.append((name, arguments or {}))
        if name == "run_script" and self.before_script:
            replaced = self.before_script(arguments["script"])
            if replaced is not None:
                return replaced
        data = self.handlers[name][1](**(arguments or {}))
        if isinstance(data, ToolResult):
            return data
        return read_result(CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]))
