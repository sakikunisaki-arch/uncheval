"""An MCP connection without a process: tools answer from the in-memory Resolve."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from mcp_types import CallToolResult, TextContent

from resolve_ai_studio.mcp_bridge import ToolInfo, ToolResult, read_result

from .fake_resolve import Resolve
from .scripting import run_script


class FakeConnection:
    def __init__(self, resolve: Resolve | None = None, tools: dict[str, tuple[ToolInfo, Callable[..., Any]]] | None = None) -> None:
        self.resolve, self.label, self.error, self.state = resolve, "fake", "", "ready"
        self.server_version = "0.2.0"
        self.handlers = dict(tools or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []
        #: Runs before a script, to imitate the user doing something in between.
        self.before_script: Callable[[str], ToolResult | None] | None = None
        if resolve is not None:
            self.handlers["run_script"] = (ToolInfo("run_script", "Run a script", {"type": "object", "properties": {"script": {"type": "string"}}}), self._script)

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    @property
    def tools(self) -> dict[str, ToolInfo]:
        return {name: info for name, (info, _) in self.handlers.items()}

    def _script(self, script: str, timeout: int = 10) -> Any:
        return run_script(self.resolve, script)

    async def call(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = 90) -> ToolResult:
        self.calls.append((name, arguments or {}))
        if name == "run_script" and self.before_script:
            replaced = self.before_script(arguments["script"])
            if replaced is not None:
                return replaced
        data = self.handlers[name][1](**(arguments or {}))
        if isinstance(data, ToolResult):
            return data
        return read_result(CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]))
