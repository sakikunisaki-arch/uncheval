"""The Python side of the window: wires the parts together and serves them to the interface."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .agent import Agent, ChatError
from .config import AppConfig, data_dir, load_config, patched, save_config
from .contract import unfit
from .events import EventHub
from .hearing import SPEECH, Hearing
from .i18n import LANGUAGES, language, set_language, tr
from .jobs import JobError, Jobs
from .llm import LLMClient, LLMError
from .mcp_bridge import MCPConnection, ScriptFailure
from .prompts import built_in
from .resolve_api import ResolveApi
from .security import LocalWindowOnly

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"

#: (suggested name, content) -> path that was written, or None when the user cancelled
SaveDialog = Callable[[str, bytes], Awaitable[str | None]]

#: Addresses that the common local servers use by default.
SERVERS = [
    {"name": "LM Studio", "url": "http://localhost:1234/v1"},
    {"name": "llama.cpp", "url": "http://localhost:8090/v1"},
    {"name": "Strata", "url": "http://localhost:8080/v1"},
    {"name": "Ollama", "url": "http://localhost:11434/v1"},
]


class Studio:
    """Everything that lives as long as the window."""

    def __init__(self) -> None:
        loaded = load_config()
        self.config: AppConfig = loaded.config
        self.problems = loaded.problems
        set_language(self.config.language)
        self.hub = EventHub()
        self.save_dialog: SaveDialog | None = None
        self._gate = asyncio.Lock()
        self._connecting: asyncio.Task[None] | None = None
        self.official, self.primary = self._connections()
        self.llm = LLMClient(lambda: self.config)
        self.api = ResolveApi(self.official)
        self.api.on_news = lambda: self.hub.publish("resolve", state=self.api.pulse, error=self.api.pulse_error)
        self.hearing = Hearing()
        self.agent = Agent(lambda: self.config, self.llm, self.primary, self.api, self.hub, self.hearing)
        self.jobs = Jobs(self.api, self.llm, self.hub, self.hearing, config=lambda: self.config)

    def _connections(self) -> tuple[MCPConnection, MCPConnection]:
        """Resolve's own server (scripts) and the tool server of the chat. They may be the same, and each may be missing."""
        cfg = self.config
        shared: dict[str, Any] = {"check": unfit, "gate": self._gate, "on_change": self._connection_changed}
        official = MCPConnection("resolve", cfg.official_program, **shared)
        one, other = cfg.official_program(), cfg.tools_program()
        if one.command and (one.command, one.args) == (other.command, other.args):
            return official, official
        return official, MCPConnection("tools", cfg.tools_program, **shared)

    def _connection_changed(self) -> None:
        self.hub.publish("connections", connections=self.connections())

    def connections(self) -> dict[str, Any]:
        def row(connection: MCPConnection) -> dict[str, Any]:
            return {
                "state": connection.state, "error": connection.error, "tools": len(connection.tools), "unfit": len(connection.unfit),
                "name": connection.server_name, "command": connection.program.command,
            }  # fmt: skip

        return {"official": row(self.official), "primary": row(self.primary)}

    async def connect(self, *, everything: bool = True) -> None:
        """Connect in the background, so that the window is usable at once."""
        if self._connecting and not self._connecting.done():
            return
        wanted = {id(c): c for c in (self.official, self.primary) if everything or not c.ready}
        self._connecting = asyncio.create_task(self._connect(list(wanted.values()), again=everything))

    async def _connect(self, wanted: list[MCPConnection], *, again: bool) -> None:
        await asyncio.gather(*(c.start(again=again) for c in wanted))
        await self.api.refresh()

    async def close(self) -> None:
        self.hub.close()
        if self._connecting:
            self._connecting.cancel()
        await self.agent.stop()
        await self.jobs.shut_down()
        await asyncio.gather(self.official.stop(), self.primary.stop(), return_exceptions=True)

    async def set_config(self, new: AppConfig) -> None:
        old, self.config = self.config, new
        set_language(new.language)
        save_config(new)
        connection = ("mcp_command", "mcp_args", "mcp_env", "official_mcp_command", "official_mcp_args")
        if any(getattr(old, k) != getattr(new, k) for k in connection):
            if self._connecting:  # to what was set before
                self._connecting.cancel()
                self._connecting = None
            await asyncio.gather(self.official.stop(), self.primary.stop(), return_exceptions=True)
            self.official, self.primary = self._connections()
            self.api.connection, self.agent.primary = self.official, self.primary
            await self.connect()

    async def llm_status(self, *, fresh: bool = False) -> dict[str, Any]:
        """Server, models and the model that would be used now."""
        out: dict[str, Any] = {"models": [], "current": None, "error": None, "context": None, "vision": False, "url": self.config.llm_base_url}
        try:
            out["models"] = [m.to_dict() for m in await self.llm.models(fresh=fresh) if m.kind == "llm"]
            model = await self.llm.current_model()
            out.update({"current": model.to_dict(), "context": self.llm.context_of(model), "vision": self.llm.sees_pictures(model)})
            out["context_known"] = bool(self.config.llm_context_tokens or model.context)
        except LLMError as exc:
            out["error"] = {"code": exc.code, "message": str(exc)}
        return out

    def config_view(self) -> dict[str, Any]:
        return {"config": self.config.public_dict(), "problems": self.problems, "servers": SERVERS, "languages": LANGUAGES, "speech_languages": SPEECH, "folder": str(data_dir())}

    def state(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "event_id": self.hub.last_id,
            "connections": self.connections(),
            "resolve": {"state": self.api.pulse, "error": self.api.pulse_error},
            "chat": self.agent.snapshot(),
            "jobs": self.jobs.list(),
            "speech_problem": self.hearing.problem(),
            "native": self.save_dialog is not None,
            **self.config_view(),
        }


# -- requests ---------------------------------------------------------------------------------


class ConfigPatch(BaseModel):
    changes: dict[str, Any]


class Message(BaseModel):
    text: str = Field(max_length=50_000)


class Approval(BaseModel):
    entry: str
    approved: bool


class ModelName(BaseModel):
    model: str


class NewJob(BaseModel):
    kind: Literal["digest", "sort"]
    clips: list[str] = Field(min_length=1, max_length=50)
    params: dict[str, Any] = Field(default_factory=dict)
    format: dict[str, Any] | None = None
    start_tc: str = ""
    by_hand: bool = False


class JobChange(BaseModel):
    params: dict[str, Any] | None = None
    format: dict[str, Any] | None = None
    start_tc: str | None = None
    name: str | None = None


class PlanEdit(BaseModel):
    cuts: list[dict[str, Any]]
    fit: bool = False


class NewCut(BaseModel):
    line_from: int = 0
    line_to: int = 0
    frame: int | None = None
    position: int | None = None


class Step(BaseModel):
    back: bool = True


class Decision(BaseModel):
    ranges: list[tuple[int, int]] = Field(min_length=1, max_length=5000)  # first and last line of each chosen row
    stage: Literal["keep", "check", "drop"] | None = None


class Scope(BaseModel):
    scope: Literal["review", "short"] = "review"
    ticket: str = ""


class TimelineId(BaseModel):
    timeline_id: str


class Seconds(BaseModel):
    seconds: float


def create_app(token: str) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        studio = Studio()
        app.state.studio = studio
        await studio.connect()
        try:
            yield
        finally:
            await studio.close()

    app = FastAPI(title="UnCheval", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(LocalWindowOnly, token=token)

    def studio() -> Studio:
        return app.state.studio

    async def explained(_: Request, exc: Exception) -> JSONResponse:
        code = getattr(exc, "code", "")
        return JSONResponse({"ok": False, "error": str(exc), "code": code}, status_code=409)

    for kind in (JobError, ChatError, ScriptFailure, LLMError, ValueError):
        app.add_exception_handler(kind, explained)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"ok": False, "error": tr("送られた内容が正しくありません。"), "detail": [e["msg"] for e in exc.errors()[:3]]}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("request failed", exc_info=exc)
        return JSONResponse({"ok": False, "error": tr("予期しないエラーです（{0}）。ログに記録しました。", type(exc).__name__)}, status_code=500)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    async def index() -> HTMLResponse:
        """The page reads its language from its first tag (i18n.js), so that it is there before anything is shown."""
        text = (STATIC / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(text.replace('<html lang="en">', f'<html lang="{language()}">'))

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        return studio().state()

    @app.get("/api/events")
    async def events(request: Request, after: int = 0) -> StreamingResponse:
        # A reconnecting page repeats its first address and reports its position in this header.
        seen = request.headers.get("last-event-id", "")
        after = int(seen) if seen.isdigit() else after
        return StreamingResponse(studio().hub.stream(after), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    # connections and settings

    @app.post("/api/refresh")
    async def refresh(retry: bool = False) -> dict[str, Any]:
        """Look at Resolve again. `retry` also reconnects what is not connected."""
        s = studio()
        if retry and not (s.official.ready and s.primary.ready):
            await s.connect(everything=False)
        elif s.official.ready:
            await s.api.refresh()
        return {"ok": True, "resolve": {"state": s.api.pulse, "error": s.api.pulse_error}, "connections": s.connections()}

    @app.post("/api/reconnect")
    async def reconnect() -> dict[str, Any]:
        await studio().connect()
        return {"ok": True}

    @app.patch("/api/config")
    async def change_config(body: ConfigPatch) -> dict[str, Any]:
        s = studio()
        await s.set_config(patched(s.config, body.changes))
        return {"ok": True, **s.config_view()}

    @app.get("/api/prompts")
    async def built_in_prompts() -> dict[str, Any]:
        return {kind: [{"title": title, "text": text} for title, text in rows] for kind, rows in built_in().items()}

    @app.get("/api/tools")
    async def tools() -> dict[str, Any]:
        return {"tools": studio().agent.toolbox()}

    @app.post("/api/open-folder")
    async def open_folder() -> dict[str, Any]:
        folder = data_dir()
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(folder)  # noqa: S606 - our own data folder
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])  # noqa: S603, S607
        return {"ok": True}

    # model server

    @app.get("/api/llm")
    async def llm(fresh: bool = False) -> dict[str, Any]:
        return await studio().llm_status(fresh=fresh)

    @app.post("/api/llm/allow-load")
    async def allow_load(body: ModelName) -> dict[str, Any]:
        s = studio()
        s.llm.may_load.add(body.model)
        return await s.llm_status()

    # project

    @app.get("/api/clips")
    async def clips(q: str = "", offset: int = 0) -> dict[str, Any]:
        s = studio()
        return await s.api.clips(await s.api.project_id(), query=q[:200], offset=max(0, offset), limit=80)

    @app.get("/api/clips/{clip_id}")
    async def clip(clip_id: str) -> dict[str, Any]:
        s = studio()
        return (await s.api.clip(await s.api.project_id(), clip_id)).to_dict()

    @app.get("/api/timelines")
    async def timelines() -> dict[str, Any]:
        s = studio()
        return await s.api.timelines(await s.api.project_id())

    @app.get("/api/timelines/current")
    async def current_timeline() -> dict[str, Any]:
        s = studio()
        return await s.api.timeline_items(await s.api.project_id(), None)

    # guided work

    @app.post("/api/jobs")
    async def new_job(body: NewJob) -> dict[str, Any]:
        s = studio()
        ids = []
        for clip_id in body.clips:
            job = await s.jobs.create(body.kind, clip_id, body.params, format_choice=body.format, start_tc=body.start_tc)
            ids.append(job["id"])
        for job_id in ids:
            s.jobs.start(job_id, by_hand=body.by_hand)
        return {"ok": True, "ids": ids}

    @app.get("/api/jobs/{job_id}")
    async def job(job_id: str) -> dict[str, Any]:
        return studio().jobs.view(job_id)

    @app.patch("/api/jobs/{job_id}")
    async def change_job(job_id: str, body: JobChange) -> dict[str, Any]:
        studio().jobs.configure(job_id, body.model_dump(exclude_none=True))
        return studio().jobs.view(job_id)

    @app.delete("/api/jobs/{job_id}")
    async def delete_job(job_id: str) -> dict[str, Any]:
        await studio().jobs.delete(job_id)
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/start")
    async def start_job(job_id: str, by_hand: bool = False) -> dict[str, Any]:
        studio().jobs.start(job_id, by_hand=by_hand)
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/stop")
    async def stop_job(job_id: str) -> dict[str, Any]:
        await studio().jobs.stop(job_id)
        return {"ok": True}

    @app.put("/api/jobs/{job_id}/plan")
    async def edit_plan(job_id: str, body: PlanEdit) -> dict[str, Any]:
        return studio().jobs.edit_plan(job_id, body.cuts, fit=body.fit)

    @app.post("/api/jobs/{job_id}/undo")
    async def undo(job_id: str, body: Step) -> dict[str, Any]:
        return studio().jobs.undo(job_id, back=body.back)

    @app.post("/api/jobs/{job_id}/cuts")
    async def add_cut(job_id: str, body: NewCut) -> dict[str, Any]:
        return studio().jobs.add_cut(job_id, line_from=body.line_from, line_to=body.line_to, frame=body.frame, position=body.position)

    @app.post("/api/jobs/{job_id}/decide")
    async def decide(job_id: str, body: Decision) -> dict[str, Any]:
        return studio().jobs.decide(job_id, body.ranges, body.stage)

    @app.post("/api/jobs/{job_id}/review-time")
    async def review_time(job_id: str, body: Seconds) -> dict[str, Any]:
        studio().jobs.add_review_time(job_id, body.seconds)
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/compare")
    async def compare(job_id: str, body: TimelineId) -> dict[str, Any]:
        return await studio().jobs.compare(job_id, body.timeline_id)

    @app.post("/api/jobs/{job_id}/preview")
    async def preview(job_id: str, body: Scope) -> dict[str, Any]:
        return await studio().jobs.preview(job_id, body.scope)

    @app.post("/api/jobs/{job_id}/build")
    async def build(job_id: str, body: Scope) -> dict[str, Any]:
        return await studio().jobs.build(job_id, body.ticket, body.scope)

    @app.post("/api/jobs/{job_id}/discard")
    async def discard(job_id: str, body: TimelineId) -> dict[str, Any]:
        return await studio().jobs.discard(job_id, body.timeline_id)

    @app.get("/api/jobs/{job_id}/frames")
    async def job_frames(job_id: str, at: str, size: int = 320) -> dict[str, Any]:
        """Several pictures in one request: Resolve answers one script at a time."""
        offsets = [int(x) for x in at.split(",")[:8] if x.strip().isdigit()]
        return {"frames": await studio().jobs.frames(job_id, offsets, max(64, min(size, 1280)))}

    @app.post("/api/jobs/{job_id}/export")
    async def export(job_id: str) -> dict[str, Any]:
        s = studio()
        name, content = s.jobs.export(job_id)
        if s.save_dialog is None:
            return {"ok": True, "name": name, "content": content}
        path = await s.save_dialog(name, content.encode("utf-8"))
        return {"ok": True, "saved": path, "cancelled": path is None}

    # chat

    @app.post("/api/chat/send")
    async def send(body: Message) -> dict[str, Any]:
        studio().agent.send(body.text)
        return {"ok": True}

    @app.post("/api/chat/approve")
    async def approve(body: Approval) -> dict[str, Any]:
        studio().agent.approve(body.entry, body.approved)
        return {"ok": True}

    @app.post("/api/chat/stop")
    async def stop() -> dict[str, Any]:
        await studio().agent.stop()
        return {"ok": True}

    @app.post("/api/chat/resume")
    async def resume() -> dict[str, Any]:
        studio().agent.resume()
        return {"ok": True}

    @app.post("/api/chat/reset")
    async def reset() -> dict[str, Any]:
        await studio().agent.reset()
        return {"ok": True}

    return app
