"""Creates one new timeline from a list of cuts and then measures what Resolve really made.

Order of work: photograph the project, create an empty timeline in the wanted format, check
that Resolve made that format, place the cuts, join the sound, read everything back. A
timeline that existed before is never opened for writing.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import resolve_scripts as scripts
from .i18n import tr
from .mcp_bridge import ScriptFailure
from .resolve_api import Clip, ResolveApi, describe_timeline, stand_in_name
from .timecode import Format, frames_to_tc, length_label, tc_to_frames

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
    crossfade_frames: int = 0  # of the timeline
    fade_out_frames: int = 0
    marks: list[dict[str, Any]] = field(default_factory=list)  # one entry per cut, see BUILD_MARK

    def __post_init__(self) -> None:
        self.crossfade_frames += self.crossfade_frames % 2  # centred on the cut, so the length has to be even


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


def refusal(clip: Clip, fmt: Format) -> str:
    """Why this timeline cannot be made from this clip, or an empty string."""
    if clip.runs_in(fmt.rate):
        return ""
    return (
        tr("{0} fps の素材から、{1} fps のタイムラインは作成できません。Resolve が素材の違う場所を置いたり、応答しなくなったりする組み合わせです。{2} fps から選んでください。", clip.rate.label, fmt.rate.label, clip.usual_rates)
    )


def preview(cuts: list[Any], clip: Clip, fmt: Format, options: Options, existing: list[str]) -> dict[str, Any]:
    """What a build would change and what it leaves alone, before anything happens."""
    errors, warnings = [], []
    if not cuts:
        errors.append(tr("配置するカットがありません。"))
    if not options.name.strip():
        errors.append(tr("タイムラインの名前を入力してください。"))
    elif options.name in existing:
        errors.append(tr("「{0}」という名前のタイムラインが、すでにあります。", options.name))
    try:
        tc_to_frames(options.start_tc, fmt.rate, fmt.drop)
    except ValueError as exc:
        errors.append(str(exc))
        return {"errors": errors, "warnings": warnings, "changes": [], "keeps": []}
    if any(c.start < 0 or c.end > clip.frames or c.end <= c.start for c in cuts):
        errors.append(tr("素材の範囲を外れたカットがあります。"))
    if reason := refusal(clip, fmt):
        errors.append(reason)

    source = clip.format
    if source is None:
        warnings.append(tr("映像のない素材です。"))
    else:
        if fmt.rate != clip.rate and not reason:
            warnings.append(tr("素材は {0} fps、タイムラインは {1} fps です。動きが不自然になることがあります。端数の出るカットは、前後のコマが混ざらないよう1フレームほど短くします。", clip.rate.label, fmt.rate.label))
        if source.interlaced != fmt.interlaced:
            words = (tr("インターレース"), tr("プログレッシブ"))
            warnings.append(tr("素材は{0}、タイムラインは{1}です。", words[not source.interlaced], words[not fmt.interlaced]))
        if (source.width, source.height) != (fmt.width, fmt.height):
            change = tr("縮小") if source.width >= fmt.width and source.height >= fmt.height else tr("拡大")
            if (source.width > source.height) != (fmt.width > fmt.height):
                change = tr("上下または左右に余白を付けて")
            warnings.append(tr("素材 {0}×{1} を、{2}×{3} に{4}表示します。", source.width, source.height, fmt.width, fmt.height, change))

    tracks, merge = audio_plan(clip, options.audio)
    placed = lay_out(cuts, clip, fmt, options.start_tc) if cuts else []
    total = sum(p.counts for p in placed) // (2 if fmt.interlaced else 1)
    fade = options.crossfade_frames
    changes = [
        {"label": tr("新しいタイムライン"), "value": options.name},
        {"label": tr("設定"), "value": tr("{0}、開始 {1}", fmt.label, frames_to_tc(tc_to_frames(options.start_tc, fmt.rate, fmt.drop), fmt.rate, fmt.drop))},
        {"label": tr("映像"), "value": tr("V1 に {0} カット、合計 {1}", len(cuts), length_label(total, fmt.rate))},
    ]
    if tracks:
        sound = tr("CH1・2 をステレオ1本にまとめる") if merge else tr("素材のまま（{0}）", tr("、").join(tr(TRACKS.get(t, t)) for t in tracks))
        changes.append({"label": tr("音声"), "value": sound})
        if fade and len(cuts) > 1:
            changes.append({"label": tr("音のつなぎ"), "value": tr("編集点ごとに {0} フレームのクロスフェード", fade)})
            half = math.ceil(fade * clip.rate.exact / fmt.rate.exact / 2)
            short = [i for i, (a, b) in enumerate(zip(cuts, cuts[1:], strict=False), 1) if a.end + half > clip.frames or b.start < half]
            if short:
                warnings.append(tr("素材の端に近いため、クロスフェードを付けられないつなぎがあります（{0} 番目の後）。", tr("、").join(map(str, short))))
        if options.fade_out_frames > 0 and placed:
            out = min(options.fade_out_frames, placed[-1].counts // (2 if fmt.interlaced else 1))
            changes.append({"label": tr("末尾"), "value": tr("音声を {0} フレームでフェードアウト", out)})
    if options.marks:
        off = sum(1 for m in options.marks if m.get("disable"))
        dropped = tr("外す候補 {0} か所は無効クリップにして、", off) if off else ""
        changes.append({"label": tr("目印"), "value": tr("段階ごとに色分けし、{0}理由をマーカーに書く", dropped)})
    changes.append({"label": tr("保存"), "value": tr("ライブ保存が有効だと自動保存されます。無効のときは、残すなら Resolve で保存してください")})
    keeps = [
        tr("既存のタイムライン {0} 本", len(existing)),
        tr("素材のクリップとファイル"),
        tr("プロジェクトの設定（作成中に Resolve が変えた値は元に戻します。そのために、空のタイムラインを仮に作って、すぐ消すことがあります）"),
    ]
    return {"errors": errors, "warnings": warnings, "changes": changes, "keeps": keeps}


async def build(
    api: ResolveApi, project_id: str, clip: Clip, cuts: list[Any], fmt: Format, options: Options, progress: Progress, created: Callable[[dict[str, str]], None] = lambda timeline: None
) -> dict[str, Any]:
    """Create, fill, join and measure. Raises BuildError or ScriptFailure.

    `created` hears about the new timeline as soon as it exists, so that it is on record even
    when this app does not live to see the end.
    """
    if api.writing.locked():
        progress(tr("ほかの変更が終わるのを待っています"))
    async with api.writing:
        return await _build(api, project_id, clip, cuts, fmt, options, progress, created)


async def _build(
    api: ResolveApi, project_id: str, clip: Clip, cuts: list[Any], fmt: Format, options: Options, progress: Progress, created: Callable[[dict[str, str]], None]
) -> dict[str, Any]:
    if reason := refusal(clip, fmt):
        raise BuildError(reason)
    progress(tr("いまの状態を記録しています"))
    before = await api.snapshot(project_id)
    tracks, merge = audio_plan(clip, options.audio)

    progress(tr("空のタイムラインを作成しています"))
    try:
        made = await api.create_timeline(project_id, options.name, fmt, options.start_tc, tracks)
    except ScriptFailure as exc:
        if not exc.uncertain:
            raise BuildError(str(exc)) from exc
        progress(tr("作成されたかどうかを確かめています"))
        left, sure = await _left_over(api, project_id, options.name, before)
        if not sure:
            raise BuildError(tr("{0}\nタイムラインの一覧に「{1}」で始まる名前のものが作られていないか、確認してください。", exc, options.name), uncertain=True) from exc
        raise BuildError(f"{exc.reason}{tr('空のタイムラインを作った所で止まっています。') if left else tr('タイムラインは作成されていません。')}", left) from exc
    timeline = {"id": made["id"], "name": made["name"]}
    created(timeline)
    own = {"project_id": project_id, "timeline_id": made["id"], "name": made["name"]}
    try:
        actual: Format | None = made["actual"]
        wrong = _format_differences(fmt, actual)
        if wrong:
            gone = (await api.write(scripts.DISCARD, **own, back_to=before.get("current")))["deleted"]
            end = tr("作りかけのタイムラインは削除しました。") if gone else tr("作りかけのタイムラインを削除できませんでした。")
            raise BuildError(tr("Resolve が指定と違う設定で作成したため、中止しました（{0}）。{1}", tr("、").join(wrong), end), None if gone else timeline)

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
            progress(tr("カットを配置しています（{0} / {1}）", min(i + BATCH, len(cuts)), len(cuts)))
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
            progress(tr("音をつないでいます"))
            sound = await api.write(
                scripts.BUILD_AUDIO,
                **own,
                merge_stereo=merge,
                crossfade=options.crossfade_frames * unit if len(cuts) > 1 else 0,
                fade_out=options.fade_out_frames * unit,
            )
        marks: dict[str, list[int]] = {}  # what: [wanted, done]
        if options.marks:
            progress(tr("色とマーカーを付けています"))
            wishes = [{**m, "start": p.record} for m, p in zip(options.marks, placed, strict=True)]
            for m, p in zip(wishes, placed, strict=True):
                if m.get("marker"):
                    m["marker"] = {**m["marker"], "duration": p.counts}
            for i in range(0, len(wishes), BATCH):
                part = await api.write(scripts.BUILD_MARK, **own, marks=wishes[i : i + BATCH])
                marks = {k: [a + b for a, b in zip(marks.get(k, [0, 0]), v, strict=True)] for k, v in part.items()}

        progress(tr("作成したタイムラインを測って確かめています"))
        report = await measure(api, project_id, made["id"], clip, cuts, placed, fmt, before=before)
        report["checks"] += _sound_checks(sound, tracks, merge, options)
        if options.marks:
            for key, label, unit_word in (("disabled", tr("外す候補の無効化"), tr("クリップ")), ("markers", tr("マーカー"), tr("個")), ("coloured", tr("色分け"), tr("クリップ"))):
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
        raise ScriptFailure(tr("クリップを配置できませんでした。素材がオフラインになっていないか確認してください。"))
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
        return [tr("設定を読み取れません")]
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
    unit, count = (2, tr("フィールド##unit")) if fmt.interlaced else (1, tr("フレーム##unit"))
    # Between two frame rates a cut may lose a frame at each end (BUILD_FILL).
    slack = 0 if fmt.rate == clip.rate else (2 * math.ceil(fmt.rate.exact / clip.rate.exact) + 1) * unit
    about = tr("約 ") if slack else ""
    found = Format.from_dict(actual["format"]) if actual["format"] else None
    differences = _format_differences(fmt, found)
    checks = [
        _check(tr("設定"), fmt.label, found.label if found else tr("不明"), not differences),
        _check(tr("カット数"), str(len(cuts)), str(len(video)), len(cuts) == len(video)),
    ]
    shown = _shown(clip, fmt, video)
    rows = []
    for i, (cut, place) in enumerate(zip(cuts, placed, strict=True)):
        row: dict[str, Any] = {"n": i + 1, "expected_in": place.tc_in, "expected_source": clip.tc(cut.start), "expected_length": about + length_label(place.counts // unit, fmt.rate)}
        if i >= len(video):
            rows.append({**row, "ok": False, "problem": tr("配置されていません")})
            continue
        item = video[i]
        problems = []
        if round(item["start"]) != place.record:
            problems.append(tr("開始位置が {0:+d} {1}", round(item['start']) - place.record, count))
        if abs(round(item["end"] - item["start"]) - place.counts) > slack:
            problems.append(tr("長さが {0:+d} {1}", round(item['end'] - item['start']) - place.counts, count))
        at, last, sure = shown[i]
        if at is None:
            problems.append(tr("素材の使用位置を読めません"))
        elif not sure:
            problems.append(tr("素材の使用位置を確かめられません（Resolve が返す値どうしが合いません）"))
        elif not 0 <= at - cut.start <= (1 if slack else 0):
            problems.append(tr("素材の使用位置が {0:+d} フレーム違います", at - cut.start))
        elif last >= cut.end:
            problems.append(tr("素材を {0} フレーム長く使っています", last - cut.end + 1))
        if item.get("clip_id") != clip.id:
            problems.append(tr("別の素材が置かれています"))
        rows.append(
            {
                **row,
                "actual_in": frames_to_tc(round(item["start"]) // unit, fmt.rate, fmt.drop),
                "actual_source": clip.tc(at) if at is not None else "—",
                "actual_length": length_label(round(item["end"] - item["start"]) // unit, fmt.rate),
                "ok": not problems,
                "problem": tr("、").join(problems),
            }
        )
    gaps = sum(1 for a, b in zip(video, video[1:], strict=False) if round(a["end"]) != round(b["start"]))
    checks.append(_check(tr("すき間・重なり"), tr("なし"), tr("なし") if not gaps else tr("{0} か所", gaps), gaps == 0))
    if placed and video:
        want = sum(p.counts for p in placed)
        have = round(video[-1]["end"] - video[0]["start"])
        checks.append(_check(tr("全体の長さ"), about + length_label(want // unit, fmt.rate), length_label(have // unit, fmt.rate), abs(want - have) <= slack * len(placed)))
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
    settings = [f"{tr(_SETTINGS.get(k, k))} {v or tr('なし')} → {after['settings'].get(k) or tr('なし')}" for k, v in sorted(before["settings"].items()) if after["settings"].get(k) != v]
    more = tr("、ほか {0} 件", len(settings) - 6) if len(settings) > 6 else ""
    return [
        _check(tr("既存のタイムライン"), tr("{0} 本とも変化なし", len(old)), tr("変化なし") if not changed and not extra else tr("変化あり: {0}", tr("、").join(changed + extra)), not changed and not extra),
        _check(tr("プロジェクト設定"), tr("変化なし"), tr("変化なし") if not settings else tr("変化あり: {0}{1}", tr("、").join(settings[:6]), more), not settings),
    ]


def _sound_checks(sound: dict[str, Any], tracks: list[str], merge: bool, options: Options) -> list[dict[str, Any]]:
    out = []
    if merge:
        out.append(_check(tr("ステレオ化"), tr("全カット"), tr("全カット") if sound.get("merged") else tr("一部できていません"), bool(sound.get("merged"))))
    if tracks and sound.get("joins"):
        out.append(_check(tr("音のクロスフェード"), tr("{0} か所", sound['joins']), tr("{0} か所", sound['crossfades']), sound["joins"] == sound["crossfades"]))
    if tracks and options.fade_out_frames > 0:
        out.append(_check(tr("末尾のフェードアウト"), tr("あり"), tr("あり") if sound.get("fade_out") else tr("なし##no"), bool(sound.get("fade_out"))))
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


__all__ = ["BuildError", "Options", "build", "describe_timeline", "discard", "lay_out", "measure", "preview", "used_ranges"]
