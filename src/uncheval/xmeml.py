"""Cuts from one clip as a timeline in Final Cut Pro 7 XML, for Premiere Pro, DaVinci Resolve and others.

The file names the material by its place on the disk, and has straight cuts only.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote

from .builder import lay_out
from .resolve_api import Clip
from .timecode import Format, Rate, frames_to_tc, parse_resolution, tc_to_frames

_WINDOWS = re.compile(r"[A-Za-z]:[\\/]|\\\\")
_NOT_IN_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def file_url(path: str) -> str:
    """Address of a file as both Premiere Pro and Resolve understand it.

    Premiere itself writes file://localhost/X%3a/..., where Resolve looks for a server and finds nothing.
    """
    path = path.replace("\\", "/") if _WINDOWS.match(path) else path
    start = "file:" if path.startswith("//") else "file://" if path.startswith("/") else "file:///"
    return start + quote(path, safe="/:")


def _add(parent: ET.Element, tag: str, value: Any = None, **attributes: str) -> ET.Element:
    el = ET.SubElement(parent, tag, attributes)
    if value is not None:
        el.text = _NOT_IN_XML.sub("", str(value))
    return el


def _add_rate(parent: ET.Element, rate: Rate) -> None:
    rate = rate.nearest_standard()  # the format knows no odd ones
    el = _add(parent, "rate")
    _add(el, "timebase", rate.nominal)
    _add(el, "ntsc", "TRUE" if rate.ntsc else "FALSE")


def _add_timecode(parent: ET.Element, first: int, rate: Rate, drop: bool) -> None:
    el = _add(parent, "timecode")
    _add_rate(el, rate)
    _add(el, "string", frames_to_tc(first, rate, drop))
    _add(el, "frame", first)
    _add(el, "displayformat", "DF" if drop else "NDF")


def _add_sound(parent: ET.Element, rate: Any = 48000) -> None:
    el = _add(parent, "samplecharacteristics")
    _add(el, "depth", 16)
    _add(el, "samplerate", rate)


def _in_and_out(start: int, length: int, clip: Clip, fmt: Format, for_resolve: bool) -> tuple[Rate, int, int, int]:
    """In and out point of a cut that lasts `length` frames of the timeline, the length of the clip, and the rate they are counted in.

    Premiere Pro finds the right pictures when these are frames of the material and one rate is a
    multiple of the other. Otherwise (25 fps on 29.97) it needs frames of the timeline. Resolve takes
    them for frames of the timeline in any case (measured with 21.1.2). Rounded so that no frame of
    the shots before and after gets in.
    """
    scale = fmt.rate.exact / clip.rate.exact
    ratio = max(scale, 1 / scale)
    if abs(ratio - round(ratio)) < 0.002 * round(ratio) and not (for_resolve and round(ratio) > 1):
        return clip.rate, start, start + math.ceil(length / scale), clip.frames
    first = math.ceil(start * scale)
    return fmt.rate, first, first + length, math.ceil(clip.frames * scale)


def _add_file(parent: ET.Element, clip: Clip) -> None:
    """The material. Premiere Pro refuses a file whose sound is not described as it is."""
    path = clip.raw["path"]
    el = _add(parent, "file", id="file-1")
    _add(el, "name", (PureWindowsPath if _WINDOWS.match(path) else PurePosixPath)(path).name)
    _add(el, "pathurl", file_url(path))
    _add_rate(el, clip.rate)
    _add(el, "duration", clip.frames)
    _add_timecode(el, clip.start_frame, clip.rate, clip.drop)
    media = _add(el, "media")
    if size := parse_resolution(clip.raw.get("resolution")):
        picture = _add(_add(media, "video"), "samplecharacteristics")
        _add_rate(picture, clip.rate)
        _add(picture, "width", size[0])
        _add(picture, "height", size[1])
    if clip.file_channels:
        sound = _add(media, "audio")
        _add_sound(sound, clip.raw.get("sample_rate") or 48000)
        _add(sound, "channelcount", clip.file_channels)


def timeline_xml(name: str, clip: Clip, cuts: list[Any], fmt: Format, start_tc: str, channels: list[int], for_resolve: bool = False) -> str:
    """One picture track, and an audio track for each of these `channels` of the file, linked to it.

    `for_resolve`: the program that will read it, where that makes a difference.
    """
    unit = 2 if fmt.interlaced else 1
    first = tc_to_frames(start_tc, fmt.rate, fmt.drop)
    places = [(p.record // unit - first, p.counts // unit) for p in lay_out(cuts, clip, fmt, start_tc)]

    root = ET.Element("xmeml", version="5")
    sequence = _add(root, "sequence", id="sequence-1")
    _add(sequence, "name", name)
    _add(sequence, "duration", sum(length for _, length in places))
    _add_rate(sequence, fmt.rate)
    _add_timecode(sequence, first, fmt.rate, fmt.drop)
    media = _add(sequence, "media")

    video = _add(media, "video")
    picture = _add(_add(video, "format"), "samplecharacteristics")
    _add_rate(picture, fmt.rate)
    for tag, value in (("width", fmt.width), ("height", fmt.height), ("anamorphic", "FALSE"), ("pixelaspectratio", "square"), ("fielddominance", fmt.field_order if fmt.interlaced else "none")):
        _add(picture, tag, value)
    tracks = [("video", 1, _add(video, "track"))]
    if channels:
        audio = _add(media, "audio")
        _add(audio, "numOutputChannels", 2)
        _add_sound(_add(audio, "format"))
        tracks += [("audio", n, _add(audio, "track")) for n in range(1, len(channels) + 1)]

    for n, (cut, (at, length)) in enumerate(zip(cuts, places, strict=True), 1):
        rate, start, end, whole = _in_and_out(cut.start, length, clip, fmt, for_resolve)
        for kind, index, track in tracks:
            item = _add(track, "clipitem", id=f"{kind}-{index}-{n}", **({"premiereChannelType": "mono"} if kind == "audio" else {}))
            _add(item, "masterclipid", "masterclip-1")
            _add(item, "name", clip.name)
            _add(item, "enabled", "TRUE")
            _add(item, "duration", whole)
            _add_rate(item, rate)
            for tag, value in (("start", at), ("end", at + length), ("in", start), ("out", end)):
                _add(item, tag, value)
            if kind == "video" and n == 1:
                _add_file(item, clip)
            else:
                _add(item, "file", id="file-1")
            if kind == "audio":
                source = _add(item, "sourcetrack")
                _add(source, "mediatype", kind)
                _add(source, "trackindex", channels[index - 1])
            for other, number, _ in tracks if channels else ():
                link = _add(item, "link")
                for tag, value in (("linkclipref", f"{other}-{number}-{n}"), ("mediatype", other), ("trackindex", number), ("clipindex", n)):
                    _add(link, tag, value)

    for kind, index, track in tracks:
        _add(track, "enabled", "TRUE")
        _add(track, "locked", "FALSE")
        if kind == "audio" and (index < len(channels) or index % 2 == 0):  # a track without a partner stays in the middle
            _add(track, "outputchannelindex", 2 - index % 2)
    ET.indent(root)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n{ET.tostring(root, encoding="unicode")}\n'
