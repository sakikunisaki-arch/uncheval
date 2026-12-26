import math
import unittest
from unittest import mock

from resolve_ai_studio import builder
from resolve_ai_studio import resolve_scripts as scripts
from resolve_ai_studio.builder import BuildError, Options
from resolve_ai_studio.digest import default_cut_count, make_plan, simple_order, speech_candidate, target_frames, without_overlaps
from resolve_ai_studio.jobs import _Span
from resolve_ai_studio.mcp_bridge import ScriptFailure, ToolResult
from resolve_ai_studio.resolve_api import Clip, stand_in_name
from resolve_ai_studio.timecode import STANDARD_RATES, Format, length_label, tc_to_frames
from resolve_ai_studio.transcript import build_lines, lines_without_transcript

from .fakes.fake_resolve import CLIPS, Item, MediaPool, Timeline
from .helpers import INTERVIEW, PROGRAMME, StudioCase


CINEMA, PHONE, STREET, SILENT = "シネマ_24p.mov", "縦動画_30p.mp4", "街歩き_25i.mxf", "映像のみ_50p.mov"


def shape(fps, *, interlaced=False, drop=False, size=(1920, 1080)):
    return Format.from_dict({"fps": fps, "width": size[0], "height": size[1], "interlaced": interlaced, "drop": drop})


class BuildCase(StudioCase):
    async def plan(self, name, seconds=20):
        clip = await self.clip(name)
        if clip.raw["transcript"]["segments"]:
            lines = build_lines(clip, (await self.api.transcript(self.resolve.open.uid, clip.id))["segments"])
            pool = without_overlaps([speech_candidate(0, lines, x.n, x.n, "話題", 1 + x.n % 5, "", clip) for x in lines if x.kind == "speech" and not x.unreliable])
            cuts, _ = make_plan(simple_order(pool, default_cut_count(seconds)), pool, target_frames(seconds, clip.format, clip), clip, lines)
        else:
            cuts = [_Span(x.start, x.end) for x in lines_without_transcript(clip)[2:6]]
        return clip, cuts

    async def build(self, clip, cuts, fmt=None, **options):
        fmt = fmt or clip.format
        start = "01:00:00;00" if fmt.drop else "01:00:00:00"
        options = Options(**{"name": "新規", "start_tc": start, "crossfade_seconds": 0.27, "fade_out_seconds": 0.67, **options})
        return await builder.build(self.api, self.resolve.open.uid, clip, cuts, fmt, options, lambda _: None)

    def assertUntouched(self, names=("本編_納品版",)):
        self.assertEqual([t.name for t in self.resolve.open.timelines], list(names))


class FormatMatrixTest(BuildCase):
    async def test_any_clip_in_any_project(self):
        """The result depends on the clip, never on the settings of the project that is open."""
        for fps, size in (("24", (3840, 2160)), ("29.97", (1920, 1080)), ("25", (1920, 1080)), ("59.94", (1280, 720)), ("23.976", (1080, 1920))):
            for name in CLIPS:
                with self.subTest(project=f"{fps} {size}", clip=name):
                    self.studio(fps=fps, size=size)
                    before = dict(self.resolve.open.settings)
                    clip, cuts = await self.plan(name)
                    report = await self.build(clip, cuts)
                    self.assertTrue(report["ok"], [c for c in report["checks"] + report["cuts"] if not c["ok"]])
                    self.assertEqual(report["timeline"]["format"], clip.format.label)
                    self.assertEqual(self.resolve.open.settings, before)

    async def test_formats_are_recognised(self):
        self.studio()
        expected = {
            "島の灯台_PGM.mxf": "1920×1080 59.94i DF", "職人インタビュー_A.mov": "3840×2160 23.976p", "街歩き_25i.mxf": "1920×1080 50i", "ドローン_5994p.mov": "3840×2160 59.94p DF",
            "縦動画_30p.mp4": "1080×1920 30p", "シネマ_24p.mov": "4096×2160 24p", "HDV_2997p.mov": "1920×1080 29.97p DF", "映像のみ_50p.mov": "1920×1080 50p",
        }  # fmt: skip
        for name, label in expected.items():
            self.assertEqual((await self.clip(name)).format.label, label)

    async def test_another_format_than_the_source_is_possible_and_warned_about(self):
        self.studio()
        clip, cuts = await self.plan(INTERVIEW)
        fmt = shape("29.97", drop=True)
        shown = builder.preview(cuts, clip, fmt, Options("新規", "01:00:00;00"), [])
        self.assertTrue(any("fps" in w for w in shown["warnings"]))
        report = await self.build(clip, cuts, fmt)
        self.assertEqual(report["timeline"]["format"], "1920×1080 29.97p DF")

    async def test_a_plan_between_two_rates_is_never_longer_than_the_cuts(self):
        self.studio()
        clip = await self.clip(INTERVIEW)  # 23.976p
        cuts = [_Span(n * 100, n * 100 + 47 + n) for n in range(9)]
        for fmt in (shape("29.97"), shape("29.97", interlaced=True), shape("59.94")):
            placed = builder.lay_out(cuts, clip, fmt, "01:00:00:00")
            unit = 2 if fmt.interlaced else 1
            lost = [(c.end - c.start) * fmt.rate.exact / clip.rate.exact - p.counts / unit for c, p in zip(cuts, placed, strict=True)]
            self.assertTrue(all(0 <= x < 1 for x in lost), (fmt.label, lost))
            self.assertEqual({p.record % unit for p in placed} | {p.counts % unit for p in placed}, {0}, "edits sit on whole frames")
            self.assertTrue(all(a.record + a.counts == b.record for a, b in zip(placed, placed[1:])))

    async def test_only_the_pictures_of_the_cut_are_seen(self):
        """One picture of the next shot at the end of a cut is the first thing a viewer notices."""
        pairs = (
            (INTERVIEW, shape("59.94")), (INTERVIEW, shape("29.97", interlaced=True)), (PROGRAMME, shape("59.94", drop=True)), (PROGRAMME, shape("23.976")), (PROGRAMME, shape("29.97")),
            ("ドローン_5994p.mov", shape("29.97", interlaced=True)), (STREET, shape("29.97", interlaced=True)), (SILENT, shape("23.976")), (CINEMA, shape("25")), (PHONE, shape("24")), (CINEMA, shape("60")),
        )  # fmt: skip
        for name, fmt in pairs:
            self.studio()
            clip = await self.clip(name)
            cuts = [_Span(0, 37), *(_Span(n * 100, n * 100 + 20 + n) for n in range(1, 12)), _Span(clip.frames - 41, clip.frames)]
            report = await self.build(clip, cuts, fmt)
            label = (clip.format.label, fmt.label)
            self.assertTrue(report["ok"], (label, [c for c in report["checks"] + report["cuts"] if not c["ok"]]))
            spare = math.ceil(clip.rate.exact / fmt.rate.exact) + 1
            for item, cut in zip(self.resolve.open.current.video[0], cuts, strict=True):
                first, last = item.shown()
                self.assertTrue(cut.start <= first <= cut.start + 1 and cut.end - 1 - spare <= last < cut.end, (label, cut, first, last))

    async def test_no_gaps_however_resolve_rounds(self):
        """One frame of black between two cuts would be worse than any rounding error."""
        def whole_frames(way):  # an interlaced timeline counts fields and cuts on frames
            return lambda counts: 2 * way(counts / 2)

        for way in (math.floor, round, math.ceil):
            for name, fmt in ((INTERVIEW, shape("29.97")), (INTERVIEW, shape("59.94")), (INTERVIEW, shape("29.97", interlaced=True)), (CINEMA, shape("25"))):
                self.studio()
                clip = await self.clip(name)
                cuts = [_Span(n * 25, n * 25 + 41 + n * 7 % 13) for n in range(90)]  # more than one batch
                with mock.patch.object(MediaPool, "rounding", staticmethod(whole_frames(way) if fmt.interlaced else way)):
                    report = await self.build(clip, cuts, fmt)
                items = self.resolve.open.current.video[0]
                label = (way.__name__, fmt.label)
                self.assertTrue(report["ok"], (label, [c for c in report["checks"] + report["cuts"] if not c["ok"]]))
                self.assertTrue(all(a.end == b.start for a, b in zip(items, items[1:])), label)
                self.assertTrue(all(x.shown()[1] < c.end for x, c in zip(items, cuts, strict=True)), label)

    async def test_positions_and_lengths_in_the_report_add_up(self):
        """Both are read against the timeline in Resolve, so both are written in its frames."""
        for fmt in (shape("23.976"), shape("29.97", interlaced=True, drop=True), shape("59.94", drop=True), shape("29.97")):
            self.studio()
            clip = await self.clip(PROGRAMME)  # 59.94i
            rows = (await self.build(clip, [_Span(n * 100, n * 100 + 47) for n in range(6)], fmt))["cuts"]
            exact = fmt.rate == clip.rate
            for at, length in (("actual_in", "actual_length"), ("expected_in", "expected_length")):
                points = [tc_to_frames(row[at], fmt.rate, fmt.drop) for row in rows]
                if at == "actual_in" or exact:
                    self.assertEqual([row[length] for row in rows[:-1]], [length_label(b - a, fmt.rate) for a, b in zip(points, points[1:])], (fmt.label, length))
            self.assertEqual({row["expected_length"].startswith("約 ") for row in rows}, {not exact}, "a length between two rates is an estimate")

    async def test_a_cut_between_two_fields_is_reported(self):
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)

        def one_field(script):
            if scripts.TIMELINE_ITEMS in script:
                first, second = self.resolve.open.current.video[0][:2]
                first.end, second.start = first.end + 1, second.start + 1

        self.connection.before_script = one_field
        report = await self.build(clip, cuts)
        self.assertFalse(report["ok"])
        self.assertIn("開始位置が +1 フィールド", report["cuts"][1]["problem"])

    async def test_a_crossfade_is_even_in_the_timeline(self):
        self.studio()
        clip, cuts = await self.plan(INTERVIEW)
        for fps in ("29.97", "23.976", "59.94"):
            await self.build(clip, cuts, shape(fps), name=fps, crossfade_seconds=0.5)
            lengths = {x.end - x.start for x in self.resolve.open.current.audio[0] if x.kind == "transition"}
            self.assertTrue(lengths and all(n % 2 == 0 for n in lengths), (fps, lengths))


class ProjectSettingsTest(BuildCase):
    """Importing a timeline can change the settings of the whole project, some of them for good."""

    async def test_the_first_timeline_of_a_project(self):
        """While no timeline uses the project settings, Resolve hands them the format of the new one."""
        for finished in ("none", "own settings"):
            for name in CLIPS:
                with self.subTest(other_timelines=finished, clip=name):
                    self.studio(fps="24", size=(1920, 1080))
                    project = self.resolve.open
                    if finished == "none":
                        project.pool.DeleteTimelines(list(project.timelines))
                    else:
                        project.timelines[0].SetSettings({"useCustomSettings": "1"})
                    before, others = dict(project.settings), [t.name for t in project.timelines]
                    clip, cuts = await self.plan(name)
                    report = await self.build(clip, cuts)
                    self.assertTrue(report["ok"], [c for c in report["checks"] + report["cuts"] if not c["ok"]])
                    self.assertEqual((report["timeline"]["format"], project.settings), (clip.format.label, before))
                    self.assertEqual([t.name for t in project.timelines], [*others, "新規"], "the stand-in is gone")

    async def test_the_same_rate_in_another_size(self):
        """Such a timeline uses the project settings at first, and would lose its size with them."""
        self.studio(fps="23.976", size=(1920, 1080))
        clip, cuts = await self.plan(INTERVIEW)
        await self.build(clip, cuts)
        self.resolve.open.SetSettings({"timelineResolutionWidth": "1280", "timelineResolutionHeight": "720"})
        self.assertEqual([self.resolve.open.current.GetSettings()[f"timelineResolution{k}"] for k in ("Width", "Height")], ["3840", "2160"])

    async def test_whatever_changes_all_the_same_is_put_back(self):
        self.studio()
        project, importing = self.resolve.open, MediaPool.ImportTimelineFromFile
        project.settings["videoMonitorFormat"] = "HD 1080PsF 24"
        before = dict(project.settings)

        def with_side_effect(pool, *args):
            pool.project.settings["videoMonitorFormat"] = "HD 1080i 59.94"
            return importing(pool, *args)

        with mock.patch.object(MediaPool, "ImportTimelineFromFile", with_side_effect):
            report = await self.build(*await self.plan(PROGRAMME))
        self.assertEqual((report["ok"], project.settings), (True, before))

    async def test_the_stand_in_never_stays(self):
        self.studio()
        project = self.resolve.open
        project.pool.DeleteTimelines(list(project.timelines))
        clip, cuts = await self.plan(PROGRAMME)
        with mock.patch.object(MediaPool, "ImportTimelineFromFile", lambda *_: None), self.assertRaises(BuildError):
            await self.build(clip, cuts)
        self.assertUntouched([])

        def cut_off(script):
            """The time ran out while the stand-in was there."""
            if scripts.BUILD_CREATE in script:
                self.connection.before_script = None
                project.pool.CreateEmptyTimeline(stand_in_name("新規"))
                return ToolResult(False, error="timed out", uncertain=True)

        self.connection.before_script = cut_off
        with self.assertRaises(BuildError) as caught:
            await self.build(clip, cuts)
        self.assertIsNone(caught.exception.timeline)
        self.assertUntouched([])


class OtherFamilyTest(BuildCase):
    """23.976, 29.97 and 59.94 on one side, 24, 30 and 60 on the other: see Clip.runs_in."""

    async def test_which_rates_are_offered(self):
        self.studio()
        ntsc = ["23.976", "29.97", "47.952", "59.94", "119.88"]
        whole = [r for r in STANDARD_RATES if r not in ntsc]
        for name, rates in ((PROGRAMME, ntsc), (INTERVIEW, ntsc), (CINEMA, whole), (PHONE, whole), (STREET, list(STANDARD_RATES)), (SILENT, list(STANDARD_RATES))):
            self.assertEqual((await self.clip(name)).to_dict()["timeline_rates"], rates, name)

    async def test_the_others_are_refused_before_anything_happens(self):
        for name, fps, advice in ((PROGRAMME, "24", "23.976・29.97・47.952・59.94 fps"), (INTERVIEW, "25", "23.976・29.97"), (PHONE, "29.97", "24・25・30・48・50・60 fps"), (CINEMA, "23.976", "24・25・30")):
            self.studio()
            clip, cuts = await self.plan(name)
            shown = builder.preview(cuts, clip, shape(fps), Options("新規"), [])
            self.assertIn(advice, " ".join(shown["errors"]))
            self.assertFalse([w for w in shown["warnings"] if "fps" in w], "one message is enough")
            calls = len(self.connection.calls)
            with self.assertRaisesRegex(BuildError, "作成できません"):
                await self.build(clip, cuts, shape(fps))
            self.assertEqual(len(self.connection.calls), calls)
            self.assertUntouched()

    async def test_a_shifted_source_stops_the_build(self):
        """Should Resolve do the same with rates that are not known for it."""
        self.studio()
        clip, cuts = await self.plan(INTERVIEW)
        with mock.patch.object(Clip, "runs_in", lambda *_: True), self.assertRaisesRegex(BuildError, "素材の別の場所") as caught:
            await self.build(clip, cuts, shape("25"))
        self.assertEqual(caught.exception.timeline["name"], "新規")

    async def test_the_seconds_of_resolve_are_not_trusted_alone(self):
        """They show the planned place even when another one is on the screen."""
        for shift, problem in ((884, "素材の使用位置が +884 フレーム違います"), (500, "素材の使用位置を確かめられません")):  # 884 is a thousandth of 10:14
            self.studio()
            clip, cuts = await self.plan(INTERVIEW)
            with mock.patch.object(Item, "GetSourceStartFrame", lambda x, shift=shift: math.floor(x.source - x.clip.first) + shift):
                report = await self.build(clip, cuts)
            self.assertFalse(report["ok"])
            self.assertIn(problem, report["cuts"][0]["problem"])


class SafetyTest(BuildCase):
    async def test_resolve_made_another_format(self):
        self.studio()
        self.resolve.open.pool.sabotage = {"timelineFrameRate": 24.0}
        clip, cuts = await self.plan(PROGRAMME)
        with self.assertRaisesRegex(BuildError, "指定と違う設定"):
            await self.build(clip, cuts)
        self.assertUntouched()

    async def test_out_point_convention_is_measured_not_assumed(self):
        self.studio()
        self.addCleanup(setattr, MediaPool, "end_inclusive", False)
        MediaPool.end_inclusive = True
        for name in (PROGRAMME, INTERVIEW):
            clip, cuts = await self.plan(name)
            self.assertTrue((await self.build(clip, cuts, name=name))["ok"], name)

    async def test_nothing_is_written_when_another_project_is_open(self):
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)
        first, other = self.resolve.open, self.resolve.projects["別の番組"]
        self.resolve.open = other
        with self.assertRaisesRegex(ScriptFailure, "プロジェクトが"):
            await builder.build(self.api, first.uid, clip, cuts, clip.format, Options("新規"), lambda _: None)
        self.assertEqual((len(first.timelines), len(other.timelines)), (1, 0))

    async def test_project_switched_in_the_middle(self):
        """The switch happens after the empty timeline was created. Nothing may land elsewhere."""
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)
        first, other = self.resolve.open, self.resolve.projects["別の番組"]

        def switch(script):
            if scripts.BUILD_FILL in script:
                self.resolve.open = other

        self.connection.before_script = switch
        with self.assertRaises(BuildError) as caught:
            await self.build(clip, cuts)
        self.assertEqual(caught.exception.timeline["name"], "新規")
        self.assertEqual((len(other.timelines), len(first.timelines[0].video[0])), (0, 3))

    async def test_name_taken_and_rendering(self):
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)
        with self.assertRaisesRegex(BuildError, "同じ名前"):
            await self.build(clip, cuts, name="本編_納品版")
        self.resolve.open.rendering = True
        with self.assertRaisesRegex(BuildError, "レンダリング中"):
            await self.build(clip, cuts)
        self.assertUntouched()

    async def test_no_answer_after_creating_is_reported_with_the_leftover(self):
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)

        def lose_answer(script):
            if scripts.BUILD_CREATE in script:
                self.connection.before_script = None
                self.connection._script(script)
                return ToolResult(False, error="90 秒待っても応答がありません。", uncertain=True)

        self.connection.before_script = lose_answer
        with self.assertRaises(BuildError) as caught:
            await self.build(clip, cuts)
        self.assertEqual(caught.exception.timeline["name"], "新規")
        await builder.discard(self.api, self.resolve.open.uid, caught.exception.timeline, None)
        self.assertUntouched()

    async def test_the_leftover_is_found_while_the_connection_comes_back(self):
        """A timeout restarts the connection, so the first look for the leftover fails."""
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)
        down = 0

        def lose_answer(script):
            nonlocal down
            if scripts.BUILD_CREATE in script:
                self.connection._script(script)
                down = 2
                return ToolResult(False, error="90 秒待っても応答がありません。", uncertain=True)
            if down:
                down -= 1
                return ToolResult(False, error="接続し直しています。")

        self.connection.before_script = lose_answer
        with mock.patch.object(builder, "LOOK_AGAIN", (0, 0, 0, 0)), self.assertRaises(BuildError) as caught:
            await self.build(clip, cuts)
        self.assertEqual((caught.exception.timeline or {}).get("name"), "新規")

        def never(script):
            if scripts.BUILD_CREATE in script:
                self.connection.before_script = lambda _: ToolResult(False, error="つながっていません。")
                return ToolResult(False, error="90 秒待っても応答がありません。", uncertain=True)

        self.connection.before_script = never
        with mock.patch.object(builder, "LOOK_AGAIN", (0, 0)), self.assertRaisesRegex(BuildError, "「二つ目」で始まる名前のものが作られていないか") as caught:
            await self.build(clip, cuts, name="二つ目")
        self.assertIsNone(caught.exception.timeline)

    async def test_a_wrong_format_that_cannot_be_removed(self):
        self.studio()
        self.resolve.open.pool.sabotage = {"timelineFrameRate": 24.0}
        clip, cuts = await self.plan(PROGRAMME)
        with mock.patch.object(MediaPool, "DeleteTimelines", lambda *_: False), self.assertRaisesRegex(BuildError, "削除できませんでした") as caught:
            await self.build(clip, cuts)
        self.assertEqual(caught.exception.timeline["name"], "新規")

    async def test_the_timeline_is_known_as_soon_as_it_exists(self):
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)
        known = []
        options = Options("新規", "01:00:00;00")
        await builder.build(self.api, self.resolve.open.uid, clip, cuts, clip.format, options, lambda _: None, lambda t: known.append((t, len(self.resolve.open.current.video[0]))))
        self.assertEqual([(t["name"], placed) for t, placed in known], [("新規", 0)])

    async def test_marks_that_did_not_take(self):
        marks = [{"color": "Brown", "disable": n % 2 == 0, "marker": {"color": "Red", "name": f"{n}", "note": "", "duration": 1}} for n in range(5)]
        calls = {"n": 0}

        def sometimes(self, value):
            calls["n"] += 1
            self.enabled = bool(value) if calls["n"] == 1 else self.enabled
            return calls["n"] == 1

        for target, name, broken, label in (
            (Item, "SetClipEnabled", sometimes, "外す候補の無効化"), (Item, "SetClipEnabled", lambda *_: True, "外す候補の無効化"),
            (Timeline, "AddMarker", lambda *_: False, "マーカー"), (Item, "SetClipColor", lambda *_: False, "色分け"),
        ):  # fmt: skip
            self.studio()
            clip = await self.clip(PROGRAMME)
            cuts = [_Span(n * 100, n * 100 + 60) for n in range(5)]
            with mock.patch.object(target, name, broken):
                report = await self.build(clip, cuts, marks=[{**m, "marker": dict(m["marker"])} for m in marks])
            self.assertEqual(([c["label"] for c in report["checks"] if not c["ok"]], report["ok"]), ([label], False), name)

    async def test_measuring_notices_what_is_wrong(self):
        self.studio()
        clip, cuts = await self.plan(PROGRAMME)

        def nudge(script):
            if scripts.TIMELINE_ITEMS in script:
                item = self.resolve.open.current.video[0][2]
                item.start, item.source = item.start + 2, item.source + 30

        self.connection.before_script = nudge
        report = await self.build(clip, cuts)
        self.assertFalse(report["ok"])
        self.assertIn("素材の使用位置が +30 フレーム違います", report["cuts"][2]["problem"])

    async def test_discard_only_removes_the_timeline_it_was_given(self):
        self.studio()
        finished = self.resolve.open.timelines[0]
        with self.assertRaisesRegex(ScriptFailure, "名前が変わっています"):
            await builder.discard(self.api, self.resolve.open.uid, {"id": finished.uid, "name": "新規"}, None)
        self.assertUntouched()

    async def test_sound(self):
        """Dual mono becomes one stereo track; other layouts stay as they are."""
        self.studio()
        for name, tracks in ((PROGRAMME, ["stereo"]), (STREET, ["mono"] * 4), (SILENT, ["mono"])):
            clip, cuts = await self.plan(name)
            report = await self.build(clip, cuts, name=name)
            timeline = self.resolve.open.current
            self.assertEqual(timeline.audio_types, tracks, name)
            if name == PROGRAMME:
                self.assertEqual(report["audio"], [{"track": "A1", "type": "stereo", "clips": len(cuts), "transitions": len(cuts) - 1}])

    async def test_a_fade_is_never_longer_than_the_last_cut(self):
        """Resolve refuses such a fade, and then there would be none at all."""
        self.studio()
        clip = await self.clip(PROGRAMME)
        cuts = [_Span(100, 200), _Span(400, 409)]
        shown = builder.preview(cuts, clip, clip.format, Options("新規", "01:00:00;00", fade_out_seconds=0.67), [])
        self.assertIn("音声を 9 フレームでフェードアウト", [c["value"] for c in shown["changes"]])
        self.assertTrue((await self.build(clip, cuts, crossfade_seconds=0.0))["ok"])
        self.assertEqual(self.resolve.open.current.audio[0][-1].fades, {"FadeIn": 0, "FadeOut": 18})  # fields

    async def test_used_ranges_of_a_finished_edit(self):
        for fps in ("24", "23.976", "29.97"):
            self.studio(fps=fps)
            clip = await self.clip()
            timeline = await self.api.timeline_items(self.resolve.open.uid, None)
            self.assertEqual(builder.used_ranges(timeline, clip), [(60, 540), (1500, 2100), (3000, 3900)])

    async def test_sound_alone_counts_as_use(self):
        """Interview sound under other pictures: the words are used, whatever is shown."""
        self.studio()
        clip = await self.clip()
        timeline = self.resolve.open.current
        del timeline.video[0][1]
        state = await self.api.timeline_items(self.resolve.open.uid, None)
        self.assertEqual(builder.used_ranges(state, clip), [(60, 540), (1500, 2100), (3000, 3900)])
        timeline.video[0].clear()
        state = await self.api.timeline_items(self.resolve.open.uid, None)
        self.assertEqual(len(builder.used_ranges(state, clip)), 3)


if __name__ == "__main__":
    unittest.main()
