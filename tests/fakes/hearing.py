"""Hears what the scripts of the in-memory Resolve say, without a process, a model or a file."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from uncheval.hearing import Hearing

from .fake_resolve import Clip, demo
from .fake_resolve import speech as say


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
        self.speech: list[str] = []  # and as which language
        self.trouble = ""

    def _clip(self, path: str) -> Clip | None:
        return self.find(Path(path.replace("\\", "/")).name) if path else None

    def problem(self) -> str: return self.trouble

    def key(self, path: str, speech: str = "ja") -> str:
        clip = self._clip(path)
        return hashlib.sha256(json.dumps([clip.name, clip.script, *([] if speech == "ja" else [speech])]).encode()).hexdigest()[:32] if clip else ""

    async def _transcribe(self, path: str, speech: str, progress: Any) -> dict[str, Any]:
        self.asked.append(path)
        self.speech.append(speech)
        clip = self._clip(path)
        seconds = clip.frames / float(clip.rate.exact)
        progress(0.5, "Transcribing")
        return {"seconds": seconds, "speech": "en" if speech == "auto" else speech, "segments": say(clip.script, seconds) if clip.script else []}
