"""Hears what the scripts of the in-memory Resolve say, without a process, a model or a file."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from uncheval.hearing import Hearing

from .fake_resolve import Clip, demo, speech


def by_name(name: str) -> Clip | None:
    """For the app in a process of its own: the material of the demo project."""
    folders = [demo().open.pool.root]
    while folders:
        folder = folders.pop()
        folders += folder.folders
        for clip in folder.clips:
            if clip.name == name:
                return clip
    return None


class FakeHearing(Hearing):
    def __init__(self, find: Callable[[str], Clip | None] = by_name) -> None:
        super().__init__()
        self.find = find
        self.asked: list[str] = []  # files that were really listened to
        self.trouble = ""

    def _clip(self, path: str) -> Clip | None:
        return self.find(Path(path.replace("\\", "/")).name) if path else None

    def problem(self) -> str: return self.trouble

    def key(self, path: str) -> str:
        clip = self._clip(path)
        return hashlib.sha256(json.dumps([clip.name, clip.script]).encode()).hexdigest()[:32] if clip else ""

    async def _transcribe(self, path: str, progress: Any) -> dict[str, Any]:
        self.asked.append(path)
        clip = self._clip(path)
        seconds = clip.frames / float(clip.rate.exact)
        progress(0.5, "Transcribing")
        return {"seconds": seconds, "segments": speech(clip.script, seconds) if clip.script else []}
