"""Connections to MCP servers over stdio.

Each connection is opened and closed by one task that owns it. The MCP library ties its
cancel scopes to the task that entered them, so opening in one request and closing in
another (as the first version did) breaks the connection or leaves processes behind.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, PaginatedRequestParams

from .config import Program, data_dir
from .i18n import tr

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 25.0
CALL_TIMEOUT = 90.0
MAX_LOG_BYTES = 1_000_000
#: With these answers a server has refused the request itself. After anything else it may have worked on it.
NOT_RUN = {INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS}


def maybe_done(reason: str) -> str:
    """What people read about a change that was sent and never confirmed. Nothing in this app sends it again."""
    return tr("実行済みの可能性があります。{0}同じ命令は送り直していません。Resolve の画面で確かめてください。", reason)


@dataclass(frozen=True)
class ToolInfo:
    name: str
    description: str
    schema: dict[str, Any]
    read_only: bool | None = None
    destructive: bool | None = None


@dataclass
class ToolResult:
    """What a tool call really did. `ok` is only true when the server says it worked."""

    ok: bool
    data: Any = None
    error: str = ""
    images: list[dict[str, str]] = field(default_factory=list)
    #: The call was sent and nobody knows how it ended, so Resolve may have carried it out.
    uncertain: bool = False
    #: False when the call has never left this app.
    sent: bool = True


class MCPConnection:
    def __init__(
        self,
        label: str,
        find: Callable[[], Program],
        *,
        check: Callable[[dict[str, ToolInfo], str], dict[str, str]] = lambda tools, version: {},
        gate: asyncio.Lock | None = None,
        on_change: Callable[[], None] | None = None,
        connect_timeout: float = CONNECT_TIMEOUT,
    ) -> None:
        self.label = label
        #: Asked before every start, so that a server which was put in place meanwhile is found.
        self._find = find
        self.program = Program()
        self.state = "off"  # off / absent / connecting / ready / failed
        self.error = ""
        self.server_name = self.server_version = ""
        self.tools: dict[str, ToolInfo] = {}
        #: Tools of the connected server that must not be used, with the reason (see contract.py).
        self.unfit: dict[str, str] = {}
        self._check = check
        self.connect_timeout = connect_timeout
        self._session: ClientSession | None = None
        self._owner: asyncio.Task[None] | None = None
        self._restart: asyncio.Task[bool] | None = None
        self._over = False
        self._stop = asyncio.Event()
        self._lifecycle = asyncio.Lock()
        # Shared by all connections: Resolve's scripting interface is used by one call at a time.
        self._gate = gate or asyncio.Lock()
        self._on_change = on_change or (lambda: None)

    @property
    def ready(self) -> bool:
        return self.state == "ready" and self._session is not None

    # -- lifecycle -----------------------------------------------------------------------

    async def start(self, *, again: bool = True) -> bool:
        """(Re)connect. Returns whether the server is usable; the reason is in `error`.

        Without `again`, a connection that works by the time it is this one's turn is left alone.
        """
        async with self._lifecycle:
            if self._over or (self.ready and not again):
                return self.ready
            await self._shut_down()
            self.program = program = self._find()
            if not program.command:
                self._set("absent", program.missing)
                return False
            if any(c in program.command for c in "/\\") and not Path(program.command).is_file():
                self._set("failed", tr("プログラムが見つかりません: {0}", program.command))
                return False
            self._stop = asyncio.Event()
            started: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._set("connecting")
            self._owner = asyncio.create_task(self._own(started, self._stop), name=f"mcp-{self.label}")
            try:
                await asyncio.wait_for(asyncio.shield(started), self.connect_timeout)
                return True
            except TimeoutError:
                reason = tr("{0:.0f} 秒待っても応答がありません。", self.connect_timeout)
            except Exception as exc:  # the owner reports why it could not start
                reason = str(exc) or type(exc).__name__
            await self._shut_down()
            self._set("failed", reason)
            return False

    async def reach(self, patience: float) -> bool:
        """Connect if need be. A server that hangs keeps nobody waiting longer than this; the try goes on behind."""
        if not self.ready:
            if self._restart is None or self._restart.done():
                self._restart = asyncio.create_task(self.start(again=False))
            await asyncio.wait({self._restart}, timeout=patience)
        return self.ready

    async def stop(self) -> None:
        """For good: other settings make another connection."""
        self._over = True
        if self.state == "connecting":  # nobody has to wait for the end of it
            self._stop.set()
        async with self._lifecycle:
            await self._shut_down()
            self._set("off")

    async def _shut_down(self) -> None:
        owner, self._owner, self._session = self._owner, None, None
        if owner is None:
            return
        self._stop.set()
        done, _ = await asyncio.wait({owner}, timeout=6)
        if not done:
            owner.cancel()
            await asyncio.wait({owner}, timeout=6)

    async def _own(self, started: asyncio.Future[None], stop: asyncio.Event) -> None:
        """Enter and leave every context manager of the connection in this one task."""
        reason = tr("接続が切れました。")
        errlog = _open_log(self.label)
        log_start = errlog.tell()
        try:
            params = StdioServerParameters(command=self.program.command, args=self.program.args, env=self.program.env)
            async with stdio_client(params, errlog=errlog) as (raw_read, write):
                # Relay the incoming stream, so that the end of the server process is noticed
                # immediately instead of at the next call.
                send, read = anyio.create_memory_object_stream[Any](0)

                async def relay() -> None:
                    async with send:
                        async for item in raw_read:
                            await send.send(item)
                    stop.set()

                relay_task = asyncio.create_task(relay())
                try:
                    async with ClientSession(read, write) as session:
                        init = asyncio.ensure_future(self._handshake(session))
                        waiter = asyncio.ensure_future(stop.wait())
                        await asyncio.wait({init, waiter}, return_when=asyncio.FIRST_COMPLETED)
                        waiter.cancel()
                        if not init.done():
                            init.cancel()
                            raise ConnectionError("Connection closed")
                        init.result()
                        self._session = session
                        self._set("ready")
                        started.set_result(None)
                        await stop.wait()
                finally:
                    relay_task.cancel()
        except asyncio.CancelledError:
            pass
        except BaseException as exc:
            reason = _explain(exc)
            if not started.done() and "closed" in reason.lower():
                said = _last_log_line(self.label, log_start)
                reason = tr("起動直後に終了しました。") + (tr("最後の出力: {0}", said) if said else "")
            log.warning("MCP %s ended: %s", self.label, reason)
        finally:
            errlog.close()
            self._session = None
            if not started.done():
                started.set_exception(ConnectionError(reason))
                started.exception()  # start() may have stopped waiting already
            elif self._owner is asyncio.current_task():
                self._set("failed", tr("接続が切れました。サーバーのプログラムが終了しています。"))

    async def _handshake(self, session: ClientSession) -> None:
        init = await session.initialize()
        self.server_name = getattr(init.server_info, "name", "") or ""
        self.server_version = getattr(init.server_info, "version", "") or ""
        tools: dict[str, ToolInfo] = {}
        cursor: str | None = None
        while True:
            page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
            for tool in page.tools:
                notes = tool.annotations
                tools[tool.name] = ToolInfo(
                    name=tool.name,
                    description=(tool.description or "").strip(),
                    schema=tool.input_schema or {"type": "object", "properties": {}},
                    read_only=getattr(notes, "read_only_hint", None),
                    destructive=getattr(notes, "destructive_hint", None),
                )
            cursor = page.next_cursor
            if not cursor:
                break
        self.tools, self.unfit = tools, self._check(tools, self.server_version)

    def _set(self, state: str, error: str = "") -> None:
        if (state, error) == (self.state, self.error) and state != "ready":
            return
        self.state, self.error = state, error
        self._on_change()

    # -- calls ---------------------------------------------------------------------------

    async def call(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = CALL_TIMEOUT) -> ToolResult:
        """Call a tool. Never raises for tool or connection problems, except when cancelled.

        A call is sent once and never again: when the answer is lost, nobody knows whether it was carried
        out, and a change that happens twice is worse than one that has to be looked at.
        """
        if not self.ready:
            return self._unsent()
        async with self._gate:
            session = self._session
            if session is None:
                return self._unsent()
            try:
                raw = await asyncio.wait_for(session.call_tool(name, arguments or {}), timeout)
            except TimeoutError:
                # A server that stopped answering cannot be trusted with the next call.
                self._session = None
                self._restart = asyncio.create_task(self.start())
                return ToolResult(False, error=tr("{0:.0f} 秒待っても、サーバーから応答がありませんでした。", timeout), uncertain=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code, reason = getattr(getattr(exc, "error", None), "code", 0), _explain(exc)
                if code in NOT_RUN:
                    return ToolResult(False, error=tr("サーバーが命令を受け付けませんでした（{0}）。", reason))
                lost = tr("応答を受け取る前に、サーバーとの接続が切れました。")
                return ToolResult(False, error=lost if "closed" in reason.lower() else tr("サーバーの応答を受け取れませんでした（{0}）。", reason), uncertain=True)
        answer = read_result(raw)
        if name == "run_script" and "timed out" in answer.error:  # Resolve's own server gave up on a script half-way
            answer.uncertain = True
        return answer

    def _unsent(self) -> ToolResult:
        return ToolResult(False, error=self.problem, sent=False)

    @property
    def problem(self) -> str:
        """Why nothing can be sent now, or an empty string."""
        if self.ready:
            return ""
        return self.error or (tr("サーバーにつないでいる途中です。") if self.state in ("ready", "connecting") else tr("サーバーに接続していません。"))


class ScriptFailure(Exception):
    """A Resolve script raised, or could not be run.

    `uncertain` means that it was to change something and nobody knows whether it did. The message
    says so then, and `reason` is only what went wrong.
    """

    def __init__(self, reason: str, *, uncertain: bool = False) -> None:
        super().__init__(maybe_done(reason) if uncertain else reason)
        self.reason, self.uncertain = reason, uncertain


def read_result(raw: Any) -> ToolResult:
    """Turn an MCP result into data plus an honest success flag."""
    texts: list[str] = []
    images: list[dict[str, str]] = []
    for part in raw.content or []:
        if getattr(part, "type", "") == "text":
            texts.append(part.text)
        elif getattr(part, "type", "") == "image":
            images.append({"mime": part.mime_type or "image/png", "data": part.data})
    text = "\n".join(texts).strip()
    data: Any = _unwrap(_parse(text))
    structured = getattr(raw, "structured_content", None)
    if structured is not None and (data in ("", None) or isinstance(structured, dict) and structured.get("uncertain") is True):
        data = structured

    error = ""
    if raw.is_error:
        error = error_text(data) or tr("サーバーがエラーを返しました。")
    elif isinstance(data, dict):
        if data.get("ok") is False or data.get("success") is False:
            error = error_text(data) or tr("失敗しました（理由は返されていません）。")
        elif data.get("error") and data.get("ok") is not True:
            error = error_text(data)
    uncertain = isinstance(data, dict) and data.get("uncertain") is True
    return ToolResult(ok=not error and not uncertain, data=data, error=error, images=images, uncertain=uncertain)


def _parse(text: str) -> Any:
    if text[:1] in "{[":
        try:
            return json.loads(text)
        except ValueError:
            pass
    return text


def _unwrap(data: Any) -> Any:
    """Some tools return a complete MCP result as text inside the result."""
    if isinstance(data, dict) and set(data) <= {"content", "isError", "is_error", "structuredContent"}:
        parts = data.get("content")
        if isinstance(parts, list):
            return _parse("\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)))
    return data


def error_text(data: Any) -> str:
    """What the server itself says about a failure, or an empty string."""
    if isinstance(data, dict):
        value = data.get("error") or data.get("message") or data.get("detail")
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) if value else ""
    return str(data or "")


def _explain(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, FileNotFoundError):
        return tr("プログラムが見つかりません。")
    if isinstance(exc, PermissionError):
        return tr("プログラムを起動する権限がありません。")
    return getattr(getattr(exc, "error", None), "message", "") or str(exc) or type(exc).__name__


def _log_path(label: str) -> Path:
    safe = "".join(c if c.isascii() and c.isalnum() else "-" for c in label) or "server"
    return data_dir() / "logs" / f"mcp-{safe}.log"


def _open_log(label: str) -> TextIO:
    """The server's stderr. A real file is required: a windowed app has no stderr to inherit."""
    path = _log_path(label)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if path.exists() and path.stat().st_size < MAX_LOG_BYTES else "w"
    stream = path.open(mode, encoding="utf-8", errors="replace")
    stream.seek(0, 2)
    return stream


def _last_log_line(label: str, start: int = 0) -> str:
    try:
        written = _log_path(label).read_bytes()[start:].decode("utf-8", "replace")
    except OSError:
        return ""
    lines = written.strip().splitlines()
    return lines[-1].strip()[:300] if lines else ""
