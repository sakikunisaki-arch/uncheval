"""What is said in the material: written down on this computer, by Whisper large-v3.

The work is done by hearing_worker.py in a process of its own. What it finds is kept beside the
jobs, because it takes minutes and does not depend on the model or on the wishes of a job.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import data_dir, write_atomic

log = logging.getLogger(__name__)

MODEL = "Systran/faster-whisper-large-v3"
#: Part of the name of a kept result. Another number makes the app listen again.
SETTINGS = "large-v3 ja 1"
WORKER = Path(__file__).with_name("hearing_worker.py")
NO_PARTS = "書き起こしの部品（Whisper）が入っていません。"
NO_MODEL = "書き起こしのモデル（Whisper large-v3）が、このパソコンにありません。"

#: (share of the work 0-1, what is going on)
Progress = Callable[[float, str], None]


class HearingError(Exception):
    """Why nothing can be written down, for the screen."""


@dataclass
class Heard:
    """Segments are [start, end, text, [[start, end, word], ...]], in seconds from the first picture."""

    key: str
    seconds: float = 0.0
    segments: list[Any] = field(default_factory=list)


def model_folder() -> Path | None:
    """Where the model is on this computer. The app never downloads it by itself."""
    home = Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface")
    snapshots = Path(os.environ.get("HF_HUB_CACHE") or home / "hub") / f"models--{MODEL.replace('/', '--')}" / "snapshots"
    return next((p.parent for p in sorted(snapshots.glob("*/model.bin")) if (p.parent / "tokenizer.json").is_file()), None)


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


class Hearing:
    def __init__(self, folder: Path | None = None) -> None:
        self.folder = folder or data_dir() / "speech"
        self._recent: OrderedDict[str, Heard] = OrderedDict()
        self._one = asyncio.Lock()  # it takes most of the computer

    def problem(self) -> str:
        """Why nothing can be written down here. Empty: it can."""
        if importlib.util.find_spec("faster_whisper") is None:
            return NO_PARTS
        return "" if model_folder() else NO_MODEL

    def key(self, path: str) -> str:
        """Names one state of one file. A file that was written again is listened to again."""
        try:
            stat = os.stat(path)
        except (OSError, ValueError):
            return ""
        return hashlib.sha256(f"{SETTINGS}|{os.path.normcase(path)}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:32]

    def known(self, path: str) -> Heard | None:
        """What was written down before, if the file is still the same."""
        key = self.key(path)
        if not key:
            return None
        if key not in self._recent:
            try:
                row = json.loads(self._file(key).read_text(encoding="utf-8"))
                self._remember(Heard(key, float(row["seconds"]), list(row["segments"])))
            except (OSError, ValueError, KeyError, TypeError):
                return None
        return self._recent[key]

    async def listen(self, path: str, progress: Progress | None = None, *, keep: bool = False) -> Heard:
        """What is said in the file. `keep`: also for the next time that the app is open."""
        progress = progress or (lambda _share, _text: None)
        if not self.key(path):
            raise HearingError("素材のファイルが見つかりません。Resolve でリンクが切れていないかを確かめてください。" if path else "ひとつのファイルでできた素材ではないため、書き起こせません。")
        if self._one.locked():
            progress(0.0, "Waiting for another transcription")
        async with self._one:
            heard = self.known(path)
            if heard is None:
                if problem := self.problem():
                    raise HearingError(problem)
                key, began = self.key(path), time.monotonic()
                row = await self._transcribe(path, progress)
                heard = Heard(key, float(row.get("seconds") or 0.0), row["segments"])
                self._remember(heard)
                log.info("written down: %.0f s of material in %.0f s, %d segments", heard.seconds, time.monotonic() - began, len(heard.segments))
            if keep and not self._file(heard.key).exists():
                write_atomic(self._file(heard.key), json.dumps({"seconds": heard.seconds, "segments": heard.segments}, ensure_ascii=False))
            return heard

    def forget(self, key: str) -> None:
        self._recent.pop(key, None)
        self._file(key).unlink(missing_ok=True)

    def _file(self, key: str) -> Path:
        return self.folder / f"{key}.json"

    def _remember(self, heard: Heard) -> None:
        self._recent[heard.key] = heard
        while len(self._recent) > 12:
            self._recent.popitem(last=False)

    # -- the process ---------------------------------------------------------------------------

    def _command(self) -> list[str]:
        # -I: the names of the app's own files must not hide those of the libraries.
        return [sys.executable, "-I", "-X", "utf8", str(WORKER)]

    async def _transcribe(self, path: str, progress: Progress) -> dict[str, Any]:
        answer, device = await self._run(path, "auto", progress)
        if answer is None and device == "GPU":  # a missing library of the card can end the whole process
            log.warning("transcribing on the graphics card ended without an answer, trying again without it")
            answer, _ = await self._run(path, "cpu", progress)
        if answer is None:
            raise HearingError("書き起こしが途中で終わりました。詳しくはログ（logs の app.log）に記録しました。")
        if answer.get("error"):
            raise HearingError(answer["error"])
        return answer

    async def _run(self, path: str, device: str, progress: Progress) -> tuple[dict[str, Any] | None, str]:
        """The answer of one process (None: it ended without one), and what it was working on."""
        progress(0.0, "Reading the sound")
        process = await asyncio.create_subprocess_exec(
            *self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            limit=64 * 1024 * 1024, env={**os.environ, "HF_HUB_OFFLINE": "1"}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )  # fmt: skip
        assert process.stdin and process.stdout and process.stderr  # noqa: S101 - all three are pipes
        complaints = asyncio.create_task(process.stderr.read())
        used, answer = "", None
        try:
            process.stdin.write(json.dumps({"path": path, "model": str(model_folder() or ""), "device": device, "app": os.getpid()}).encode() + b"\n")
            with contextlib.suppress(ConnectionError):
                await process.stdin.drain()
            process.stdin.close()
            while line := await process.stdout.readline():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # a library that talks
                if "segments" in row or "error" in row:
                    answer = row
                    break
                if "device" in row:
                    used = row["device"]
                    progress(0.0, f"Loading Whisper ({used})")
                elif "reading" in row:
                    progress(0.0, f"Reading the sound ({row['reading']:.0%})")
                elif "at" in row:
                    progress(min(1.0, row["at"] / max(row["of"], 0.01)), f"Transcribing {_clock(row['at'])} of {_clock(row['of'])} ({used})")
        finally:  # also when the user stops the work
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await asyncio.shield(process.wait())
            text = (await complaints).decode("utf-8", "replace").strip()
            if text:
                log.warning("transcribing: %s", text[-2000:])
        return answer, used
