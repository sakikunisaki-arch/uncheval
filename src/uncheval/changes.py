"""The open timeline before and after a change from the chat: what it will do, and what it did.

Resolve's manual does not say what happens to the clips around a change. Measured with 21.1.2:

* Moving a clip, or pulling out one of its ends, overwrites what is there. A longer clip is split.
* Placing never overwrites. What is taken, on any track the clip needs, is left out of it: the clip
  begins later or ends earlier than asked, or nothing is placed at all. Of several clips the rest
  goes behind the last clip. A range outside the material gives clips without a picture.
* Scripts take 23.976 and 24, 29.97 and 30, 59.94 and 60 for one another, which puts another part of
  the material on the timeline, and one such timeline froze Resolve.

So the app only lets a clip be placed or moved when its whole length is free on all the tracks it and
its linked clips need, when its material goes with the rate of the timeline, and when all of this could
be read. What cannot be told is refused as well.

* Deleting takes only the clips that were named. With `ripple`, their time is cut out of every track.
* Positions on an interlaced timeline are counted in fields. With an odd number of fields, picture
  and sound end in different places. The range of the material is always counted in frames.
* Trimming sets the rest of material behind an edge, and linked clips in one call all get the same.
  Since 0.2.0 davinci-resolve-mcp trims them one by one, each by the same length, and refuses what
  only some of them could do. The version before let their ends jump to the same frame, so it may
  not trim (`SINCE` in tool_policy.py). Titles never get longer than they were at first. Generators
  and subtitles cannot be trimmed.
* A locked track is left as it is, and the call still counts as a success: a clip is placed without
  its sound, a deleted picture leaves its sound behind, and closing up moves only the other tracks.
  Moving and trimming do nothing at all when one of the clips is on a locked track.
* Without a range, material is placed from its In to its Out point. The picture and the sound have
  points of their own, and land apart when these differ. Sound files tell their length in the rate
  of the open timeline, although their own rate is that of the project.
* Closing a gap pulls everything from its beginning on forward, markers too. Those inside land on
  what was in front of the gap and replace markers there, or vanish at the start of the timeline.
  The last gap is closed first, so a marker that gets in front of an earlier one stays there.
  Locked tracks do not count: time where only these go on behind all other clips is a gap, too.
  With `ripple`, markers in the time that goes stay where they are. Nothing else moves a marker.
* A transition follows an edge that is trimmed. It is gone with either of its clips, when that one
  is moved or deleted, and when something lands on the join.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .resolve_api import Clip
from .timecode import STANDARD_RATES, Format, Rate, frames_to_tc, length_label, read_tc, seconds_to_frames
from .tool_policy import without_added

Row = dict[str, Any]


def short(track: str) -> str:
    """The name of a track as Resolve's window writes it."""
    return track.replace("subtitle", "ST").replace("video", "V").replace("audio", "A")


def _split(track: str) -> tuple[str, int]:
    kind = track.rstrip("0123456789")
    return kind, int(track[len(kind) :])


def _within(at: float, spans: list[tuple[float, float]]) -> bool:
    return any(start <= at < end for start, end in spans)


def _later(at: float, cuts: list[tuple[float, float]]) -> float:
    """Where a place is once these stretches of time are cut out."""
    return at - sum(min(end, at) - start for start, end in cuts if start < at)


def _merged(times: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for start, end in sorted(times):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


class Board:
    """The clips of a timeline by id, with positions and lengths written as editors do."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.tracks: dict[str, list[Row]] = {track: content["rows"] for track, content in state["items"].items()}
        self.locked = [track for track, content in state["items"].items() if content.get("locked")]
        self.clips: dict[str, tuple[str, Row]] = {row["id"]: (track, row) for track, rows in self.tracks.items() for row in rows}
        self.format = Format.from_dict(state["format"]) if state["format"] else None
        self.unit = 2 if self.format and self.format.interlaced else 1
        self.start, self.end = round(state["start"]), round(state["end"])
        self.markers: dict[str, list[str]] = state.get("markers") or {}

    # -- for people ------------------------------------------------------------------------------

    def at(self, count: float) -> str:
        """A position as the timecode that Resolve's window shows."""
        return frames_to_tc(round(count) // self.unit, self.format.rate, self.format.drop) if self.format else str(round(count))

    def marker(self, frame: str) -> str:
        """A marker of the timeline, by its distance from the start."""
        return " ".join([self.at(self.start + int(frame)), *filter(None, self.markers[frame])])

    def length(self, counts: float) -> str:
        return length_label(abs(round(counts)) // self.unit, self.format.rate) if self.format else f"{abs(round(counts))} フレーム"

    def span(self, row: Row) -> str:
        return f"{self.at(row['start'])} – {self.at(row['end'])}（{self.length(row['end'] - row['start'])}）"

    def place(self, key: str) -> str:
        track, row = self.clips[key]
        return f"{short(track)}「{row['name']}」 {self.span(row)}"

    def places(self, keys: Iterable[str]) -> str:
        return "\n".join(self.place(key) for key in keys)

    # -- looking around ----------------------------------------------------------------------------

    def linked(self, keys: list[str]) -> list[str]:
        """What is linked to these clips, without the clips themselves. In the order of the tracks."""
        found = {i for key in keys if key in self.clips for i in self.clips[key][1].get("linked") or []}
        return [i for i in self.clips if i in found and i not in keys]

    def under(self, track: str, start: float, end: float, leaving: Iterable[str] = ()) -> list[str]:
        """Clips of a track that reach into this stretch of time."""
        return [r["id"] for r in self.tracks.get(track, []) if r["type"] != "transition" and r["id"] not in leaving and r["start"] < end and r["end"] > start]

    def free(self, keys: Iterable[str]) -> list[str]:
        """The clips that can be changed: those on locked tracks cannot."""
        return [key for key in keys if self.clips[key][0] not in self.locked]

    def gaps(self, without: Iterable[str], cuts: list[tuple[float, float]]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
        """Time with nothing on any track, once these clips are gone and these stretches cut out. Locked tracks do not count.

        And the end of the timeline if only these go on there. That goes along with the gaps, but no clip moves for it.
        """
        rows = [r for track, rows in self.tracks.items() if track not in self.locked for r in rows if r["type"] != "transition" and r["id"] not in without]
        spans = [(_later(r["start"], cuts), _later(r["end"], cuts)) for r in rows]
        at, out = float(self.start), []
        for start, end in _merged(span for span in spans if span[0] < span[1]):
            if start > at:
                out.append((at, start))
            at = max(at, end)
        last = max((r["end"] for track in self.locked for r in self.tracks[track]), default=at)
        return out, [(at, last)] if out and last > at else []

    # -- what a call means, whichever way it says it -------------------------------------------------

    def counts(self, seconds: float) -> int:
        """Whole frames, in the unit of the timeline."""
        assert self.format
        return seconds_to_frames(seconds, self.format.rate) * self.unit

    def position(self, args: dict[str, Any], frame_key: str) -> int | None:
        assert self.format
        if args.get("position_tc"):
            return read_tc(args["position_tc"], self.format.rate, self.format.drop) * self.unit
        if args.get(frame_key) is not None:
            return round(args[frame_key]) // self.unit * self.unit  # no clip begins with the second field
        if args.get("position_sec") is not None:
            return self.start + self.counts(args["position_sec"])
        return None

    def whole(self, counts: float) -> int:
        """The nearest number of whole frames, but never nothing for something."""
        return int(math.copysign(int(abs(counts) / self.unit + 0.5) * self.unit, counts))

    def amount(self, args: dict[str, Any], stem: str) -> int | None:
        if args.get(f"{stem}_frames") is not None:
            return self.whole(args[f"{stem}_frames"])
        if args.get(f"{stem}_sec") is not None:
            return self.counts(args[f"{stem}_sec"])
        return None


@dataclass
class Forecast:
    """What a call will do. `send` are the arguments that say exactly this to the tool server."""

    send: dict[str, Any]
    #: Rows of the approval card by argument: label and value in place of the bare number, or None to leave it out.
    rows: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    #: Linked clips that change together with the named ones.
    along: list[str] = field(default_factory=list)
    #: Clips that lose something although nobody named them.
    hit: list[str] = field(default_factory=list)
    #: Where trimmed clips begin and end afterwards.
    ends: dict[str, tuple[int, int]] = field(default_factory=dict)
    refusal: str = ""

    def dress(self, rows: list[dict[str, str]]) -> list[dict[str, str]]:
        """The rows of the approval card with timecodes and names in place of numbers."""
        rest = dict(self.rows)
        shown = []
        for row in rows:
            new = rest.pop(row["key"], (row["label"], row["value"]))
            if new:
                shown.append({"key": row["key"], "label": new[0], "value": new[1]})
        more = [{"key": key, "label": new[0], "value": new[1]} for key, new in rest.items() if new]
        shown[1:1] = [row for row in more if row["key"] == "linked"]
        return shown + [row for row in more if row["key"] != "linked"]


def foresee(name: str, args: dict[str, Any], board: Board, material: list[Clip | None]) -> Forecast:
    out = Forecast(without_added(name, args))
    try:
        _READERS[name](args, board, out, material)
    except ValueError as exc:  # a timecode that does not exist at this rate
        out.refusal = f"{exc}。何も実行していません。"
    out.hit = [key for key in dict.fromkeys(out.hit) if key not in out.along]
    return out


def unfit(clip: Clip, fmt: Format) -> str:
    """Why this material must not be placed on such a timeline, or moved there. An empty string when it may be.

    Stricter than `Clip.runs_in`, which is about a new timeline made for one clip and also takes 25 fps to 29.97.
    """
    if not clip.rate_known:
        return f"「{clip.name}」の fps を読み取れないため、{fmt.scan_label} のタイムラインに合うかを確かめられません。メディア オフラインになっていないかなど、Resolve の画面で素材を確かめてください。何も実行していません。"
    whole = clip.rate.is_whole
    if clip.rateless or whole == fmt.rate.is_whole:
        return ""
    rates = "・".join(rate for rate in STANDARD_RATES if float(rate) <= 60 and Rate.parse(rate).is_whole == whole)
    return (
        f"「{clip.name}」は {clip.rate.label} fps、タイムラインは {fmt.scan_label} です。小数の fps と整数の fps をまたぐと、Resolve が素材の違う場所を置いたり、応答しなくなったりするため、"
        f"配置も移動もできません。この素材を使えるのは、{'整数' if whole else '小数'}の fps（{rates}）のタイムラインです。何も実行していません。"
    )


# -- one reader per tool ---------------------------------------------------------------------------


def _locked(tracks: Iterable[str], board: Board, out: Forecast, fate: str) -> bool:
    """Whether the call needs a locked track. Resolve would do nothing or only half of it, without a reason."""
    needed = set(tracks)
    if held := [short(track) for track in board.locked if track in needed]:
        out.refusal = f"{'・'.join(held)} がロックされているため、{fate}。Resolve の画面でロックを外してから、やり直してください。何も実行していません。"
    return bool(held)


def _too_early(at: int, board: Board, out: Forecast) -> bool:
    if at < board.start:
        out.refusal = (
            f"タイムラインの始まり（{board.at(board.start)}）より前には置けません。position_tc はタイムラインのタイムコード、"
            f"start_frame と record_frame は {board.start} から始まる絶対フレーム、position_sec は先頭からの秒です。何も実行していません。"
        )
    return bool(out.refusal)


def _move(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    """Resolve would overwrite what is in the way, so every track that the clip and its linked clips go to has to be free."""
    key = args["item_id"]
    if key not in board.clips:
        out.refusal = "動かすクリップが、開いているタイムラインに見つかりません。studio_check_timeline で item_id を確かめてください。何も実行していません。"
        return
    track, row = board.clips[key]
    wanted, index, along = board.position(args, "start_frame"), args.get("track_index"), args.get("move_linked", True)
    if wanted is None and index is None:
        out.refusal = "動かす先の指定がありません。position_tc か track_index を指定してください。何も実行していません。"
        return
    to = round(row["start"]) if wanted is None else wanted
    if _too_early(to, board, out):
        return
    shift, side = to - round(row["start"]), 0 if index is None else index - _split(track)[1]
    if along and any(one not in board.clips for one in row.get("linked") or []):
        out.refusal = "リンクしたクリップの一部が見つからず、動く先が空いているかを確かめられないため、移動できません。何も実行していません。"
        return
    out.along = board.linked([key]) if along else []
    moving = [key, *out.along]
    if reason := next((text for one in moving if (text := _unfit_there(one, board))), ""):
        out.refusal = reason
        return
    if any(_split(board.clips[one][0])[1] + side < 1 for one in moving):
        out.refusal = "リンクしたクリップも同じ数だけトラックを移るので、行き先のトラックがありません。このクリップだけを移すなら、move_linked を false にしてください。何も実行していません。"
        return
    first = min(moving, key=lambda one: board.clips[one][1]["start"])
    if (lead := round(row["start"] - board.clips[first][1]["start"])) > to - board.start:
        out.refusal = (
            f"先に始まるリンクしたクリップ（{board.place(first)}）が、タイムラインの始まりより前へ出るため、移動できません。"
            f"{board.at(board.start + lead)} から後ろを指定するか、このクリップだけを移すなら move_linked を false にしてください。何も実行していません。"
        )
        return
    goals = {one: f"{kind}{number + side}" for one in moving for kind, number in [_split(board.clips[one][0])]}
    if absent := [short(goal) for goal in dict.fromkeys(goals.values()) if goal not in board.tracks]:
        out.refusal = f"{'と'.join(absent)} がまだありません。先に timeline_manage_track で追加してください。何も実行していません。"
        return
    if _locked([*(board.clips[one][0] for one in moving), *goals.values()], board, out, "移動できません"):
        return
    if taken := dict.fromkeys(other for one, goal in goals.items() for r in [board.clips[one][1]] for other in board.under(goal, r["start"] + shift, r["end"] + shift, moving)):
        out.refusal = f"動く先に {_named(taken, board)} があるため、移動できません。移動すると、重なった部分が消えてしまいます。空いている位置か別のトラックを指定するか、先にそこを空けてください。何も実行していません。"
        return
    out.send["move_linked"] = along  # said in any case, because the check was made for it
    out.rows["item_id"] = ("対象", board.place(key))  # so that a clip that has changed since the question is noticed
    for name in ("position_tc", "start_frame", "position_sec"):
        out.rows[name] = None
        out.send.pop(name, None)
    if wanted is not None:
        out.send["start_frame"] = to
        way = f"{board.length(shift)} {'後ろ' if shift > 0 else '前'}へ" if shift else "いまと同じ位置"
        out.rows["to"] = ("移動先", f"{board.at(to)}（{way}）")
    if index is not None:
        out.rows["track_index"] = ("トラック", f"{short(track)} → {short(f'{_split(track)[0]}{index}')}" if side else f"{short(track)}（いまと同じ）")
    _tell_linked(out, board, "一緒に動きます")


def _unfit_there(key: str, board: Board) -> str:
    """Why a clip of the timeline must not be moved: its material and the timeline have rates that do not go together."""
    assert board.format
    _, row = board.clips[key]
    if row["type"] in ("generator", "subtitle"):  # made by the timeline itself, at its own rate
        return ""
    if not row.get("material"):  # Text+ and other effects, transitions, and material that is no longer in the media pool
        return f"{board.place(key)} は、メディアプールの素材と結び付いていないため、fps を確かめられません。Resolve の画面で動かしてください。何も実行していません。"
    return unfit(Clip.of(row["material"]), board.format)


def _named(keys: Iterable[str], board: Board) -> str:
    """The clips in the way, for a sentence."""
    found = [*keys]
    return "、".join(board.place(key) for key in found[:4]) + (f" ほか {len(found) - 4} クリップ" if len(found) > 4 else "")


def _reach(by: int | None, side: str, changing: list[str], board: Board, out: Forecast) -> tuple[int, str]:
    """How far these clips can be trimmed together, and which of them stands in the way of more.

    Each one needs the material, and none may begin before the timeline.
    """
    if not by or by > 0:
        return by or 0, ""
    edge, end = ("先頭", "始まり") if side == "left" else ("末尾", "終わり")
    rows = [(one, board.clips[one][1]) for one in changing]
    room = [(max(0, int(r[side])), one, "素材") for one, r in rows if r.get(side) is not None]
    if side == "left":
        room += [(max(0, r["start"] - board.start), one, "タイムライン") for one, r in rows]
    most, one, what = min(room, key=lambda x: x[0], default=(math.inf, "", ""))
    if by >= -most:
        return by, ""
    most = int(most) // board.unit * board.unit
    limit = f" {board.length(most)} しかのばせません（指定は {board.length(by)}）。" if most else "のばせません。"
    if one != changing[0]:
        why = "の素材の残りが足りない" if what == "素材" else "がタイムラインの始まりに届く"
        out.warnings.append(f"リンクした {short(board.clips[one][0])} {why}ため、{edge}は{limit}")
    elif board.clips[one][1].get("clip_id") is None and what == "素材":
        out.warnings.append("テロップは、置いたときより長くはできません。Resolve の画面でのばしてください。")
    else:
        out.warnings.append(f"{edge}は{what}の{end}{'まで' if most else 'にあるため、'}{limit}")
    return -most, one


def _trim(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    """Every linked clip is trimmed by the same length, or none of them is."""
    key = args["item_id"]
    if key not in board.clips:
        return
    track, row = board.clips[key]
    out.along = board.linked([key]) if args.get("update_linked", True) else []
    changing = [key, *out.along]
    alone = f"{short(track)} だけをトリムするときは、update_linked を false にします。"
    if fixed := next((one for one in changing if board.clips[one][1]["type"] in ("generator", "subtitle")), ""):
        kind = "字幕" if board.clips[fixed][1]["type"] == "subtitle" else "標準のテロップやジェネレーター"
        way = "Resolve の画面でトリムしてください。" if fixed == key else alone
        out.refusal = f"このツールでは、{kind}（{board.place(fixed)}）をトリムできません。{way}何も実行していません。"
        return
    if _locked([board.clips[one][0] for one in changing], board, out, "トリムできません"):
        return
    head, first = _reach(board.amount(args, "trim_start"), "left", changing, board, out)
    tail, last = _reach(board.amount(args, "trim_end"), "right", changing, board, out)
    held = {first, last} & {*out.along}
    if not head and not tail:
        reason = "".join(out.warnings) or "削る量が 0 です。trim_start_frames か trim_end_frames に、削る長さ（のばすときはマイナス）を指定してください。"
        out.refusal = f"{reason}{alone if held else ''}何も実行していません。"
        return
    if held:
        out.warnings.append(f"{short(track)} だけをのばすときは、「リンクしたクリップはそのままで」と頼んでください。")
    for stem, label, by, edge in (("trim_start", "先頭", head, f"{board.at(row['start'] + head)} から"), ("trim_end", "末尾", tail, f"{board.at(row['end'] - tail)} まで")):
        for name in (f"{stem}_sec", f"{stem}_frames"):
            out.rows[name] = None
            out.send.pop(name, None)
        if by:
            out.send[f"{stem}_frames"] = by
            out.rows[stem] = (label, f"{board.length(by)} {'削る' if by > 0 else 'のばす'}（{edge}）")
    for one in changing:
        place, r = board.clips[one]
        start, end = r["start"] + head, r["end"] - tail
        if start >= end:
            what = f"クリップの長さ（{board.length(r['end'] - r['start'])}）を全部削る指定です。" if one == key else f"リンクした {board.place(one)} が残らない指定です。{alone}"
            out.refusal = f"{what}何も実行していません。"
            return
        reached = board.under(place, start, r["start"], [one]) + board.under(place, r["end"], end, [one])
        if other := next((k for k in reached if k in changing), ""):
            out.refusal = f"リンクしたクリップどうし（{board.place(one)} と {board.place(other)}）が、のばすと重なります。{alone}何も実行していません。"
            return
        out.ends[one] = (start, end)
        out.hit += reached
    _tell_linked(out, board, "同じ長さだけトリムされます")
    if hit := [key for key in dict.fromkeys(out.hit) if key not in out.along]:
        out.rows["hit"] = ("上書きされるクリップ", board.places(hit))
        out.warnings.append("のばした先に別のクリップがあります。重なる部分は上書きされて消えます。")


def _delete(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    named = [key for key in args.get("item_ids") or [] if key in board.clips]
    if _locked([board.clips[key][0] for key in named], board, out, "消せません"):
        return
    linked, closing, gaps, tail = board.linked(named), [], [], []
    if args.get("ripple"):  # takes a stretch of time out, so a sound that begins earlier or ends later is only cut
        closing = _merged((board.clips[key][1]["start"], board.clips[key][1]["end"]) for key in named)
        inside = [key for key in linked if any(a <= board.clips[key][1]["start"] and board.clips[key][1]["end"] <= b for a, b in closing)]
        out.along = board.free(inside)
        for a, b in closing:
            for track in board.tracks:
                if track not in board.locked:
                    out.hit += board.under(track, a, b, [*named, *inside])
    elif args.get("with_linked", True) and (free := board.free(linked)):
        out.along = free
        out.send["item_ids"] = [*args["item_ids"], *free]
    out.rows["with_linked"] = None
    left = [] if closing else [key for key in linked if key not in out.along]
    if out.along or left:
        out.rows["linked"] = ("リンクしたクリップ", "\n".join(f"{board.places(keys)}\n（{fate}）" for keys, fate in ((out.along, "一緒に消えます"), (left, "残ります")) if keys))
    if out.hit:
        out.rows["hit"] = ("切り取られるクリップ", board.places(dict.fromkeys(out.hit)))
        out.warnings.append("同じ時間にあるほかのクリップも、重なる部分が切り取られます。")
    if args.get("delete_all_gaps"):
        gaps, tail = board.gaps([*named, *out.along], closing)
        out.rows["delete_all_gaps"] = ("すき間もすべて詰める", f"{len(gaps)} か所（合計 {board.length(sum(b - a for a, b in gaps))}）" if gaps else "すき間はありません")
        if gaps:
            out.warnings.append("どのトラックにも何もない時間が、タイムライン全体で詰まります。")
        else:
            del out.send["delete_all_gaps"]
            if not args.get("item_ids"):
                out.refusal = "すき間はありません。何も実行していません。"
    # The gaps are closed after the clips are gone, so by then what is behind those has already come forward.
    if inside := [frame for frame in board.markers if _within(at := board.start + int(frame), closing) or _within(_later(at, closing), [*gaps, *tail])]:
        out.rows["markers"] = ("詰める所のマーカー", "\n".join(board.marker(frame) for frame in inside))
        there = any(_within(_later(board.start + int(frame), closing), tail) for frame in inside)
        alone = "・".join(short(track) for track in board.locked if any(r["end"] > start for start, _ in tail for r in board.tracks[track]))
        also = f"（{alone} だけが続く末尾の分も含みます）" if there else ""
        out.warnings.append(f"詰める時間に、マーカーが {len(inside)} 個あります{also}。Resolve では、消えるか、ほかの場所へずれます。ずれた先にあるマーカーが、代わりに消えることもあります。")
    closing = [*closing, *gaps]
    first = min((a for a, _ in closing), default=math.inf)
    if closing and (still := [short(track) for track in board.locked if any(r["end"] > first for r in board.tracks[track])]):
        out.warnings.append(f"ただし {'・'.join(still)} は、ロックされているため、切り取られず、前へも動きません。ここから後ろで、ほかのトラックとの位置がずれます。")
    elif len(board.free(left)) < len(left) and args.get("with_linked", True):
        out.warnings.append(f"{'・'.join(dict.fromkeys(short(board.clips[key][0]) for key in left))} はロックされているため、リンクしたクリップがそこに残ります。")


def _add(args: dict[str, Any], board: Board, out: Forecast, material: list[Clip | None]) -> None:
    fmt = board.format
    assert fmt
    known = [clip for clip in material if clip]
    if len(known) < len(material):
        unknown = "、".join(f"「{ref}」" for ref, clip in zip(args["clips"], material, strict=True) if clip is None)
        out.refusal = f"素材 {unknown} が見つからないか、同じ名前のものが複数あります。mediapool_list_clips で確かめて、clip_id で指定してください。何も実行していません。"
        return
    if reason := next((text for clip in known if (text := unfit(clip, fmt))), ""):
        out.refusal = reason
        return
    if args.get("media_type") != "video" and (unclear := next((clip.name for clip in known if not clip.sounds_known), "")):
        out.refusal = f"「{unclear}」に音声が何本あるかを読み取れず、置く先が全部空いているかを確かめられません。映像だけなら、media_type を video にすると置けます。何も実行していません。"
        return
    lengths = _source_range(args, board, out, known)
    if out.refusal:
        return

    out.send.update({"clips": [clip.id for clip in known], "media_type": args.get("media_type") or "all"})  # exactly what was checked, whatever a name means later
    index = args.get("track_index") or 1
    needed = [_tracks_for(clip, index, args.get("media_type")) for clip in known]
    if empty := next((clip.name for clip, tracks in zip(known, needed, strict=True) if not tracks), ""):
        out.refusal = f"「{empty}」には{'音声' if args.get('media_type') == 'audio' else '映像'}がありません。何も実行していません。"
        return
    tracks = sorted({track for some in needed for track in some}, key=lambda track: (track[0] != "v", _split(track)[1]))
    missing = [track for track in tracks if track not in board.tracks]
    if absent := [short(track) for track in missing if _split(track)[1] == index]:
        out.refusal = f"{'と'.join(absent)} がまだありません。先に timeline_manage_track で追加してください。何も実行していません。"
        return
    if _locked(tracks, board, out, "そこには置けません"):
        return
    out.send["track_index"] = index
    created = f"（{'・'.join(short(track) for track in missing)} は新しくできます）" if missing else ""
    out.rows["track_index"] = ("トラック", "・".join(short(track) for track in tracks) + created)

    at, behind = board.position(args, "record_frame"), ""
    for name in ("position_tc", "record_frame", "position_sec"):
        out.rows[name] = None
        out.send.pop(name, None)
    if at is None:
        ends = [row["end"] for track in tracks for row in board.tracks.get(track, []) if row["type"] != "transition"]
        if not ends and any(board.tracks.values()):
            out.refusal = f"{'・'.join(short(track) for track in tracks)} にはまだ何もないため、どこに続けるかを決められません。position_tc で位置を指定してください（先頭なら {board.at(board.start)}）。何も実行していません。"
            return
        at, behind = round(max(ends, default=board.start)), "（最後のクリップの直後）" if ends else "（先頭）"
    if _too_early(at, board, out):
        return
    out.send["record_frame"] = at
    out.rows["to"] = ("位置", f"{board.at(at)}{behind}")

    end = at + sum(length or board.unit for length in lengths)
    if taken := [key for track in tracks for key in board.under(track, at, end)]:
        first = min(board.clips[key][1]["start"] for key in taken)
        out.refusal = f"{board.at(at)} – {board.at(end)} には {_named(taken, board)} があるため、置けません。上書きはしません。"
        if first > at:
            out.refusal += f"空いているのは {board.at(first)} まで（{board.length(first - at)}）です。素材の範囲をそれに合わせるか、別の位置やトラックを指定してください。"
        else:
            out.refusal += "空いている位置か別のトラックを指定するか、先にそこを空けてください。"
        if tracks[0].startswith("video") and all(board.clips[key][0].startswith("audio") for key in taken):
            out.refusal += "映像だけなら、media_type を video にすると置けます。"
        out.refusal += "何も実行していません。"
        return
    following = min((row["start"] for track in tracks for row in board.tracks.get(track, []) if row["type"] != "transition" and row["start"] > at), default=None)
    if following is not None and "source_end_frame" not in out.send and any(clip.marked for clip in known[:-1]):
        out.refusal = "イン点・アウト点の付いた素材を続けて置けるのは、後ろに何もない位置だけです。1本ずつ位置を指定してください。何も実行していません。"
        return
    if None in lengths and following is not None:
        still = next(clip.name for clip, length in zip(known, lengths, strict=True) if length is None)
        out.refusal = (
            f"「{still}」は静止画です。置いたときの長さは Resolve の設定で決まり、先に確かめられないため、後ろにクリップがある位置（次のクリップまで {board.length(following - at)}）には置けません。"
            "後ろに何もない位置に置き、長さを決めてから動かしてください。何も実行していません。"
        )


def _tracks_for(clip: Clip, index: int, media_type: str | None) -> list[str]:
    """Where a clip goes: its picture on one track, and its sounds on as many as it has."""
    video = [f"video{index}"] if clip.format and media_type != "audio" else []
    return video + [f"audio{index + n}" for n in range(clip.sound_tracks) if media_type != "video"]


def _source_range(args: dict[str, Any], board: Board, out: Forecast, known: list[Clip]) -> list[int | None]:
    """Checks which part of the material is asked for. Returns the room that it needs on the timeline, None where unknown.

    Resolve drops what is left of a frame at the end. Here it is rounded up, so that not even that much overlaps.
    """
    assert board.format
    names = ("source_start_tc", "source_start_frame", "source_end_tc", "source_end_frame")
    given = any(args.get(name) is not None for name in names)
    if (args.get("source_start_tc") or args.get("source_end_tc")) and len(known) != 1:
        out.refusal = "素材のタイムコードは、素材を1本だけ置くときに使えます。何も実行していません。"
        return []
    lengths: list[int | None] = []
    shown = []
    for clip in known:
        if clip.still:
            lengths.append(None)
            shown.append("静止画（長さは Resolve の設定どおり）")
            if given:
                out.warnings.append("静止画には、使う範囲の指定は効きません。長さは、置いた後にトリムで変えられます。")
            continue
        if clip.frames < 1:
            out.refusal = f"「{clip.name}」の長さを読み取れないため、置く先が全部空いているかを確かめられません。Resolve の画面で素材を確かめてください。何も実行していません。"
            return []
        first, last, part = args.get("source_start_frame") or 0, args.get("source_end_frame"), ""
        if not given and (used := clip.used(args.get("media_type"))):
            if len(set(used.values())) > 1:  # the two would not even begin at the same place
                ranges = "、".join(f"{'映像' if kind == 'video' else '音声'}は {clip.tc(a)} – {clip.tc(b)}" for kind, (a, b) in used.items())
                out.refusal = (
                    f"「{clip.name}」に付いているイン点・アウト点が、映像と音声で違います（{ranges}）。source_start_tc と source_end_tc で範囲を指定するか、"
                    "media_type を video と audio に分けて、1回ずつ置いてください。何も実行していません。"
                )
                return []
            first, last = next(iter(used.values()))
            part = "全体 " if (first, last) == (0, clip.frames) else "イン点からアウト点まで "
        if args.get("source_start_tc"):
            first = read_tc(args["source_start_tc"], clip.rate, clip.drop) - clip.start_frame
        if args.get("source_end_tc"):
            last = read_tc(args["source_end_tc"], clip.rate, clip.drop) - clip.start_frame
        last = clip.frames if last is None else last
        if not 0 <= first < last <= clip.frames:
            out.refusal = (
                f"「{clip.name}」の範囲を外れています。この素材は {clip.tc(0)} – {clip.tc(clip.frames)}、コマ番号では 0〜{clip.frames} です"
                "（終わりのコマは含みません）。何も実行していません。"
            )
            return []
        if given or (clip.marked and len(known) == 1):  # several clips can only share one range, so there Resolve goes by the points
            out.send.update({"source_start_frame": first, "source_end_frame": last})
        if clip.format:
            lengths.append(math.ceil((last - first) / clip.rate.exact * board.format.rate.exact) * board.unit)
        elif given or clip.marked:  # sound also ends between the two fields of a frame
            lengths.append(math.ceil((last - first) / clip.rate.exact * board.format.count_rate.exact))
        else:  # a range ends with a whole frame of the project, the file itself need not, and it only tells the whole ones
            lengths.append(math.floor(clip.seconds * board.format.count_rate.exact) + 1)
        shown.append(f"{part}{clip.tc(first)} – {clip.tc(last)}（{length_label(last - first, clip.rate)}）")
    out.rows.update(dict.fromkeys(names))
    out.rows["range"] = ("素材の範囲", "\n".join(shown))
    return lengths


def _track(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    track = f"{args.get('track_type')}{args.get('track_index')}"
    if args.get("action") != "delete" or track not in board.tracks:
        return
    if _locked([track], board, out, "トラックを消せません"):
        return
    kind = _split(track)[0]
    if kind != "subtitle" and len([other for other in board.tracks if other.startswith(kind)]) == 1:
        out.refusal = f"{short(track)} は最後の{'映像' if kind == 'video' else '音声'}トラックのため、消せません。何も実行していません。"
        return
    out.hit = [row["id"] for row in board.tracks[track] if row["type"] != "transition"]
    if out.hit:
        out.rows["hit"] = ("消えるクリップ", board.places(out.hit))
        out.warnings.append(f"{short(track)} にある {len(out.hit)} クリップも、トラックと一緒に消えます。")


def _properties(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    if args.get("enabled") is not None and args["item_id"] in board.clips and _locked([board.clips[args["item_id"]][0]], board, out, "有効と無効を切り替えられません"):
        return
    for name, label in (("fade_in_frames", "フェードイン"), ("fade_out_frames", "フェードアウト")):
        if args.get(name) is not None:
            out.send[name] = board.whole(args[name])
            out.rows[name] = (label, board.length(out.send[name]))


def _transition(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    if args.get("item_id") in board.clips and _locked([board.clips[args["item_id"]][0]], board, out, "トランジションを付けられません"):
        return
    if args.get("duration_frames") is not None:
        out.send["duration_frames"] = board.whole(args["duration_frames"])
        out.rows["duration_frames"] = ("長さ", board.length(out.send["duration_frames"]))


def _marker(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    if args.get("target", "timeline") != "timeline":  # counted from the start of the clip, in its own rate
        if args.get("position_tc"):
            out.refusal = "position_tc は、タイムラインのマーカーにだけ使えます。何も実行していません。"
        return
    at = args.get("frame")
    if args.get("position_tc"):
        at = (board.position(args, "") or 0) - board.start
    elif at is None and args.get("offset_sec") is not None:
        at = board.counts(args["offset_sec"])
    if at is None:
        return
    if _too_early(board.start + at, board, out):
        return
    out.send.pop("offset_sec", None)
    out.send["frame"] = at
    out.rows.update({"position_tc": None, "offset_sec": None, "frame": None, "to": ("位置", board.at(board.start + at))})
    if (args.get("duration_frames") or 1) > 1:
        out.rows["duration_frames"] = ("長さ", board.length(args["duration_frames"]))


_READERS = {
    "edit_add_clips": _add,
    "edit_move_clip": _move,
    "edit_trim_clip": _trim,
    "edit_delete_clips": _delete,
    "edit_clip_properties": _properties,
    "edit_add_transition": _transition,
    "edit_markers": _marker,
    "timeline_manage_track": _track,
}
#: Tools that change the open timeline in a way that can be told beforehand.
FORESEEN = frozenset(_READERS)


def _tell_linked(out: Forecast, board: Board, fate: str) -> None:
    if out.along:
        out.rows["linked"] = ("リンクしたクリップ", f"{board.places(out.along)}\n（{fate}）")


# -- afterwards --------------------------------------------------------------------------------------


def differences(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What really changed on the open timeline, for people and for the model."""
    if before["id"] != after["id"]:
        return [f"開いているタイムラインが「{before['name']}」から「{after['name']}」に変わりました"]
    old, new = Board(before), Board(after)
    out = [f"なくなったトラック: {short(track)}" for track in old.tracks if track not in new.tracks]
    out += [f"増えたトラック: {short(track)}" for track in new.tracks if track not in old.tracks]
    out += [f"なくなった: {old.place(key)}" for key in old.clips if key not in new.clips]
    out += [f"増えた: {new.place(key)}" for key in new.clips if key not in old.clips]
    moved: dict[float, list[str]] = {}
    for key, (track, a) in old.clips.items():
        if key not in new.clips:
            continue
        to, b = new.clips[key]
        shift, longer = b["start"] - a["start"], (b["end"] - b["start"]) - (a["end"] - a["start"])
        if longer:
            out.append(f"{'長く' if longer > 0 else '短く'}なった: {old.place(key)} → {new.span(b)}")
        elif track != to:
            out.append(f"動いた: {old.place(key)} → {short(to)} の {new.at(b['start'])}")
        elif shift:
            moved.setdefault(shift, []).append(key)
        elif a.get("enabled") != b.get("enabled"):
            out.append(f"{'有効' if b.get('enabled') else '無効'}になった: {new.place(key)}")
    for shift, keys in moved.items():
        if len(keys) > 3:  # closing a gap moves everything behind it
            tracks = "・".join(dict.fromkeys(short(old.clips[key][0]) for key in keys))
            first = min(old.clips[key][1]["start"] for key in keys)
            out.append(f"動いた: {old.at(first)} から後ろの {len(keys)} クリップ（{tracks}）が {new.length(shift)} {'後ろ' if shift > 0 else '前'}へ")
        else:
            out += [f"動いた: {old.place(key)} → {new.at(new.clips[key][1]['start'])}" for key in keys]
    out += _marker_differences(old, new)
    if (before["start"], before["end"]) != (after["start"], after["end"]):
        out.append(f"終わりの位置: {old.at(before['end'])} → {new.at(after['end'])}")
    return out[:40] + ([f"ほか {len(out) - 40} 件"] if len(out) > 40 else [])


def _marker_differences(old: Board, new: Board) -> list[str]:
    """Closing up pulls markers along with the clips. They have nothing but their place, colour and name to be known by."""
    if new.markers == old.markers:  # wherever the clips went
        return []
    whole = sorted(  # clips that are as long as before, and how far they went. Markers do not care for locked tracks.
        (row["start"], row["end"], round(new.clips[key][1]["start"] - row["start"]))
        for key, (track, row) in old.clips.items()
        if track not in old.locked and key in new.clips and new.clips[key][1]["end"] - new.clips[key][1]["start"] == row["end"] - row["start"]
    )
    behind = whole[-1][2] if whole else 0
    along = {frame: int(frame) + next((shift for _, end, shift in whole if end > old.start + int(frame)), behind) for frame in sorted(old.markers, key=int)}
    left, places = dict(new.markers), {}
    for where in (along, {frame: frame for frame in along}):  # with `ripple` some stay
        for frame in along:
            if frame not in places and left.get(to := str(where[frame])) == old.markers[frame]:
                places[frame] = to
                del left[to]
    for to in sorted(left, key=int, reverse=True):  # and those in a gap do not always go as far as the clip behind it
        alike = [frame for frame in along if frame not in places and old.markers[frame] == left[to]]
        if alike:  # rather the last one, because the first ones may have gone before the start of the timeline
            places[alike[-1]] = to
            del left[to]
    out = [f"なくなったマーカー: {old.marker(frame)}" for frame in along if frame not in places]
    moved: dict[int, list[str]] = {}
    for frame in along:
        if shift := int(places.get(frame, frame)) - int(frame):
            moved.setdefault(shift, []).append(frame)
    for shift, frames in moved.items():
        if len(frames) > 3:
            out.append(f"動いたマーカー: {old.at(old.start + int(frames[0]))} から後ろの {len(frames)} 個が {new.length(shift)} {'後ろ' if shift > 0 else '前'}へ")
        else:
            out += [f"動いたマーカー: {old.marker(frame)} → {new.at(new.start + int(frame) + shift)}" for frame in frames]
    return out + [f"増えたマーカー: {new.marker(frame)}" for frame in left]


#: What the errors of davinci-resolve-mcp mean that come before anything is done. One without a kind comes afterwards.
_SETBACKS = {
    "ValueError": "この指定では実行できないため、サーバーが断りました。",
    "ResolveNotFoundError": "指定された対象が、Resolve に見つかりません。",
    "FileNotFoundError": "指定されたファイルが見つかりません。",
    "ResolveConnectionError": "サーバーから Resolve を操作できません。Resolve が起動していて、プロジェクトが開いているかを確かめてください。",
}


def setback(data: Any, found: list[str] | None, reading: bool) -> str:
    """What the card says when the tool server reports a failure. Its own words are English, and written for the model."""
    kind = data.get("error_type") or "" if isinstance(data, dict) and "ok" in data else "?"  # other servers have other ways
    text = _SETBACKS.get(kind) or ("サーバーでエラーが起きました。" if kind else "")
    if reading:
        return _SETBACKS.get(kind, "読み取れませんでした。")
    if found:
        return f"{text or '実行しましたが、頼んだとおりになりませんでした。'}変わったのは、次の所です。"
    if found is not None:
        return f"{text or 'Resolve がこの操作を受け付けませんでした。'}タイムラインは変わっていません。"
    if kind in _SETBACKS:
        return text
    return f"{text or 'Resolve が受け付けなかったか、頼んだとおりになりませんでした。'}どうなったかは、Resolve の画面で確かめてください。"


# -- timecodes on their way to and from the tool server ------------------------------------------------


def field_tc(count: int, fmt: Format) -> str:
    """The timecode as Resolve's scripts take it: at 59.94i the last two digits number the fields, 0 to 59.

    People and the model see the numbers of Resolve's window, 0 to 29.
    """
    return frames_to_tc(count, fmt.count_rate, fmt.drop)


def playhead(args: dict[str, Any], timeline: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Arguments for edit_playhead that hold for every scan type, and the timecode to show."""
    fmt = Format.from_dict(timeline["format"])
    unit = 2 if fmt.interlaced else 1
    if args.get("timecode"):
        frame = read_tc(args["timecode"], fmt.rate, fmt.drop)
    elif args.get("offset_sec") is not None:
        frame = round(timeline["start"]) // unit + seconds_to_frames(args["offset_sec"], fmt.rate)
    else:
        return args, ""
    rest = {k: v for k, v in args.items() if k not in ("timecode", "offset_sec")}
    return {**rest, "timecode": field_tc(frame * unit, fmt)}, frames_to_tc(frame, fmt.rate, fmt.drop)


def in_frames(data: Any, fmt: Format | None) -> Any:
    """A result with the timecodes of an interlaced timeline numbered as everywhere else in the app."""
    if not fmt or not fmt.interlaced:
        return data
    if isinstance(data, list):
        return [in_frames(value, fmt) for value in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        if key in ("current_timecode", "requested_timecode") and isinstance(value, str) and value:
            try:
                value = frames_to_tc(read_tc(value, fmt.count_rate, fmt.drop) // 2, fmt.rate, fmt.drop)
            except ValueError:
                pass
        out[key] = in_frames(value, fmt)
    return out
