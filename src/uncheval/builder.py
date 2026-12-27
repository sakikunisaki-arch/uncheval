"""Creates one new timeline from a list of cuts and then measures what Resolve really made.

Order of work: photograph the project, create an empty timeline in the wanted format, check
that Resolve made that format, place the cuts, join the sound, read everything back. A
timeline that existed before is never opened for writing.

Or, with build_from_xml, Resolve reads the cuts from a file, and the same comparison follows.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import resolve_scripts as scripts
from .mcp_bridge import ScriptFailure
from .resolve_api import Clip, ResolveApi, describe_timeline, stand_in_name
from .timecode import Format, Rate, frames_to_tc, length_label, seconds_to_frames, tc_to_frames

BATCH = 40
TRACKS = {"mono": "モノ", "stereo": "ステレオ"}
#: Pauses before each look for a leftover. A timeout restarts the connection, which takes a moment.
LOOK_AGAIN = (0, 2, 3, 5, 8)
Progress = Callable[[str], None]


class Span(Protocol):
    start: int
    end: int


@dataclass
class Place:
    """Where a cut lands. `record` and `counts` are in Resolve's units (fields when interlaced)."""

    record: int
    counts: int
    tc_in: str
    tc_out: str


@dataclass
class Options:
    name: str
    start_tc: str = "01:00:00:00"
    audio: str = "auto"  # auto / keep / stereo
    crossfade_seconds: float = 0.0
    fade_out_seconds: float = 0.0
    marks: list[dict[str, Any]] = field(default_factory=list)  # one entry per cut, see BUILD_MARK


class BuildError(Exception):
    """The build stopped. `timeline` says what was already created, so it can be removed.

    `uncertain` as in ScriptFailure: the last change was sent, and nobody knows whether it happened.
    """

    def __init__(self, message: str, timeline: dict[str, str] | None = None, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.timeline, self.uncertain = timeline, uncertain


def lay_out(cuts: list[Any], clip: Clip, fmt: Format, start_tc: str) -> list[Place]:
    """Edit points on whole frames of the timeline.

    With another frame rate than the clip's, a cut hardly ever ends on a whole frame. It is made
    shorter and not longer, because one frame of the next shot at the end of a cut would be seen.
    """
    unit = 2 if fmt.interlaced else 1
    scale = fmt.rate.exact / clip.rate.exact
    at = tc_to_frames(start_tc, fmt.rate, fmt.drop)
    out = []
    for cut in cuts:
        end = at + max(1, math.floor((cut.end - cut.start) * scale))
        out.append(Place(at * unit, (end - at) * unit, frames_to_tc(at, fmt.rate, fmt.drop), frames_to_tc(end, fmt.rate, fmt.drop)))
        at = end
    return out


def audio_plan(clip: Clip, choice: str) -> tuple[list[str], bool]:
    """Track layout for the new timeline, and whether two mono channels become one stereo track."""
    tracks = clip.to_dict()["audio_tracks"]
    if not tracks:
        return [], False
    pair = len(tracks) >= 2 and tracks[0] == tracks[1] == "mono"
    merge = pair and (choice == "stereo" or (choice == "auto" and len(tracks) == 2))
    return (["stereo"], True) if merge else (tracks, False)


def even_frames(seconds: float, rate: Rate) -> int:
    """Crossfades sit centred on the cut, so their length has to be even."""
    frames = seconds_to_frames(seconds, rate)
    return frames + frames % 2


def refusal(clip: Clip, fmt: Format) -> str:
    """Why this timeline cannot be made from this clip, or an empty string."""
    if clip.runs_in(fmt.rate):
        return ""
    return (
        f"{clip.rate.label} fps の素材から、{fmt.rate.label} fps のタイムラインは作成できません。Resolve が素材の違う場所を置いたり、応答しなくなったりする組み合わせです。"
        f"{clip.usual_rates} fps から選んでください。"
    )


def preview(cuts: list[Any], clip: Clip, fmt: Format, options: Options, existing: list[str], channels: list[int] | None = None) -> dict[str, Any]:
    """What a build would change and what it leaves alone, before anything happens. `channels`: it goes through an XML with these."""
    errors, warnings = [], []
    if not cuts:
        errors.append("配置するカットがありません。")
    if not options.name.strip():
        errors.append("タイムラインの名前を入力してください。")
    elif options.name in existing:
        errors.append(f"「{options.name}」という名前のタイムラインが、すでにあります。")
    try:
        tc_to_frames(options.start_tc, fmt.rate, fmt.drop)
    except ValueError as exc:
        errors.append(str(exc))
        return {"errors": errors, "warnings": warnings, "changes": [], "keeps": []}
    if any(c.start < 0 or c.end > clip.frames or c.end <= c.start for c in cuts):
        errors.append("素材の範囲を外れたカットがあります。")
    if reason := refusal(clip, fmt):
        errors.append(reason)

    source = clip.format
    if source is None:
        warnings.append("映像のない素材です。")
    else:
        if fmt.rate != clip.rate and not reason:
            warnings.append(f"素材は {clip.rate.label} fps、タイムラインは {fmt.rate.label} fps です。動きが不自然になることがあります。端数の出るカットは、前後のコマが混ざらないよう1フレームほど短くします。")
        if source.interlaced != fmt.interlaced:
            words = ("インターレース", "プログレッシブ")
            warnings.append(f"素材は{words[not source.interlaced]}、タイムラインは{words[not fmt.interlaced]}です。")
        if (source.width, source.height) != (fmt.width, fmt.height):
            change = "縮小" if source.width >= fmt.width and source.height >= fmt.height else "拡大"
            if (source.width > source.height) != (fmt.width > fmt.height):
                change = "上下または左右に余白を付けて"
            warnings.append(f"素材 {source.width}×{source.height} を、{fmt.width}×{fmt.height} に{change}表示します。")

    tracks, merge = audio_plan(clip, options.audio)
    placed = lay_out(cuts, clip, fmt, options.start_tc) if cuts else []
    total = sum(p.counts for p in placed) // (2 if fmt.interlaced else 1)
    fade = even_frames(options.crossfade_seconds, fmt.rate)
    changes = [
        {"label": "新しいタイムライン", "value": options.name},
        {"label": "設定", "value": f"{fmt.label}、開始 {frames_to_tc(tc_to_frames(options.start_tc, fmt.rate, fmt.drop), fmt.rate, fmt.drop)}"},
        {"label": "映像", "value": f"V1 に {len(cuts)} カット、合計 {length_label(total, fmt.rate)}"},
    ]
    if channels is not None:
        if channels:
            changes.append({"label": "音声", "value": f"{_names(channels)} を、チャンネルごとに1トラック"})
        changes.append({"label": "入らないもの", "value": "音のクロスフェードとフェードアウト、色分け、マーカー"})
    elif tracks:
        sound = "CH1・2 をステレオ1本にまとめる" if merge else f"素材のまま（{'、'.join(TRACKS.get(t, t) for t in tracks)}）"
        changes.append({"label": "音声", "value": sound})
        if fade and len(cuts) > 1:
            changes.append({"label": "音のつなぎ", "value": f"編集点ごとに {fade} フレームのクロスフェード"})
            half = even_frames(options.crossfade_seconds, clip.rate) // 2
            short = [i for i, (a, b) in enumerate(zip(cuts, cuts[1:], strict=False), 1) if a.end + half > clip.frames or b.start < half]
            if short:
                warnings.append(f"素材の端に近いため、クロスフェードを付けられないつなぎがあります（{'、'.join(map(str, short))} 番目の後）。")
        if options.fade_out_seconds > 0 and placed:
            out = min(seconds_to_frames(options.fade_out_seconds, fmt.rate), placed[-1].counts // (2 if fmt.interlaced else 1))
            changes.append({"label": "末尾", "value": f"音声を {out} フレームでフェードアウト"})
    if options.marks:
        off = sum(1 for m in options.marks if m.get("disable"))
        dropped = f"外す候補 {off} か所は無効クリップにして、" if off else ""
        changes.append({"label": "目印", "value": f"段階ごとに色分けし、{dropped}理由をマーカーに書く"})
    changes.append({"label": "保存", "value": "ライブ保存が有効だと自動保存されます。無効のときは、残すなら Resolve で保存してください"})
    keeps = [
        f"既存のタイムライン {len(existing)} 本",
        "素材のクリップとファイル",
        "プロジェクトの設定（作成中に Resolve が変えた値は元に戻します。そのために、空のタイムラインを仮に作って、すぐ消すことがあります）",
    ]
    return {"errors": errors, "warnings": warnings, "changes": changes, "keeps": keeps}


def _names(channels: list[int]) -> str:
    return "、".join(f"CH{n}" for n in channels)


async def build(
    api: ResolveApi, project_id: str, clip: Clip, cuts: list[Any], fmt: Format, options: Options, progress: Progress, created: Callable[[dict[str, str]], None] = lambda timeline: None
) -> dict[str, Any]:
    """Create, fill, join and measure. Raises BuildError or ScriptFailure.

    `created` hears about the new timeline as soon as it exists, so that it is on record even
    when this app does not live to see the end.
    """
    if api.writing.locked():
        progress("ほかの変更が終わるのを待っています")
    async with api.writing:
        return await _build(api, project_id, clip, cuts, fmt, options, progress, created)


async def build_from_xml(
    api: ResolveApi, project_id: str, clip: Clip, cuts: list[Any], fmt: Format, options: Options, write: Callable[[Format], str], channels: list[int],
    progress: Progress, created: Callable[[dict[str, str]], None] = lambda timeline: None,
) -> dict[str, Any]:  # fmt: skip
    """Let Resolve read the cuts from an XML and measure what became of them. Raises like build().

    `write` makes the file for a given format, with an audio track for each of the `channels`.
    """
    if api.writing.locked():
        progress("ほかの変更が終わるのを待っています")
    async with api.writing:
        if reason := refusal(clip, fmt):
            raise BuildError(reason)
        before, made, timeline = await _create(
            api, project_id, fmt, options, progress, created, "XML を Resolve に読み込ませています", "XML を読み込んだ所で止まっています。",
            api.import_timeline(project_id, options.name, fmt, write, clip.id),
        )  # fmt: skip
        try:
            if channels:
                progress("音声のチャンネルをつないでいます")
                await api.write(scripts.BUILD_CONNECT, project_id=project_id, timeline_id=made["id"], name=made["name"], channels=channels)
            progress("できあがりを測って確かめています")
            placed = lay_out(cuts, clip, fmt, options.start_tc)
            report = await measure(api, project_id, made["id"], clip, cuts, placed, fmt, before=before)
            sounds = await api.run(scripts.SOUND_SOURCES, project_id=project_id, timeline_id=made["id"])
        except ScriptFailure as exc:
            raise BuildError(str(exc), timeline, uncertain=exc.uncertain) from exc
        clips = [track["clips"] for track in report["audio"] if track["clips"]]
        found = "、".join(f"{track['track']} に {track['clips']} カット" for track in report["audio"] if track["clips"]) or "なし"
        report["checks"].append(_check("音声", f"{len(channels)} トラックに {len(cuts)} カットずつ" if channels else "なし", found, clips == [len(cuts)] * len(channels)))
        if channels:
            played = [[tuple(numbers) for numbers in track] for track in sounds if track]
            shown = "、".join(" / ".join("・".join(f"CH{n}" if n else "つながっていません" for n in numbers) or "不明" for numbers in track) for track in played) or "なし"
            report["checks"].append(_check("音声のチャンネル", _names(channels), shown, played == [[(n,)] for n in channels]))
        added = made["added"]
        report["checks"].append(_check("メディアプールの素材", "変化なし", "変化なし" if not added else f"{added:+d} 件", not added))
        report["ok"] = all(c["ok"] for c in report["checks"]) and all(c["ok"] for c in report["cuts"])
        return {**report, "timeline": {**timeline, "format": fmt.label}}


async def _create(
    api: ResolveApi, project_id: str, fmt: Format, options: Options, progress: Progress, created: Callable[[dict[str, str]], None], doing: str, stopped: str, make: Coroutine[Any, Any, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """The project as it was, what `make` made, and its id and name. Something in another format than wanted is removed again."""
    try:
        progress("いまの状態を記録しています")
        before = await api.snapshot(project_id)
        progress(doing)
        try:
            made = await make
        except ScriptFailure as exc:
            if not exc.uncertain:
                raise BuildError(str(exc)) from exc
            progress("作成されたかどうかを確かめています")
            left, sure = await _left_over(api, project_id, options.name, before)
            if not sure:
                raise BuildError(f"{exc}\nタイムラインの一覧に「{options.name}」で始まる名前のものが作られていないか、確認してください。", uncertain=True) from exc
            raise BuildError(f"{exc.reason}{stopped if left else 'タイムラインは作成されていません。'}", left) from exc
    finally:
        make.close()  # it may never have begun
    timeline = {"id": made["id"], "name": made["name"]}
    created(timeline)
    if wrong := _format_differences(fmt, made["actual"]):
        try:
            answer = await api.write(scripts.DISCARD, project_id=project_id, timeline_id=made["id"], name=made["name"], back_to=before.get("current"))
        except ScriptFailure as exc:
            raise BuildError(str(exc), timeline, uncertain=exc.uncertain) from exc
        end = "作りかけのタイムラインは削除しました。" if answer["deleted"] else "作りかけのタイムラインを削除できませんでした。"
        raise BuildError(f"Resolve が指定と違う設定で作成したため、中止しました（{'、'.join(wrong)}）。{end}", None if answer["deleted"] else timeline)
    return before, made, timeline


async def _build(
    api: ResolveApi, project_id: str, clip: Clip, cuts: list[Any], fmt: Format, options: Options, progress: Progress, created: Callable[[dict[str, str]], None]
) -> dict[str, Any]:
    if reason := refusal(clip, fmt):
        raise BuildError(reason)
    tracks, merge = audio_plan(clip, options.audio)
    before, made, timeline = await _create(
        api, project_id, fmt, options, progress, created, "空のタイムラインを作成しています", "空のタイムラインを作った所で止まっています。",
        api.create_timeline(project_id, options.name, fmt, options.start_tc, tracks),
    )  # fmt: skip
    own = {"project_id": project_id, "timeline_id": made["id"], "name": made["name"]}
    try:
        placed = lay_out(cuts, clip, fmt, options.start_tc)
        shift = round(made["start"]) - (placed[0].record if placed else 0)
        for place in placed:
            place.record += shift

        unit = 2 if fmt.interlaced else 1
        same_rate = fmt.rate == clip.rate
        mixed = None if same_rate else _mixed(clip, fmt)
        extra = 0
        rows: list[Any] = []
        for i in range(0, len(cuts), BATCH):
            progress(f"カットを配置しています（{min(i + BATCH, len(cuts))} / {len(cuts)}）")
            rows = await _fill(api, own, clip, cuts, placed, i, extra, mixed)
            if i == 0 and same_rate:
                # Read back how Resolve counts the out point, instead of assuming it.
                extra = -_end_offset(rows, placed[:BATCH], unit)
                if extra:
                    await api.write(scripts.BUILD_CLEAR, **own)
                    await _fill(api, own, clip, cuts, placed, 0, extra, mixed)
        if not same_rate and len(rows) == len(cuts):
            for place, (start, _) in zip(placed, rows, strict=True):
                place.record = round(start) // unit * unit
                place.tc_in = frames_to_tc(place.record // unit, fmt.rate, fmt.drop)

        sound: dict[str, Any] = {}
        if tracks:
            progress("音をつないでいます")
            sound = await api.write(
                scripts.BUILD_AUDIO,
                **own,
                merge_stereo=merge,
                crossfade=even_frames(options.crossfade_seconds, fmt.rate) * unit if len(cuts) > 1 else 0,
                fade_out=seconds_to_frames(options.fade_out_seconds, fmt.rate) * unit,
            )
        marks: dict[str, list[int]] = {}  # what: [wanted, done]
        if options.marks:
            progress("色とマーカーを付けています")
            wishes = [{**m, "start": p.record} for m, p in zip(options.marks, placed, strict=True)]
            for m, p in zip(wishes, placed, strict=True):
                if m.get("marker"):
                    m["marker"] = {**m["marker"], "duration": p.counts}
            for i in range(0, len(wishes), BATCH):
                part = await api.write(scripts.BUILD_MARK, **own, marks=wishes[i : i + BATCH])
                marks = {k: [a + b for a, b in zip(marks.get(k, [0, 0]), v, strict=True)] for k, v in part.items()}

        progress("できあがりを測って確かめています")
        report = await measure(api, project_id, made["id"], clip, cuts, placed, fmt, before=before)
        report["checks"] += _sound_checks(sound, tracks, merge, options)
        if options.marks:
            for key, label, unit_word in (("disabled", "外す候補の無効化", "クリップ"), ("markers", "マーカー", "個"), ("coloured", "色分け", "クリップ")):
                wanted, done = marks[key]
                report["checks"].append(_check(label, f"{wanted} {unit_word}", f"{done} {unit_word}", wanted == done))
        report["ok"] = all(c["ok"] for c in report["checks"]) and all(c["ok"] for c in report["cuts"])
        return {**report, "timeline": {**timeline, "format": fmt.label}}
    except ScriptFailure as exc:
        raise BuildError(str(exc), timeline, uncertain=exc.uncertain) from exc


async def _fill(
    api: ResolveApi, own: dict[str, Any], clip: Clip, cuts: list[Any], placed: list[Place], at: int, extra: int, mixed: dict[str, Any] | None
) -> list[list[float]]:
    batch = [
        {"clip_id": clip.id, "start": c.start, "end": c.end + extra, "record": p.record}
        for c, p in zip(cuts[at : at + BATCH], placed[at : at + BATCH], strict=True)
    ]
    answer = await api.write(scripts.BUILD_FILL, **own, cuts=batch, first=at == 0, mixed=mixed)
    if not answer["rows"]:
        raise ScriptFailure("クリップを配置できませんでした。素材がオフラインになっていないか確認してください。")
    return answer["rows"]


def _mixed(clip: Clip, fmt: Format) -> dict[str, Any]:
    """What BUILD_FILL needs to look at a cut between two frame rates."""
    return {
        "base": clip.start_frame, "limit": clip.frames, "parts": 2 if clip.counts_fields else 1, "rate": float(clip.rate.exact),
        "timeline": float(fmt.count_rate.exact), "unit": 2 if fmt.interlaced else 1,
    }  # fmt: skip


def _end_offset(rows: list[list[float]], placed: list[Place], unit: int) -> int:
    """+1 / -1 when every cut came out one frame long / short, otherwise 0."""
    if not rows:
        return 0
    # Only the first cut shows it. The others begin late, or are missing, when the one before is too long.
    difference = round(rows[0][1] - rows[0][0]) - placed[0].counts
    return difference // unit if abs(difference) == unit else 0


async def _left_over(api: ResolveApi, project_id: str, name: str, before: dict[str, Any]) -> tuple[dict[str, str] | None, bool]:
    """After an unclear failure: the timeline, if it was created after all, and whether that is certain."""
    for pause in LOOK_AGAIN:
        await asyncio.sleep(pause)
        try:
            now = await api.snapshot(project_id)
            new = [{"id": uid, "name": row[0]} for uid, row in now["timelines"].items() if uid not in before["timelines"]]
            for timeline in new:
                if timeline["name"] == stand_in_name(name):
                    await api.write(scripts.DISCARD, project_id=project_id, timeline_id=timeline["id"], name=timeline["name"], back_to=None)
        except ScriptFailure:
            continue
        return next((t for t in new if t["name"] == name), None), True
    return None, False


# -- measuring ------------------------------------------------------------------------------


def _check(label: str, expected: str, actual: str, ok: bool) -> dict[str, Any]:
    return {"label": label, "expected": expected, "actual": actual, "ok": bool(ok)}


def _format_differences(wanted: Format, actual: Format | None) -> list[str]:
    if actual is None:
        return ["設定を読み取れません"]
    out = []
    if actual.rate != wanted.rate or actual.interlaced != wanted.interlaced or actual.drop != wanted.drop:
        out.append(f"{wanted.scan_label}{' DF' if wanted.drop else ''} → {actual.scan_label}{' DF' if actual.drop else ''}")
    if (actual.width, actual.height) != (wanted.width, wanted.height):
        out.append(f"{wanted.width}×{wanted.height} → {actual.width}×{actual.height}")
    return out


async def measure(
    api: ResolveApi, project_id: str, timeline_id: str, clip: Clip, cuts: list[Any], placed: list[Place], fmt: Format, *, before: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Compare the timeline in Resolve with the plan, number by number."""
    actual = await api.timeline_items(project_id, timeline_id, fades=True)
    video = sorted((r for r in actual["items"].get("video1", {}).get("rows", []) if r["type"] == "video"), key=lambda r: r["start"])
    unit, count = (2, "フィールド") if fmt.interlaced else (1, "フレーム")
    # Between two frame rates a cut may lose a frame at each end (BUILD_FILL).
    slack = 0 if fmt.rate == clip.rate else (2 * math.ceil(fmt.rate.exact / clip.rate.exact) + 1) * unit
    about = "約 " if slack else ""
    found = Format.from_dict(actual["format"]) if actual["format"] else None
    differences = _format_differences(fmt, found)
    checks = [
        _check("設定", fmt.label, found.label if found else "不明", not differences),
        _check("カット数", str(len(cuts)), str(len(video)), len(cuts) == len(video)),
    ]
    shown = _shown(clip, fmt, video)
    rows = []
    for i, (cut, place) in enumerate(zip(cuts, placed, strict=True)):
        row: dict[str, Any] = {"n": i + 1, "expected_in": place.tc_in, "expected_source": clip.tc(cut.start), "expected_length": about + length_label(place.counts // unit, fmt.rate)}
        if i >= len(video):
            rows.append({**row, "ok": False, "problem": "配置されていません"})
            continue
        item = video[i]
        problems = []
        if round(item["start"]) != place.record:
            problems.append(f"開始位置が {round(item['start']) - place.record:+d} {count}")
        if abs(round(item["end"] - item["start"]) - place.counts) > slack:
            problems.append(f"長さが {round(item['end'] - item['start']) - place.counts:+d} {count}")
        at, last, sure = shown[i]
        if at is None:
            problems.append("素材の使用位置を読めません")
        elif not sure:
            problems.append("素材の使用位置を確かめられません（Resolve が返す値どうしが合いません）")
        elif not 0 <= at - cut.start <= (1 if slack else 0):
            problems.append(f"素材の使用位置が {at - cut.start:+d} フレーム違います")
        elif last >= cut.end:
            problems.append(f"素材を {last - cut.end + 1} フレーム長く使っています")
        if item.get("clip_id") != clip.id:
            problems.append("別の素材が置かれています" if item.get("clip_id") else "素材につながっていません")
        rows.append(
            {
                **row,
                "actual_in": frames_to_tc(round(item["start"]) // unit, fmt.rate, fmt.drop),
                "actual_source": clip.tc(at) if at is not None else "—",
                "actual_length": length_label(round(item["end"] - item["start"]) // unit, fmt.rate),
                "ok": not problems,
                "problem": "、".join(problems),
            }
        )
    gaps = sum(1 for a, b in zip(video, video[1:], strict=False) if round(a["end"]) != round(b["start"]))
    checks.append(_check("すき間・重なり", "なし", "なし" if not gaps else f"{gaps} か所", gaps == 0))
    if placed and video:
        want = sum(p.counts for p in placed)
        have = round(video[-1]["end"] - video[0]["start"])
        checks.append(_check("全体の長さ", about + length_label(want // unit, fmt.rate), length_label(have // unit, fmt.rate), abs(want - have) <= slack * len(placed)))
    if before is not None:
        checks += _untouched(before, await api.snapshot(project_id), timeline_id)
    return {"checks": checks, "cuts": rows, "audio": _audio_summary(actual["items"])}


def _source_rate(clip: Clip, items: list[dict[str, Any]]) -> tuple[float, bool]:
    """Which rate turns Resolve's seconds into frames of this clip, and whether that is certain.

    In some timelines the seconds are a thousandth too long or too short (see Clip.runs_in). The
    frame number that Resolve gives as well is up to two too low, but it does tell them apart.
    """
    exact, parts = float(clip.rate.exact), 2 if clip.counts_fields else 1
    known = [(i["source_start"], i["source_frame"] / parts) for i in items if i.get("source_start") is not None and i.get("source_frame") is not None]
    for rate in (exact, exact * 1.001, exact / 1.001):
        if all(abs(seconds * rate - clip.start_frame - number) <= 3 for seconds, number in known):
            return rate, True
    return exact, False


def _shown(clip: Clip, fmt: Format, items: list[dict[str, Any]]) -> list[tuple[int | None, int, bool]]:
    """For each item the first and the last source frame that are visible, as offsets in the clip."""
    rate, sure = _source_rate(clip, items)
    unit, out = 2 if fmt.interlaced else 1, []
    for item in items:
        if item.get("source_start") is None:
            out.append((None, 0, False))
            continue
        first = item["source_start"] * rate - clip.start_frame
        last = first + (item["end"] - item["start"] - unit) * rate / float(fmt.count_rate.exact)
        # A position just below a whole frame is that frame: the seconds are rounded.
        out.append((math.floor(first + 0.02), min(math.floor(last + 0.02), clip.frames - 1), sure))
    return out


def _audio_summary(items: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for name, track in items.items():
        if name.startswith("audio"):
            rows = track["rows"]
            out.append({"track": name.replace("audio", "A"), "type": track["sub_type"], "clips": sum(r["type"] == "audio" for r in rows), "transitions": sum(r["type"] == "transition" for r in rows)})
    return out


#: Project settings that Resolve is known to change by itself, in the words of its own dialogs.
_SETTINGS = {
    "timelineFrameRate": "フレームレート",
    "timelinePlaybackFrameRate": "再生フレームレート",
    "timelineDropFrameTimecode": "ドロップフレーム",
    "timelineInterlaceProcessing": "インターレース処理",
    "timelineResolutionWidth": "解像度の幅",
    "timelineResolutionHeight": "解像度の高さ",
    "timelineOutputResolutionWidth": "出力解像度の幅",
    "timelineOutputResolutionHeight": "出力解像度の高さ",
    "videoMonitorFormat": "ビデオモニターの形式",
    "videoDeckFormat": "デッキの形式",
}


def _untouched(before: dict[str, Any], after: dict[str, Any], own: str) -> list[dict[str, Any]]:
    """Proof that nothing else in the project changed."""
    old, new = before["timelines"], {k: v for k, v in after["timelines"].items() if k != own}
    changed = [old[k][0] for k in old if new.get(k) != old[k]]
    extra = [v[0] for k, v in new.items() if k not in old]
    settings = [f"{_SETTINGS.get(k, k)} {v or 'なし'} → {after['settings'].get(k) or 'なし'}" for k, v in sorted(before["settings"].items()) if after["settings"].get(k) != v]
    more = f"、ほか {len(settings) - 6} 件" if len(settings) > 6 else ""
    return [
        _check("既存のタイムライン", f"{len(old)} 本とも変化なし", "変化なし" if not changed and not extra else f"変化あり: {'、'.join(changed + extra)}", not changed and not extra),
        _check("プロジェクト設定", "変化なし", "変化なし" if not settings else f"変化あり: {'、'.join(settings[:6])}{more}", not settings),
    ]


def _sound_checks(sound: dict[str, Any], tracks: list[str], merge: bool, options: Options) -> list[dict[str, Any]]:
    out = []
    if merge:
        out.append(_check("ステレオ化", "全カット", "全カット" if sound.get("merged") else "一部できていません", bool(sound.get("merged"))))
    if tracks and sound.get("joins"):
        out.append(_check("クロスフェード", f"{sound['joins']} か所", f"{sound['crossfades']} か所", sound["joins"] == sound["crossfades"]))
    if tracks and options.fade_out_seconds > 0:
        out.append(_check("末尾のフェードアウト", "あり", "あり" if sound.get("fade_out") else "なし", bool(sound.get("fade_out"))))
    return out


async def discard(api: ResolveApi, project_id: str, timeline: dict[str, str], back_to: str | None) -> dict[str, Any]:
    """Remove a timeline that this app created, identified by id and name."""
    async with api.writing:
        return await api.write(scripts.DISCARD, project_id=project_id, timeline_id=timeline["id"], name=timeline["name"], back_to=back_to)


def used_ranges(timeline: dict[str, Any], clip: Clip) -> list[tuple[int, int]]:
    """Which parts of a clip a timeline uses (frame offsets), for comparing with a finished edit.

    Sound counts as well: the words of an interview are used when they run under other pictures.
    """
    used = [
        item
        for track in timeline["items"].values()
        for item in track["rows"]
        if item.get("clip_id") == clip.id and item.get("enabled", True) and item.get("source_start") is not None
    ]
    rate = _source_rate(clip, used)[0]
    out: list[tuple[int, int]] = []
    for a, b in sorted(tuple(math.floor(i[k] * rate + 0.02) - clip.start_frame for k in ("source_start", "source_end")) for i in used):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


__all__ = ["BuildError", "Options", "build", "build_from_xml", "describe_timeline", "discard", "lay_out", "measure", "preview", "used_ranges"]
