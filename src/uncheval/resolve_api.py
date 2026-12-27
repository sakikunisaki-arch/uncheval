"""What the app can ask DaVinci Resolve, in the app's own terms.

All formats are read from the open project and the chosen clip each time. The only fixed
assumptions are how Resolve itself behaves, and those are checked against what it reports.
"""

from __future__ import annotations

import asyncio
import logging
import math
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from . import resolve_scripts as scripts
from .mcp_bridge import MCPConnection, ScriptFailure
from .timecode import STANDARD_RATES, Format, Rate, frames_to_tc, parse_resolution, tc_to_frames

log = logging.getLogger(__name__)

SCRIPT_SECONDS = 55
TRANSCRIPT_PAGE = 60

_REASONS = {
    "PROJECT_CHANGED": "開いているプロジェクトが、この作業を始めたときのものと違います。元のプロジェクトを開いてから、もう一度実行してください。",
    "CLIP_NOT_FOUND": "素材がメディアプールに見つかりません。移動または削除された可能性があります。",
    "TIMELINE_NOT_FOUND": "タイムラインが見つかりません。削除された可能性があります。",
    "TIMELINE_RENAMED": "作成したタイムラインの名前が変わっています。取り違えを防ぐため、処理を止めました。",
    "WRONG_TIMELINE": "作成したタイムラインを開けませんでした。別のタイムラインに書き込まないよう、処理を止めました。",
    "NOT_EMPTY": "作成したタイムラインに、すでにクリップがあります。二重に配置しないよう、処理を止めました。",
    "NAME_EXISTS": "同じ名前のタイムラインがあります。別の名前にしてください。",
    "RENDERING": "Resolve がレンダリング中です。終わってから実行してください。",
    "CREATE_FAILED": "Resolve がタイムラインを作成できませんでした。名前に使えない文字がないか確認してください。",
    "SOURCE_SHIFT": "この素材とタイムラインのフレームレートの組み合わせでは、Resolve が素材の別の場所を置いてしまうため、中止しました。素材と同じ設定のタイムラインで作成してください。",
    "NO_TIMELINE": "開いているタイムラインがありません。",
}


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Clip:
    """A media pool clip with its format worked out."""

    raw: dict[str, Any]
    rate: Rate
    frames: int
    drop: bool
    start_frame: int  # frame number of the first frame's timecode
    format: Format | None
    counts_fields: bool
    seconds: Fraction = Fraction(0)  # of a sound file, to the count of the open timeline, which is finer than its own frames
    rate_known: bool = True  # else Resolve tells none, and everything here that rests on it is made up

    @property
    def id(self) -> str:
        return self.raw["id"]

    @property
    def name(self) -> str:
        return self.raw["name"]

    @property
    def tc_rate(self) -> Rate:
        """Unit of the timecodes that Resolve reports inside the clip (transcript)."""
        return self.rate.doubled() if self.counts_fields else self.rate

    def runs_in(self, timeline: Rate) -> bool:
        """Whether a timeline with this rate can be made from this clip.

        Scripts in Resolve take 23.976 and 24, 29.97 and 30, 59.94 and 60 for one another. The clip
        then lands a thousandth of its timecode away from the frame that was asked for, which is 36
        seconds at ten o'clock. Asking for another frame to make up for it gave the right pictures,
        but one such timeline froze Resolve 21.1.2 each time its project was opened.
        """
        if self.rate.ntsc:
            return timeline.ntsc
        return not timeline.ntsc or self.rate.odd is not None or self.rate.nominal % 25 == 0

    @property
    def still(self) -> bool:
        return self.format is not None and self.frames == 1

    @property
    def rateless(self) -> bool:
        """A sound file. Resolve gives the frame rate of the project for it, which says nothing about it."""
        return self.format is None and not self.raw.get("frames") and not self.raw.get("codec")

    @property
    def timeline_rates(self) -> list[str]:
        return [rate for rate in STANDARD_RATES if self.runs_in(Rate.parse(rate))]

    @property
    def usual_rates(self) -> str:
        """The rates to suggest for a timeline with this clip."""
        return "・".join(rate for rate in self.timeline_rates if float(rate) <= 60)

    @property
    def _sounds(self) -> list[dict[str, Any]]:
        mapping = (self.raw.get("audio_mapping") or {}).get("track_mapping") or {}
        return [track for _, track in sorted(mapping.items(), key=lambda pair: int(pair[0]))]

    @property
    def sound_tracks(self) -> int:
        """How many audio tracks the clip takes up on a timeline."""
        return len(self._sounds) or int(str(self.raw.get("audio_channels") or "0").strip() != "0")

    @property
    def sounds_known(self) -> bool:
        """Whether `sound_tracks` is certain. Material that says nothing about its sound may have some."""
        mapping = self.raw.get("audio_mapping") or {}
        silent = str(self.raw.get("audio_channels") or "").strip() == "0" or (mapping.get("embedded_audio_channels") == 0 and not mapping.get("linked_audio"))
        return bool(self._sounds) or silent

    @property
    def file_channels(self) -> int:
        """How many audio channels its own file has."""
        count = (self.raw.get("audio_mapping") or {}).get("embedded_audio_channels")
        told = str(self.raw.get("audio_channels") or "").strip()
        return int(count if count is not None else told if told.isdigit() else 0)

    @property
    def heard(self) -> list[int]:
        """Channels of its own file that sound, track by track. Those of linked sound files are numbered behind them, and left out."""
        if not self._sounds:
            return list(range(1, self.file_channels + 1))
        numbers = [int(n or 0) for track in self._sounds if not track.get("mute") for n in track.get("channel_idx") or []]
        return [n for n in numbers if 0 < n <= self.file_channels]

    @property
    def marked(self) -> bool:
        """Whether it has an In or Out point."""
        return any((self.raw.get("marks") or {}).values())

    def used(self, media_type: str | None = None) -> dict[str, tuple[int, int]]:
        """What Resolve places of the picture and of the sound when it is given no range: from In to Out, or everything.

        Each has points of its own. The end is the frame behind the last one that is used.
        """
        found = {}
        for kind, there in (("video", self.format), ("audio", self.sound_tracks)):
            if there and media_type in (None, "all", kind):
                points = (self.raw.get("marks") or {}).get(kind) or {}
                last = points.get("out")
                found[kind] = (int(points.get("in") or 0), self.frames if last is None else min(int(last) + 1, self.frames))
        return found

    def tc(self, frame: int) -> str:
        """Source timecode of a frame offset from the clip start."""
        return frames_to_tc(self.start_frame + frame, self.rate, self.drop)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "folder": self.raw.get("folder") or [],
            "is_timeline": bool(self.raw.get("is_timeline")),
            "fps": self.rate.label,
            "nominal": self.rate.nominal,
            "frames": self.frames,
            "drop": self.drop,
            "start_frame": self.start_frame,
            "start_tc": self.tc(0),
            "end_tc": self.tc(self.frames),
            "format": self.format.to_dict() if self.format else None,
            "odd_rate": not self.rate.is_standard,
            "timeline_rates": self.timeline_rates,
            "counts_fields": self.counts_fields,
            "audio_tracks": [str(track.get("type") or "") for track in self._sounds],
            "audio_channels": self.raw.get("audio_channels") or "",
            "codec": self.raw.get("codec") or "",
            "transcript": self.raw.get("transcript"),
        }

    @classmethod
    def of(cls, raw: dict[str, Any]) -> Clip:
        """Also of material that tells no frame rate, as when its file is missing. Then the length is unknown, too."""
        try:
            return cls.from_raw(raw)
        except ValueError:
            return replace(cls.from_raw({**raw, "fps": 24, "frames": 0, "duration": ""}), raw=raw, rate_known=False)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> Clip:
        rate = Rate.parse(raw.get("fps"))
        start_tc, length = raw.get("start_tc") or "00:00:00:00", raw.get("duration") or ""
        drop = rate.supports_drop and (_truthy(raw.get("drop")) or ";" in start_tc)
        counts_fields = bool(raw.get("counts_fields"))
        try:
            start = tc_to_frames(start_tc, rate, drop)
        except ValueError:
            start = 0
        frames, seconds = 0, Fraction(0)
        try:
            frames = int(float(raw.get("frames") or 0))
            if not frames:  # sound files only have a length, written in the rate of the open timeline
                shown = Rate.parse(raw.get("duration_fps") or raw.get("fps"))
                seconds = tc_to_frames(length, shown, shown.supports_drop and ";" in length) / shown.exact
                frames = math.floor(seconds * rate.exact)
        except ValueError:
            pass
        size = parse_resolution(raw.get("resolution"))
        fmt = None
        if size:
            # In the list view the field test has not run yet, so the clip attribute stands in.
            interlaced = (counts_fields or (_truthy(raw.get("deinterlace")) and not raw.get("is_timeline"))) and rate.nominal <= 30
            # 1440x1080 is stored with stretched pixels and is always shown as 1920x1080.
            width, height = (1920, 1080) if size == (1440, 1080) else size
            lower = "lower" in str(raw.get("field") or "").lower() or "bottom" in str(raw.get("field") or "").lower()
            fmt = Format(rate.nearest_standard(), width + width % 2, height + height % 2, interlaced, drop, "lower" if lower else "upper")
        return cls(raw, rate, frames, drop, start, fmt, counts_fields, seconds)


def format_of_timeline(raw: dict[str, Any]) -> Format | None:
    """Format from Resolve's settings. Interlaced timelines report their field rate there."""
    try:
        rate = Rate.parse(raw.get("timelineFrameRate"))
        width, height = int(raw.get("timelineResolutionWidth") or 0), int(raw.get("timelineResolutionHeight") or 0)
    except (TypeError, ValueError):
        return None
    if not width or not height:
        return None
    interlaced = _truthy(raw.get("timelineInterlaceProcessing")) and rate.nominal in (50, 60)
    drop = _truthy(raw.get("timelineDropFrameTimecode")) and rate.supports_drop
    return Format(rate.halved() if interlaced else rate, width, height, interlaced, drop)


def describe_timeline(raw: dict[str, Any]) -> dict[str, Any]:
    fmt = format_of_timeline(raw.get("format") or {})
    out = {k: raw.get(k) for k in ("id", "name", "start", "end", "start_tc", "tracks")}
    out["format"] = fmt.to_dict() if fmt else None
    if fmt:
        length = max(0, round(raw["end"]) - round(raw["start"]))
        out["length"] = frames_to_tc(length, fmt.count_rate, False)
        out["seconds"] = float(length / fmt.count_rate.exact)
    return out


def empty_timeline_xml(name: str, fmt: Format, start_tc: str) -> str:
    """An empty timeline as Final Cut Pro 7 XML.

    This is the only scriptable way to get a fractional rate: Timeline.SetSettings refuses
    23.976, 29.97 and 59.94, in every notation (measured with Resolve 21.1.2).
    """
    rate = fmt.rate
    unit = f"<rate><timebase>{rate.nominal}</timebase><ntsc>{'TRUE' if rate.ntsc else 'FALSE'}</ntsc></rate>"
    first = tc_to_frames(start_tc, rate, fmt.drop)
    field = fmt.field_order if fmt.interlaced else "none"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="5">
  <sequence id="sequence-1">
    <name>{escape(name)}</name>
    <duration>0</duration>
    {unit}
    <timecode>{unit}<string>{frames_to_tc(first, rate, fmt.drop)}</string><frame>{first}</frame><displayformat>{"DF" if fmt.drop else "NDF"}</displayformat></timecode>
    <media>
      <video>
        <format><samplecharacteristics>{unit}<width>{fmt.width}</width><height>{fmt.height}</height><anamorphic>FALSE</anamorphic><pixelaspectratio>square</pixelaspectratio><fielddominance>{field}</fielddominance></samplecharacteristics></format>
        <track></track>
      </video>
      <audio><numOutputChannels>2</numOutputChannels><format><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics></format><track></track></audio>
    </media>
  </sequence>
</xmeml>
"""


def stand_in_name(name: str) -> str:
    """Name of the empty timeline that exists for a moment while the real one is created."""
    return f"{name}（作成中の仮タイムライン）"


class ResolveApi:
    """Runs the scripts and keeps the last known picture of the open project."""

    def __init__(self, connection: MCPConnection) -> None:
        self.connection = connection
        self.pulse: dict[str, Any] | None = None
        self.pulse_error = ""
        #: Called when another project or timeline is open, or the reading fails. Only news counts:
        #: the window asks every 20 seconds and must not be redrawn for nothing.
        self.on_news: Callable[[], None] = lambda: None
        self._frames: OrderedDict[tuple[str, str, int, int], str] = OrderedDict()
        #: Held while something is being changed, so that a build and a chat edit cannot mix.
        self.writing = asyncio.Lock()

    @property
    def problem(self) -> str:
        """Why no script can be run in Resolve now, or an empty string."""
        server = self.connection
        if not server.ready:
            return server.problem
        if "run_script" not in server.tools:
            return "つながっているサーバーに、Resolve でスクリプトを実行するツール（run_script）がありません。DaVinci Resolve 21.1 以降に付属するサーバーを指定してください。"
        return server.unfit.get("run_script", "")

    @property
    def available(self) -> bool:
        return not self.problem

    async def run(self, body: str, *, timeout: int = SCRIPT_SECONDS, writes: bool = False, **args: Any) -> Any:
        """Run one script, once. Raises ScriptFailure with a message fit for the screen. `writes`: it changes the project."""
        if problem := self.problem:
            raise ScriptFailure(problem)
        answer = await self.connection.call(
            "run_script", {"script": scripts.compose(body, args), "timeout": min(timeout, 60)}, timeout=timeout + 20
        )
        if not answer.ok:
            raise ScriptFailure(_readable(answer.error) if answer.data is not None else answer.error, uncertain=writes and answer.uncertain)
        if not isinstance(answer.data, dict) or "result" not in answer.data:
            raise ScriptFailure("Resolve から結果が返りませんでした。", uncertain=writes)
        return answer.data["result"]

    # -- reading ---------------------------------------------------------------------------

    async def refresh(self) -> dict[str, Any] | None:
        """Which project and timeline are open right now. Never raises."""
        raw, error = None, ""
        try:
            raw = await self.run(scripts.PULSE, timeout=20)
        except ScriptFailure as exc:
            error = str(exc)
        else:
            if raw.get("project"):
                fmt = format_of_timeline(raw["project"].get("format") or {})
                raw["project"]["format"] = fmt.to_dict() if fmt else None
            if raw.get("timeline"):
                raw["timeline"] = describe_timeline(raw["timeline"])
        if (raw, error) != (self.pulse, self.pulse_error):
            self.pulse, self.pulse_error = raw, error
            self.on_news()
        return raw

    async def project_id(self) -> str:
        pulse = await self.refresh()
        if pulse is None:
            raise ScriptFailure(self.pulse_error)
        if not pulse.get("project"):
            raise ScriptFailure("Resolve でプロジェクトを開いてください。")
        return pulse["project"]["id"]

    async def timelines(self, project_id: str) -> dict[str, Any]:
        raw = await self.run(scripts.TIMELINES, project_id=project_id, seconds=30)
        return {"timelines": [describe_timeline(t) for t in raw["timelines"]], "truncated": raw["truncated"]}

    async def clips(
        self, project_id: str, *, query: str = "", folder: list[str] | None = None, offset: int = 0, limit: int = 100, include_timelines: bool = False
    ) -> dict[str, Any]:
        raw = await self.run(
            scripts.CLIPS, project_id=project_id, query=query, folder=folder, offset=offset, limit=limit,
            include_timelines=include_timelines, seconds=20,
        )
        rows = []
        for item in raw["clips"]:
            try:
                rows.append(Clip.from_raw(item).to_dict())
            except ValueError:  # stills, compound items and offline media can lack a frame rate
                rows.append({"id": item["id"], "name": item["name"], "folder": item["folder"], "unusable": True})
        return {**raw, "clips": rows}

    async def clip(self, project_id: str, clip_id: str) -> Clip:
        raw = await self.run(scripts.CLIP, project_id=project_id, clip_id=clip_id)
        try:
            clip = Clip.from_raw(raw)
        except ValueError as exc:
            raise ScriptFailure(f"この素材の情報を読み取れません: {exc}") from exc
        return clip

    async def find_clips(self, project_id: str, refs: list[str]) -> list[Clip | None]:
        """Media pool clips by id or name, looked up as the tool server does. None: not there, or not clear which one."""
        return [raw and Clip.of(raw) for raw in await self.run(scripts.FIND_CLIPS, project_id=project_id, refs=refs)]

    async def transcript(self, project_id: str, clip_id: str) -> dict[str, Any]:
        """All transcript segments, read in pages so that a long programme cannot time out."""
        segments: list[Any] = []
        while True:
            page = await self.run(scripts.TRANSCRIPT, project_id=project_id, clip_id=clip_id, offset=len(segments), limit=TRANSCRIPT_PAGE)
            segments += page["segments"]
            if not page["segments"] or len(segments) >= page["total"]:
                return {"language": page["language"], "segments": segments}

    async def frames(self, project_id: str, clip: Clip, wanted: list[int], size: int = 320) -> dict[int, str]:
        """JPEG pictures (base64) of source frames, by frame offset from the clip start."""
        unit = 2 if clip.counts_fields else 1
        found: dict[int, str] = {}
        missing: list[int] = []
        for frame in dict.fromkeys(max(0, min(int(f), clip.frames - 1)) for f in wanted):
            key = (project_id, clip.id, frame, size)
            if key in self._frames:
                self._frames.move_to_end(key)
                found[frame] = self._frames[key]
            else:
                missing.append(frame)
        for i in range(0, len(missing), 8):
            batch = missing[i : i + 8]
            rows = await self.run(scripts.FRAMES, project_id=project_id, clip_id=clip.id, offsets=[f * unit for f in batch], size=size, seconds=40)
            for frame, row in zip(batch, rows, strict=False):
                if row.get("data"):
                    found[frame] = self._frames[(project_id, clip.id, frame, size)] = row["data"]
            while len(self._frames) > 600:
                self._frames.popitem(last=False)
            await asyncio.sleep(0)
        return found

    async def timeline_items(self, project_id: str, timeline_id: str | None, *, fades: bool = False, links: bool = False, about: Sequence[str] = ()) -> dict[str, Any]:
        """The clips of a timeline. `links` adds what is linked to each, and `about` the material of these clips and of the ones linked to them."""
        raw = await self.run(scripts.TIMELINE_ITEMS, project_id=project_id, timeline_id=timeline_id, seconds=45, fades=fades, links=links or bool(about), about=list(about))
        return {**describe_timeline(raw), "items": raw["items"], "markers": raw["markers"], "truncated": raw["truncated"]}

    async def snapshot(self, project_id: str) -> dict[str, Any]:
        return await self.run(scripts.SNAPSHOT, project_id=project_id)

    # -- writing (new timelines of this app only) --------------------------------------------

    async def create_timeline(self, project_id: str, name: str, fmt: Format, start_tc: str, audio_tracks: list[str]) -> dict[str, Any]:
        """An empty one."""
        return await self._import(project_id, name, fmt, lambda shape: empty_timeline_xml(name, shape, start_tc), audio_tracks=audio_tracks)

    async def import_timeline(self, project_id: str, name: str, fmt: Format, write: Callable[[Format], str], clip_id: str) -> dict[str, Any]:
        """One with cuts from this clip. `write` makes the file for a given format."""
        return await self._import(project_id, name, fmt, write, clip_id=clip_id)

    async def _import(self, project_id: str, name: str, fmt: Format, write: Callable[[Format], str], *, audio_tracks: Sequence[str] = (), clip_id: str = "") -> dict[str, Any]:
        project = format_of_timeline(await self.run(scripts.PROJECT_FORMAT, project_id=project_id))
        in_file = replace(fmt, width=project.width, height=project.height) if project else fmt
        own = [
            ("timelineResolutionWidth", str(fmt.width)),
            ("timelineResolutionHeight", str(fmt.height)),
            ("timelineInterlaceProcessing", "1" if fmt.interlaced else "0"),
            ("timelineDropFrameTimecode", "1" if fmt.drop else "0"),
        ]
        # The script engine has no file access of its own, but Resolve reads the import file.
        with tempfile.TemporaryDirectory(prefix="uncheval-") as folder:
            path = Path(folder) / "timeline.xml"
            path.write_text(write(in_file), encoding="utf-8")
            raw = await self.write(
                scripts.BUILD_CREATE, project_id=project_id, name=name, path=path.as_posix(), own=own, stand_in=stand_in_name(name), audio_tracks=list(audio_tracks), clip_id=clip_id
            )
        return {**raw, "actual": format_of_timeline(raw["format"])}

    async def write(self, body: str, **args: Any) -> dict[str, Any]:
        return await self.run(body, writes=True, **args)


def _readable(error: str) -> str:
    for code, text in _REASONS.items():
        if f"STUDIO:{code}" in error:
            return text
    if "timed out" in error:
        return "Resolve の処理が時間内に終わりませんでした。"
    lines = [line for line in error.strip().splitlines() if line.strip()]
    return f"Resolve の処理でエラーが起きました: {lines[-1].strip()[:300]}" if lines else "Resolve の処理でエラーが起きました。"
