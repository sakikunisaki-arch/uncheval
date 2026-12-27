"""An in-memory stand-in for DaVinci Resolve's scripting objects.

It copies behaviour that was measured with Resolve Studio 21.1.2, including the traps:
* interlaced timelines and clips count fields, `Type` is a localised word, dual-mono sound adds
  a second track, a fade longer than its clip is refused;
* SetSettings refuses fractional rates, and importing a timeline changes the project: always its
  size, and its frame rate as well while no timeline uses the project settings;
* a timeline with the frame rate of the project uses the project settings, and changes with them;
* 23.976 and 24, 29.97 and 30, 59.94 and 60 are taken for one another, which moves the source by a
  thousandth of its timecode. The seconds that Resolve reports hide this, its frame numbers do not.
All programme content is invented.
"""

from __future__ import annotations

import base64
import json
import math
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from fractions import Fraction
from itertools import count
from typing import Any

from uncheval.timecode import Rate, frames_to_tc, tc_to_frames
from uncheval.xmeml import file_url

_ids = count(1)


def _uid(kind: str) -> str:
    return f"{kind}-{next(_ids):05d}"


# -- invented speech ------------------------------------------------------------------------

PROGRAMME = [
    ("N", "瀬戸内海に浮かぶ小さな島に、百年のあいだ光り続ける灯台があります。", 1.2),
    ("", "", 4.0),
    ("N", "今日の主役は、その灯りを守る七十八歳の元船長です。", 0.8),
    ("A", "灯台は船のためだけにあるんじゃないんですよ。", 0.6),
    ("A", "帰ってくる人のためにあるんです。", 2.2),
    ("", "", 6.0),
    ("N", "島の人口は四十二人。店は一軒だけになりました。", 0.7),
    ("B", "昔はね、この坂に魚屋が五軒も並んでたの。", 0.5),
    ("B", "いまは猫のほうが多いくらい。", 1.0),
    ("N", "ところが去年、灯台に思いがけない知らせが届きます。", 0.9),
    ("N", "老朽化のため、来年の春に灯りを消すというのです。", 2.5),
    ("", "", 8.0),
    ("A", "最初に聞いたときは、足が動かんかった。", 0.8),
    ("A", "父も祖父も、この階段を毎晩のぼったんです。", 0.7),
    ("N", "船長は、島じゅうの家を一軒ずつ訪ねて回りました。", 1.4),
    ("B", "あの灯りがないと、うちの人が帰る場所を間違えるでしょう。", 0.9),
    ("", "", 5.0),
    ("N", "集まった署名は、島の人口の百倍を超えました。", 1.1),
    ("A", "四千三百。数え間違いかと思って、三回数えました。", 0.8),
    ("※", "※※※※※※※※※※※※", 0.5),
    ("N", "そして迎えた、春の最後の夜。", 1.8),
    ("", "", 9.0),
    ("A", "ともれ。", 1.6),
    ("", "", 7.0),
    ("N", "灯りは、消えませんでした。", 1.4),
    ("A", "次はあんたらの番や、いうて、子どもらに鍵を渡しました。", 1.0),
    ("N", "百年の光は、いまも誰かの帰り道を照らしています。", 2.0),
    ("", "", 5.0),
]

INTERVIEW = [
    ("Q", "じゃあ、カメラ回ってます。いつでもどうぞ。", 2.0),
    ("", "", 7.0),
    ("A", "えっと、私がこの仕事を始めたのは、三十年前の、あ、すみません。", 1.4),
    ("A", "私がこの仕事を始めたのは、三十年前の春でした。", 0.8),
    ("A", "最初は、三か月でやめるつもりだったんです。", 0.6),
    ("A", "でも、最初のお客さんが泣いてくれて、それでやめられなくなりました。", 1.2),
    ("", "", 11.0),
    ("Q", "すみません、飛行機の音が入ったので、もう一度お願いします。", 1.5),
    ("A", "最初のお客さんが泣いてくれて、それでやめられなくなりました。", 1.6),
    ("A", "うん。", 2.4),
    ("A", "道具は全部、師匠から受け継いだものです。", 0.6),
    ("A", "この傷も、あの傷も、全部覚えてます。", 3.0),
    ("Q", "お水、飲みますか。", 1.0),
    ("A", "あ、いただきます。", 6.0),
    ("", "", 14.0),
    ("A", "一番大事なのは、急がないことですね。", 0.9),
    ("A", "急ぐと、手が嘘をつくんです。", 2.2),
    ("※", "※※※※※※※※", 0.8),
    ("A", "若い人には、失敗しなさいって言ってます。", 0.7),
    ("A", "失敗の数だけ、手が覚えますから。", 3.5),
    ("Q", "ありがとうございました。以上です。", 2.0),
    ("", "", 9.0),
]


def speech(script: list[tuple[str, str, float]], rate: Rate, fields: bool, start: int, drop: bool, total: int) -> list[dict[str, Any]]:
    """Transcript segments with word timing, in the timecode unit that Resolve uses."""
    unit = rate.doubled() if fields else rate
    factor = 2 if fields else 1

    def tc(seconds: float) -> str:
        return frames_to_tc(start * factor + round(seconds * float(unit.exact)), unit, drop)

    segments, at = [], 0.8
    end = total / float(rate.exact)
    while script:
        for speaker, sentence, gap in script:
            if not sentence:
                segments.append({"start": tc(at), "end": tc(at + gap), "speaker": "", "text": "(...)", "words": [{"start": tc(at), "end": tc(at + gap), "text": "(...)"}]})
                at += gap
                continue
            per_char = 0.025 if "※" in sentence else 0.145
            words, first = [], at
            for piece in re.findall(r"[^、。]{1,3}[、。]*", sentence):
                length = len(piece) * per_char
                words.append({"start": tc(at), "end": tc(at + length), "text": piece})
                at += length
            segments.append({"start": tc(first), "end": tc(at), "speaker": speaker, "text": sentence, "words": words})
            at += gap
            if at > end - 12:
                return segments
        at += 2
    return segments


# -- pictures -------------------------------------------------------------------------------

_FONT = {
    "0": ("111", "101", "101", "101", "111"), "1": ("010", "110", "010", "010", "111"), "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"), "4": ("101", "101", "111", "001", "001"), "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"), "7": ("111", "001", "010", "010", "010"), "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"), ":": ("000", "010", "000", "010", "000"), ";": ("000", "010", "000", "010", "100"),
}


def picture(seed: int, label: str, width: int, height: int, dark: bool = False, caption: bool = False) -> bytes:
    """A small PNG: sky, sea and land in a colour of the scene, with the timecode burnt in."""
    hue = (seed * 47) % 360
    top = _rgb(hue, 0.30, 0.10 if dark else 0.62)
    low = _rgb((hue + 25) % 360, 0.38, 0.05 if dark else 0.30)
    horizon = height * (50 + seed * 13 % 25) // 100
    rows = []
    for y in range(height):
        shade = 0.75 + 0.25 * (y / max(1, height))
        colour = top if y < horizon else low
        row = bytearray(bytes(min(255, int(c * shade)) for c in colour) * width)
        rows.append(row)
    peak, base = width * (20 + seed * 31 % 60) // 100, height // 6
    for y in range(max(0, horizon - base), horizon):  # an island on the horizon
        half = (y - (horizon - base)) * 3
        a, b = max(0, peak - half), min(width, peak + half)
        rows[y][a * 3 : b * 3] = bytes(_rgb(hue, 0.25, 0.04 if dark else 0.20)) * (b - a)
    if caption:
        for y in range(height * 62 // 100, height * 82 // 100):
            rows[y][width * 3 // 10 // 3 * 3 : width * 27 // 10 // 3 * 3] = bytes((250, 214, 60)) * ((width * 27 // 10 // 3) - (width * 3 // 10 // 3))
    size = max(1, width // 160)
    x = size * 3
    for char in label:
        for dy, line in enumerate(_FONT.get(char, _FONT["0"])):
            for dx, bit in enumerate(line):
                if bit == "1":
                    for yy in range(height - size * 8 + dy * size, height - size * 8 + (dy + 1) * size):
                        rows[yy][(x + dx * size) * 3 : (x + (dx + 1) * size) * 3] = b"\xf0\xf0\xf0" * size
        x += size * 4
    raw = b"".join(b"\0" + bytes(row) for row in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def _rgb(hue: float, saturation: float, value: float) -> tuple[int, int, int]:
    import colorsys

    return tuple(int(c * 255) for c in colorsys.hsv_to_rgb(hue / 360, saturation, value))  # type: ignore[return-value]


# -- Resolve's objects ----------------------------------------------------------------------


class Item:
    def __init__(self, kind: str, clip: Clip | None, start: float, end: float, source: float, source_end: float, name: str = "") -> None:
        self.kind, self.clip, self.start, self.end = kind, clip, start, end
        self.source, self.source_end = source, source_end  # frames that are really shown, incl. the start timecode
        self.name = name or (clip.name if clip else "")
        self.uid, self.enabled, self.color, self.fades, self.mapping = _uid("item"), True, "", {"FadeIn": 0, "FadeOut": 0}, None
        self.mates: set[str] = set()  # placed together with this one: linked, wherever they go
        self.timeline: Timeline | None = None
        self.imported = False  # from an XML, where the seconds are told without the half frame

    def GetUniqueId(self): return self.uid
    def GetType(self): return self.kind
    def GetName(self): return self.name
    def GetStart(self, subframe=False): return float(self.start) if subframe else int(self.start)
    def GetEnd(self, subframe=False): return float(self.end) if subframe else int(self.end)
    def GetDuration(self): return self.end - self.start
    def GetMediaPoolItem(self): return self.clip
    def GetClipEnabled(self): return self.enabled
    def GetClipColor(self): return self.color
    def GetLinkedItems(self): return [y for t in self.timeline.video + self.timeline.audio for y in t if self.clip and y is not self and (y.uid in self.mates or y.clip is self.clip and (y.start, y.end) == (self.start, self.end))]
    def GetLeftOffset(self, precise=False): return self._rest(self.source - self.clip.first, precise, 6e-12) if self.clip else self._no_rest
    def GetRightOffset(self, precise=False): return self._rest(self.clip.first + self.clip.frames - self.source_end, precise, -6e-12) if self.clip else self._no_rest
    def SetLeftOffset(self, rest, ripple=False, update_linked=False): return self._trim(rest, Item.GetLeftOffset, update_linked)  # noqa: ARG002
    def SetRightOffset(self, rest, ripple=False, update_linked=False): return self._trim(rest, Item.GetRightOffset, update_linked)  # noqa: ARG002

    @property
    def _no_rest(self): return None if self.kind in ("generator", "subtitle") else 0  # titles made with Fusion can at least get shorter

    def _rest(self, frames, precise, noise):  # the exact numbers are a little off, as in Resolve
        rest = round(frames * self.timeline.counts_per(self.clip), 6)
        return float(rest) + noise if precise else int(rest)

    def _trim(self, rest, offset, update_linked):
        """All linked clips get the same rest of material, even if this one has it already."""
        t, ends = self.timeline, {}
        for y in [self, *self.GetLinkedItems()] if update_linked else [self]:
            cut = int(round(rest - offset(y, True), 6))  # less than a frame is not enough for one
            if t.interlaced and y.kind == "video":  # only the picture is kept on whole frames
                cut = cut // 2 * 2
            ends[y] = (y.start + cut, y.end) if offset is Item.GetLeftOffset else (y.start, y.end - cut)
        if any(start >= end or t.is_locked(t._track_of(y)) for y, (start, end) in ends.items()):
            return False
        for y, (start, end) in ends.items():
            track, part = t._track_of(y), y.rest(start, end)
            track.remove(y)
            y.start, y.end, y.source, y.source_end = part.start, part.end, part.source, part.source_end
            t.place(y, track)
        return True

    def GetTrackTypeAndIndex(self):
        track = self.timeline._track_of(self)
        return next([kind, n] for kind in ("video", "audio", "subtitle") for n, t in enumerate(self.timeline._tracks(kind), 1) if t is track)

    def SetPosition(self, where, move_linked=False):
        """Linked clips go the same way and by as many tracks. Nothing moves when one of them cannot."""
        t = self.timeline
        moving = [(y, *y.GetTrackTypeAndIndex()) for y in ([self, *self.GetLinkedItems()] if move_linked else [self])]
        shift, side = where.get("startFrame", self.start) - self.start, where.get("trackIndex", moving[0][2]) - moving[0][2]
        if any(n + side < 1 or y.start + shift < t.first for y, _, n in moving):
            return False
        if any(t.GetIsTrackLocked(kind, at) for _, kind, n in moving for at in (n, n + side) if at <= t.GetTrackCount(kind)):
            return False
        for y, _, _ in moving:
            t._track_of(y).remove(y)
        for y, kind, n in moving:
            while t.GetTrackCount(kind) < n + side:
                t.AddTrack(kind)
            y.start, y.end = y.start + shift, y.end + shift
            t.place(y, t._tracks(kind)[n + side - 1])
        return True

    def GetFades(self): return dict(self.fades)

    def rest(self, start: float, end: float) -> Item:
        """A new clip with this part of the time, as when a clip is split."""
        per = self.timeline.counts_per(self.clip) if self.clip else 1  # titles and subtitles have no material
        item = Item(self.kind, self.clip, start, end, self.source + (start - self.start) / per, self.source_end - (self.end - end) / per, self.name)
        item.enabled, item.color, item.timeline = self.enabled, self.color, self.timeline
        return item

    @property
    def _middle(self) -> Fraction: return Fraction(1, 2) if not self.imported and (self.clip.fields or not self.timeline.same_rate(self.clip)) else Fraction(0)

    def shown(self) -> tuple[int, int]:
        """Not a call of Resolve: the first and the last frame of the clip that a viewer sees."""
        first, field = self.source - self.clip.first + self._middle, 2 if self.timeline.interlaced else 1
        last = first + (self.end - self.start - field) / self.timeline.counts_per(self.clip)
        return math.floor(first), min(math.floor(last), self.clip.frames - 1)

    def _seconds(self, frame): return round(float((Fraction(frame) + self._middle) / self.timeline.counting(self.clip)), 5)
    def GetSourceStartTime(self): return self._seconds(self.source) if self.clip else 0.0
    def GetSourceEndTime(self): return self._seconds(self.source_end) if self.clip else 0.0

    def GetSourceStartFrame(self):
        """Right, but one too low at times. Counts fields for interlaced clips."""
        if not self.clip:
            return 0
        number = math.floor((self.source - self.clip.first) * (2 if self.clip.fields else 1))
        return number - (1 if number % 7 == 3 and not self.clip.fields else 0)

    def SetClipEnabled(self, value):
        if self.timeline.is_locked(self.timeline._track_of(self)):
            return False
        self.enabled = bool(value)
        return True

    def GetSourceAudioChannelMapping(self): return json.dumps(self.mapping) if self.mapping else ""

    def SetClipColor(self, value): self.color = value; return True

    def SetFades(self, value):
        if self.kind != "audio" or max(value.values()) > self.end - self.start:
            return False
        self.fades = dict(value)
        return True

    def SetSourceAudioChannelMapping(self, text):
        self.mapping = json.loads(text)
        return self.kind == "audio" and len(self.clip.audio) >= 2

    def AddTransition(self, options):
        if options.get("type") not in ("Cross Fade +3 dB", "Cross Fade 0 dB") or self.kind != "audio":
            return None
        half = options["duration"] / 2
        track = self.timeline._track_of(self)
        if self.timeline.is_locked(track):
            return None
        following = next((x for x in track if x.kind == "audio" and x.start == self.end), None)
        unit = self.timeline.counts_per(self.clip)
        if following is None or self.source_end + half / unit > self.clip.first + self.clip.frames or following.source - half / unit < self.clip.first:
            return None
        item = Item("transition", None, self.end - half, self.end + half, 0, 0, "クロスフェード +3dB")
        item.timeline = self.timeline
        track.append(item)
        track.sort(key=lambda x: (x.start, x.kind == "transition"))
        return item


FORMAT = ("timelineFrameRate", "timelineDropFrameTimecode", "timelineInterlaceProcessing", "timelineResolutionWidth", "timelineResolutionHeight")


class Timeline:
    def __init__(self, project: Project, name: str, settings: dict[str, Any], start: int, custom: bool = True) -> None:
        self.project, self.name, self.uid, self.first, self.custom = project, name, _uid("timeline"), start, custom
        self.settings = settings
        self.video: list[list[Item]] = [[]]
        self.audio: list[list[Item]] = [[]]
        self.subtitle: list[list[Item]] = []
        self.audio_types = ["mono"]
        self.markers: dict[int, dict[str, Any]] = {}
        self.locked: list[list[Item]] = []  # tracks, whatever number they have

    @property
    def rate(self) -> Rate: return Rate.parse(self.GetSettings()["timelineFrameRate"])

    @property
    def interlaced(self) -> bool: return self.GetSettings()["timelineInterlaceProcessing"] == "1"

    def same_rate(self, clip: Clip) -> bool: return (self.rate.halved() if self.interlaced else self.rate) == clip.rate

    def counting(self, clip: Clip) -> Fraction:
        """Frames of the clip per second, as Resolve sees them in this timeline."""
        if not clip.size:
            return clip.rate.exact
        if clip.rate.ntsc and not self.rate.ntsc:
            return Fraction(clip.rate.nominal)
        if self.rate.ntsc and not clip.rate.ntsc and clip.rate.nominal not in (25, 50):
            return Fraction(clip.rate.nominal * 1000, 1001)
        return clip.rate.exact

    def counts_per(self, clip: Clip) -> Fraction: return self.rate.exact / self.counting(clip)

    @property
    def everything(self) -> list[list[Item]]: return self.video + self.audio + self.subtitle

    def _tracks(self, kind): return {"video": self.video, "audio": self.audio, "subtitle": self.subtitle}[kind]
    def _track_of(self, item): return next(t for t in self.everything if item in t)
    def is_locked(self, track): return any(t is track for t in self.locked)

    @property
    def open_tracks(self) -> list[list[Item]]: return [t for t in self.everything if not self.is_locked(t)]

    def GetUniqueId(self): return self.uid
    def GetName(self): return self.name
    def GetStartFrame(self): return self.first
    def GetEndFrame(self): return max([x.end for t in self.everything for x in t], default=self.first)
    def GetStartTimecode(self): return frames_to_tc(self.first, self.rate, self.GetSettings().get("timelineDropFrameTimecode") == "1")
    def GetTrackCount(self, kind): return len(self._tracks(kind))
    def GetItemListInTrack(self, kind, index): return list(self._tracks(kind)[index - 1]) if 0 < index <= len(self._tracks(kind)) else []
    def GetTrackSubType(self, kind, index): return self.audio_types[index - 1] if kind == "audio" and 0 < index <= len(self.audio_types) else ""
    def GetMarkers(self): return dict(self.markers)
    def GetIsTrackLocked(self, kind, index): return self.is_locked(self._tracks(kind)[index - 1])

    def SetTrackLock(self, kind, index, locked):
        track = self._tracks(kind)[index - 1]
        self.locked = [t for t in self.locked if t is not track] + ([track] if locked else [])
        return True

    def GetSettings(self):
        return {**self.project.settings, **self.settings, "useCustomSettings": "1"} if self.custom else {**self.project.settings, "useCustomSettings": None}

    def SetSettings(self, values):
        if values.get("useCustomSettings") == "1" and not self.custom:
            self.settings, self.custom = {k: v for k, v in self.project.settings.items() if k in FORMAT}, True
        for key, value in values.items():
            if key == "useCustomSettings":
                continue
            if not self.custom or (key == "timelineFrameRate" and str(value) not in ("24", "25", "30", "48", "50", "60")):
                return False
            self.settings[key] = float(value) if key == "timelineFrameRate" else value
        return True

    def AddTrack(self, kind, sub="mono"):
        self._tracks(kind).append([])
        if kind == "audio":
            self.audio_types.append(sub or "mono")
        return True

    def DeleteTrack(self, kind, index):
        if self.GetIsTrackLocked(kind, index) or (kind != "subtitle" and self.GetTrackCount(kind) == 1):  # the last one stays
            return False
        del self._tracks(kind)[index - 1]
        if kind == "audio":
            del self.audio_types[index - 1]
        return True

    def DeleteClips(self, items, ripple=False):
        """Without ripple only what was named, and the transitions on it. With it, the time is gone from every track. Locked tracks stay as they are."""
        items = [x for x in items if not self.is_locked(self._track_of(x))]
        if not items:
            return False
        for track in self.open_tracks:
            gone = [x for x in track if x in items]
            track[:] = [x for x in track if x not in gone and not (x.kind == "transition" and any(x.start < y.end and x.end > y.start for y in gone))]
        if ripple:
            for start, end in reversed(_merged((x.start, x.end) for x in items)):
                self._cut_out(start, end)
                self._pull_markers(end, end - start)
        return True

    def DeleteGaps(self):
        """The last one first. Time behind all other clips where only locked tracks go on is taken for one, too."""
        at, gaps = self.first, []
        for start, end in _merged((x.start, x.end) for t in self.open_tracks for x in t):
            gaps += [(at, start)] if start > at else []
            at = end
        if self.first < at < self.GetEndFrame():
            gaps.append((at, self.GetEndFrame()))
        for start, end in reversed(gaps):  # the ones in front are still where they were
            self._cut_out(start, end)
            self._pull_markers(start, end - start)
        return True  # also when there is none

    def _pull_markers(self, start, by):
        """Those from here on go forward. None gets before the start of the timeline, and one that lands on another replaces it."""
        start -= self.first
        moved = {n - by: about for n, about in self.markers.items() if n >= max(start, by)}
        self.markers = {**{n: about for n, about in self.markers.items() if n < start}, **moved}

    def _cut_out(self, start, end):
        for track in self.open_tracks:
            for x in list(track):
                if x.end <= start:
                    continue
                if x.start >= end:
                    x.start, x.end = x.start - (end - start), x.end - (end - start)
                    continue
                track.remove(x)
                if x.kind == "transition":
                    continue
                parts = [x.rest(x.start, start)] if x.start < start else []
                if x.end > end:
                    parts.append(x.rest(end, x.end))
                    parts[-1].start, parts[-1].end = start, start + x.end - end
                track += parts
            track.sort(key=lambda x: (x.start, x.kind == "transition"))

    def AddMarker(self, frame, color, name, note, duration, custom=None):
        if frame in self.markers or frame < 0:
            return False
        self.markers[int(frame)] = {"color": color, "name": name, "note": note, "duration": duration, "customData": custom}
        return True

    def place(self, item: Item, track: list[Item]) -> None:
        """What moving a clip does: it overwrites what is there, and splits a longer clip."""
        for other in list(track):
            if other.kind == "transition" or other.end <= item.start or other.start >= item.end:
                continue
            head, tail = other.start < item.start, other.end > item.end
            if head and tail:
                track.append(other.rest(item.end, other.end))
            if not head and not tail:
                track.remove(other)
            else:
                part = other.rest(other.start, item.start) if head else other.rest(item.end, other.end)
                other.start, other.end, other.source, other.source_end = part.start, part.end, part.source, part.source_end
        item.timeline = self
        track.append(item)
        track.sort(key=lambda x: x.start)


def _merged(spans) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


class Clip:
    def __init__(self, name: str, fps: str, frames: int, start_tc: str, size: tuple[int, int], *, fields=False, drop=False, audio=("stereo",), script=None, codec="Apple ProRes 422 HQ") -> None:
        self.name, self.rate, self.frames, self.size = name, Rate.parse(fps), frames, size
        self.fields, self.drop, self.audio, self.codec = fields, drop, list(audio), codec
        self.first = tc_to_frames(start_tc, self.rate, drop)
        self.start_tc, self.uid = start_tc, _uid("clip")
        self.script, self.timeline = script, None
        self.dark: list[tuple[int, int]] = []
        self.used = 0  # on how many places of timelines
        self.marks = {}  # In and Out points, for the picture and for the sound
        self.path = rf"X:\灯台 #2\{name}"

    def GetUniqueId(self): return self.uid
    def GetName(self): return self.name
    def GetTimeline(self): return self.timeline

    def GetClipProperty(self, name=None):
        props = {
            "FPS": float(self.rate.exact.__round__(3)) if self.rate.ntsc else float(self.rate.nominal), "Frames": str(self.frames) if self.size else "",
            "Duration": frames_to_tc(self.frames, self.rate, False),
            "Start TC": self.start_tc, "End TC": frames_to_tc(self.first + self.frames, self.rate, self.drop),
            "Resolution": f"{self.size[0]}x{self.size[1]}" if self.size else "", "Drop frame": "1" if self.drop else "0",
            "Field Dominance": "Auto", "Enable Deinterlacing": "1" if self.fields else "0", "Audio Ch": str(sum(2 if a == "stereo" else 1 for a in self.audio)),
            "Type": "タイムライン" if self.timeline else "ビデオ + オーディオ", "Video Codec": self.codec, "Format": "MXF", "Usage": str(self.used),
            "File Path": self.path, "Sample Rate": "48000" if self.audio else "",
        }
        return props if name is None else props.get(name, "")

    def kinds(self, media_type=None):
        """The tracks that it takes up: one for the picture, and one for each sound."""
        return ([] if media_type == 2 or not self.size else ["video"]) + ([] if media_type == 1 else ["audio"] * len(self.audio))

    def GetMarkInOut(self): return {kind: dict(self.marks.get(kind, {})) for kind in ("video", "audio")}

    def SetMarkInOut(self, first, last, kind="all"):
        self.marks.update({k: {"in": first, "out": last} for k in ("video", "audio") if kind in (k, "all")})
        return True

    def GetAudioMapping(self):
        tracks, channel = {}, 1
        for n, kind in enumerate(self.audio, 1):
            width = 2 if kind == "stereo" else 1
            tracks[str(n)] = {"channel_idx": list(range(channel, channel + width)), "mute": False, "type": kind}
            channel += width
        return json.dumps({"embedded_audio_channels": channel - 1, "linked_audio": {}, "track_mapping": tracks})

    def GetTranscription(self, nested=False):
        if not self.script:
            return {}
        return {"language": "ja", "segments": speech(self.script, self.rate, self.fields, self.first, self.drop, self.frames)}

    def ExportFrame(self, offset, options=None):
        unit = 2 if self.fields else 1
        if not 0 <= offset <= self.frames * unit - unit // 2 - (0 if unit == 2 else 1):
            return {"success": False, "error": "frameOffset is out of range for the clip"}
        frame = offset // unit
        limit = (options or {}).get("maxDimension") or 320
        scale = min(1.0, limit / max(self.size))
        width, height = max(16, int(self.size[0] * scale)), max(16, int(self.size[1] * scale))
        scene = frame // max(1, self.rate.nominal * 6)
        dark = any(a <= frame < b for a, b in self.dark)
        data = picture(scene, frames_to_tc(self.first + frame, self.rate, self.drop), width, height, dark, caption=scene % 7 == 3)
        return {"success": True, "error": None, "data": base64.b64encode(data).decode()}


class Sound(Clip):
    """A sound file. It has the rate of the project, and tells its length in the rate of the open timeline. No codec for a picture."""

    def __init__(self, project: Project, name: str, seconds: str) -> None:
        fps = str(project.settings["timelineFrameRate"])
        super().__init__(name, fps, Fraction(seconds) * Rate.parse(fps).exact, "00:00:00:00", None, codec="")
        self.project = project

    def GetClipProperty(self, name=None):
        settings = (self.project.current or self.project).GetSettings()
        rate, drop = Rate.parse(settings["timelineFrameRate"]), settings["timelineDropFrameTimecode"] == "1"
        length = frames_to_tc(math.floor(self.frames / self.rate.exact * rate.exact), rate, drop)
        props = {**super().GetClipProperty(), "Duration": length, "Start TC": frames_to_tc(0, rate, drop), "End TC": length}
        return props if name is None else props.get(name, "")


class Folder:
    def __init__(self, name: str) -> None:
        self.name, self.uid, self.folders, self.clips = name, _uid("bin"), [], []

    def GetName(self): return self.name
    def GetUniqueId(self): return self.uid
    def GetSubFolderList(self): return list(self.folders)
    def GetClipList(self): return list(self.clips)


class MediaPool:
    #: Real behaviour is False. True imitates an engine that includes the end frame.
    end_inclusive = False
    #: How a length is rounded between two frame rates: down, to whole frames.
    rounding = staticmethod(math.floor)
    #: Set to a dict to make Resolve create timelines with other settings than requested.
    sabotage: dict[str, Any] | None = None

    def __init__(self, project: Project) -> None:
        self.project, self.root = project, Folder("Master")

    def GetRootFolder(self): return self.root
    def GetCurrentFolder(self): return self.root

    def DeleteClips(self, clips):
        folders = [self.root]
        for folder in folders:
            folder.clips = [c for c in folder.clips if c not in clips]
            folders += folder.folders
        return True

    def ImportTimelineFromFile(self, path, options=None):
        with open(path, encoding="utf-8") as stream:
            xml = stream.read()
        get = lambda tag: re.search(rf"<{tag}>([^<]*)</{tag}>", xml).group(1)  # noqa: E731
        rate = Rate(int(get("timebase")), get("ntsc") == "TRUE")
        interlaced = get("fielddominance") != "none"
        name = (options or {}).get("timelineName") or get("name")
        if name in [t.name for t in self.project.timelines]:
            return None
        counting = rate.doubled() if interlaced else rate
        width, height = get("width"), get("height")
        settings = {
            "timelineFrameRate": round(float(counting), 3), "timelineDropFrameTimecode": "1" if get("displayformat") == "DF" else "0",
            "timelineInterlaceProcessing": "1" if interlaced else "0", "timelineResolutionWidth": width, "timelineResolutionHeight": height,
        }
        project, size = self.project, {"timelineResolutionWidth": width, "timelineResolutionHeight": height}
        if all(t.custom for t in project.timelines):
            project.settings.update({**settings, "timelinePlaybackFrameRate": str(settings["timelineFrameRate"])})
        elif any(project.settings[k] != settings[k] for k in size):
            project.settings.update({**size, "videoMonitorFormat": f"for {width}x{height}"})
        settings.update(self.sabotage or {})
        custom = any(project.settings[k] != v for k, v in settings.items())
        timeline = Timeline(project, name, settings if custom else {}, int(get("frame")) * (2 if interlaced else 1), custom)
        project.add(timeline)
        self._read_cuts(ET.fromstring(xml.split("<!DOCTYPE xmeml>")[1]), timeline, options or {})
        return timeline

    def _read_cuts(self, root, timeline, options):
        """Material is found by its file, only in the folders that are named. Otherwise the clip is offline (as documented).

        The number of a channel is looked for in the first audio track of the material, and 0 is no channel.
        In points are taken for frames of the timeline, whatever rate the clip names (both measured).
        """
        files = {f.get("id"): f.findtext("pathurl") for f in root.iter("file") if f.find("pathurl") is not None}
        known = {file_url(c.path): c for folder in options.get("sourceClipsFolders") or [self.root] for c in folder.clips if c.timeline is None}
        field, placed = 2 if timeline.interlaced else 1, {}
        for kind in ("video", "audio"):
            for n, track in enumerate(root.findall(f"sequence/media/{kind}/track")):
                if n >= timeline.GetTrackCount(kind):
                    timeline.AddTrack(kind, "mono")
                for el in track.findall("clipitem"):
                    clip = known.get(files[el.find("file").get("id")])
                    number = lambda tag: int(el.findtext(tag))  # noqa: B023, E731
                    span = (timeline.first + number("start") * field, timeline.first + number("end") * field)
                    a = (clip.first if clip else 0) + Fraction(number("in")) * (clip.rate.exact * field / timeline.rate.exact if clip else 1)
                    item = Item(kind, clip, *span, a, a + (Fraction(span[1] - span[0]) / timeline.counts_per(clip) if clip else 0), name=el.findtext("name"))
                    item.imported = True
                    if kind == "audio":
                        index = int(el.findtext("sourcetrack/trackindex"))
                        channel = index if clip and index <= (2 if clip.audio[0] == "stereo" else 1) else 0
                        item.mapping = {"track_mapping": {"1": {"channel_idx": [channel], "mute": False, "type": "mono"}}}
                    timeline.place(item, timeline._tracks(kind)[n])
                    placed[el.get("id")] = (item, [link.findtext("linkclipref") for link in el.findall("link")])
        for item, links in placed.values():
            item.mates = {placed[name][0].uid for name in links}

    def CreateEmptyTimeline(self, name):
        if name in [t.name for t in self.project.timelines]:
            return None
        rate = Rate.parse(self.project.settings["timelineFrameRate"])
        timeline = Timeline(self.project, name, {}, tc_to_frames("01:00:00:00", rate), custom=False)
        self.project.add(timeline)
        return timeline

    def AppendToTimeline(self, infos):
        """Never overwrites. What is taken is left out: a clip begins later, ends earlier, or is not placed. The tracks must exist.

        Without a range, In and Out points count, the last frame included.
        """
        timeline, added, behind = self.project.current, [], None
        for info in infos:
            clip = info["mediaPoolItem"]
            unit, field, part = timeline.counts_per(clip), 2 if timeline.interlaced and clip.size else 1, 2 if clip.fields else 1
            whole = {(points["in"], points["out"] + 1) if (points := clip.marks.get(kind)) else (0, clip.frames) for kind in clip.kinds(info.get("mediaType"))}
            if len(whole) > 1 and not info.keys() & {"startFrame", "endFrame"}:
                raise NotImplementedError("the picture and the sound land apart, as far from each other as their In points")
            whole = (0, clip.frames) if info.keys() & {"startFrame", "endFrame"} or not whole else whole.pop()
            a, b = (Fraction(round(x * part), part) if clip.size else Fraction(x) for x in (info.get("startFrame", whole[0]), info.get("endFrame", whole[1])))
            b += 1 if self.end_inclusive else 0
            length = max(1, int(self.rounding((b - a) * unit / field))) * field
            kinds = clip.kinds(info.get("mediaType"))
            index = info.get("trackIndex", 1) - 1
            if b <= a or any(index >= len(timeline._tracks(kind)) for kind in kinds):
                added.append(None)
                continue
            while "audio" in kinds and len(timeline.audio) < index + kinds.count("audio"):  # only the first has to be there
                timeline.AddTrack("audio", clip.audio[len(timeline.audio) - index])
            places = [(kind, timeline._tracks(kind)[index + (n - kinds.index(kind))]) for n, kind in enumerate(kinds)]
            places = [(kind, track) for kind, track in places if not timeline.is_locked(track)]  # without a word
            if not places:
                added.append(None)
                continue
            others = sorted((x for _, track in places for x in track if x.kind != "transition"), key=lambda x: x.start)
            last = max((x.end for x in others), default=timeline.GetEndFrame())
            at = info["recordFrame"] if "recordFrame" in info else last if behind is None else behind
            if "recordFrame" not in info and any(x.start < at + length and x.end > at for x in others):
                at = last
            wanted, end = at, at + length
            for x in others:
                if x.start <= at < x.end:
                    at = x.end
            end = min([x.start for x in others if x.start > at] + [end])
            if at >= end:
                added.append(None)
                continue
            a, length, behind = a + (at - wanted) / unit, end - at, end
            if timeline.same_rate(clip):
                source = clip.first + a
            else:
                source = (clip.first + a + Fraction(1, 2)) * timeline.counting(clip) / clip.rate.exact - Fraction(1, 2)
                if timeline.interlaced:  # the start sits on a whole frame of the timeline
                    source = clip.first + math.floor((source - clip.first) * unit / 2) * 2 / unit
                source = min(max(source, clip.first), clip.first + clip.frames - 1)
            span = (at, at + length, source, source + length / unit)
            placed = [Item(kind, clip, *span) for kind, _ in places]
            for item, (_, track) in zip(placed, places, strict=True):
                item.mates = {x.uid for x in placed}
                timeline.place(item, track)
            added.append(placed[0])
        return added

    def DeleteTimelines(self, timelines):
        for t in timelines:
            self.project.timelines.remove(t)
            self.root.clips = [c for c in self.root.clips if c.timeline is not t]
        self.project.current = self.project.timelines[0] if self.project.timelines else None
        return bool(timelines)


class Project:
    def __init__(self, name: str, fps: str, size: tuple[int, int]) -> None:
        self.name, self.uid = name, _uid("project")
        self.settings: dict[str, Any] = {
            "timelineFrameRate": round(float(Rate.parse(fps)), 3), "timelineDropFrameTimecode": "0", "timelineInterlaceProcessing": "0",
            "timelineResolutionWidth": str(size[0]), "timelineResolutionHeight": str(size[1]), "colorScienceMode": "davinciYRGB", "videoMonitorFormat": "UHD 2160p 24",
            "timelinePlaybackFrameRate": fps,
        }
        self.timelines: list[Timeline] = []
        self.current: Timeline | None = None
        self.pool = MediaPool(self)
        self.rendering = False
        self.saves = 0

    def add(self, timeline: Timeline) -> None:
        self.timelines.append(timeline)
        self.current = timeline
        item = Clip(timeline.name, "24", 1, "00:00:00:00", (1920, 1080))
        item.timeline = timeline
        self.pool.root.clips.append(item)

    def GetName(self): return self.name
    def GetUniqueId(self): return self.uid
    def GetMediaPool(self): return self.pool
    def GetSettings(self): return dict(self.settings)
    def GetSetting(self, key): return self.settings.get(key)

    def SetSettings(self, values):
        done = True
        for key, value in values.items():
            locked = key == "timelinePlaybackFrameRate" or (key == "timelineFrameRate" and not all(t.custom for t in self.timelines))
            if locked and str(self.settings.get(key)) != str(value):
                done = False
            else:
                self.settings[key] = value
        return done

    def GetTimelineCount(self): return len(self.timelines)
    def GetTimelineByIndex(self, i): return self.timelines[i - 1] if 0 < i <= len(self.timelines) else None
    def GetCurrentTimeline(self): return self.current
    def SetCurrentTimeline(self, t): self.current = t; return t in self.timelines
    def IsRenderingInProgress(self): return self.rendering


class Resolve:
    def __init__(self) -> None:
        self.projects: dict[str, Project] = {}
        self.open: Project | None = None

    def GetVersionString(self): return "21.1.2.10"
    def GetCurrentTimeline(self): return self.open.current if self.open else None
    def GetProjectManager(self): return self
    def GetCurrentProject(self): return self.open


CLIPS: dict[str, dict[str, Any]] = {
    # Every common format, each with its own rate, size, scan type, timecode and sound layout.
    "島の灯台_PGM.mxf": dict(fps="29.97", frames=7200, start_tc="00:59:45;00", size=(1920, 1080), fields=True, drop=True, audio=("mono", "mono"), script=PROGRAMME, codec="XDCAM MPEG2"),
    "職人インタビュー_A.mov": dict(fps="23.976", frames=2700, start_tc="10:14:03:12", size=(3840, 2160), script=INTERVIEW),
    "街歩き_25i.mxf": dict(fps="25", frames=4500, start_tc="09:00:00:00", size=(1920, 1080), fields=True, audio=("mono",) * 4, script=PROGRAMME, codec="AVC-Intra 100"),
    "ドローン_5994p.mov": dict(fps="59.94", frames=9000, start_tc="01:59:58;04", size=(3840, 2160), drop=True, script=PROGRAMME),
    "縦動画_30p.mp4": dict(fps="30", frames=3600, start_tc="00:00:00:00", size=(1080, 1920), script=INTERVIEW, codec="H.265"),
    "シネマ_24p.mov": dict(fps="24", frames=4000, start_tc="14:22:10:05", size=(4096, 2160), audio=("stereo", "stereo"), script=PROGRAMME),
    "HDV_2997p.mov": dict(fps="29.97", frames=5400, start_tc="00:00:59;28", size=(1440, 1080), drop=True, script=PROGRAMME),
    "映像のみ_50p.mov": dict(fps="50", frames=3000, start_tc="00:00:00:00", size=(1920, 1080), audio=()),
}


def demo(project_fps: str = "24", project_size: tuple[int, int] = (3840, 2160)) -> Resolve:
    """A project with clips in every format and one finished timeline that must stay untouched."""
    resolve = Resolve()
    project = Project("灯台プロジェクト", project_fps, project_size)
    interviews = Folder("取材素材")
    project.pool.root.folders.append(interviews)
    for name, spec in CLIPS.items():
        clip = Clip(name, **spec)
        (interviews if "PGM" not in name else project.pool.root).clips.append(clip)
        clip.dark = [(clip.frames - clip.rate.nominal * 8, clip.frames)]
    programme = project.pool.root.clips[0]
    finished = Timeline(project, "本編_納品版", {}, tc_to_frames("01:00:00:00", Rate.parse(project_fps)), custom=False)
    finished.audio_types, finished.audio = ["stereo"], [[]]
    project.add(finished)
    unit = finished.counts_per(programme)
    at = finished.first
    for a, b in ((60, 540), (1500, 2100), (3000, 3900)):
        end = at + round((b - a) * unit)
        pair = [Item(kind, programme, at, end, programme.first + a, programme.first + b) for kind in ("video", "audio")]
        for item, track in zip(pair, (finished.video[0], finished.audio[0]), strict=True):
            item.mates = {x.uid for x in pair}
            finished.place(item, track)
        at = end
    other = Project("別の番組", "25", (1920, 1080))
    resolve.projects = {project.name: project, other.name: other}
    resolve.open = project
    return resolve
