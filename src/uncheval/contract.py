"""What the tools of other programs take, as this app knows them, and whether a connected server agrees.

What the chat says before a change, and what it sends, only holds for tools with exactly these arguments
(changes.py). So the list of a server is compared with this table as soon as it is connected. A tool that
changes something and looks different, or that nobody has written down here, cannot be used then. Tools
that only read stay on: a model gets their arguments from the server itself, and they do no harm.
"""

from __future__ import annotations

from typing import Any

from .config import NEIGHBOUR
from .i18n import tr
from .mcp_bridge import ToolInfo
from .tool_policy import BLOCKED, READ, outdated, risk_of, simplify

#: The tools of UnCheval-DaVinci-MCP-Server 0.2. Each argument with its kind, and "!" when it must be given, or its default.
NEIGHBOURS: dict[str, str] = {
    "resolve_get_status": "",
    "resolve_open_page": "page:color|cut|deliver|edit|fairlight|fusion|media|photo!",
    "resolve_save_project": "",
    "mediapool_list_bins": "",
    "mediapool_list_clips": "bin_path:str, recursive:bool=False, search:str, limit:int=100",
    "mediapool_create_bin": "name:str!, parent_bin_path:str, set_as_current:bool=False",
    "mediapool_import_media": "file_paths:str[]!, bin_path:str",
    "mediapool_move_clips": "clips:str[]!, target_bin_path:str!",
    "mediapool_update_clip": (
        "clip:str!, new_name:str, clip_color:str, clear_clip_color:bool=False, add_flag:str, clear_flag:str, "
        "mark_in_frame:int, mark_out_frame:int, clear_mark_in_out:bool=False, metadata:object"
    ),
    "mediapool_delete_clips": "clips:str[]!, confirm:bool=False",
    "timeline_create": "name:str!, clips:str[], start_timecode:str, fps:num, width:int, height:int, drop_frame:bool=False, scan_type:interlaced|progressive",
    "timeline_switch": "name:str!",
    "timeline_get_overview": "include_audio:bool=True, include_subtitles:bool=False, include_markers:bool=True",
    "timeline_manage_track": "action:add|delete|disable|enable|lock|rename|unlock!, track_type:audio|subtitle|video!, track_index:int, name:str, audio_sub_type:str",
    "edit_add_clips": "clips:str[]!, track_index:int, position_sec:num, record_frame:int, source_start_frame:int, source_end_frame:int, media_type:all|audio|video=all",
    "edit_move_clip": "item_id:str!, position_sec:num, start_frame:int, track_index:int, move_linked:bool=True",
    "edit_trim_clip": "item_id:str!, trim_start_sec:num, trim_end_sec:num, trim_start_frames:int, trim_end_frames:int, update_linked:bool=True",
    "edit_delete_clips": "item_ids:str[], ripple:bool=False, delete_all_gaps:bool=False",
    "edit_clip_properties": (
        "item_id:str!, zoom_x:num, zoom_y:num, pan:num, tilt:num, rotation:num, opacity:num, audio_volume_db:num, audio_pan:num, "
        "speed_percent:num, ripple_on_speed:bool=False, fade_in_frames:int, fade_out_frames:int, enabled:bool, clip_color:str"
    ),
    "edit_add_transition": (
        "item_id:str!, transition_type:str=Cross Dissolve, category:audio|fusion|ofx|simple=simple, position:end|start=end, alignment:center|left|right=center, duration_frames:int"
    ),
    "edit_markers": "action:add|delete|list!, target:clip|mediapool|timeline=timeline, target_id:str, offset_sec:num, frame:int, color:str=Blue, name:str, note:str, duration_frames:int=1",
    "edit_playhead": "timecode:str, offset_sec:num",
    "edit_ripple_delete_silence": "item_id:str!, threshold_db:num=-25.0, min_silence_frames:int, pre_head_frames:int=0, post_tail_frames:int=0, cross_fade_audio:bool=False",
}

#: Of the server that ships with Resolve, everything that can change something. A newer one may take more, as long
#: as it does without: this app sends only these, and in the chat a person reads every one of these calls first.
RESOLVES: dict[str, str] = {
    "run_script": "script:str!, timeout:int",
    "launch_resolve": "",
    "generate_lut": "path:str!, size:int!, transform:str!",
    "update_dctl": "path:str!, content:str!",
    "delete_dctl": "path:str!",
    "delete_lut": "path:str!",
}

_SHORT = {"string": "str", "integer": "int", "number": "num", "boolean": "bool"}


def signature(schema: dict[str, Any]) -> dict[str, str]:
    """The arguments of a tool in the words of the table."""
    plain, raw = simplify(schema), schema.get("properties") or {}
    must = plain.get("required") or []

    def rest(name: str) -> str:
        default = raw[name].get("default") if isinstance(raw[name], dict) else None
        return "!" if name in must else "" if default in (None, "") else f"={default}"

    return {name: _kind(part) + rest(name) for name, part in (plain.get("properties") or {}).items()}


def _kind(part: dict[str, Any]) -> str:
    if "const" in part or "enum" in part:
        return "|".join(sorted(str(v) for v in part.get("enum") or [part["const"]]))
    if either := part.get("anyOf") or part.get("oneOf"):
        return " or ".join(sorted(_kind(p) for p in either))
    kind = str(part.get("type") or "anything")
    return f"{_kind(part.get('items') or {})}[]" if kind == "array" else _SHORT.get(kind, kind)


def written(text: str) -> dict[str, str]:
    """A line of the table, taken apart."""
    return dict(item.split(":", 1) for item in text.split(", ") if item)


def unfit(tools: dict[str, ToolInfo], version: str) -> dict[str, str]:
    """The tools of a connected server that must not be used, with the reason. Those that only read are never among them."""
    reasons = {}
    for name, info in tools.items():
        if name in BLOCKED or risk_of(name, None, info) == READ:
            continue
        there = signature(info.schema)
        if name in RESOLVES:
            wanted = written(RESOLVES[name])
            there = {k: v.split("=")[0] for k, v in there.items() if k in wanted or v.endswith("!")}
        elif name in NEIGHBOURS:
            wanted = written(NEIGHBOURS[name])
        else:
            reasons[name] = tr("このアプリが内容を知らないツールのため、使えません。")
            continue
        if outdated(name, version):
            reasons[name] = tr("つながっている {0} は古い版（{1}）で、リンクしたクリップが予告と違う長さになるため、使えません。サーバーを新しい版にして、つなぎ直してください。", NEIGHBOUR, version)
        elif different := _differences(wanted, there):
            reasons[name] = tr("サーバーの引数が、このアプリの想定と違うため、使えません（{0}）。", different)
    return reasons


def _differences(wanted: dict[str, str], there: dict[str, str]) -> str:
    """In words, or an empty string."""
    found = {
        tr("ない引数"): [name for name in wanted if name not in there],
        tr("知らない引数"): [name for name in there if name not in wanted],
        tr("形や既定値の違う引数"): [name for name in wanted if name in there and wanted[name] != there[name]],
    }
    return tr("。").join(f"{label}: {tr('、').join(names)}" for label, names in found.items() if names)
