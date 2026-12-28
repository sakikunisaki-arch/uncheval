"""The app's own tools for the chat: the same reading, building and measuring as the guided
work, in a form that a small model can call. Lines are numbers, so nothing needs computing.
"""

from __future__ import annotations

import re
from typing import Any

from . import builder, digest
from .changes import unfit
from .hearing import Hearing, HearingError, usual_speech
from .i18n import tr
from .llm import estimate_tokens
from .mcp_bridge import ScriptFailure, ToolInfo, ToolResult
from .resolve_api import Clip, ResolveApi
from .timecode import Format, frames_to_tc, length_label, read_tc
from .transcript import Line, build_lines, line_for_chat, lines_without_transcript


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> ToolInfo:
    return ToolInfo(name, description, {"type": "object", "properties": properties, "required": required}, read_only=name != "studio_build_timeline")


_CLIP = {"type": "string", "description": "studio_overview が返す clip_id"}

TOOLS: dict[str, ToolInfo] = {
    t.name: t
    for t in (
        _tool(
            "studio_overview",
            "開いているプロジェクト、タイムラインの一覧、素材の一覧（名前、clip_id、fps、解像度、長さ）を返す。作業の最初に使う。",
            {"search": {"type": "string", "description": "素材名の一部で絞り込む"}},
            [],
        ),
        _tool(
            "studio_read_transcript",
            "素材の文字起こしを「行番号|start_tc|end_tc|長さ|発話」で返す。初めての素材は、書き起こしに数分かかる。行番号は studio_look と studio_build_timeline で使う。",
            {
                "clip_id": _CLIP,
                "from_line": {"type": "integer", "minimum": 1, "description": "読み始める行。省略すると1。続きがあるときは note で知らせる"},
                "count": {"type": "integer", "minimum": 1, "description": "行数。省略すると、一度に返せるだけ返す"},
                "search": {"type": "string", "description": "この言葉を含む行だけを返す"},
            },
            ["clip_id"],
        ),
        _tool(
            "studio_look",
            "素材の静止画を取り出して、画面に表示する。画像を読めるモデルなら内容も見える。",
            {"clip_id": _CLIP, "lines": {"type": "array", "items": {"type": "integer"}, "description": "見たい行番号（6つまで）"}},
            ["clip_id", "lines"],
        ),
        _tool(
            "studio_build_timeline",
            "素材の範囲を順に並べて、新しいタイムラインを作る。fps・解像度・走査方式は素材に合わせる。既存のタイムラインは変えない。作成後に数値を照合して返す。",
            {
                "clip_id": _CLIP,
                "name": {"type": "string", "description": "新しいタイムラインの名前"},
                "cuts": {
                    "type": "array",
                    "description": "並べる順。発話は行番号を優先（前後に短い間が付く）。厳密な位置は、ツールが返した素材のタイムコードをそのまま使う（間は付かない）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from_line": {"type": "integer"},
                            "to_line": {"type": "integer"},
                            "start_tc": {"type": "string"},
                            "end_tc": {"type": "string"},
                        },
                    },
                },
                "length_seconds": {"type": "number", "description": "全体の長さを、発話の前後の間で合わせたいときの秒数"},
            },
            ["clip_id", "name", "cuts"],
        ),
        _tool(
            "studio_check_timeline",
            "タイムラインの設定、クリップ（item_id、名前、開始・終了タイムコード）、トランジション数を返す。",
            {
                "name": {"type": "string", "description": "タイムライン名。省略すると、開いているもの"},
                "from_tc": {"type": "string", "description": "この位置より後ろのクリップだけを返す。続きがあるときは note で知らせる"},
            },
            [],
        ),
    )
}


#: Room for everything around the rows: names, format, the note on how to go on.
ENVELOPE = 200


class StudioTools:
    def __init__(self, api: ResolveApi, hearing: Hearing) -> None:
        self.api, self.hearing = api, hearing
        self._lines: dict[tuple[str, str], tuple[Clip, list[Line]]] = {}

    async def call(self, name: str, args: dict[str, Any], room: int = 4000) -> ToolResult:
        """`room` is what the model can take in, in tokens. What does not fit is announced, with the way to go on."""
        try:
            return await getattr(self, f"_{name.removeprefix('studio_')}")(args, room - ENVELOPE)
        except ScriptFailure as exc:
            return ToolResult(False, error=str(exc), uncertain=exc.uncertain)
        except builder.BuildError as exc:
            left = tr(" 作りかけのタイムライン「{0}」が残っています。", exc.timeline['name']) if exc.timeline else ""
            return ToolResult(False, error=f"{exc}{left}", uncertain=exc.uncertain)
        except ValueError as exc:
            return ToolResult(False, error=str(exc))

    async def explain(self, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """What a build would change, for the approval card. None for the reading tools."""
        if name != "studio_build_timeline":
            return None
        try:
            project_id, clip, cuts, fmt, options = await self._build_input(args)
            names = [t["name"] for t in (await self.api.timelines(project_id))["timelines"]]
        except (ScriptFailure, ValueError) as exc:
            return {"errors": [str(exc)], "rows": [], "warnings": [], "keeps": []}
        shown = builder.preview(cuts, clip, fmt, options, names)
        rows = [{"label": c["label"], "value": c["value"]} for c in shown["changes"]]
        listing = [tr("{0}. {1} – {2}（{3}）{4}", n, clip.tc(c.start), clip.tc(c.end), length_label(c.length, clip.rate), c.text[:40]) for n, c in enumerate(cuts, 1)]
        rows.append({"label": tr("カット"), "value": "\n".join(listing)})
        return {"errors": shown["errors"], "rows": rows, "warnings": shown["warnings"], "keeps": shown["keeps"]}

    # -- tools ---------------------------------------------------------------------------------

    async def _overview(self, args: dict[str, Any], _: int) -> ToolResult:
        project_id = await self.api.project_id()
        pulse = self.api.pulse or {}
        clips = await self.api.clips(project_id, query=str(args.get("search") or ""), limit=60)
        timelines = await self.api.timelines(project_id)
        now = pulse.get("timeline")
        return ToolResult(
            True,
            {
                "project": pulse["project"]["name"],
                "project_format": (pulse["project"]["format"] or {}).get("label"),
                "open_timeline": now and now["name"],
                "timelines": [{"name": t["name"], "timeline_id": t["id"], "format": (t["format"] or {}).get("label"), "length": t.get("length")} for t in timelines["timelines"]],
                "clips": [
                    {"clip_id": c["id"], "name": c["name"], "format": (c.get("format") or {}).get("label"), "start_tc": c.get("start_tc"), "end_tc": c.get("end_tc"), "bin": "/".join(c["folder"])}
                    for c in clips["clips"]
                ],
                "clip_count": clips["total"],
                "note": tr("素材は全 {0} 本のうち {1} 本です。search で名前を絞ると、残りも読めます。", clips['total'], len(clips['clips'])) if clips["total"] > len(clips["clips"]) else "",
            },
        )

    async def _material(self, clip_id: str, *, listen: bool = False) -> tuple[str, Clip, list[Line]]:
        """The clip and its lines. `listen`: write down what is said, which takes minutes, unless that was done before."""
        project_id = await self.api.project_id()
        key = (project_id, clip_id)
        if key not in self._lines:
            clip = await self.api.clip(project_id, clip_id)
            heard = self.hearing.known_in_any(clip.path)
            if not heard and listen and clip.has_sound:
                heard = await self.hearing.listen(clip.path, speech=usual_speech())
            if not heard or not heard.segments or (heard.seconds and abs(heard.seconds - clip.frames / clip.rate.exact) > 1):
                return project_id, clip, lines_without_transcript(clip)  # not kept: a transcript may be made during the conversation
            lines = build_lines(clip, heard.segments)
            if len(self._lines) > 12:
                self._lines.pop(next(iter(self._lines)))
            self._lines[key] = (clip, lines)
        clip, lines = self._lines[key]
        return project_id, clip, lines

    async def _read_transcript(self, args: dict[str, Any], room: int) -> ToolResult:
        why = tr("聞き取れる発話がない")
        try:
            project_id, clip, lines = await self._material(args["clip_id"], listen=True)
        except HearingError as exc:
            why = str(exc)
            project_id, clip, lines = await self._material(args["clip_id"])
        if (project_id, args["clip_id"]) not in self._lines:
            return ToolResult(False, error=tr("この素材には文字起こしがありません（{0}）。studio_look に行番号（1〜{1}。素材を同じ長さに区切ったもの）を渡すと、画を見て選べます。", why.removesuffix(tr("。##end")), len(lines)))
        search = str(args.get("search") or "").strip()
        first, count = int(args.get("from_line") or 1), int(args.get("count") or len(lines))
        rows = [line for line in lines[first - 1 :] if search in line.text]
        note = "" if clip.tc_known else tr("この素材の開始タイムコードを読み取れないため、時刻は不明です。タイムコードを推測せず、studio_build_timeline に行番号で指定してください。")
        texts = [line_for_chat(line, clip) for line in rows[:count]]
        texts = texts[: _fitting(texts, room - estimate_tokens(note))]
        if len(texts) < len(rows):
            note += tr("続きは from_line={0} で読めます。", rows[len(texts)].n)
            if not search and count >= len(rows) > 3 * len(texts):  # more than a conversation can hold
                note += tr(" 長い素材のため、読み進めると前の部分を忘れます。全体から選ぶ作業なら、「ダイジェスト」か「素材整理」のタブを使うよう、ユーザーに勧めてください。")
        elif not rows:
            note += tr("{0}{1}行はありません（全 {2} 行）。", tr("{0} 行目から後ろに、", first) if first > 1 else '', tr("「{0}」を含む", search) if search else '', len(lines))
        return ToolResult(True, {"clip": clip.name, "lines": "\n".join(texts), "total_lines": len(lines), "note": note.strip()})

    async def _look(self, args: dict[str, Any], _: int) -> ToolResult:
        project_id, clip, lines = await self._material(args["clip_id"])
        wanted = [lines[n - 1] for n in args["lines"][:6] if 1 <= n <= len(lines)]
        if not wanted:
            raise ValueError(tr("行番号は 1〜{0} で指定してください。", len(lines)))
        middles = {line.n: (line.start + line.end) // 2 for line in wanted}
        frames = await self.api.frames(project_id, clip, list(middles.values()), 448)
        images = [{"mime": "image/jpeg", "data": frames[f], "label": tr("{0} 行目 {1}", n, clip.tc(f))} for n, f in middles.items() if f in frames]
        return ToolResult(True, {"pictures": [i["label"] for i in images]}, images=images)

    async def _build_input(self, args: dict[str, Any]) -> tuple[str, Clip, list[digest.Cut], Format, builder.Options]:
        project_id, clip, lines = await self._material(args["clip_id"])
        if clip.format is None:
            raise ValueError(tr("映像のない素材です。"))
        cuts: list[digest.Cut] = []
        for n, row in enumerate(args["cuts"], 1):
            if row.get("start_tc") or row.get("end_tc"):
                start = clip.offset(row.get("start_tc") or "")
                end = clip.offset(row.get("end_tc") or "")
                if not 0 <= start < end <= clip.frames:
                    raise ValueError(tr("{0} 番目のカットが素材の範囲（{1}〜{2}）を外れています。", n, clip.tc(0), clip.tc(clip.frames)) + tr("素材の開始タイムコードが、読み込み時に変わっていないか確認してください。"))
                cuts.append(digest.Cut(f"c{n}", "picture", "", "", "", 0, 0, start, end, start, end, start, end, locked=True))
                continue
            first = int(row.get("from_line") or 0)
            last = int(row.get("to_line") or first)
            if not 1 <= first <= last <= len(lines):
                raise ValueError(tr("{0} 番目のカットの行番号が正しくありません（1〜{1}）。", n, len(lines)))
            candidate = digest.speech_candidate(n, lines, first, last, "", 3, "", clip)
            if candidate is None:
                line = lines[first - 1]
                candidate = digest.picture_candidate(n, line, (line.start + line.end) // 2, clip, score=3, reason="")
            cuts.append(digest.new_cut(cuts, candidate, clip))
        fmt = clip.format
        if problem := unfit(clip, fmt):  # an odd rate, whose nearest standard is on the other side
            raise ValueError(problem)
        if args.get("length_seconds"):
            missing = digest.fit(cuts, digest.target_frames(float(args["length_seconds"]), fmt, clip), clip)
            if missing:
                have = sum(c.length for c in cuts)
                raise ValueError(tr("選んだカットでは {0:g} 秒に合いません（調整しても {1}）。カットを{2}ください。", args['length_seconds'], length_label(have, clip.rate), tr("足して") if missing > 0 else tr("減らして")))
        start_tc = "01:00:00;00" if fmt.drop else "01:00:00:00"
        options = builder.Options(re.sub(r'[\\/:*?"<>|]', "_", str(args["name"])).strip()[:120], start_tc, "auto", digest.fades(fmt.rate)["crossfade_frames"])
        return project_id, clip, cuts, fmt, options

    async def _build_timeline(self, args: dict[str, Any], _: int) -> ToolResult:
        project_id, clip, cuts, fmt, options = await self._build_input(args)
        names = [t["name"] for t in (await self.api.timelines(project_id))["timelines"]]
        shown = builder.preview(cuts, clip, fmt, options, names)
        if shown["errors"]:
            raise ValueError(" ".join(shown["errors"]))
        report = await builder.build(self.api, project_id, clip, cuts, fmt, options, lambda _: None)
        bad = [tr("{0}: 予定 {1} / 実際 {2}", c['label'], c['expected'], c['actual']) for c in report["checks"] if not c["ok"]] + [tr("{0} 番目: {1}", c['n'], c['problem']) for c in report["cuts"] if not c["ok"]]
        data = {
            "timeline": report["timeline"]["name"],
            "format": report["timeline"]["format"],
            "verified": report["ok"],
            "checks": [f"{c['label']}: {c['actual']}" for c in report["checks"]],
            "differences": bad,
            "report": report,
        }
        return ToolResult(True, data)

    async def _check_timeline(self, args: dict[str, Any], room: int) -> ToolResult:
        project_id = await self.api.project_id()
        timeline_id = None
        if args.get("name"):
            rows = (await self.api.timelines(project_id))["timelines"]
            match = next((t for t in rows if t["name"] == args["name"]), None)
            if match is None:
                raise ValueError(tr("「{0}」というタイムラインはありません。あるもの: {1}", args['name'], tr("、").join(t['name'] for t in rows)))
            timeline_id = match["id"]
        raw = await self.api.timeline_items(project_id, timeline_id)
        fmt = Format.from_dict(raw["format"]) if raw["format"] else None
        unit = 2 if fmt and fmt.interlaced else 1

        def place(frame: float) -> str | int:
            return frames_to_tc(round(frame) // unit, fmt.rate, fmt.drop) if fmt else round(frame)

        given = str(args.get("from_tc") or "").strip()
        if given and not fmt:
            raise ValueError(tr("このタイムラインの fps を判別できないため、from_tc は使えません。省略して読んでください。"))
        since = read_tc(given, fmt.rate, fmt.drop) * unit if given else -1
        subtitles = sum(len(track["rows"]) for name, track in raw["items"].items() if name.startswith("subtitle"))
        listed_tracks = {name: track["rows"] for name, track in raw["items"].items() if not name.startswith("subtitle")}
        # Not listed as clips, so they are counted: otherwise a model says that there are none. Unknown when only a part was read.
        transitions = None if raw["truncated"] else {name: sum(r["type"] == "transition" for r in items) for name, items in listed_tracks.items()}
        # In the order of time over all tracks, so that a part that is cut off is a part of the time.
        rows = sorted(
            ((name, r) for name, items in listed_tracks.items() for r in items if r["type"] != "transition" and r["end"] > since),
            key=lambda row: row[1]["start"],
        )
        listed = [
            (name, {"item_id": r["id"], "name": r["name"], "start_tc": place(r["start"]), "end_tc": place(r["end"]), **({} if r.get("enabled", True) else {"enabled": False})})
            for name, r in rows
        ]
        shown = _fitting([row for _, row in listed], room - estimate_tokens(transitions))
        tracks: dict[str, list[dict[str, Any]]] = {name: [] for name in listed_tracks}
        for name, row in listed[:shown]:
            tracks[name].append(row)
        notes = []
        if shown < len(rows):
            following = rows[shown][1]["start"]
            goes_on = fmt and following // unit > since // unit  # else the same page would come again
            notes.append(tr("続きは from_tc={0} で読めます。", place(following)) if goes_on else tr("ここに重なるクリップが多く、一部だけを返しています。"))
        elif not rows:
            notes.append(tr("{0}クリップはありません。", tr("この位置より後ろに") if given else ''))
        if subtitles:
            notes.append(tr("ほかに、字幕トラックに字幕が {0} 個あります（timeline_get_overview の include_subtitles で読めます）。", subtitles))
        if locked := [name for name, track in raw["items"].items() if track.get("locked")]:
            notes.append(tr("ロックされているトラック: {0}（変更できません）。", tr("、").join(locked)))
        if raw["truncated"]:
            notes.append(tr("クリップが多く、Resolve から読み取れたのは途中までです。"))
        return ToolResult(
            True,
            {"name": raw["name"], "timeline_id": raw["id"], "format": fmt.label if fmt else None, "length": raw.get("length"), "transitions": transitions, "tracks": tracks, "note": " ".join(notes)},
        )


def _fitting(rows: list[Any], room: int) -> int:
    """How many of the rows fit into `room` tokens. At least one, so that reading always goes on."""
    for n, row in enumerate(rows):
        room -= estimate_tokens(row)
        if room < 0:
            return max(n, 1)
    return len(rows)
