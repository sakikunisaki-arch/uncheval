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
  Since 0.2.0 UnCheval-DaVinci-MCP-Server trims them one by one, each by the same length, and refuses what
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

from .i18n import tr
from .resolve_api import Clip
from .timecode import STANDARD_RATES, Format, Rate, frames_to_tc, length_label, read_tc, seconds_to_frames
from .tool_policy import item_ids, without_added

Row = dict[str, Any]


def _bounds(row: Row) -> tuple[float, float]:
    """Audio may occupy parts of both boundary frames. Keep these fractions for moves and durations."""
    return row.get("exact_start", row["start"]), row.get("exact_end", row["end"])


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
        self.locked = [track for track, content in state["items"].items() if content.get("locked") is True]
        self.unknown_locks = [track for track, content in state["items"].items() if not isinstance(content.get("locked"), bool)]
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
        return length_label(abs(round(counts)) // self.unit, self.format.rate) if self.format else tr("{0} フレーム", abs(round(counts)))

    def span(self, row: Row) -> str:
        return tr("{0} – {1}（{2}）", self.at(row['start']), self.at(row['end']), self.length(row['end'] - row['start']))

    def place(self, key: str) -> str:
        track, row = self.clips[key]
        return tr("{0}「{1}」 {2}", short(track), row['name'], self.span(row))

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
    retimed: list[str] = field(default_factory=list)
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
    except ValueError as exc:  # a timecode that does not exist at this rate, or that this clip cannot be asked for
        out.refusal = tr("{0}。何も実行していません。", exc)
    out.hit = [key for key in dict.fromkeys(out.hit) if key not in out.along]
    if not out.refusal and name in ("edit_move_clip", "edit_trim_clip", "edit_delete_clips"):
        keys = dict.fromkeys([*item_ids(args), *out.along, *out.hit])
        out.retimed = [key for key in keys if key in board.clips and _looks_retimed(board, board.clips[key][1])]
        if out.retimed:
            out.warnings.append(tr("速度変更や逆再生の可能性があります。編集後の速度と長さを Resolve で確認してください。対象は {0} です。", _named(out.retimed, board)))
    return out


def _looks_retimed(board: Board, row: Row) -> bool:
    """Source times are seconds. Timeline positions count fields on interlaced timelines."""
    first, last = row.get("source_start"), row.get("source_end")
    if row.get("still") or not board.format or not row.get("clip_id") or not all(isinstance(v, (float, int)) for v in (first, last)):
        return False
    start, end = _bounds(row)
    duration = end - start
    source = (last - first) * float(board.format.count_rate.exact)
    # Allow one frame for rounding at a different rate and sub-frame audio boundaries.
    return source < 0 or abs(source - duration) > board.unit + 0.01


def unfit(clip: Clip, fmt: Format) -> str:
    """Why this material must not be placed on such a timeline, or moved there. An empty string when it may be.

    Stricter than `Clip.runs_in`, which is about a new timeline made for one clip and also takes 25 fps to 29.97.
    """
    if not clip.rate_known:
        return tr("「{0}」の fps を読み取れないため、{1} のタイムラインに合うかを確かめられません。メディア オフラインになっていないかなど、Resolve の画面で素材を確かめてください。何も実行していません。", clip.name, fmt.scan_label)
    if clip.still:  # nobody has seen what Resolve does with one, and how long it gets is not known before
        return tr("「{0}」は静止画です。静止画の配置と移動は、実際の Resolve で確かめられていないため、チャットからはできません。Resolve の画面で行ってください。何も実行していません。", clip.name)
    whole = clip.rate.is_whole
    if clip.rateless or whole == fmt.rate.is_whole:
        return ""
    rates = tr("・").join(rate for rate in STANDARD_RATES if float(rate) <= 60 and Rate.parse(rate).is_whole == whole)
    return (
        tr("「{0}」は {1} fps、タイムラインは {2} です。ドロップフレームの fps（29.97 など）とノンドロップフレームの fps（30 など）をまたぐと、Resolve が素材の違う場所を置いたり、応答しなくなったりするため、配置も移動もできません。この素材を使えるのは、{3}の fps（{4}）のタイムラインです。何も実行していません。", clip.name, clip.rate.label, fmt.scan_label, tr("ノンドロップフレーム##rate") if whole else tr("ドロップフレーム##rate"), rates)
    )


# -- one reader per tool ---------------------------------------------------------------------------


def _locked(tracks: Iterable[str], board: Board, out: Forecast, fate: str, *, allow_locked: bool = False) -> bool:
    """Some edits can leave locked tracks in place, but still need to know which ones they are."""
    needed = set(tracks)
    if unknown := [short(track) for track in board.unknown_locks if track in needed]:
        out.refusal = tr("{0} のロック状態を確認できないため、{1}。何も実行していません。", tr("・").join(unknown), fate)
        return True
    if not allow_locked and (held := [short(track) for track in board.locked if track in needed]):
        out.refusal = tr("{0} がロックされているため、{1}。Resolve の画面でロックを外してから、やり直してください。何も実行していません。", tr("・").join(held), fate)
        return True
    return False


def _too_early(at: float, board: Board, out: Forecast) -> bool:
    if at < board.start:
        out.refusal = (
            tr("タイムラインの始まり（{0}）より前には置けません。position_tc はタイムラインのタイムコード、start_frame と record_frame は {1} から始まる絶対フレーム、position_sec は先頭からの秒です。何も実行していません。", board.at(board.start), board.start)
        )
    return bool(out.refusal)


def _move(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    """Resolve would overwrite what is in the way, so every track that the clip and its linked clips go to has to be free."""
    key = args["item_id"]
    if key not in board.clips:
        out.refusal = tr("動かすクリップが、開いているタイムラインに見つかりません。studio_check_timeline で item_id を確かめてください。何も実行していません。")
        return
    track, row = board.clips[key]
    wanted, index, along = board.position(args, "start_frame"), args.get("track_index"), args.get("move_linked", True)
    if wanted is None and index is None:
        out.refusal = tr("動かす先の指定がありません。position_tc か track_index を指定してください。何も実行していません。")
        return
    origin = _bounds(row)[0]
    to = origin if wanted is None else wanted
    if _too_early(to, board, out):
        return
    shift, side = to - origin, 0 if index is None else index - _split(track)[1]
    if along and any(one not in board.clips for one in row.get("linked") or []):
        out.refusal = tr("リンクしたクリップの一部が見つからず、動く先が空いているかを確かめられないため、移動できません。何も実行していません。")
        return
    out.along = board.linked([key]) if along else []
    moving = [key, *out.along]
    if reason := next((text for one in moving if (text := _unfit_there(one, board))), ""):
        out.refusal = reason
        return
    if any(_split(board.clips[one][0])[1] + side < 1 for one in moving):
        out.refusal = tr("リンクしたクリップも同じ数だけトラックを移るので、行き先のトラックがありません。このクリップだけを移すなら、move_linked を false にしてください。何も実行していません。")
        return
    spans = {}
    for one in moving:
        start, end = _bounds(board.clips[one][1])
        spans[one] = math.floor(round(start + shift, 3)), math.ceil(round(end + shift, 3))
    first = min(moving, key=lambda one: spans[one][0])
    if spans[first][0] < board.start:
        lead = math.ceil(to - spans[first][0])
        out.refusal = (
            tr("先に始まるリンクしたクリップ（{0}）が、タイムラインの始まりより前へ出るため、移動できません。{1} から後ろを指定するか、このクリップだけを移すなら move_linked を false にしてください。何も実行していません。", board.place(first), board.at(board.start + lead))
        )
        return
    goals = {one: f"{kind}{number + side}" for one in moving for kind, number in [_split(board.clips[one][0])]}
    if absent := [short(goal) for goal in dict.fromkeys(goals.values()) if goal not in board.tracks]:
        out.refusal = tr("{0} がまだありません。先に timeline_manage_track で追加してください。何も実行していません。", tr("と").join(absent))
        return
    if _locked([*(board.clips[one][0] for one in moving), *goals.values()], board, out, tr("移動できません")):
        return
    if taken := dict.fromkeys(other for one, goal in goals.items() for other in board.under(goal, *spans[one], moving)):
        out.refusal = tr("動く先に {0} があるため、移動できません。移動すると、重なった部分が消えてしまいます。空いている位置か別のトラックを指定するか、先にそこを空けてください。何も実行していません。", _named(taken, board))
        return
    out.send["move_linked"] = along  # said in any case, because the check was made for it
    out.rows["item_id"] = (tr("対象"), board.place(key))  # so that a clip that has changed since the question is noticed
    for name in ("position_tc", "start_frame", "position_sec"):
        out.rows[name] = None
        out.send.pop(name, None)
    if wanted is not None:
        out.send["start_frame"] = wanted
        way = tr("{0} {1}へ", board.length(shift), tr("後ろ") if shift > 0 else tr("前")) if shift else tr("いまと同じ位置")
        out.rows["to"] = (tr("移動先"), tr("{0}（{1}）", board.at(to), way))
    if index is not None:
        out.rows["track_index"] = (tr("トラック"), f"{short(track)} → {short(f'{_split(track)[0]}{index}')}" if side else tr("{0}（いまと同じ）", short(track)))
    _tell_linked(out, board, tr("一緒に動きます"))


def _unfit_there(key: str, board: Board) -> str:
    """Why a clip of the timeline must not be moved: its material and the timeline have rates that do not go together."""
    assert board.format
    _, row = board.clips[key]
    if row["type"] in ("generator", "subtitle"):  # made by the timeline itself, at its own rate
        return ""
    if not row.get("material"):  # Text+ and other effects, transitions, and material that is no longer in the media pool
        return tr("{0} は、メディアプールの素材と結び付いていないため、fps を確かめられません。Resolve の画面で動かしてください。何も実行していません。", board.place(key))
    return unfit(Clip.of(row["material"]), board.format)


def _named(keys: Iterable[str], board: Board) -> str:
    """The clips in the way, for a sentence."""
    found = [*keys]
    return tr("、").join(board.place(key) for key in found[:4]) + (tr(" ほか {0} クリップ", len(found) - 4) if len(found) > 4 else "")


def _reach(by: int | None, side: str, changing: list[str], board: Board, out: Forecast) -> tuple[int, str]:
    """How far these clips can be trimmed together, and which of them stands in the way of more.

    Each one needs the material, and none may begin before the timeline.
    """
    if not by or by > 0:
        return by or 0, ""
    edge, end = (tr("先頭##edge"), tr("始まり##edge")) if side == "left" else (tr("末尾##edge"), tr("終わり##edge"))
    rows = [(one, board.clips[one][1]) for one in changing]
    room = [(max(0, int(r[side])), one, tr("素材##edge")) for one, r in rows if r.get(side) is not None]
    if side == "left":
        room += [(max(0, r["start"] - board.start), one, tr("タイムライン##edge")) for one, r in rows]
    most, one, what = min(room, key=lambda x: x[0], default=(math.inf, "", ""))
    if by >= -most:
        return by, ""
    most = int(most) // board.unit * board.unit
    limit = tr(" {0} しかのばせません（指定は {1}）。", board.length(most), board.length(by)) if most else tr("のばせません。")
    if one != changing[0]:
        why = tr("の素材の残りが足りない") if what == tr("素材##edge") else tr("がタイムラインの始まりに届く")
        out.warnings.append(tr("リンクした {0} {1}ため、{2}は{3}", short(board.clips[one][0]), why, edge, limit))
    elif board.clips[one][1].get("clip_id") is None and what == tr("素材##edge"):
        out.warnings.append(tr("テロップは、置いたときより長くはできません。Resolve の画面でのばしてください。"))
    else:
        out.warnings.append(tr("{0}は{1}の{2}{3}{4}", edge, what, end, tr("まで") if most else tr("にあるため、"), limit))
    return -most, one


def _trim(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    """Every linked clip is trimmed by the same length, or none of them is."""
    key = args["item_id"]
    if key not in board.clips:
        return
    track, row = board.clips[key]
    if args.get("update_linked", True) and any(one not in board.clips for one in row.get("linked") or []):
        out.refusal = tr("リンクしたクリップの一部が見つからないため、トリムできません。何も実行していません。")
        return
    out.along = board.linked([key]) if args.get("update_linked", True) else []
    changing = [key, *out.along]
    alone = tr("{0} だけをトリムするときは、update_linked を false にします。", short(track))
    if fixed := next((one for one in changing if board.clips[one][1]["type"] in ("generator", "subtitle")), ""):
        kind = tr("字幕") if board.clips[fixed][1]["type"] == "subtitle" else tr("標準のテロップやジェネレーター")
        way = tr("Resolve の画面でトリムしてください。") if fixed == key else alone
        out.refusal = tr("このツールでは、{0}（{1}）をトリムできません。{2}何も実行していません。", kind, board.place(fixed), way)
        return
    if _locked([board.clips[one][0] for one in changing], board, out, tr("トリムできません")):
        return
    head, first = _reach(board.amount(args, "trim_start"), "left", changing, board, out)
    tail, last = _reach(board.amount(args, "trim_end"), "right", changing, board, out)
    held = {first, last} & {*out.along}
    if not head and not tail:
        reason = "".join(out.warnings) or tr("削る量が 0 です。trim_start_frames か trim_end_frames に、削る長さ（のばすときはマイナス）を指定してください。")
        out.refusal = tr("{0}{1}何も実行していません。", reason, alone if held else '')
        return
    if held:
        out.warnings.append(tr("{0} だけをのばすときは、「リンクしたクリップはそのままで」と頼んでください。", short(track)))
    for stem, label, by, edge in (("trim_start", tr("先頭"), head, tr("{0} から", board.at(row['start'] + head))), ("trim_end", tr("末尾"), tail, tr("{0} まで", board.at(row['end'] - tail)))):
        for name in (f"{stem}_sec", f"{stem}_frames"):
            out.rows[name] = None
            out.send.pop(name, None)
        if by:
            out.send[f"{stem}_frames"] = by
            out.rows[stem] = (label, tr("{0} {1}（{2}）", board.length(by), tr("削る") if by > 0 else tr("のばす"), edge))
    for one in changing:
        place, r = board.clips[one]
        start, end = r["start"] + head, r["end"] - tail
        exact_start, exact_end = _bounds(r)
        if exact_start + head >= exact_end - tail:
            what = tr("クリップの長さ（{0}）を全部削る指定です。", board.length(r['end'] - r['start'])) if one == key else tr("リンクした {0} が残らない指定です。{1}", board.place(one), alone)
            out.refusal = tr("{0}何も実行していません。", what)
            return
        reached = board.under(place, start, r["start"], [one]) + board.under(place, r["end"], end, [one])
        # Two linked clips can each extend into the same gap without reaching the original edges.
        other = next((k for k in reached if k in changing), "")
        if not other:
            other = next((k for k, (a, b) in out.ends.items() if board.clips[k][0] == place and a < end and b > start), "")
        if other:
            out.refusal = tr("リンクしたクリップどうし（{0} と {1}）が、のばすと重なります。{2}何も実行していません。", board.place(one), board.place(other), alone)
            return
        out.ends[one] = (start, end)
        out.hit += reached
    _tell_linked(out, board, tr("同じ長さだけトリムされます"))
    if hit := [key for key in dict.fromkeys(out.hit) if key not in out.along]:
        out.refusal = tr("のばした先に {0} があるため、トリムできません。何も実行していません。", _named(hit, board))


def _delete(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    named = [key for key in args.get("item_ids") or [] if key in board.clips]
    if _locked([board.clips[key][0] for key in named], board, out, tr("消せません")):
        return
    linked, closing, gaps, tail = board.linked(named), [], [], []
    affected = [board.clips[key][0] for key in linked] if args.get("with_linked", True) else []
    if args.get("ripple") or args.get("delete_all_gaps"):
        affected = list(board.tracks)
    if _locked(affected, board, out, tr("消せません"), allow_locked=True):
        return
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
        out.rows["linked"] = (tr("リンクしたクリップ"), "\n".join(tr("{0}\n（{1}）", board.places(keys), fate) for keys, fate in ((out.along, tr("一緒に消えます")), (left, tr("残ります"))) if keys))
    if out.hit:
        out.rows["hit"] = (tr("切り取られるクリップ"), board.places(dict.fromkeys(out.hit)))
        out.warnings.append(tr("同じ時間にあるほかのクリップも、重なる部分が切り取られます。"))
    if args.get("delete_all_gaps"):
        gaps, tail = board.gaps([*named, *out.along], closing)
        out.rows["delete_all_gaps"] = (tr("すき間もすべて詰める"), tr("{0} か所（合計 {1}）", len(gaps), board.length(sum(b - a for a, b in gaps))) if gaps else tr("すき間はありません"))
        if gaps:
            out.warnings.append(tr("どのトラックにも何もない時間が、タイムライン全体で詰まります。"))
        else:
            del out.send["delete_all_gaps"]
            if not args.get("item_ids"):
                out.refusal = tr("すき間はありません。何も実行していません。")
    # The gaps are closed after the clips are gone, so by then what is behind those has already come forward.
    if inside := [frame for frame in board.markers if _within(at := board.start + int(frame), closing) or _within(_later(at, closing), [*gaps, *tail])]:
        out.rows["markers"] = (tr("詰める所のマーカー"), "\n".join(board.marker(frame) for frame in inside))
        there = any(_within(_later(board.start + int(frame), closing), tail) for frame in inside)
        alone = tr("・").join(short(track) for track in board.locked if any(r["end"] > start for start, _ in tail for r in board.tracks[track]))
        also = tr("（{0} だけが続く末尾の分も含みます）", alone) if there else ""
        out.warnings.append(tr("詰める時間に、マーカーが {0} 個あります{1}。Resolve では、消えるか、ほかの場所へずれます。ずれた先にあるマーカーが、代わりに消えることもあります。", len(inside), also))
    closing = [*closing, *gaps]
    first = min((a for a, _ in closing), default=math.inf)
    if closing and (still := [short(track) for track in board.locked if any(r["end"] > first for r in board.tracks[track])]):
        out.warnings.append(tr("ただし {0} は、ロックされているため、切り取られず、前へも動きません。ここから後ろで、ほかのトラックとの位置がずれます。", tr("・").join(still)))
    elif len(board.free(left)) < len(left) and args.get("with_linked", True):
        out.warnings.append(tr("{0} はロックされているため、リンクしたクリップがそこに残ります。", tr("・").join(dict.fromkeys(short(board.clips[key][0]) for key in left))))


def _add(args: dict[str, Any], board: Board, out: Forecast, material: list[Clip | None]) -> None:
    fmt = board.format
    assert fmt
    known = [clip for clip in material if clip]
    if len(known) < len(material):
        unknown = tr("、").join(tr("「{0}」", ref) for ref, clip in zip(args["clips"], material, strict=True) if clip is None)
        out.refusal = tr("素材 {0} が見つからないか、同じ名前のものが複数あります。mediapool_list_clips で確かめて、clip_id で指定してください。何も実行していません。", unknown)
        return
    if reason := next((text for clip in known if (text := unfit(clip, fmt))), ""):
        out.refusal = reason
        return
    if args.get("media_type") != "video" and (unclear := next((clip.name for clip in known if not clip.sounds_known), "")):
        out.refusal = tr("「{0}」に音声が何本あるかを読み取れず、置く先が全部空いているかを確かめられません。映像だけなら、media_type を video にすると置けます。何も実行していません。", unclear)
        return
    lengths = _source_range(args, board, out, known)
    if out.refusal:
        return

    out.send.update({"clips": [clip.id for clip in known], "media_type": args.get("media_type") or "all"})  # exactly what was checked, whatever a name means later
    index = args.get("track_index") or 1
    needed = [_tracks_for(clip, index, args.get("media_type")) for clip in known]
    if empty := next((clip.name for clip, tracks in zip(known, needed, strict=True) if not tracks), ""):
        out.refusal = tr("「{0}」には{1}がありません。何も実行していません。", empty, tr("音声##kind") if args.get('media_type') == 'audio' else tr("映像##kind"))
        return
    tracks = sorted({track for some in needed for track in some}, key=lambda track: (track[0] != "v", _split(track)[1]))
    missing = [track for track in tracks if track not in board.tracks]
    if absent := [short(track) for track in missing if _split(track)[1] == index]:
        out.refusal = tr("{0} がまだありません。先に timeline_manage_track で追加してください。何も実行していません。", tr("と").join(absent))
        return
    if _locked(tracks, board, out, tr("そこには置けません")):
        return
    out.send["track_index"] = index
    created = tr("（{0} は新しくできます）", tr("・").join(short(track) for track in missing)) if missing else ""
    out.rows["track_index"] = (tr("トラック"), tr("・").join(short(track) for track in tracks) + created)

    at, behind = board.position(args, "record_frame"), ""
    for name in ("position_tc", "record_frame", "position_sec"):
        out.rows[name] = None
        out.send.pop(name, None)
    if at is None:
        ends = [row["end"] for track in tracks for row in board.tracks.get(track, []) if row["type"] != "transition"]
        if not ends and any(board.tracks.values()):
            out.refusal = tr("{0} にはまだ何もないため、どこに続けるかを決められません。position_tc で位置を指定してください（先頭なら {1}）。何も実行していません。", tr("・").join(short(track) for track in tracks), board.at(board.start))
            return
        at, behind = round(max(ends, default=board.start)), tr("（最後のクリップの直後）") if ends else tr("（先頭）")
    if _too_early(at, board, out):
        return
    out.send["record_frame"] = at
    out.rows["to"] = (tr("位置"), f"{board.at(at)}{behind}")

    end = at + sum(lengths)
    if taken := [key for track in tracks for key in board.under(track, at, end)]:
        first = min(board.clips[key][1]["start"] for key in taken)
        out.refusal = tr("{0} – {1} には {2} があるため、置けません。上書きはしません。", board.at(at), board.at(end), _named(taken, board))
        if first > at:
            out.refusal += tr("空いているのは {0} まで（{1}）です。素材の範囲をそれに合わせるか、別の位置やトラックを指定してください。", board.at(first), board.length(first - at))
        else:
            out.refusal += tr("空いている位置か別のトラックを指定するか、先にそこを空けてください。")
        if tracks[0].startswith("video") and all(board.clips[key][0].startswith("audio") for key in taken):
            out.refusal += tr("映像だけなら、media_type を video にすると置けます。")
        out.refusal += tr("何も実行していません。##after")
        return
    more = any(row["start"] > at for track in tracks for row in board.tracks.get(track, []) if row["type"] != "transition")
    if more and "source_end_frame" not in out.send and any(clip.marked for clip in known[:-1]):
        out.refusal = tr("イン点・アウト点の付いた素材を続けて置けるのは、後ろに何もない位置だけです。1本ずつ位置を指定してください。何も実行していません。")


def _tracks_for(clip: Clip, index: int, media_type: str | None) -> list[str]:
    """Where a clip goes: its picture on one track, and its sounds on as many as it has."""
    video = [f"video{index}"] if clip.format and media_type != "audio" else []
    return video + [f"audio{index + n}" for n in range(clip.sound_tracks) if media_type != "video"]


def _source_range(args: dict[str, Any], board: Board, out: Forecast, known: list[Clip]) -> list[int]:
    """Checks which part of the material is asked for. Returns the room that it needs on the timeline.

    Resolve drops what is left of a frame at the end. Here it is rounded up, so that not even that much overlaps.
    """
    assert board.format
    names = ("source_start_tc", "source_start_frame", "source_end_tc", "source_end_frame")
    given = any(args.get(name) is not None for name in names)
    if (args.get("source_start_tc") or args.get("source_end_tc")) and len(known) != 1:
        out.refusal = tr("素材のタイムコードは、素材を1本だけ置くときに使えます。何も実行していません。")
        return []
    lengths: list[int] = []
    shown = []
    for clip in known:
        if clip.frames < 1:
            out.refusal = tr("「{0}」の長さを読み取れないため、置く先が全部空いているかを確かめられません。Resolve の画面で素材を確かめてください。何も実行していません。", clip.name)
            return []
        first, last, part = args.get("source_start_frame") or 0, args.get("source_end_frame"), ""
        if not given and (used := clip.used(args.get("media_type"))):
            if len(set(used.values())) > 1:  # the two would not even begin at the same place
                ranges = tr("、").join(tr("{0}は {1} – {2}", tr("映像##kind") if kind == 'video' else tr("音声##kind"), clip.tc(a), clip.tc(b)) for kind, (a, b) in used.items())
                out.refusal = (
                    tr("「{0}」に付いているイン点・アウト点が、映像と音声で違います（{1}）。source_start_tc と source_end_tc で範囲を指定するか、media_type を video と audio に分けて、1回ずつ置いてください。何も実行していません。", clip.name, ranges)
                )
                return []
            first, last = next(iter(used.values()))
            part = tr("全体 ") if (first, last) == (0, clip.frames) else tr("イン点からアウト点まで ")
        if args.get("source_start_tc"):
            first = clip.offset(args["source_start_tc"])
        if args.get("source_end_tc"):
            last = clip.offset(args["source_end_tc"])
        last = clip.frames if last is None else last
        if not 0 <= first < last <= clip.frames:
            by_tc = args.get("source_start_tc") or args.get("source_end_tc")  # frames count from the start of the clip, whatever its timecode
            hint = tr("素材の開始タイムコードが、読み込み時に変わっていないか確認してください。") if by_tc else ""
            out.refusal = (
                tr("「{0}」の範囲を外れています。この素材は {1} – {2}、コマ番号では 0〜{3} です（終わりのコマは含みません）。{4}何も実行していません。", clip.name, clip.tc(0), clip.tc(clip.frames), clip.frames, hint)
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
        shown.append(tr("{0}{1} – {2}（{3}）", part, clip.tc(first), clip.tc(last), length_label(last - first, clip.rate)))
    out.rows.update(dict.fromkeys(names))
    out.rows["range"] = (tr("素材の範囲"), "\n".join(shown))
    return lengths


def _track(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    track = f"{args.get('track_type')}{args.get('track_index')}"
    if args.get("action") != "delete" or track not in board.tracks:
        return
    if _locked([track], board, out, tr("トラックを消せません")):
        return
    kind = _split(track)[0]
    if kind != "subtitle" and len([other for other in board.tracks if other.startswith(kind)]) == 1:
        out.refusal = tr("{0} は最後の{1}トラックのため、消せません。何も実行していません。", short(track), tr("映像##kind") if kind == 'video' else tr("音声##kind"))
        return
    out.hit = [row["id"] for row in board.tracks[track] if row["type"] != "transition"]
    if out.hit:
        out.rows["hit"] = (tr("消えるクリップ"), board.places(out.hit))
        out.warnings.append(tr("{0} にある {1} クリップも、トラックと一緒に消えます。", short(track), len(out.hit)))


def speed_refusal(args: dict[str, Any]) -> str:
    if args.get("speed_percent") is not None or args.get("ripple_on_speed"):
        return tr("速度変更は一時停止中です。同時に指定されたほかの変更も含め、何も実行していません。")
    return ""


def _properties(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    out.refusal = speed_refusal(args)
    if out.refusal:
        return
    if args.get("enabled") is not None and args["item_id"] in board.clips and _locked([board.clips[args["item_id"]][0]], board, out, tr("有効と無効を切り替えられません")):
        return
    for name, label in (("fade_in_frames", tr("フェードイン")), ("fade_out_frames", tr("フェードアウト"))):
        if args.get(name) is not None:
            out.send[name] = board.whole(args[name])
            out.rows[name] = (label, board.length(out.send[name]))


def _transition(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    if args.get("item_id") in board.clips and _locked([board.clips[args["item_id"]][0]], board, out, tr("トランジションを付けられません")):
        return
    if args.get("duration_frames") is not None:
        out.send["duration_frames"] = board.whole(args["duration_frames"])
        out.rows["duration_frames"] = (tr("長さ"), board.length(out.send["duration_frames"]))


def _marker(args: dict[str, Any], board: Board, out: Forecast, _: Any) -> None:
    if args.get("target", "timeline") != "timeline":  # counted from the start of the clip, in its own rate
        if args.get("position_tc"):
            out.refusal = tr("position_tc は、タイムラインのマーカーにだけ使えます。何も実行していません。")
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
    out.rows.update({"position_tc": None, "offset_sec": None, "frame": None, "to": (tr("位置"), board.at(board.start + at))})
    if (args.get("duration_frames") or 1) > 1:
        out.rows["duration_frames"] = (tr("長さ"), board.length(args["duration_frames"]))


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
        out.rows["linked"] = (tr("リンクしたクリップ"), tr("{0}\n（{1}）", board.places(out.along), fate))


# -- afterwards --------------------------------------------------------------------------------------


def differences(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What really changed on the open timeline, for people and for the model."""
    if before["id"] != after["id"]:
        return [tr("開いているタイムラインが「{0}」から「{1}」に変わりました", before['name'], after['name'])]
    old, new = Board(before), Board(after)
    out = [tr("消去したトラック: {0}", short(track)) for track in old.tracks if track not in new.tracks]
    out += [tr("増えたトラック: {0}", short(track)) for track in new.tracks if track not in old.tracks]
    out += [tr("消去: {0}", old.place(key)) for key in old.clips if key not in new.clips]
    out += [tr("増えた: {0}", new.place(key)) for key in new.clips if key not in old.clips]
    moved: dict[float, list[str]] = {}
    for key, (track, a) in old.clips.items():
        if key not in new.clips:
            continue
        to, b = new.clips[key]
        start, end = _bounds(a)
        new_start, new_end = _bounds(b)
        shift = round(new_start - start, 3)
        longer = round((new_end - new_start) - (end - start), 3)
        if longer:
            out.append(tr("{0}なった: {1} → {2}", tr("長く##first") if longer > 0 else tr("短く##first"), old.place(key), new.span(b)))
        elif track != to:
            out.append(tr("動いた: {0} → {1} の {2}", old.place(key), short(to), new.at(b['start'])))
        elif shift:
            moved.setdefault(shift, []).append(key)
        elif a.get("enabled") != b.get("enabled"):
            out.append(tr("{0}になった: {1}", tr("有効") if b.get('enabled') else tr("無効"), new.place(key)))
    for shift, keys in moved.items():
        if len(keys) > 3:  # closing a gap moves everything behind it
            tracks = tr("・").join(dict.fromkeys(short(old.clips[key][0]) for key in keys))
            first = min(old.clips[key][1]["start"] for key in keys)
            out.append(tr("動いた: {0} から後ろの {1} クリップ（{2}）が {3} {4}へ", old.at(first), len(keys), tracks, new.length(shift), tr("後ろ") if shift > 0 else tr("前")))
        else:
            out += [tr("動いた: {0} → {1}", old.place(key), new.at(new.clips[key][1]['start'])) for key in keys]
    out += _marker_differences(old, new)
    if (before["start"], before["end"]) != (after["start"], after["end"]):
        out.append(tr("終わりの位置: {0} → {1}", old.at(before['end']), new.at(after['end'])))
    return out[:40] + ([tr("ほか {0} 件", len(out) - 40)] if len(out) > 40 else [])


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
    out = [tr("消去したマーカー: {0}", old.marker(frame)) for frame in along if frame not in places]
    moved: dict[int, list[str]] = {}
    for frame in along:
        if shift := int(places.get(frame, frame)) - int(frame):
            moved.setdefault(shift, []).append(frame)
    for shift, frames in moved.items():
        if len(frames) > 3:
            out.append(tr("動いたマーカー: {0} から後ろの {1} 個が {2} {3}へ", old.at(old.start + int(frames[0])), len(frames), new.length(shift), tr("後ろ") if shift > 0 else tr("前")))
        else:
            out += [tr("動いたマーカー: {0} → {1}", old.marker(frame), new.at(new.start + int(frame) + shift)) for frame in frames]
    return out + [tr("増えたマーカー: {0}", new.marker(frame)) for frame in left]


#: What the errors of UnCheval-DaVinci-MCP-Server mean that come before anything is done. One without a kind comes afterwards.
_SETBACKS = {
    "PermissionError": "サーバーが読み取り専用のため、何も変更していません。",
    "ValueError": "この指定では実行できないため、サーバーが断りました。",
    "ResolveNotFoundError": "指定された対象が、Resolve に見つかりません。",
    "FileNotFoundError": "指定されたファイルが見つかりません。",
    "ResolveConnectionError": "サーバーから Resolve を操作できません。Resolve が起動していて、プロジェクトが開いているかを確かめてください。",
}


def setback(data: Any, found: list[str] | None, reading: bool) -> str:
    """What the card says when the tool server reports a failure. Its own words are English, and written for the model."""
    kind = data.get("error_type") or "" if isinstance(data, dict) and "ok" in data else "?"  # other servers have other ways
    text = tr(_SETBACKS.get(kind, "")) or (tr("サーバーでエラーが起きました。") if kind else "")
    if reading:
        return tr(_SETBACKS.get(kind, "読み取れませんでした。"))
    if found:
        return tr("{0}変わったのは、次の所です。", text or tr("実行しましたが、頼んだとおりになりませんでした。"))
    if found is not None:
        return tr("{0}タイムラインは変わっていません。", text or tr("Resolve がこの操作を受け付けませんでした。"))
    if kind in _SETBACKS:
        return text
    return tr("{0}どうなったかは、Resolve の画面で確かめてください。", text or tr("Resolve が受け付けなかったか、頼んだとおりになりませんでした。"))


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
