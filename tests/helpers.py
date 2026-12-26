"""Shared setup: a private data folder, an in-memory Resolve and a scripted model."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unittest
from typing import Any

import httpx

from resolve_ai_studio import agent as chat
from resolve_ai_studio.agent import Agent
from resolve_ai_studio.config import AppConfig
from resolve_ai_studio.events import EventHub
from resolve_ai_studio.jobs import Jobs
from resolve_ai_studio.llm import LLMClient
from resolve_ai_studio.resolve_api import Clip, ResolveApi
from resolve_ai_studio.timecode import Rate, tc_to_frames

from .fakes.connection import FakeConnection
from .fakes.fake_resolve import Timeline, demo
from .fakes.llm_server import FakeLLM
from .fakes.tools import sibling_tools

PROGRAMME, INTERVIEW = "島の灯台_PGM.mxf", "職人インタビュー_A.mov"


class HomeCase(unittest.TestCase):
    """Settings, jobs and logs go to a temporary folder. The user's own are never touched."""

    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="ras-test-")
        self._old = os.environ.get("RESOLVE_AI_STUDIO_HOME")
        os.environ["RESOLVE_AI_STUDIO_HOME"] = self.home

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("RESOLVE_AI_STUDIO_HOME", None)
        else:
            os.environ["RESOLVE_AI_STUDIO_HOME"] = self._old
        shutil.rmtree(self.home, ignore_errors=True)


def broadcast_timeline(resolve, name="放送", clip="島の灯台_PGM.mxf", count=6, length=60, interlaced=True):
    """A 59.94i (or p) timeline with clips in a row, picture and sound, and opens it."""
    project = resolve.open
    material = next(c for c in project.pool.root.clips if c.name == clip)
    settings = {"timelineFrameRate": 59.94, "timelineDropFrameTimecode": "1", "timelineInterlaceProcessing": str(int(interlaced)), "timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080"}
    timeline = Timeline(project, name, settings, tc_to_frames("01:00:00;00", Rate(60, True), True))
    timeline.audio_types = ["mono"]
    project.add(timeline)
    for n in range(count):
        project.pool.AppendToTimeline([{"mediaPoolItem": material, "startFrame": 200 * n + 100, "endFrame": 200 * n + 100 + length}])
    return timeline


class StudioCase(HomeCase, unittest.IsolatedAsyncioTestCase):
    """All parts wired together as in the app, without processes or network."""

    def studio(self, replies: list[Any] | None = None, *, fps: str = "24", size: tuple[int, int] = (3840, 2160), **llm: Any) -> None:
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1")
        self.resolve = demo(fps, size)
        self.connection = FakeConnection(self.resolve, sibling_tools(self.resolve))
        self.fake = FakeLLM(replies, **llm)
        self.llm = LLMClient(lambda: self.config, httpx.ASGITransport(app=self.fake.app))
        self.hub, self.api = EventHub(), ResolveApi(self.connection)
        self.jobs = Jobs(self.api, self.llm, self.hub)
        self.agent = Agent(lambda: self.config, self.llm, self.connection, self.api, self.hub)
        self.addCleanup(setattr, chat, "SETTLE", chat.SETTLE)
        chat.SETTLE = 0

    async def clip(self, name: str = PROGRAMME) -> Clip:
        project_id = await self.api.project_id()
        rows = (await self.api.clips(project_id))["clips"]
        return await self.api.clip(project_id, next(c["id"] for c in rows if c["name"] == name))

    def source(self, name: str) -> Any:
        """The clip inside the in-memory Resolve."""
        folders = [self.resolve.open.pool.root]
        while folders:
            folder = folders.pop()
            for clip in folder.clips:
                if clip.name == name:
                    return clip
            folders += folder.folders
        raise LookupError(name)

    async def finished_job(self, kind: str, name: str = PROGRAMME, *, by_hand: bool = False, **params: Any) -> dict[str, Any]:
        job = await self.jobs.create(kind, (await self.clip(name)).id, params)
        self.jobs.start(job["id"], by_hand=by_hand)
        await self.jobs._tasks[job["id"]]
        return self.jobs.view(job["id"])

    async def say(self, text: str) -> None:
        self.agent.send(text)
        await asyncio.wait({self.agent._task}, timeout=20)
        self.assertFalse(self.agent.running, f"the turn waits for something: {self.agent.entries[-1]}")

    def entries(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.agent.entries if e["type"] == kind]
