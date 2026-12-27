"""The chat tools of the sibling MCP server, acting on the in-memory Resolve.

sibling_tools.json says in our own short words which tools there are and what they take. test_sibling.py
compares the names and arguments with the real server. Only the behaviour that the tests and the demo
need is imitated.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from uncheval.mcp_bridge import ToolInfo
from uncheval.timecode import frames_to_tc, tc_to_frames

from .fake_resolve import Item, Resolve


def _schema(kind: str) -> dict[str, Any]:
    if "|" in kind:
        return {"enum": kind.split("|"), "type": "string"}
    return {"items": {"type": "string"}, "type": "array"} if kind == "strings" else {"type": kind}


def _argument(text: str) -> dict[str, Any]:
    """One that may be left out: "integer=1" has a value of its own then, "integer" has none."""
    kind, given, default = text.partition("=")
    if not given:
        return {"anyOf": [_schema(kind), {"type": "null"}], "default": None}
    return {**_schema(kind), "default": json.loads(default) if kind in ("integer", "number", "boolean") else default}


def _tool(name: str, about: str, args: dict[str, str]) -> ToolInfo:
    """Written out the way MCP servers send it. A name with a question mark may be left out, and a note can follow after " -- "."""
    properties, required, notes = {}, [], []
    for key, text in args.items():
        kind, _, note = text.partition(" -- ")
        plain = key.rstrip("?")
        properties[plain] = _schema(kind) if plain == key else _argument(kind)
        required += [plain] if plain == key else []
        notes += [f"    {plain}: {note}"] if note else []
    return ToolInfo(name, "\n".join([about, *(["", "Args:", *notes] if notes else [])]), {"type": "object", "properties": properties, "required": required})


DEFINITIONS = {name: _tool(name, **row) for name, row in json.loads((Path(__file__).parent / "sibling_tools.json").read_text(encoding="utf-8")).items()}


def sibling_tools(resolve: Resolve) -> dict[str, tuple[ToolInfo, Callable[..., Any]]]:
    def timeline():
        return resolve.open.current

    def items() -> list[Item]:
        return [x for t in timeline().everything for x in t]

    def item(item_id: str) -> Item:
        found = next((x for x in items() if x.uid == item_id), None)
        if found is None:
            raise LookupError(f"Timeline item '{item_id}' not found.")
        return found

    def pool(folder=None, path=()):
        folder = folder or resolve.open.pool.root
        for c in folder.clips:
            yield c, "/".join(("Master", *path))
        for f in folder.folders:
            yield from pool(f, (*path, f.name))

    def material(ref: str):
        for test in (lambda c: c.uid == ref, lambda c: c.name == ref, lambda c: c.name.lower() == ref.lower()):
            found = [c for c, _ in pool() if test(c)]
            if len(found) == 1:
                return found[0]
        raise LookupError(f"Media pool clip '{ref}' not found.")

    def seconds(frames: float) -> float:
        return round(frames / float(timeline().rate.exact), 3)

    def list_clips(bin_path=None, recursive=False, search=None, limit=100):
        rows = [{"clip_id": c.uid, "name": c.name, "bin": b, "fps": float(c.rate), "duration_frames": c.frames} for c, b in pool() if c.timeline is None and (not search or search.casefold() in c.name.casefold())]
        return {"ok": True, "bin_path": bin_path or "Master", "count": len(rows), "clips": rows[:limit]}

    def overview(include_audio=True, include_subtitles=False, include_markers=True):
        t = timeline()
        if t is None:
            return {"ok": False, "error": "No timeline is open."}
        tracks = []
        for kind, group in (("video", t.video), ("audio", t.audio if include_audio else [])):
            for n, track in enumerate(group, 1):
                rows = [
                    {"item_id": x.uid, "name": x.name, "start_frame": x.start, "end_frame": x.end, "start_sec": seconds(x.start - t.first), "duration_sec": seconds(x.end - x.start), "track_type": kind, "track_index": n}
                    for x in track if x.kind == kind
                ]  # fmt: skip
                tracks.append({"track_type": kind, "track_index": n, "name": f"{kind.title()} {n}", "item_count": len(rows), "items": rows})
        return {"ok": True, "timeline_id": t.uid, "name": t.name, "fps": float(t.rate), "start_timecode": t.GetStartTimecode(), "duration_sec": seconds(t.GetEndFrame() - t.first), "tracks": tracks}

    def switch(name):
        found = next((t for t in resolve.open.timelines if t.name == name), None)
        if found is None:
            return {"ok": False, "error": f"Timeline '{name}' not found."}
        resolve.open.current = found
        return {"ok": True, "name": name}

    def delete(item_ids=None, ripple=False, delete_all_gaps=False):
        gone = [item(i) for i in item_ids or []]
        if gone and not timeline().DeleteClips(gone, ripple):
            return {"ok": False}
        if delete_all_gaps and not timeline().DeleteGaps():
            return {"ok": False, "error": "Resolve did not close the gaps and gave no reason. There may be none."}
        return {"ok": True, "deleted_count": len(gone), "ripple": ripple}

    def move(item_id, position_sec=None, start_frame=None, track_index=None, move_linked=True):
        x, where = item(item_id), {}
        if start_frame is not None or position_sec is not None:
            where["startFrame"] = start_frame if start_frame is not None else timeline().first + round(position_sec * float(timeline().rate.exact))
        if track_index is not None:
            where["trackIndex"] = track_index
        moving = [x, *x.GetLinkedItems()] if move_linked else [x]
        shift = where.get("startFrame", x.start) - x.start
        side = 0 if track_index is None else track_index - x.GetTrackTypeAndIndex()[1]
        for y in moving:
            kind, index = y.GetTrackTypeAndIndex()
            if any(z not in moving and z.kind != "transition" and z.end > y.start + shift and z.start < y.end + shift
                   for z in (timeline().GetItemListInTrack(kind, index + side) or [])):
                return {"ok": False, "error": "This would overwrite another clip.", "error_type": "ValueError"}
        return {"ok": x.SetPosition(where, move_linked), "item_id": item_id, "start_frame": x.start}

    def trim(item_id, trim_start_sec=None, trim_end_sec=None, trim_start_frames=None, trim_end_frames=None, update_linked=True):
        """First the beginning, then the end."""
        x, rate = item(item_id), float(timeline().rate.exact)
        a = trim_start_frames if trim_start_frames is not None or trim_start_sec is None else round(trim_start_sec * rate)
        b = trim_end_frames if trim_end_frames is not None or trim_end_sec is None else round(trim_end_sec * rate)
        changing, first = [x, *x.GetLinkedItems()] if update_linked else [x], timeline().first
        for y in changing:
            start, end = y.start + min(a or 0, 0), y.end - min(b or 0, 0)
            if any(z not in changing and z.kind != "transition" and z.end > start and z.start < end for z in timeline()._track_of(y)):
                return {"ok": False, "error": "This would overwrite another clip.", "error_type": "ValueError"}
            rests = y.GetLeftOffset(True), y.GetRightOffset(True)
            if not (a or b) or None in rests or timeline().is_locked(timeline()._track_of(y)) or y.start + (a or 0) >= y.end - (b or 0) or y.start + (a or 0) < first or rests[0] + (a or 0) < -0.001 or rests[1] + (b or 0) < -0.001:
                return {"ok": False, "error": "This trim is not possible. Nothing was changed.", "error_type": "ValueError"}
        done = []
        for y in changing:  # each by the same amount; what gets longer goes first, so that something is always left
            for by, get, put in sorted(((a, y.GetLeftOffset, y.SetLeftOffset), (b, y.GetRightOffset, y.SetRightOffset)), key=lambda z: z[0] or 0):
                if by:
                    done.append(put(round(get(True), 3) + by, False, False))
        return {"ok": all(done), "item_id": item_id}

    def add(clips, track_index=None, position_sec=None, record_frame=None, source_start_frame=None, source_end_frame=None, media_type="all"):
        t, infos = timeline(), []
        at = record_frame if record_frame is not None else None if position_sec is None else t.first + round(position_sec * float(t.rate.exact))
        for n, ref in enumerate(clips):
            given = {"startFrame": source_start_frame, "endFrame": source_end_frame, "trackIndex": track_index, "recordFrame": None if n else at, "mediaType": {"video": 1, "audio": 2}.get(media_type)}
            infos.append({"mediaPoolItem": material(ref), **{k: v for k, v in given.items() if v is not None}})
        if at is not None and (source_start_frame, source_end_frame) == (None, None) and any(material(ref).marks for ref in clips[:-1]) and any(x.end > at for some in (*t.video, *t.audio) for x in some):
            return {"ok": False, "error": "Only Resolve knows how long it gets. Place the clips one at a time.", "error_type": "ValueError"}
        added = resolve.open.pool.AppendToTimeline(infos)
        if None in added:
            return {"ok": False, "error": "type NoneType doesn't define __round__ method"}
        return {"ok": bool(added), "added_count": len(added), "items": [{"item_id": x.uid, "name": x.name, "start_frame": x.start, "end_frame": x.end} for x in added]}

    def track(action, track_type, track_index=None, name=None, audio_sub_type=None):  # noqa: ARG001
        t = timeline()
        if action == "add":
            return {"ok": t.AddTrack(track_type, audio_sub_type or "mono"), "track_index": t.GetTrackCount(track_type)}
        if action == "delete":
            return {"ok": t.DeleteTrack(track_type, track_index)}
        return {"ok": True}

    def delete_clips(clips, confirm=False):
        gone = [material(ref) for ref in clips]
        if not confirm:
            return {"ok": False, "error": "Deletion aborted because confirm is False."}
        return {"ok": resolve.open.pool.DeleteClips(gone), "deleted_count": len(gone), "deleted_clips": [c.name for c in gone]}

    def playhead(timecode=None, offset_sec=None):  # noqa: ARG001 - the app always sends a timecode
        t = timeline()
        if timecode:  # at 59.94i the last two digits number the fields, as in the real one
            t.head = tc_to_frames(timecode, t.rate, t.GetSettings().get("timelineDropFrameTimecode") == "1")
        now = frames_to_tc(getattr(t, "head", t.first), t.rate, t.GetSettings().get("timelineDropFrameTimecode") == "1")
        return {"ok": True, "requested_timecode": timecode, "current_timecode": now}

    def markers(action, offset_sec=None, frame=None, color="Blue", name="", note="", duration_frames=1, **_):
        t = timeline()
        if action == "list":
            return {"ok": True, "markers": [{"frame": f, **m} for f, m in t.markers.items()]}
        at = frame if frame is not None else round((offset_sec or 0) * float(t.rate.exact))
        return {"ok": t.AddMarker(at, color, name, note, duration_frames)} if action == "add" else {"ok": bool(t.markers.pop(at, None))}

    def status():
        p, t = resolve.open, timeline()
        return {"ok": True, "version": resolve.GetVersionString(), "project": {"name": p.name}, "current_timeline": {"name": t.name, "fps": float(t.rate)} if t else None}

    def save():
        resolve.open.saves += 1
        return {"ok": True}

    known: dict[str, Callable[..., Any]] = {
        "resolve_get_status": status, "resolve_save_project": save, "mediapool_list_clips": list_clips, "timeline_get_overview": overview, "timeline_switch": switch,
        "edit_delete_clips": delete, "edit_move_clip": move, "edit_trim_clip": trim, "edit_add_clips": add, "edit_markers": markers, "timeline_manage_track": track,
        "edit_playhead": playhead, "mediapool_delete_clips": delete_clips,
    }  # fmt: skip

    def guarded(name: str) -> Callable[..., Any]:
        def run(**arguments: Any) -> Any:
            if name not in known:
                return {"ok": False, "error": f"{name} is not imitated."}
            try:
                return known[name](**arguments)
            except LookupError as exc:
                return {"ok": False, "error": str(exc), "error_type": "ResolveNotFoundError"}

        return run

    return {name: (info, guarded(name)) for name, info in DEFINITIONS.items()}
