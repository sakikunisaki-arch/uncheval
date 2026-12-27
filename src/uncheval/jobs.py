"""Guided work: "digest" and "sort". Read the material, let the model suggest, let a person
decide, build a new timeline, measure it.

A job is one JSON file in the data folder. It belongs to one project and one clip and keeps
their formats, so nothing here depends on what happens to be open. Work runs in the
background; the window only watches.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import builder, digest, prompts, sorting
from .config import AppConfig, data_dir, write_atomic
from .events import EventHub
from .hearing import SPEECH, Hearing, HearingError, usual_speech
from .i18n import keep_language, tr, tr_all
from .llm import LLMClient, LLMError, estimate_tokens
from .mcp_bridge import ScriptFailure
from .resolve_api import Clip, ResolveApi
from .timecode import Format, frames_to_tc, length_label, length_words, tc_to_frames
from .transcript import Line, build_lines, clock, line_for_model, lines_without_transcript, longest_silences, short, words_around

log = logging.getLogger(__name__)

CHUNK_TOKENS = 2600  # small models lose the thread in longer lists
WHOLE_TOKENS = 12000  # to be summed up in one go, which takes less care than choosing lines
PICTURES_PER_QUESTION = 6
PICTURES_PER_RUN = 96
#: What every stored job has. A file without them is damaged or from another version.
JOB_FIELDS = {"id", "kind", "title", "created", "updated", "state", "project", "clip", "clip_raw", "params", "format", "start_tc", "name", "lines", "warnings", "build", "leftovers"}
CLOSED_WHILE_BUILDING = "タイムラインの作成中に終了しました。途中まで実行済みの可能性があります。Resolve に作りかけが残っていないか確認してください。"
NOT_LOOKED = "画は確認していません。発話だけで判定しています（発話のない区間は「要確認」に入れています）。"
NOTHING_KNOWN = "話の内容も画も見ていないため、見分けていません。すべて「要確認」に入れています。"


class JobError(Exception):
    """A request that cannot be carried out now, with the reason for the screen."""


class JobStore:
    def __init__(self, folder: Path | None = None) -> None:
        self.folder = folder or data_dir() / "jobs"

    def _path(self, job_id: str) -> Path:
        if not re.fullmatch(r"[a-z0-9-]{6,60}", job_id):
            raise JobError(tr("作業が見つかりません。"))
        return self.folder / f"{job_id}.json"

    def save(self, job: dict[str, Any]) -> None:
        job["updated"] = time.time()
        write_atomic(self._path(job["id"]), json.dumps(job, ensure_ascii=False))

    def load(self, job_id: str) -> dict[str, Any]:
        try:
            return json.loads(self._path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise JobError(tr("作業が見つかりません。")) from exc

    def delete(self, job_id: str) -> None:
        self._path(job_id).unlink(missing_ok=True)

    def all(self) -> list[dict[str, Any]]:
        out = []
        for path in self.folder.glob("*.json") if self.folder.is_dir() else []:
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or JOB_FIELDS - job.keys():
                    raise ValueError("not a job")
                out.append(job)
            except (OSError, ValueError):
                log.warning("unreadable job file, left alone: %s", path.name)
        return sorted(out, key=lambda job: -job["updated"])


class Jobs:
    def __init__(self, api: ResolveApi, llm: LLMClient, hub: EventHub, hearing: Hearing, store: JobStore | None = None, config: Callable[[], AppConfig] = AppConfig) -> None:
        self.api, self.llm, self.hub, self.hearing, self._config = api, llm, hub, hearing, config
        self.store = store or JobStore()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._queue = asyncio.Lock()  # one job at a time: they share the model and Resolve
        for job in self.store.all():
            if job["state"] in ("working", "queued", "building"):  # the app was closed meanwhile
                self._interrupted(job)
            self._in_frames(job)
            job["params"] = self._params(job["kind"], {}, job["params"])  # settings that did not exist when it was made
            self._jobs[job["id"]] = job

    @staticmethod
    def _in_frames(job: dict[str, Any]) -> None:
        """Older digests hold the lengths of their fades in seconds."""
        old = [job["params"].pop(key, None) for key in ("crossfade_seconds", "fade_out_seconds")]
        if None not in old:
            job["params"].update(digest.fades(Format.from_dict(job["format"]).rate, *old))

    @staticmethod
    def _interrupted(job: dict[str, Any]) -> None:
        was_building = job["state"] == "building"
        job["state"] = "ready" if job.get("lines") else "error"
        text = tr(CLOSED_WHILE_BUILDING) if was_building else tr("前回は途中で終了しました。続きから実行できます。")
        job["error"] = {"code": "build" if was_building else "interrupted", "message": text}

    # -- access ------------------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return any(not t.done() for t in self._tasks.values())

    @property
    def building(self) -> bool:
        return any(j["state"] == "building" for j in self._jobs.values())

    def get(self, job_id: str) -> dict[str, Any]:
        if job_id not in self._jobs:
            raise JobError(tr("作業が見つかりません。"))
        return self._jobs[job_id]

    def list(self) -> list[dict[str, Any]]:
        return [self.brief(job) for job in sorted(self._jobs.values(), key=lambda j: -j["updated"])]

    def brief(self, job: dict[str, Any]) -> dict[str, Any]:
        out = {k: job.get(k) for k in ("id", "kind", "title", "state", "step", "error", "created", "updated", "project")}
        out["clip"] = {"id": job["clip"]["id"], "name": job["clip"]["name"]}
        out["seconds"] = job["params"].get("seconds")
        out["read"] = bool(job.get("lines"))
        out["built"] = bool((job.get("build") or {}).get("ok"))
        return out

    def view(self, job_id: str) -> dict[str, Any]:
        """Everything the screen shows for one job, including derived numbers."""
        job = self.get(job_id)
        clip = self._clip(job)
        out = {k: v for k, v in job.items() if k not in ("verdicts", "clip_raw", "undo", "redo", "candidates", "own_prompt")}
        out["clip"] = clip.to_dict()
        out["can_undo"], out["can_redo"] = bool(job.get("undo")), bool(job.get("redo"))
        if job.get("build"):
            made = job["build"].get("content")
            out["build"] = {**job["build"], "outdated": bool(made) and made != self._content(job, job["build"].get("scope", "review"))}
        rows, verdicts = [], job.get("verdicts") or {}
        for line in job.get("lines") or []:
            row = {**line, "tc": clip.tc(line["start"]), "length": length_label(line["end"] - line["start"], clip.rate)}
            if str(line["n"]) in verdicts:
                verdict = verdicts[str(line["n"])]
                row["stage"], row["human"] = verdict["stage"], verdict["human"]
            rows.append(row)
        out["lines"], out["heard"] = rows, self._heard(job)
        if job["kind"] == "digest":
            out["plan"] = digest.describe(self._cuts(job), self._target(job), clip, self._format(job), job["start_tc"])
            shown = ("n", "kind", "role", "line_from", "line_to", "start", "end", "score", "reason", "picture", "text_strength", "what")
            out["candidates"] = [{k: c.get(k) for k in shown} for c in job.get("candidates") or []]
        else:
            blocks = self._blocks(job)
            ranges = sorting.effective_ranges(blocks, job["params"], clip)
            texts = {line["n"]: line for line in job.get("lines") or []}
            out["blocks"] = [
                {
                    **b.to_dict(),
                    "cut_in": a,
                    "cut_out": z,
                    "empty": a == z,  # all of it is margin: nothing goes
                    "short": b.note == sorting.TOO_SHORT,
                    "source_in": clip.tc(a if a < z else b.start),
                    "source_out": clip.tc(z if a < z else b.end),
                    "length": length_label(z - a, clip.rate),
                    "text": " ".join(texts[n]["text"] for n in range(b.line_from, b.line_to + 1) if texts[n]["text"]),
                    "twin": texts[b.same_as]["text"] if b.same_as in texts else "",
                }
                for b, (a, z) in zip(blocks, ranges, strict=True)
            ]
            out["summary"] = sorting.summary(blocks, job["params"], clip) if blocks else None
        return out

    def _publish(self, job: dict[str, Any], *, save: bool = True) -> None:
        if save:
            self.store.save(job)
        self.hub.publish("job", job=self.brief(job))

    # -- parts of a job ------------------------------------------------------------------------

    @staticmethod
    def _clip(job: dict[str, Any]) -> Clip:
        return Clip.from_raw(job["clip_raw"])

    @staticmethod
    def _format(job: dict[str, Any]) -> Format:
        return Format.from_dict(job["format"])

    @staticmethod
    def _lines(job: dict[str, Any]) -> list[Line]:
        return [Line(**row) for row in job.get("lines") or []]

    @staticmethod
    def _heard(job: dict[str, Any]) -> bool:
        """Whether the lines come from a transcript. Otherwise they are even steps, and nobody knows what is said there.

        Older jobs do not say so, but tell of the transcript of Resolve, which was used then.
        """
        return job.get("heard", bool((job["clip_raw"].get("transcript") or {}).get("segments")))

    @staticmethod
    def _cuts(job: dict[str, Any]) -> list[digest.Cut]:
        return digest.cuts_from_dicts(job.get("cuts") or [])

    @staticmethod
    def _verdicts(job: dict[str, Any]) -> dict[int, sorting.Verdict]:
        return {int(n): sorting.Verdict(**v) for n, v in (job.get("verdicts") or {}).items()}

    def _blocks(self, job: dict[str, Any]) -> list[sorting.Block]:
        verdicts = self._verdicts(job)
        if not verdicts:
            return []
        lines, clip = self._lines(job), self._clip(job)
        blocks = sorting.make_blocks(lines, verdicts, job["params"], clip)
        for block in blocks:
            block.why = self._with_timecodes(block.why, lines, clip)
        return blocks

    @staticmethod
    def _with_timecodes(text: str, lines: list[Line], clip: Clip) -> str:
        """The model refers to lines by number. People, markers and tables need the place."""

        def place(match: re.Match[str]) -> str:
            n = int(match.group(1))
            return f" {clip.tc(lines[n - 1].start)} " if 1 <= n <= len(lines) else match.group(0)

        def places(match: re.Match[str]) -> str:
            tcs = [clip.tc(lines[int(n) - 1].start) if n and 1 <= int(n) <= len(lines) else n or "" for n in match.group(1, 3)]
            return f"{tcs[0]}{match.group(2) or ''}{tcs[1]}"

        text = re.sub(r"\b[Ll]ines?\s+(\d+)(?:(\s*(?:[-–,&]|to|and)\s*)(\d+))?\b", places, text)
        return re.sub(r"(\d+)\s*(?:行目|番目の行|行)(?![数動為])", place, text).strip()

    def _target(self, job: dict[str, Any]) -> int:
        return digest.target_frames(float(job["params"]["seconds"]), self._format(job), self._clip(job))

    # -- creating and changing -------------------------------------------------------------------

    async def create(self, kind: str, clip_id: str, params: dict[str, Any], *, format_choice: dict[str, Any] | None = None, start_tc: str = "", name: str = "") -> dict[str, Any]:
        """A new job for a clip of the open project. The timeline format defaults to the clip's."""
        if kind not in ("digest", "sort"):
            raise JobError(tr("作業の種類が正しくありません。"))
        pulse = await self.api.refresh()
        if not pulse or not pulse.get("project"):
            raise JobError(self.api.pulse_error or tr("Resolve でプロジェクトを開いてください。"))
        project = {"id": pulse["project"]["id"], "name": pulse["project"]["name"]}
        clip = await self.api.clip(project["id"], clip_id)
        if clip.format is None:
            raise JobError(tr("映像のない素材は、まだ扱えません。"))
        if clip.still:
            raise JobError(tr("静止画は、まだ扱えません。"))
        try:
            fmt = Format.from_dict(format_choice) if format_choice else clip.format
        except ValueError as exc:
            raise JobError(str(exc)) from exc
        now = time.time()
        job = {
            "id": f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
            "kind": kind,
            "title": clip.name,
            "created": now,
            "updated": now,
            "state": "new",
            "step": None,
            "error": None,
            "warnings": [],
            "project": project,
            "clip": clip.to_dict(),
            "clip_raw": clip.raw,
            "params": self._params(kind, {"speech": usual_speech(), **params}, digest.fades(fmt.rate) if kind == "digest" else None),
            "format": fmt.to_dict(),
            "start_tc": self._start_tc(start_tc, fmt),
            "name": "",
            "lines": [],
            "build": None,  # the last finished timeline, with the numbers read back
            "leftovers": [],  # timelines that were started and not finished
        }
        job["name"] = name.strip() or self._default_name(job)
        self._jobs[job["id"]] = job
        self._publish(job)
        return job

    @staticmethod
    def _params(kind: str, given: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
        defaults = digest.DEFAULTS if kind == "digest" else sorting.DEFAULTS
        out = {**defaults, **(base or {})}
        limits = {
            "seconds": (2, 3600), "cuts": (0, 60), "crossfade_frames": (0, 300), "fade_out_frames": (0, 600),
            "min_confidence": (0, 100), "handle_seconds": (0, 10), "min_drop_seconds": (0, 60),
        }  # fmt: skip
        for key, value in given.items():
            if key not in defaults:
                continue
            if key in limits:
                try:
                    value = type(defaults[key])(float(value))
                except (TypeError, ValueError) as exc:
                    raise JobError(tr("数値を入力してください（{0}）。", key)) from exc
                low, high = limits[key]
                if not low <= value <= high:
                    raise JobError(tr("{0}〜{1} の範囲で入力してください。", low, high))
            elif key == "audio" and value not in ("auto", "keep", "stereo"):
                raise JobError(tr("音声の扱いが正しくありません。"))
            elif key == "speech" and value not in SPEECH:
                raise JobError(tr("この言語は選べません。"))
            elif key == "brief":
                value = str(value)[:2000]
            elif key in ("use_transcript", "use_vision"):
                value = bool(value)
            out[key] = value
        return out

    @staticmethod
    def _start_tc(text: str, fmt: Format) -> str:
        text = text.strip() or "01:00:00:00"
        try:
            # The separator follows the format, whatever was typed.
            return frames_to_tc(tc_to_frames(re.sub(r"[;.,](\d+)$", r":\1", text), fmt.rate, fmt.drop), fmt.rate, fmt.drop)
        except ValueError as exc:
            raise JobError(str(exc)) from exc

    def _default_name(self, job: dict[str, Any]) -> str:
        stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", job["clip"]["name"])
        stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", stem).strip()[:60] or "clip"
        if job["kind"] == "digest":
            seconds = float(job["params"]["seconds"])
            return f"{stem}_digest_{seconds:g}s_{time.strftime('%H%M%S')}"
        return tr("{0}_整理_{1}", stem, time.strftime('%H%M%S'))

    def _editable(self, job_id: str) -> dict[str, Any]:
        job = self.get(job_id)
        if job["state"] in ("working", "queued", "building"):
            raise JobError(tr("実行中は変更できません。先に停止してください。"))
        return job

    def configure(self, job_id: str, change: dict[str, Any]) -> dict[str, Any]:
        """Change settings of a job. Cuts keep their source positions."""
        job = self._editable(job_id)
        try:
            fmt = Format.from_dict(change["format"]) if change.get("format") else self._format(job)
        except ValueError as exc:
            raise JobError(str(exc)) from exc
        params = self._params(job["kind"], change.get("params") or {}, job["params"])
        start = self._start_tc(change.get("start_tc") or job["start_tc"], fmt)
        if params != job["params"]:
            job["comparison"] = None
        job.update({"params": params, "format": fmt.to_dict(), "start_tc": start})
        if change.get("name") is not None:
            job["name"] = str(change["name"]).strip()[:120]
        self._publish(job)
        return job

    async def delete(self, job_id: str) -> None:
        await self.stop(job_id)
        speech = self.get(job_id).get("speech")
        self.store.delete(job_id)
        self._jobs.pop(job_id, None)
        if speech and all(job.get("speech") != speech for job in self._jobs.values()):
            self.hearing.forget(speech)
        self.hub.publish("job_deleted", job_id=job_id)

    # -- running -------------------------------------------------------------------------------

    def start(self, job_id: str, *, by_hand: bool = False) -> None:
        """Read the material and ask the model, in the background. By hand: only read it."""
        job = self._editable(job_id)
        job.update({"state": "queued", "error": None, "warnings": [], "step": {"label": tr("順番を待っています"), "done": 0, "total": 0}})
        self._publish(job)
        self._tasks[job_id] = asyncio.create_task(self._run(job, by_hand), name=f"job-{job_id}")

    async def stop(self, job_id: str) -> None:
        task = self._tasks.get(job_id)
        if task and not task.done():
            if self.get(job_id)["state"] == "building":
                raise JobError(tr("タイムラインの作成中は停止できません。終わるまで待ってください。"))
            task.cancel()
            await asyncio.wait({task}, timeout=5)

    async def shut_down(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks.values(), timeout=5)

    def _step(self, job: dict[str, Any], label: str, done: int = 0, total: int = 0, detail: str = "") -> None:
        job["step"] = {"label": label, "done": done, "total": total, "detail": detail}
        self._publish(job, save=False)

    async def _run(self, job: dict[str, Any], by_hand: bool) -> None:
        keep_language()
        try:
            async with self._queue:
                job["state"] = "working"
                await self._read(job)
                self._publish(job)
                if not by_hand:
                    # Read once: a change in the settings counts from the next run on, not from the middle of this one.
                    job["own_prompt"] = (self._config().digest_prompt if job["kind"] == "digest" else self._config().sorting_prompt).strip()
                    await (self._propose_digest(job) if job["kind"] == "digest" else self._propose_sorting(job))
                job["state"] = "ready"
        except asyncio.CancelledError:
            job["state"] = "ready" if job.get("lines") else "new"
            job["error"] = {"code": "stopped", "message": tr("停止しました。")}
        except LLMError as exc:
            # The material is read, so the work can go on by hand.
            job["state"], job["error"] = "ready" if job.get("lines") else "error", {"code": exc.code, "message": str(exc)}
        except (ScriptFailure, JobError) as exc:
            job["state"], job["error"] = "ready" if job.get("lines") else "error", {"code": "resolve", "message": str(exc)}
        except Exception as exc:
            log.exception("job failed")
            job["state"], job["error"] = "ready" if job.get("lines") else "error", {"code": "bug", "message": tr("予期しないエラーです（{0}）。ログに記録しました。", type(exc).__name__)}
        finally:
            job["step"] = None
            self._publish(job)
            self.hub.attention()

    async def _read(self, job: dict[str, Any]) -> None:
        """The lines of the material: what is said in it, or even steps when there is no transcript or it is not wanted."""
        known, wanted, before = self._lines(job), job["params"]["use_transcript"], self._heard(job)
        if known and wanted == before:
            return
        self._step(job, tr("素材を読んでいます"))
        clip, lines, heard = self._clip(job), known, False
        if wanted:
            clip = await self.api.clip(job["project"]["id"], job["clip"]["id"])
            job["clip"], job["clip_raw"] = clip.to_dict(), clip.raw
            if segments := await self._listen(job, clip):
                lines, heard = build_lines(clip, segments), True
        if not heard and (not known or before):
            lines = lines_without_transcript(clip)
        if known and lines is not known:
            self._move_to(job, lines)
        job["lines"], job["heard"] = [line.to_dict() for line in lines], heard

    async def _listen(self, job: dict[str, Any], clip: Clip) -> list[Any]:
        """What is said in the material. Nothing, with a warning, when it cannot be written down: the pictures are still there."""
        if not clip.has_sound:
            return []
        told = 0.0

        def progress(share: float, text: str) -> None:
            nonlocal told
            if time.monotonic() - told > 0.4:
                told = time.monotonic()
                self._step(job, tr("音声を書き起こしています"), int(share * 100), 100 if share else 0, text)

        try:
            heard = await self.hearing.listen(clip.path, progress, keep=True, speech=job["params"].get("speech", "ja"))
        except HearingError as exc:
            job["warnings"].append(tr("文字起こしを使っていません。{0}", exc))
            return []
        job["speech"], job["spoken"] = heard.key, heard.speech
        if heard.seconds and abs(heard.seconds - clip.frames / clip.rate.exact) > 1:
            job["warnings"].append(tr("文字起こしを使っていません。素材の長さが、もとのファイルと違うため、時刻を合わせられません（サブクリップや、fps を変えた素材など）。"))
            return []
        return heard.segments

    def _move_to(self, job: dict[str, Any], lines: list[Line]) -> None:
        """The transcript was made after the first run, or is no longer wanted: keep the work, on the new lines."""
        moved = sorting.carry_over(self._lines(job), self._verdicts(job), lines)
        job["verdicts"] = {str(n): asdict(v) for n, v in moved.items()}
        job["cuts"] = [asdict(c) for c in digest.on_new_lines(self._cuts(job), lines)]
        job.update({"candidates": [], "outline": None, "comparison": None, "undo": [], "redo": []})

    def _chunks(self, lines: list[Line], clip: Clip, context: int) -> list[list[Line]]:
        """Consecutive lines that fit the model, leaving room for thinking and the answer."""
        room = max(500, min(CHUNK_TOKENS, int(context * 0.4)))
        out: list[list[Line]] = [[]]
        used = 0
        for line in lines:
            cost = estimate_tokens(line_for_model(line, clip))
            if out[-1] and used + cost > room:
                out.append([])
                used = 0
            out[-1].append(line)
            used += cost
        return [chunk for chunk in out if chunk]

    async def _ask(self, job: dict[str, Any], label: str, done: int, total: int, system: str, user: Any, schema: dict[str, Any]) -> Any:
        """One question to the model, with a sign of life while it thinks."""
        self._step(job, label, done, total, "Waiting for the model")
        writing, shown_at = False, 0.0

        def on_delta(kind: str, _piece: str, tokens: int) -> None:
            nonlocal writing, shown_at
            writing = writing or kind == "text"
            if time.monotonic() - shown_at > 0.4:
                shown_at = time.monotonic()
                self._step(job, label, done, total, f"{'Writing the answer' if writing else 'Thinking'} (~{tokens:,} tokens)")

        return await self.llm.ask_json(prompts.with_own(system, job.get("own_prompt", "")), user, tr_all(schema), on_delta=on_delta)

    def _context(self, job: dict[str, Any], model: Any) -> int:
        """Tokens there are for the work itself, next to what the user wrote in the settings."""
        return self.llm.context_of(model) - estimate_tokens(job.get("own_prompt", ""))

    # -- digest ----------------------------------------------------------------------------------

    async def _outline(self, job: dict[str, Any], lines: list[Line], clip: Clip, context: int, count: int) -> dict[str, Any] | None:
        """Take in the whole programme first: a summary, and the parts a digest of it should have."""
        room, used = max(500, min(WHOLE_TOKENS, int(context * 0.5))), 0
        parts: list[list[str]] = [[]]
        for line in lines:
            if line.kind != "speech":
                continue
            row = f"{clock(line.start, clip)} {line.text}"
            cost = estimate_tokens(row)
            if parts[-1] and used + cost > room:
                parts.append([])
                used = 0
            parts[-1].append(row)
            used += cost
        told, missing, steps = ["\n".join(part) for part in parts], 0, len(parts) + 1 if len(parts) > 1 else 1
        if len(parts) > 1:
            notes = []
            for i, text in enumerate(told):
                try:
                    answer = await self._ask(job, tr("番組の全体を読んでいます"), i, steps, prompts.say("DIGEST_NOTES"), f"{self._header(job, clip, i, len(told))}\n\n{text}", prompts.DIGEST_NOTES_SCHEMA)
                    note = short(str(answer.get("note") or "").strip(), 500) if isinstance(answer, dict) else ""
                except LLMError as exc:
                    if exc.code != "bad_answer":
                        raise
                    note = ""
                if note:
                    notes.append(tr("範囲 {0}: {1}", i + 1, note))
                else:
                    missing += 1
            told = notes
        most = min(10, count)
        least = max(2, most - 2)
        outline = None
        if told:
            user = tr("{0}\nダイジェストの長さ: {1:g}秒、カット数: {2} 前後、構成の部分の数: {3}〜{4}\n\n", self._header(job, clip, 0, 1), job['params']['seconds'], count, least, most) + "\n".join(told)
            try:
                outline = digest.read_outline(await self._ask(job, tr("要約から構成を考えています"), steps - 1, steps, prompts.say("DIGEST_OUTLINE"), user, prompts.outline_schema(least, most)), most)
            except LLMError as exc:
                if exc.code != "bad_answer":
                    raise
        if not outline:
            job["warnings"].append(tr("番組全体の要約と構成を、モデルから読み取れませんでした。要約なしで、強い発言からカットを選んでいます。"))
        elif missing:
            job["warnings"].append(tr("番組の {0} 範囲のうち {1} 範囲は、モデルの答えを読めず、要約に入っていません。", len(parts), missing))
        return outline

    async def _propose_digest(self, job: dict[str, Any]) -> None:
        clip, lines, params = self._clip(job), self._lines(job), job["params"]
        model = await self.llm.current_model()
        context = self._context(job, model)
        count = int(params["cuts"]) or digest.default_cut_count(float(params["seconds"]))
        target = self._target(job)
        speech = [line for line in lines if line.kind == "speech"]
        found: list[digest.Candidate] = []
        outline, story = None, ""

        if speech:
            outline = await self._outline(job, lines, clip, context, count)
            story = digest.outline_for_model(outline)
            chunks = self._chunks(lines, clip, context)
            wanted = max(3, min(10, -(-count * 4 // len(chunks))))
            parts = len(outline["parts"]) if outline else 0

            async def scan(label: str, order: str) -> int:
                """Ask for places in every range. Returns how many answers could not be read."""
                unread = 0
                for i, chunk in enumerate(chunks):
                    text = "\n".join(line_for_model(line, clip) for line in chunk)
                    try:
                        answer = await self._ask(job, label, i, len(chunks), prompts.say("DIGEST_SCAN"), f"{self._header(job, clip, i, len(chunks))}\n{order}\n{story}\n{text}", prompts.DIGEST_SCAN_SCHEMA)
                    except LLMError as exc:
                        if exc.code != "bad_answer":
                            raise
                        unread += 1
                        continue
                    found.extend(digest.read_picks(answer, lines, chunk[0].n, chunk[-1].n, clip, len(found) + 1, parts))
                return unread

            missing = await scan(tr("構成に合う場所を探しています") if story else tr("使えそうな場所を探しています"), tr("最大 {0} か所を選ぶ。", wanted))
            lost = sorted(set(range(1, parts + 1)) - {p for c in found for p in c.told})
            if lost and found:  # asked for all of them at once, a model forgets some
                known = len(found)
                await scan(tr("足りない場面を探しています"), tr("構成案の {0} 番を伝えられる場所だけを、最大 {1} か所選ぶ。ほかの部分の場所は、もう見つかっている。", tr("、").join(map(str, lost)), max(3, len(lost))))
                found[known:] = [c for c in found[known:] if set(c.told) & set(lost)]
            if missing:
                job["warnings"].append(tr("{0} 回のうち {1} 回、モデルの答えを読めませんでした。その範囲からは候補を選んでいません。", len(chunks), missing))

        sees = bool(params["use_vision"]) and self.llm.sees_pictures(model)
        found = digest.without_overlaps(found)
        found += await self._picture_candidates(job, lines, clip, sees, 24 if speech else 40, found, story)
        for c in found:
            c.shown = [p for p in c.shown if p <= len(outline["parts"])] if outline else []
        candidates = digest.without_overlaps(found)
        job["candidates"] = [asdict(c) for c in candidates]
        rated = [c for c in candidates if c.kind == "speech" or c.picture is not None]
        if not rated and (speech or not candidates):
            raise JobError(tr("ダイジェストの候補が見つかりませんでした。右の一覧から、手で選んでください。"))
        if not rated:  # neither words nor pictures: something to begin with, and no more than that
            why = tr("画の評価を読み取れなかった") if sees else tr("話の内容も画も見ていない")
            job["warnings"].append(tr("{0}ため、素材の全体から等間隔に取り出した、仮の案です。画を確かめて、差し替えてください。", why))
            return self._keep_plan(job, digest.make_plan(digest.evenly(candidates, count), candidates, target, clip, lines, count), outline)
        if not sees and params["use_vision"]:
            job["warnings"].append(tr("画の良し悪しは評価していません（画像を読めるモデルではないため）。語りのないカットは、画を見て選んでください。"))

        order, trouble = [], ""
        best = digest.shortlist(rated, max(12, count * 4))
        heard = self._heard(job)
        while len(best) > 6 and sum(estimate_tokens(digest.candidate_for_model(c, clip, heard)) for c in best) > context * 0.45:
            best.pop()
        best.sort(key=lambda c: c.start)
        table = "\n".join(digest.candidate_for_model(c, clip, heard) for c in best)
        user = tr("{0}\n長さの合計: {1:g}秒、カット数: {2} 前後\n{3}", self._header(job, clip, 0, 1), params['seconds'], count, story)
        if not heard:
            user += f"{prompts.say('COMPOSE_WITHOUT_WORDS')}\n"
        user += f"\n{table}"
        try:
            answer = await self._ask(job, tr("カットを選んで並べています"), 0, 1, prompts.say("DIGEST_COMPOSE"), user, prompts.DIGEST_COMPOSE_SCHEMA)
            order = digest.read_order(answer, best)
        except LLMError as exc:  # the candidates are found, so there is a plan in any case
            trouble = "" if exc.code == "bad_answer" else tr("（{0}）", exc)
        if not order:
            order = digest.simple_order(rated, count)
            job["warnings"].append(tr("モデルがカットの並びを決められなかったため、強い候補を素材の順に並べました。順番を確認してください。{0}", trouble))
        self._keep_plan(job, digest.make_plan(order, rated, target, clip, lines, count), outline)

    def _keep_plan(self, job: dict[str, Any], plan: tuple[list[digest.Cut], list[str]], outline: dict[str, Any] | None) -> None:
        if job.get("cuts"):  # what was there may be hours of work by hand
            self._remember(job)
        job["cuts"] = [asdict(c) for c in plan[0]]
        job["outline"] = outline
        job["warnings"] += plan[1]
        held = {p for cut in plan[0] for p in cut.parts}
        if lost := [tr("「{0}」", part['tells']) for n, part in enumerate(outline["parts"], 1) if n not in held] if outline else []:
            job["warnings"].append(tr("構成のうち{0}は、合う場面が見つからないか、長さに収まらないため、カットがありません。必要なら、文字起こしから選んで加えてください。", tr("、").join(lost)))

    def _header(self, job: dict[str, Any], clip: Clip, part: int, parts: int) -> str:
        return prompts.material_header(clip.name, length_words(clip.frames, clip.rate), part + 1, parts, job["params"]["brief"])

    async def _picture_candidates(self, job: dict[str, Any], lines: list[Line], clip: Clip, sees: bool, limit: int, spoken: list[digest.Candidate], story: str) -> list[digest.Candidate]:
        """Moments without speech. Rated when the model can see, otherwise offered unrated.

        With an outline, the model looks first around the places that speak of its parts, and also at
        what is on screen during those words: `spoken` learns what it shows.
        """
        rate = float(clip.rate.exact)
        silent = [line for line in lines if line.kind == "silence"]
        quiet = digest.quiet_near(spoken, [line for line in silent if line.end - line.start >= 1.2 * rate], limit * 2 // 3, clip) if sees else []
        rest = [line for line in silent if line.end - line.start >= 2 * rate and line not in quiet]
        quiet = sorted(quiet + longest_silences(rest, limit - len(quiet), clip), key=lambda line: line.start)
        middles = {line.n: (line.start + line.end) // 2 for line in quiet}
        seen: dict[int, list[dict[str, Any]]] = {}
        if sees:
            wanted = [(line.n, middles[line.n]) for line in quiet]
            words = {line.n: line for c in sorted((c for c in spoken if c.told), key=lambda c: -c.score)[:12] for line in [lines[(c.line_from + c.line_to) // 2 - 1]]}
            held = {c.n: next((n for n in words if c.line_from <= n <= c.line_to), 0) for c in spoken}
            wanted += [(n, (line.start + line.end) // 2) for n, line in words.items() if n not in middles]
            seen = await self._look(job, clip, sorted(wanted, key=lambda w: w[1]), tr("画を見ています"), story, lines)
            for c in spoken:
                for view in seen.get(held[c.n], []):
                    c.what, c.picture, c.shown = view["what"], view["picture"], view.get("parts", []) if view["picture"] else []
        number, out = len(spoken) + 1, []
        for line in quiet:
            if line.n not in seen:
                out.append(digest.picture_candidate(number + len(out), line, middles[line.n], clip, score=2, reason=tr("画は未評価")))
            for view in seen.get(line.n, []):
                if view["picture"] < 1:
                    continue
                c = digest.picture_candidate(number + len(out), line, middles[line.n], clip, score=min(5, 1 + view["picture"] + (view["picture"] == 3)), reason=view["what"])
                c.picture, c.text_strength, c.what, c.shown = view["picture"], view["text"], view["what"], view.get("parts", [])
                if view["text"] >= 2:
                    c.score = max(1, c.score - 1)  # eye-catching captions must not win by themselves
                out.append(c)
        return out

    async def _look(self, job: dict[str, Any], clip: Clip, wanted: list[tuple[int, int]], label: str, story: str = "", lines: list[Line] | None = None) -> dict[int, list[dict[str, Any]]]:
        """Let a vision model rate frames: (key, frame) pairs in, views by key out.

        With the outline of a digest (`story`, and then the lines), it also says which parts a picture shows.

        Trouble with the pictures never costs what the words have shown: it ends in a warning.
        """
        out: dict[int, list[dict[str, Any]]] = {}
        unread = 0
        system, schema = (prompts.say("PICTURES") + prompts.say("PICTURES_FOR_PARTS"), prompts.PICTURES_FOR_PARTS_SCHEMA) if story else (prompts.say("PICTURES"), prompts.PICTURES_SCHEMA)
        groups = [wanted[i : i + PICTURES_PER_QUESTION] for i in range(0, len(wanted), PICTURES_PER_QUESTION)]
        for g, group in enumerate(groups):
            self._step(job, label, g, len(groups), "Extracting stills")
            try:
                frames = await self.api.frames(job["project"]["id"], clip, [frame for _, frame in group], 448)
            except ScriptFailure as exc:
                job["warnings"].append(tr("画の確認を {0} / {1} 回で終えました。{2}", g, len(groups), exc))
                break
            words = "" if self._heard(job) else prompts.say("PICTURES_WITHOUT_WORDS")
            parts: list[dict[str, Any]] = [{"type": "text", "text": tr("静止画 {0} 枚です。番号ごとに評価してください。{1}", len(group), words) + (f"\n\n{story}" if story else "")}]
            for i, (_, frame) in enumerate(group, 1):
                if frame in frames:
                    parts.append({"type": "text", "text": tr("番号 {0}", i) + (words_around(lines or [], frame) if story else "")})
                    parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frames[frame]}"}})
            if len(parts) == 1:
                continue
            try:
                answer = await self._ask(job, label, g, len(groups), system, parts, schema)
            except LLMError as exc:
                if exc.code != "bad_answer":
                    job["warnings"].append(tr("画の確認を {0} / {1} 回で終えました。{2}", g, len(groups), exc))
                    break
                unread += 1
                continue
            views = _read_pictures(answer, len(group))
            if not views:
                unread += 1
            for i, view in views.items():
                key, frame = group[i]
                if frame in frames:
                    out.setdefault(key, []).append(view)
        if unread:
            job["warnings"].append(tr("画の確認 {0} 回のうち {1} 回、モデルの答えを読めませんでした。その画は評価していません。", len(groups), unread))
        return out

    # -- undo ------------------------------------------------------------------------------------

    @staticmethod
    def _remember(job: dict[str, Any], lines: list[str] | None = None) -> None:
        """Keep what a change is about to replace: the cuts, or the verdicts of some lines."""
        job.setdefault("undo", []).append(Jobs._now(job, lines))
        del job["undo"][:-50]
        job["redo"] = []

    @staticmethod
    def _now(job: dict[str, Any], lines: list[str] | None) -> dict[str, Any]:
        if lines is None:
            return {"cuts": job.get("cuts") or [], "outline": job.get("outline")}
        verdicts = job.get("verdicts") or {}
        return {"verdicts": {n: verdicts[n] for n in lines if n in verdicts}}

    def undo(self, job_id: str, *, back: bool = True) -> dict[str, Any]:
        job = self._editable(job_id)
        source, target = ("undo", "redo") if back else ("redo", "undo")
        if not job.get(source):
            raise JobError(tr("これより前には戻せません。") if back else tr("やり直せる操作はありません。"))
        saved = job[source].pop()
        job.setdefault(target, []).append(self._now(job, list(saved["verdicts"]) if "verdicts" in saved else None))
        if "cuts" in saved:
            job["cuts"] = saved["cuts"]
            job["outline"] = saved.get("outline", job.get("outline"))  # the summary these cuts were chosen from
        else:
            job["verdicts"].update(saved["verdicts"])
            job["comparison"] = None
        self._publish(job)
        return self.view(job_id)

    def edit_plan(self, job_id: str, cuts: list[dict[str, Any]], *, fit: bool = False) -> dict[str, Any]:
        job = self._editable(job_id)
        clip = self._clip(job)
        try:
            new = digest.update_cuts(self._cuts(job), cuts, clip)
        except (ValueError, TypeError) as exc:
            raise JobError(str(exc)) from exc
        if fit:
            digest.fit(new, self._target(job), clip)
        after = [asdict(c) for c in new]
        if after != job["cuts"]:
            self._remember(job)
            job["cuts"] = after
            self._publish(job)
        return self.view(job_id)

    def add_cut(self, job_id: str, *, line_from: int = 0, line_to: int = 0, frame: int | None = None, position: int | None = None) -> dict[str, Any]:
        """Add a cut from transcript lines, or a picture around one frame."""
        job = self._editable(job_id)
        clip, lines, cuts = self._clip(job), self._lines(job), self._cuts(job)
        line_to = line_to or line_from
        candidate = None
        if frame is not None:
            line = next((x for x in lines if x.cell_start <= frame < x.cell_end), None)
            if line is not None:
                candidate = digest.picture_candidate(0, line, frame, clip, score=3, reason=tr("手で追加"))
        elif 1 <= line_from <= line_to <= len(lines):
            candidate = digest.speech_candidate(0, lines, line_from, line_to, "話題", 3, tr("手で追加"), clip)
            if candidate is None:
                line = lines[line_from - 1]
                candidate = digest.picture_candidate(0, line, (line.start + line.end) // 2, clip, score=3, reason=tr("手で追加"))
        if candidate is None:
            raise JobError(tr("素材の範囲を選んでください。"))
        cut = digest.new_cut(cuts, candidate, clip)
        cuts.insert(len(cuts) if position is None else max(0, min(position, len(cuts))), cut)
        self._remember(job)
        job["cuts"] = [asdict(c) for c in cuts]
        self._publish(job)
        return self.view(job_id)

    # -- sorting ----------------------------------------------------------------------------------

    async def _propose_sorting(self, job: dict[str, Any]) -> None:
        clip, lines, params = self._clip(job), self._lines(job), job["params"]
        old = self._verdicts(job)
        model = await self.llm.current_model()
        chunks = self._chunks(lines, clip, self._context(job, model))
        verdicts: dict[int, sorting.Verdict] = {}
        missing = 0
        spoken = any(line.kind == "speech" for line in lines)
        if spoken:
            for i, chunk in enumerate(chunks):
                before = "\n".join(line_for_model(line, clip) for line in lines[max(0, chunk[0].n - 5) : chunk[0].n - 1])
                text = "\n".join(line_for_model(line, clip) for line in chunk)
                user = f"{self._header(job, clip, i, len(chunks))}\n"
                user += tr("\n直前の流れ（判定しない）:\n{0}\n", before) if before else ""
                user += tr("\n判定する行（{0}〜{1}）:\n{2}", chunk[0].n, chunk[-1].n, text)
                try:
                    answer = await self._ask(job, tr("素材を見分けています"), i, len(chunks), prompts.say("SORT"), user, prompts.SORT_SCHEMA)
                    verdicts |= sorting.read_verdicts(answer, chunk[0].n, chunk[-1].n)
                except LLMError as exc:
                    if exc.code != "bad_answer":
                        raise
                    missing += 1  # these lines stay "check"
        if missing:
            job["warnings"].append(tr("{0} 回のうち {1} 回、モデルの答えを読めませんでした。その範囲は「要確認」にしています。", len(chunks), missing))
        result = sorting.apply_rules(lines, verdicts, params, clip)
        # From here on, stopping or an error only costs the pictures.
        self._keep_verdicts(job, lines, sorting.spare_unseen(lines, result), old)

        if params["use_vision"] and self.llm.sees_pictures(model):
            looks = sorting.places_to_look(lines, sorting.make_blocks(lines, result, params, clip), params, clip, PICTURES_PER_RUN)
            job["warnings"].append(tr(NOT_LOOKED if spoken else NOTHING_KNOWN))  # stays when the work is stopped here
            seen = await self._look(job, clip, [(i, frame) for i, look in enumerate(looks) for frame in look.frames], tr("画を見ています"))
            job["warnings"].remove(tr(NOT_LOOKED if spoken else NOTHING_KNOWN))
            sorting.apply_pictures(lines, result, looks, seen, params)
            final = sorting.spare_unseen(lines, result)
            unseen = sum(v.note in (sorting.UNSEEN, sorting.UNJUDGED) for line in lines if line.kind == "silence" and (v := final[line.n]).picture is None)
            if unseen:
                job["warnings"].append(tr("{0}{1} 行は、画を確認していません。「要確認」に入れています。", tr("発話のない所のうち ") if spoken else '', unseen))
            self._keep_verdicts(job, lines, final, old)
        elif not spoken:
            job["warnings"].append(tr(NOTHING_KNOWN))
        elif params["use_vision"]:
            job["warnings"].append(tr("画とテロップの強さは評価していません（画像を読めるモデルではないため）。発話のない区間は「要確認」に入れています。"))

    @staticmethod
    def _keep_verdicts(job: dict[str, Any], lines: list[Line], result: dict[int, sorting.Verdict], old: dict[int, sorting.Verdict]) -> None:
        for n, v in old.items():  # decisions made by a person survive a second run
            if v.human and n in result:
                result[n].asked = result[n].asked or result[n].stage
                result[n].stage, result[n].human = v.stage, True
        sorting.keep_one_take(lines, result)
        job["verdicts"] = {str(n): asdict(v) for n, v in result.items()}
        job.update({"comparison": None, "undo": [], "redo": []})

    def decide(self, job_id: str, ranges: list[tuple[int, int]], stage: str | None) -> dict[str, Any]:
        """A person's decision about some lines, given as (first, last) pairs."""
        job = self._editable(job_id)
        lines, verdicts = self._lines(job), self._verdicts(job)
        if not verdicts:  # sorting by hand, without the model
            verdicts = {line.n: sorting.Verdict() for line in lines}
            job["verdicts"] = {str(n): asdict(v) for n, v in verdicts.items()}
        try:
            for first, last in ranges:
                if stage is None:
                    sorting.undecide(verdicts, first, last)
                else:
                    sorting.decide(verdicts, first, last, stage)
        except ValueError as exc:
            raise JobError(str(exc)) from exc
        sorting.keep_one_take(lines, verdicts)
        after = {str(n): asdict(v) for n, v in verdicts.items()}
        if changed := [n for n, v in after.items() if v != job["verdicts"][n]]:
            self._remember(job, changed)
            job["verdicts"], job["comparison"] = after, None
            self._publish(job)
        return self.view(job_id)

    def add_review_time(self, job_id: str, seconds: float) -> None:
        job = self.get(job_id)
        job["review_seconds"] = round(float(job.get("review_seconds") or 0) + max(0.0, min(120.0, float(seconds))), 1)
        self.store.save(job)

    async def compare(self, job_id: str, timeline_id: str) -> dict[str, Any]:
        """Did the sorting suggest to drop something that a finished edit uses?"""
        job = self._editable(job_id)
        clip = self._clip(job)
        timeline = await self.api.timeline_items(job["project"]["id"], timeline_id)
        if timeline["truncated"]:
            raise JobError(tr("タイムラインが大きすぎて、時間内に読み切れませんでした。"))
        used = builder.used_ranges(timeline, clip)
        if not used:
            raise JobError(tr("そのタイムラインでは、この素材が使われていません。"))
        job["comparison"] = {"timeline": timeline["name"], "at": time.time(), **sorting.compare_with_edit(self._blocks(job), job["params"], clip, used)}
        self._publish(job)
        return self.view(job_id)

    # -- building ---------------------------------------------------------------------------------

    def _build_input(self, job: dict[str, Any], scope: str) -> tuple[list[Any], builder.Options]:
        params, clip = job["params"], self._clip(job)
        if job["kind"] == "digest":
            options = builder.Options(job["name"], job["start_tc"], params["audio"], params["crossfade_frames"], params["fade_out_frames"])
            return list(self._cuts(job)), options
        colors = {"keep": "Teal", "check": "Yellow", "drop": "Brown"}
        markers = {"check": "Yellow", "drop": "Red"}
        cuts: list[Any] = []
        marks: list[dict[str, Any]] = []
        blocks = self._blocks(job)
        for block, (a, b) in zip(blocks, sorting.effective_ranges(blocks, params, clip), strict=True):
            if b <= a or (scope == "short" and block.stage == "drop"):
                continue
            cuts.append(_Span(a, b))
            mark: dict[str, Any] = {"color": colors[block.stage], "disable": block.stage == "drop"}
            if block.stage in markers:
                name, more = block.label()
                mark["marker"] = {"color": markers[block.stage], "name": name[:80], "note": "\n".join([tr("素材 {0} – {1}", clip.tc(a), clip.tc(b)), *more])[:300]}
            marks.append(mark)
        return cuts, builder.Options(job["name"], job["start_tc"], "auto", 0.0, 0.0, marks)

    def _ticket(self, job: dict[str, Any], scope: str) -> str:
        """Fingerprint of exactly what was shown for approval."""
        cuts, options = self._build_input(job, scope)
        shown = [job["project"]["id"], job["clip"]["id"], job["format"], asdict(options), [[c.start, c.end] for c in cuts]]
        return hashlib.sha256(json.dumps(shown, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]

    def _content(self, job: dict[str, Any], scope: str) -> str:
        """The same without the name, which is new after every build."""
        return self._ticket({**job, "name": ""}, scope)

    async def preview(self, job_id: str, scope: str = "review") -> dict[str, Any]:
        """What building would change. Building needs the ticket that comes with this answer."""
        job = self._editable(job_id)
        cuts, options = self._build_input(job, scope)
        names = [t["name"] for t in (await self.api.timelines(job["project"]["id"]))["timelines"]]
        clip = self._clip(job)
        shown = builder.preview(cuts, clip, self._format(job), options, names)
        if job["kind"] == "digest" and cuts:
            plan = digest.describe(cuts, self._target(job), clip, self._format(job), job["start_tc"])
            if off := plan["difference"]:
                shown["warnings"].insert(0, tr("目標の {0:g} 秒より {1} {2}なっています。合わせるには、戻って「長さを合わせる」を押してください。", job['params']['seconds'], length_label(abs(off), clip.rate), tr("長く") if off > 0 else tr("短く")))
        if job["kind"] == "sort" and (stay := sum(b["empty"] for b in self.view(job_id)["blocks"])):
            shown["warnings"].insert(0, tr("外す候補のうち {0} か所は、前後ののりしろ（{1:g} 秒ずつ）だけで埋まるため、外れずに残ります。", stay, job['params']['handle_seconds']))
        return {**shown, "project": job["project"]["name"], "ticket": self._ticket(job, scope), "scope": scope}

    async def build(self, job_id: str, ticket: str, scope: str = "review") -> dict[str, Any]:
        job = self._editable(job_id)
        if ticket != self._ticket(job, scope):
            raise JobError(tr("確認した後に内容が変わりました。もう一度、内容を確認してから作成してください。"))
        if self.busy:
            raise JobError(tr("ほかの作業を実行中です。終わってから作成してください。"))
        job.update({"state": "building", "error": None, "step": {"label": tr("作成を始めています"), "done": 0, "total": 0}})
        self._publish(job)
        task = asyncio.create_task(self._build(job, scope), name=f"build-{job_id}")
        self._tasks[job_id] = task
        await asyncio.shield(task)
        return self.view(job_id)

    async def _build(self, job: dict[str, Any], scope: str) -> None:
        keep_language()
        cuts, options = self._build_input(job, scope)
        opened: dict[str, Any] = {}
        known = list(job["leftovers"])

        def created(timeline: dict[str, str]) -> None:
            """On record at once, so that a leftover can be removed even after a crash."""
            job["leftovers"] = [*known, {"timeline": timeline, "previous_timeline": opened.get("id")}]
            self.store.save(job)

        try:
            async with self._queue:
                opened = (await self.api.refresh() or {}).get("timeline") or {}
                report = await builder.build(self.api, job["project"]["id"], self._clip(job), cuts, self._format(job), options, lambda label: self._step(job, label), created)
            job["build"] = {**report, "at": time.time(), "scope": scope, "content": self._content(job, scope), "previous_timeline": opened.get("id")}
            job["leftovers"] = known
            job["name"] = self._default_name(job)
        except asyncio.CancelledError:  # only when the app is closed
            job["error"] = {"code": "build", "message": tr(CLOSED_WHILE_BUILDING)}
            raise
        except (builder.BuildError, ScriptFailure) as exc:
            job["error"] = {"code": "build", "message": str(exc)}
            job["leftovers"] = known
            if left := getattr(exc, "timeline", None):
                created(left)
        except Exception as exc:
            log.exception("build failed")
            job["error"] = {"code": "build", "message": tr("予期しないエラーです（{0}）。Resolve に作りかけが残っていないか確認してください。", type(exc).__name__)}
        finally:
            job["state"], job["step"] = "ready", None
            self._publish(job)
            self.hub.attention()
        await self.api.refresh()

    async def discard(self, job_id: str, timeline_id: str) -> dict[str, Any]:
        """Remove a timeline that this job created: exactly the one that the person confirmed."""
        job = self._editable(job_id)
        record = next((r for r in [*job["leftovers"], job["build"]] if r and r["timeline"]["id"] == timeline_id), None)
        if not record:
            raise JobError(tr("この作業で作成したタイムラインではありません。"))
        answer = await builder.discard(self.api, job["project"]["id"], record["timeline"], record.get("previous_timeline"))
        if not answer["deleted"]:
            raise JobError(tr("Resolve がタイムラインを削除できませんでした。"))
        if record is job["build"]:
            job["build"] = None
        else:
            job["leftovers"].remove(record)
            if not job["leftovers"] and (job.get("error") or {}).get("code") == "build":
                job["error"] = None  # dealt with
        self._publish(job)
        await self.api.refresh()
        return self.view(job_id)

    # -- pictures and files --------------------------------------------------------------------------

    async def frames(self, job_id: str, offsets: list[int], size: int) -> dict[int, str]:
        job = self.get(job_id)
        return await self.api.frames(job["project"]["id"], self._clip(job), offsets, size)

    def export(self, job_id: str) -> tuple[str, str]:
        """File name and content of a CSV."""
        job = self.get(job_id)
        stem = re.sub(r'[\\/:*?"<>|]', "_", job["name"] or job["title"])
        return f"{stem}.csv", self._csv(job)

    def _csv(self, job: dict[str, Any]) -> str:
        view = self.view(job["id"])
        rate = self._clip(job).rate

        def length(frames: int) -> str:
            return frames_to_tc(frames, rate, False)

        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\r\n")
        if job["kind"] == "digest":
            writer.writerow([tr("順番"), tr("役割"), tr("素材"), tr("素材IN"), tr("素材OUT"), tr("長さ"), tr("タイムラインIN"), tr("理由"), tr("発話"), tr("注意")])
            for n, cut in enumerate(view["plan"]["cuts"], 1):
                writer.writerow([n, tr(cut["role"]), job["clip"]["name"], cut["source_in"], cut["source_out"], length(cut["end"] - cut["start"]), cut["record_in"], cut["reason"], cut["text"], " ".join(cut["notes"])])
        else:
            writer.writerow([tr("段階"), tr("決めた人"), tr("モデルの判定"), tr("素材"), tr("素材IN"), tr("素材OUT"), tr("長さ"), tr("理由"), tr("確信度"), tr("根拠"), tr("注意"), tr("画の強さ"), tr("文字の強さ"), tr("発話"), tr("残る方のテイク")])
            for b in view["blocks"]:
                writer.writerow(
                    [tr(sorting.STAGE_LABELS[b["stage"]]), tr("人") if b["human"] else "AI", tr(sorting.STAGE_LABELS[b["suggested"]]) if b["judged"] else "", job["clip"]["name"], b["source_in"], b["source_out"], length(b["cut_out"] - b["cut_in"]), tr(b["reason"]), b["confidence"] or "",
                     b["why"], b["note"] or (tr("のりしろで埋まり、外れない") if b["empty"] else ""), "" if b["picture"] is None else b["picture"], "" if b["text_strength"] is None else b["text_strength"], b["text"], b["twin"]]
                )  # fmt: skip
        return "\ufeff" + out.getvalue()  # Excel needs the mark to read Japanese


def _read_pictures(answer: Any, count: int) -> dict[int, dict[str, Any]]:
    """Ratings by the position of the picture (from 0). One rating a picture, the better one.

    The pictures were numbered from 1. A model that counts from 0 is understood; numbers that
    fit neither way are not used at all, because a rating may never land on another picture.
    """
    rows = answer.get("pictures") if isinstance(answer, dict) else answer
    found: list[tuple[int, dict[str, Any]]] = []
    for row in rows if isinstance(rows, list) else []:
        try:
            view = {"picture": max(0, min(3, int(row["picture"]))), "text": max(0, min(3, int(row["text"]))), "what": short(str(row.get("what") or ""), 40)}
            if isinstance(row.get("parts"), list):
                view["parts"] = [p for p in dict.fromkeys(row["parts"]) if isinstance(p, int) and p > 0][:2]  # one that shows everything shows nothing
            found.append((int(row["n"]), view))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    numbers = {n for n, _ in found}
    first = 0 if 0 in numbers else 1
    if any(not first <= n < first + count for n in numbers):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for n, view in found:
        old = out.get(n - first)
        if old is None or view["picture"] > old["picture"]:
            out[n - first] = view
    return out


class _Span:
    def __init__(self, start: int, end: int) -> None:
        self.start, self.end = start, end
