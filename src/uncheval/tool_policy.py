"""What a tool may do without asking, how a call is explained, and what the model gets to see.

Risk is decided from a list of known tools. One that is not on the list counts as dangerous, unless
its server says that it only reads. Whether it can be used at all is decided in contract.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

import jsonschema

from .i18n import language, tr, tr_all
from .llm import estimate_tokens
from .mcp_bridge import ToolInfo

READ, VIEW, EDIT, DANGER = "read", "view", "edit", "danger"
RISK_LABELS = {READ: "読み取り", VIEW: "表示の切り替え", EDIT: "変更", DANGER: "取り消しにくい変更"}

#: name -> (risk, Japanese label)
KNOWN: dict[str, tuple[str, str]] = {
    "studio_overview": (READ, "プロジェクトと素材を確認"),
    "studio_read_transcript": (READ, "文字起こしを読む"),
    "studio_look": (READ, "画を確認"),
    "studio_check_timeline": (READ, "タイムラインを確認"),
    "studio_build_timeline": (EDIT, "新しいタイムラインを作成"),
    "resolve_get_status": (READ, "Resolve の状態を確認"),
    "mediapool_list_bins": (READ, "ビンの一覧を確認"),
    "mediapool_list_clips": (READ, "クリップの一覧を確認"),
    "timeline_get_overview": (READ, "タイムラインの中身を確認"),
    "resolve_open_page": (VIEW, "Resolve のページを切り替え"),
    "timeline_switch": (VIEW, "開くタイムラインを切り替え"),
    "edit_playhead": (VIEW, "再生ヘッドを移動"),
    "mediapool_create_bin": (EDIT, "ビンを作成"),
    "mediapool_import_media": (EDIT, "素材を読み込み"),
    "mediapool_move_clips": (EDIT, "素材を別のビンへ移動"),
    "mediapool_update_clip": (EDIT, "素材の情報を変更"),
    "timeline_create": (EDIT, "タイムラインを作成"),
    "timeline_manage_track": (EDIT, "トラックを変更"),
    "edit_add_clips": (EDIT, "クリップを配置"),
    "edit_move_clip": (EDIT, "クリップを移動"),
    "edit_trim_clip": (EDIT, "クリップをトリム"),
    "edit_clip_properties": (EDIT, "クリップの設定を変更"),
    "edit_add_transition": (EDIT, "トランジションを追加"),
    "edit_markers": (EDIT, "マーカーを変更"),
    "edit_delete_clips": (DANGER, "クリップを削除"),
    "edit_ripple_delete_silence": (DANGER, "無音部分を詰めて削除"),
    "mediapool_delete_clips": (DANGER, "メディアプールから素材を削除"),
    "resolve_save_project": (DANGER, "プロジェクトを上書き保存"),
    "run_script": (DANGER, "Resolve でスクリプトを実行"),
    "launch_resolve": (VIEW, "Resolve を起動"),
    "get_resolve_status": (READ, "Resolve の状態を確認"),
    "get_scripting_api": (READ, "スクリプト API を調べる"),
    "search_scripting_api": (READ, "スクリプト API を検索"),
    "get_scripting_docs": (READ, "スクリプトの説明を読む"),
    "get_whats_new": (READ, "更新内容を読む"),
    "list_dctls": (READ, "DCTL の一覧を確認"),
    "list_luts": (READ, "LUT の一覧を確認"),
    "generate_lut": (DANGER, "LUT を書き出し"),
    "update_dctl": (DANGER, "DCTL を書き換え"),
    "delete_dctl": (DANGER, "DCTL を削除"),
    "delete_lut": (DANGER, "LUT を削除"),
}

#: Never offered to a model, whatever the settings say.
BLOCKED = {"run_script_unsafe"}

#: These put a clip somewhere on the open timeline. They run only when the app itself has seen, right before,
#: that the place is free and the frame rates go together (agent.py and changes.py).
PLACING = frozenset({"edit_add_clips", "edit_move_clip"})

#: Asked for in every mode. The last two put clips on a new timeline.
ALWAYS_ASKED = PLACING | {"timeline_create", "studio_build_timeline"}

#: Off unless the user turns them on, with the reason shown in the settings.
OFF_BY_DEFAULT = {
    "timeline_create": "素材の設定を読まずに作るため、fps や走査方式が素材と違うものになりやすいため。代わりに「新しいタイムラインを作成」を使います。",
    "run_script": "任意の処理を実行できるため。必要なときだけ有効にしてください（毎回確認します）。",
    "edit_ripple_delete_silence": "無音の間も編集では意味を持つため。無音の整理は「素材整理」で、確認しながら行えます。",
}

_AT = {"type": "string", "description": "位置。タイムラインのタイムコード（studio_check_timeline の start_tc や end_tc をそのまま使える）"}

#: Arguments that this app adds to a tool and works out itself, so that no model has to turn
#: timecodes into frame counts. They never reach the server (see changes.py).
ADDED: dict[str, dict[str, Any]] = {
    "edit_add_clips": {
        "position_tc": _AT,
        "source_start_tc": {"type": "string", "description": "使い始めの位置。素材のタイムコード。範囲を省けば、イン点〜アウト点（なければ全体）"},
        "source_end_tc": {"type": "string", "description": "使い終わりの位置。素材のタイムコード（このコマは含まない）"},
    },
    "edit_move_clip": {"position_tc": _AT},
    "edit_markers": {"position_tc": _AT},
    "edit_delete_clips": {"with_linked": {"type": "boolean", "default": True, "description": "リンクした音声や映像も一緒に消す"}},
}

#: What a model reads in place of the server's description, where this app does something else. The server
#: overwrites when it moves a clip, leaves linked clips behind when it deletes one, and says so. Everything
#: else a model has to know, it says itself since 0.2.0.
OWN = {
    "edit_move_clip": (
        "クリップを別の位置やトラックへ動かす。リンクした音声や映像も一緒に動く。片方だけなら move_linked を false にする。"
        "行き先が全部空いているときだけ動く。上書きはしない。"
    ),
    "edit_delete_clips": (
        "タイムラインのクリップを消す。リンクした音声や映像も一緒に消える。残すときは with_linked を false にする。"
        "item_ids を省いて delete_all_gaps だけを指定すると、すき間だけを詰める。"
    ),
}

#: What the server wants a model to confirm. A person has approved every one of these calls by then, so
#: the app answers, and nobody has to approve the same thing twice because a model left it out.
SETTLED = {"mediapool_delete_clips": {"confirm": True}}

#: The forecast in changes.py holds for a tool since this version of UnCheval-DaVinci-MCP-Server.
SINCE = {"edit_trim_clip": (0, 2)}

#: Tools whose work shows in the comparison of the timeline before and after. Without a
#: difference they did nothing. For the others, no difference says nothing.
SHOWS = {"edit_add_clips", "edit_move_clip", "edit_trim_clip", "edit_delete_clips", "edit_add_transition", "edit_ripple_delete_silence"}

#: For models with a short context: the tools that ordinary requests need.
COMPACT = {
    "studio_overview", "studio_read_transcript", "studio_look", "studio_check_timeline", "studio_build_timeline",
    "mediapool_list_clips", "timeline_get_overview", "timeline_switch", "edit_add_clips", "edit_move_clip", "edit_trim_clip",
    "edit_delete_clips", "edit_clip_properties", "edit_add_transition", "edit_markers",
}  # fmt: skip


def as_offered(info: ToolInfo) -> ToolInfo:
    """The tool in the form a model gets it."""
    added = ADDED.get(info.name)
    return replace(info, schema={**info.schema, "properties": {**(info.schema.get("properties") or {}), **added}}) if added else info


def outdated(name: str, version: str) -> bool:
    """Whether the connected server still does this in the old way. One that tells no version counts as current."""
    numbers = tuple(int(n) for n in re.findall(r"\d+", version)[:2])
    return bool(numbers) and numbers < SINCE.get(name, ())


def without_added(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in arguments.items() if k not in ADDED.get(name, {})}


def risk_of(name: str, arguments: dict[str, Any] | None = None, info: ToolInfo | None = None) -> str:
    args = arguments or {}
    if name in KNOWN:
        risk = KNOWN[name][0]
        action = str(args.get("action") or "").lower()
        if name == "edit_markers" and action in ("list", "get"):
            return READ
        if name in ("edit_markers", "timeline_manage_track") and re.search(r"delete|remove|clear", action):
            return DANGER
        return risk
    # A server's own hint may make a tool stricter, or mark a tool that only reads.
    if info is not None and info.read_only and not info.destructive:
        return READ
    return DANGER


def needs_approval(name: str, risk: str, mode: str) -> bool:
    if risk == READ:
        return False
    if risk == DANGER or name in ALWAYS_ASKED:
        return True
    return mode == "always" or (mode != "auto" and risk == EDIT)


def label_of(name: str) -> str:
    return tr(KNOWN[name][1]) if name in KNOWN else name


def verb_of(name: str) -> str:
    """What the button that allows the call says: "削除する" instead of "OK"."""
    if name not in KNOWN:
        return tr("実行する")
    if language() != "ja":
        return label_of(name)
    noun = re.split("[をへ]", label_of(name))[-1]
    return {"読み込み": "読み込む", "書き出し": "書き出す", "書き換え": "書き換える"}.get(noun, f"{noun}する")


# -- explaining a call before it runs ----------------------------------------------------------

_ARGUMENTS = {
    "name": "名前", "new_name": "新しい名前", "clips": "対象", "clip": "対象", "item_id": "対象", "item_ids": "対象", "target_id": "対象",
    "bin_path": "ビン", "target_bin_path": "移動先のビン", "parent_bin_path": "親のビン", "file_paths": "ファイル",
    "track_index": "トラック", "track_type": "トラックの種類", "action": "操作", "position_sec": "位置", "offset_sec": "位置", "record_frame": "位置（フレーム）",
    "start_frame": "位置（フレーム）", "source_start_frame": "素材の開始フレーム", "source_end_frame": "素材の終了フレーム", "media_type": "配置するもの",
    "trim_start_sec": "先頭のトリム", "trim_end_sec": "末尾のトリム", "trim_start_frames": "先頭のトリム（フレーム）", "trim_end_frames": "末尾のトリム（フレーム）",
    "ripple": "後ろを詰める", "delete_all_gaps": "すき間もすべて詰める", "move_linked": "リンクしたクリップも動かす", "update_linked": "リンクしたクリップも変える",
    "position_tc": "位置", "source_start_tc": "素材の開始", "source_end_tc": "素材の終わり", "with_linked": "リンクしたクリップも消す", "target": "マーカーを付ける所",
    "audio_pan": "音声のパン", "ripple_on_speed": "後ろを動かす", "drop_frame": "ドロップフレーム", "scan_type": "走査方式", "audio_sub_type": "音声の形式",
    "zoom_x": "ズーム X", "zoom_y": "ズーム Y", "pan": "位置 X", "tilt": "位置 Y", "rotation": "回転", "opacity": "不透明度", "audio_volume_db": "音量",
    "speed_percent": "速度", "fade_in_frames": "フェードイン（フレーム）", "fade_out_frames": "フェードアウト（フレーム）", "enabled": "有効", "clip_color": "クリップの色",
    "transition_type": "種類", "category": "分類", "position": "付ける側", "alignment": "そろえ方", "duration_frames": "長さ（フレーム）",
    "color": "色", "note": "メモ", "frame": "フレーム", "timecode": "タイムコード", "page": "ページ", "script": "スクリプト",
    "threshold_db": "無音とみなす音量", "min_silence_frames": "最短の無音（フレーム）", "start_timecode": "開始タイムコード", "fps": "fps", "width": "幅", "height": "高さ",
}  # fmt: skip
_SECONDS = {"position_sec", "offset_sec", "trim_start_sec", "trim_end_sec"}
_IDS = {"clip", "clips", "item_id", "item_ids", "target_id"}


def item_ids(arguments: dict[str, Any]) -> list[str]:
    """The timeline clips that a call is about."""
    found: list[Any] = []
    for key in ("item_id", "item_ids", "target_id"):
        value = arguments.get(key)
        found += value if isinstance(value, list) else [value]
    return [v for v in found if isinstance(v, str)]


UNNAMED = "ID {0}…（名前が分かりません）"


class NameBook:
    """Remembers what the ids in earlier results stand for, to show names instead of ids."""

    def __init__(self) -> None:
        self.names: dict[str, str] = {}

    def learn(self, data: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(data, list):
            for value in data:
                self.learn(value, depth + 1)
        elif isinstance(data, dict):
            for key in ("item_id", "clip_id", "timeline_id", "id"):
                uid, name = data.get(key), data.get("name") or data.get("clip_name")
                if isinstance(uid, str) and uid and isinstance(name, str):
                    self.names[uid] = self._describe(data, name)
            for value in data.values():
                if isinstance(value, (dict, list)):
                    self.learn(value, depth + 1)

    @staticmethod
    def _describe(data: dict[str, Any], name: str) -> str:
        where = data.get("start_timecode") or data.get("start_tc") or ""
        if not where and isinstance(data.get("start_sec"), (int, float)):
            where = tr("先頭から {0:.2f} 秒", data['start_sec'])
        length = tr("、長さ {0:.2f} 秒", data['duration_sec']) if isinstance(data.get("duration_sec"), (int, float)) and "item_id" in data else ""
        track = tr("、トラック {0}", data['track_index']) if "item_id" in data and data.get("track_index") else ""
        return tr("{0}（{1}{2}{3}）", name, where, length, track) if where and "item_id" in data else name

    def show(self, value: Any) -> str:
        text = str(value)
        return self.names.get(text) or (tr(UNNAMED, text[:8]) if re.fullmatch(r"[0-9a-fA-F-]{16,}", text) else text)


def explain(name: str, arguments: dict[str, Any], book: NameBook) -> dict[str, Any]:
    """Title, readable arguments and warnings for the approval card and the log."""
    rows, warnings = [], []
    for key, value in arguments.items():
        if value is None or value == "" or value == [] or key in SETTLED.get(name, {}):
            continue
        label = tr(_ARGUMENTS.get(key, key))
        if key in _IDS:
            values = value if isinstance(value, list) else [value]
            shown = [book.show(v if not isinstance(v, dict) else v.get("clip_id") or v.get("name") or json.dumps(v, ensure_ascii=False)) for v in values]
            text = "\n".join(shown)
            if any(s == tr(UNNAMED, s[3:11]) for s in shown):
                warnings.append(tr("対象の名前を確認できません。先に一覧を確認するよう、チャットで頼むと安全です。"))
            if len(values) > 1:
                label = tr("{0}（{1} 件）", label, len(values))
        elif isinstance(value, bool):
            text = tr("はい") if value else tr("いいえ")
        elif key in _SECONDS and isinstance(value, (int, float)):
            text = tr("{0:g} 秒", value)
        elif isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False, indent=1)
        else:
            text = str(value)
        # Never shortened: people can only approve what they were able to read. Long ones scroll.
        rows.append({"key": key, "label": label, "value": text})
    if name == "edit_delete_clips" and arguments.get("ripple"):
        warnings.append(tr("この時間が全トラックから切り取られ、後ろがすべて前へ詰まります。"))
    if name == "edit_clip_properties" and arguments.get("ripple_on_speed"):
        warnings.append(tr("速度に合わせて長さが変わり、後ろがすべて動きます。"))
    if name == "edit_markers" and arguments.get("action") == "delete" and not {"frame", "offset_sec", "position_tc"} & arguments.keys():
        color = arguments.get("color") or "Blue"  # the server's own default
        warnings.append(tr("すべてのマーカーを消します。") if color == "All" else tr("色が {0} のマーカーを、すべて消します。", color))
    if name == "resolve_save_project":
        warnings.append(tr("いまの状態で上書き保存します。保存前の状態には戻せません。"))
    if name not in KNOWN:
        warnings.append(tr("このアプリが内容を知らないツールです。何をするツールか確かめてから許可してください。"))
    return {"title": label_of(name), "verb": verb_of(name), "rows": rows, "warnings": list(dict.fromkeys(warnings))}


# -- tool definitions for the model ------------------------------------------------------------


def summary_of(info: ToolInfo) -> tuple[str, str]:
    """The description without the argument list, and the argument list."""
    head, *rest = re.split(r"\n\s*Args:\s*\n", tr(info.description), maxsplit=1)
    return " ".join(head.split()), rest[0] if rest else ""


def definition(info: ToolInfo) -> dict[str, Any]:
    """OpenAI tool definition. Argument notes from the docstring go to the arguments.

    They carry the units (seconds, source frames, timeline frames), without which a model
    can only guess.
    """
    head, tail = summary_of(info)
    notes: dict[str, str] = {}
    if tail:
        block = re.split(r"\n\s*(?:Returns?|Raises|Examples?|Notes?):", tail)[0]
        key = ""
        for line in block.splitlines():
            match = re.match(r"\s*\*{0,2}(\w+)\*{0,2}\s*(?:\([^)]*\))?\s*:\s*(.*)", line)
            if match and match.group(1) in (info.schema.get("properties") or {}):
                key = match.group(1)
                notes[key] = match.group(2).strip()
            elif key and line.strip():
                notes[key] += " " + line.strip()
    schema = simplify(tr_all(info.schema))
    for key, note in notes.items():
        if key in schema.get("properties", {}):
            schema["properties"][key].setdefault("description", note[:300])
    return {"type": "function", "function": {"name": info.name, "description": tr(OWN.get(info.name, "")) or head[:600], "parameters": schema}}


def simplify(schema: dict[str, Any], root: dict[str, Any] | None = None, depth: int = 0) -> dict[str, Any]:
    """Resolve references and "or null" unions, which small models and grammars handle badly."""
    root = root or schema
    if depth > 6 or not isinstance(schema, dict):
        return {}
    if "$ref" in schema:
        target: Any = root
        for part in str(schema["$ref"]).lstrip("#/").split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        merged = simplify(target, root, depth + 1)
        return {**merged, **({"description": schema["description"]} if "description" in schema else {})}
    for union in ("anyOf", "oneOf"):
        if union in schema:
            options = [simplify(o, root, depth + 1) for o in schema[union] if o.get("type") != "null"]
            keep = {k: v for k, v in schema.items() if k in ("description",)}
            if len(options) == 1:
                return {**options[0], **keep}
            return {union: options, **keep}
    out = {k: v for k, v in schema.items() if k in ("type", "description", "enum", "const", "minimum", "maximum", "required", "additionalProperties") and v is not None}
    if isinstance(out.get("type"), list):
        out["type"] = next((t for t in out["type"] if t != "null"), "string")
    if isinstance(out.get("additionalProperties"), dict):
        out["additionalProperties"] = simplify(out["additionalProperties"], root, depth + 1)
    if schema.get("default") not in (None, "", [], {}):
        out["default"] = schema["default"]
    if isinstance(schema.get("properties"), dict):
        out["type"] = "object"
        out["properties"] = {k: simplify(v, root, depth + 1) for k, v in schema["properties"].items()}
    if "items" in schema:
        out["items"] = simplify(schema["items"], root, depth + 1)
    if not out.get("type") and not any(k in out for k in ("enum", "const")) and depth == 0:
        out["type"] = "object"
    if out.get("type") == "object" and depth == 0:
        out.setdefault("properties", {})
    return out


def read_arguments(raw: str, schema: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Arguments of a call, or the reason why it must not run.

    Broken JSON used to run as "no arguments", which turns "delete these" into "delete".
    """
    try:
        value = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None, tr("引数の JSON が途中で切れているか、壊れています。何も実行していません。正しい JSON で、もう一度呼び出してください。")
    if isinstance(value, str):  # some models encode the arguments twice
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, dict):
        return None, tr("引数はオブジェクトで渡してください。何も実行していません。")
    clean = simplify(schema)
    properties = clean.get("properties", {})
    value = {k: _coerce(v, properties.get(k, {})) for k, v in value.items()}
    # An explicit null means "not given" for optional arguments.
    value = {k: v for k, v in value.items() if v is not None or k in clean.get("required", [])}
    unknown = [k for k in value if properties and k not in properties]
    if unknown:
        return None, tr("存在しない引数です: {0}。使える引数: {1}。何も実行していません。", ', '.join(unknown), ', '.join(properties))
    try:
        jsonschema.validate(value, clean)
    except jsonschema.ValidationError as exc:
        where = ".".join(str(p) for p in exc.absolute_path)
        return None, tr("引数が正しくありません{0}: {1}。何も実行していません。", tr("（{0}）", where) if where else '', exc.message[:200])
    except jsonschema.SchemaError:
        pass
    return value, ""


def _coerce(value: Any, schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    if isinstance(value, str):
        text = value.strip()
        if kind == "integer" and re.fullmatch(r"-?\d+", text):
            return int(text)
        if kind == "number" and re.fullmatch(r"-?\d+(\.\d+)?", text):
            return float(text)
        if kind == "boolean" and text.lower() in ("true", "false"):
            return text.lower() == "true"
        if kind == "array":
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            return parsed if isinstance(parsed, list) else [value]
    if kind == "integer" and isinstance(value, float) and value.is_integer():
        return int(value)
    if kind == "array" and isinstance(value, (int, float, dict)):
        return [value]
    return value


# -- results for the model ---------------------------------------------------------------------


#: How to get at the rest when a result did not fit.
REST = {
    "timeline_get_overview": "入り切らなかったクリップは、studio_check_timeline の from_tc で位置を指定すると読めます。",
    "mediapool_list_clips": "入り切らなかった素材は、search で名前を絞ると読めます。",
    "studio_overview": "入り切らなかった素材は、search で名前を絞ると読めます。",
}


def compact(data: Any, limit: int, rest: str = "") -> str:
    """A result within `limit` tokens that is still valid JSON and says what was left out."""
    data = _tidy(data)
    for longest, text in ((None, None), (None, 600), (80, 300), (40, 200), (20, 160), (10, 120), (5, 80), (2, 60), (1, 40)):
        value = _shorten(data, longest, text)
        if rest and isinstance(value, dict) and value != data:
            value["note"] = rest
        out = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if estimate_tokens(out) <= limit:
            return out
    return json.dumps({"note": tr("結果が大きすぎるため省略しました。範囲や件数を絞って、もう一度確認してください。")}, ensure_ascii=False)


def _tidy(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _tidy(v) for k, v in value.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_tidy(v) for v in value]
    if isinstance(value, float):
        return round(value, 3)
    return value


def _shorten(value: Any, longest: int | None, text: int | None) -> Any:
    if isinstance(value, dict):
        return {k: _shorten(v, longest, text) for k, v in value.items()}
    if isinstance(value, list):
        if longest is not None and len(value) > longest:
            head = [_shorten(v, longest, text) for v in value[:longest]]
            return [*head, tr("…ほか {0} 件を省略（全 {1} 件）", len(value) - longest, len(value))]
        return [_shorten(v, longest, text) for v in value]
    if isinstance(value, str) and text is not None and len(value) > text and not value.startswith(("…ほか", "… and ")):
        return tr("{0}…（全 {1} 文字のうち {2} 文字）", value[:text], len(value), text)
    return value
