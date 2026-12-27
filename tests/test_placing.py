"""Placing and moving from the chat: no command leaves the app unless it has just seen that it is safe.

Everything goes the whole way, from the call of the model to what reaches the tool server. test_sibling.py runs
the same against the code of davinci-resolve-mcp itself.
"""

import asyncio

from uncheval.config import AppConfig
from uncheval.mcp_bridge import ToolResult
from uncheval.resolve_scripts import FIND_CLIPS, TIMELINE_ITEMS
from uncheval.timecode import Rate
from uncheval.tool_policy import ALWAYS_ASKED

from .fakes.fake_resolve import Clip, Item, Sound
from .helpers import INTERVIEW, PROGRAMME, broadcast_timeline
from .test_agent import AgentCase

CINEMA, FILM_25, PHONE_30 = "シネマ_24p.mov", "街歩き_25i.mxf", "縦動画_30p.mp4"
MODES = ("auto", "destructive", "always")


class PlacingCase(AgentCase):
    """A timeline at 59.94i or 59.94p with six shots in a row on V1, A1 and A2, each 120 counts long."""

    def ready(self, mode="auto", **more):
        self.studio(fps="29.97")
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode=mode, tool_profile="full", enabled_tools=["timeline_create"])
        self.timeline = broadcast_timeline(self.resolve, **more)
        self.first = self.timeline.first

    def clear(self, n):
        """Takes a shot away with all its sounds, so that a gap of 120 counts is left."""
        self.timeline.DeleteClips([track[n] for track in self.timeline.video[:1] + self.timeline.audio])

    def put(self, at, frames, clip=PROGRAMME, **more):
        """Something that a person places by hand."""
        return self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": self.source(clip), "startFrame": 0, "endFrame": frames, "recordFrame": self.first + at, **more}])[0]

    def picture(self):
        """Everything that a command could change."""
        project = self.resolve.open
        tracks = lambda t: [[(x.uid, x.start, x.end, x.source, x.source_end, x.enabled, x.name) for x in track] for track in t.everything]  # noqa: E731
        timelines = [(t.uid, t.name, dict(t.settings), dict(t.markers), tracks(t)) for t in project.timelines]
        return timelines, project.current and project.current.uid, [c.uid for c in project.pool.root.clips], dict(project.settings), project.saves

    def ask_for(self, name, args):
        self.connection.calls.clear()
        self.fake.replies = [{"text": "", "calls": [(name, args)]}, "はい。"]
        self.before = self.picture()
        self.agent.send("お願いします")

    def assertNothingSent(self, why=""):
        self.assertEqual(self.ran(), [], why)
        self.assertEqual(self.picture(), self.before, why)

    async def refused(self, name, args, words, why=""):
        """Nobody is even asked."""
        await self.agent.reset()
        self.ask_for(name, args)
        await self.finished()
        card = self.entries("tool")[-1]
        self.assertEqual((card["state"], words in card["summary"]), ("failed", True), (why, name, args, card["summary"]))
        self.assertIn("実行していません", card["summary"], "a refusal says that nothing was done")
        self.assertNothingSent(why)

    async def finished(self):
        """Until the answer is complete. A card that nobody expected fails the test, instead of waiting for ever."""
        task, patience = self.agent._task, 50
        while task and not task.done():
            patience -= any(card["state"] == "waiting" for card in self.entries("tool"))
            if not patience:
                await self.agent.stop()
                self.fail(f"asked for something that has to be refused or decided: {self.entries('tool')[-1]}")
            await asyncio.sleep(0.01)
        if task:
            await task
        self.assertFalse(self.agent.running)

    async def allowed(self, name, args, why=""):
        """Asked for, and then done. Returns what was sent."""
        await self.agent.reset()
        self.ask_for(name, args)
        card = await self.until_waiting()
        self.assertNothingSent("not before the answer")
        self.agent.approve(card["id"], True)
        await self.finished()
        self.assertEqual(card["state"], "done", (why, name, args, card["summary"], card["told"]))
        return next(given for tool, given in self.connection.calls if tool == name)

    async def undecided(self, name, args, meanwhile, words, why=""):
        """Something happens while the card is open. The answer is yes, and still nothing is sent."""
        await self.agent.reset()
        self.ask_for(name, args)
        card = await self.until_waiting()
        meanwhile()
        self.before = self.picture()
        self.agent.approve(card["id"], True)
        await self.finished()
        self.assertEqual((card["state"], words in card["summary"]), ("skipped", True), (why, name, card["summary"]))
        self.assertNothingSent(why)


class PlaceTest(PlacingCase):
    async def test_one_frame_too_many(self):
        """Exactly into a gap goes, right behind and right in front of others. One frame more does not, on either side."""
        for interlaced, frame, whole in ((True, 2, 60), (False, 1, 120)):
            material = PROGRAMME if interlaced else "ドローン_5994p.mov"
            for early, frames, fits in ((0, whole, True), (0, whole + 1, False), (1, whole, False), (-1, whole, False), (-1, whole - 1, True), (1, 1, False), (0, 1, True)):
                self.ready(interlaced=interlaced)
                self.clear(1)
                name, args = "edit_add_clips", {"clips": [material], "record_frame": self.first + 120 - early * frame, "source_start_frame": 0, "source_end_frame": frames}
                why = f"{'59.94i' if interlaced else '59.94p'}, {early} early, {frames} long"
                if fits:
                    await self.allowed(name, args, why)
                    self.assertEqual((self.item(1).start, self.item(1).end), (args["record_frame"], args["record_frame"] + frames * frame), why)
                else:
                    await self.refused(name, args, "上書きはしません", why)

    async def test_several_in_a_row(self):
        """They need the room of all of them together. Each of these would fit alone."""
        for frames, fits in ((30, True), (31, False)):
            self.ready()
            self.clear(1)
            args = {"clips": [PROGRAMME, PROGRAMME], "record_frame": self.first + 120, "source_start_frame": 0, "source_end_frame": frames}
            await (self.allowed("edit_add_clips", args) if fits else self.refused("edit_add_clips", args, "上書きはしません"))
            self.assertEqual(len(self.timeline.video[0]), 5 + 2 * fits)

    async def test_one_frame_too_far(self):
        """The same for moving. Here Resolve would overwrite the other clip without a word."""
        for interlaced, frame in ((True, 2), (False, 1)):
            for off, fits in ((0, True), (-1, False), (1, False)):
                self.ready(interlaced=interlaced)
                self.clear(1)
                shot = self.item(-1)
                name, args = "edit_move_clip", {"item_id": shot.uid, "start_frame": self.first + 120 + off * frame}
                why = f"{'59.94i' if interlaced else '59.94p'}, {off} off"
                if fits:
                    await self.allowed(name, args, why)
                    self.assertEqual((shot.start, [len(track) for track in self.timeline.everything]), (args["start_frame"], [5, 5, 5]), why)
                else:
                    await self.refused(name, args, "あるため、移動できません", why)

    async def test_right_behind_the_last_clip(self):
        self.ready()
        end = self.timeline.GetEndFrame()
        await self.allowed("edit_add_clips", {"clips": [PROGRAMME], "record_frame": end, "source_start_frame": 0, "source_end_frame": 30})
        await self.refused("edit_add_clips", {"clips": [PROGRAMME], "record_frame": end + 58, "source_start_frame": 0, "source_end_frame": 30}, "上書きはしません")
        await self.allowed("edit_move_clip", {"item_id": self.item(0).uid, "start_frame": end + 60})
        await self.refused("edit_move_clip", {"item_id": self.item(0).uid, "start_frame": end + 178}, "あるため、移動できません")

    async def test_the_sound_needs_room_too(self):
        """The picture would fit. One of its sounds would reach one frame into another sound."""
        for lane in (1, 2):
            for again in (("edit_add_clips", {"source_end_frame": 59}), ("edit_add_clips", {"media_type": "video"}), ("edit_move_clip", {"move_linked": False})):
                self.ready()
                self.clear(1)
                wall = self.put(238, 1, trackIndex=lane, mediaType=2)
                self.assertEqual((wall.start, wall.end), (self.first + 238, self.first + 240))
                place = {"clips": [PROGRAMME], "record_frame": self.first + 120, "source_start_frame": 0, "source_end_frame": 60}
                calls = {"edit_add_clips": place, "edit_move_clip": {"item_id": self.item(-1).uid, "start_frame": self.first + 120}}
                name, less = again
                await self.refused(name, calls[name], f"A{lane}「", f"A{lane}")
                await self.allowed(name, {**calls[name], **less}, "shorter, or without the sound")

    async def test_a_sound_that_is_longer_than_its_picture(self):
        """The clip that is moved fits into the gap. The sound that goes with it does not."""
        self.ready()
        self.clear(1)
        shot, sound = self.item(-1), self.sound(-1)
        self.assertTrue(self.connection.handlers["edit_trim_clip"][1](item_id=sound.uid, trim_end_frames=-2, update_linked=False)["ok"])
        self.assertEqual((sound.start, sound.end - shot.end), (shot.start, 2))
        await self.refused("edit_move_clip", {"item_id": shot.uid, "start_frame": self.first + 120}, "A1「")
        await self.allowed("edit_move_clip", {"item_id": shot.uid, "start_frame": self.first + 720})

    async def test_sound_that_ends_between_two_frames(self):
        """Resolve allows that for sound, and gives a whole number unless it is asked for more."""
        self.ready(interlaced=False)
        last = self.sound(-1)
        end, last.end = self.timeline.GetEndFrame(), last.end + 0.4
        self.assertEqual((last.GetEnd(), last.GetEnd(True)), (end, end + 0.4))
        place = {"clips": ["ドローン_5994p.mov"], "source_start_frame": 0, "source_end_frame": 60}
        await self.refused("edit_add_clips", {**place, "record_frame": end}, "上書きはしません")
        await self.refused("edit_move_clip", {"item_id": self.item(0).uid, "start_frame": end}, "あるため、移動できません")
        await self.allowed("edit_add_clips", {**place, "record_frame": end + 1})

    async def test_a_length_that_is_no_whole_frame(self):
        """61 frames at 59.94 are thirty and a half at 29.97. Resolve would leave the half out, and nobody would know."""
        for frames, fits in ((60, True), (61, False), (62, False), (59, True)):
            self.ready()
            self.clear(1)
            self.put(180, 60, clip="ドローン_5994p.mov")
            args = {"clips": ["ドローン_5994p.mov"], "record_frame": self.first + 120, "source_start_frame": 0, "source_end_frame": frames}
            await (self.allowed("edit_add_clips", args, frames) if fits else self.refused("edit_add_clips", args, "上書きはしません", frames))

    async def test_a_sound_file_tells_only_whole_frames(self):
        """Two seconds are 119.88 counts, and the file says 119. So there may be some more of it."""
        for gap, fits in ((119, False), (120, True)):
            self.ready(interlaced=False)
            self.clear(1)
            self.resolve.open.pool.root.clips.append(Sound(self.resolve.open, "曲.wav", "2"))
            args = {"clips": ["曲.wav"], "record_frame": self.first + 240 - gap}
            await (self.allowed("edit_add_clips", args, gap) if fits else self.refused("edit_add_clips", args, "上書きはしません", gap))

    async def test_a_clip_is_not_in_its_own_way(self):
        self.ready()
        self.clear(1)
        shot = self.item(0)
        await self.allowed("edit_move_clip", {"item_id": shot.uid, "start_frame": self.first + 2}, "one frame on, over its own old place")
        self.assertEqual({x.start for x in (shot, self.sound(0), self.timeline.audio[1][0])}, {self.first + 2})
        # But a sound that stays behind is, for the sound that is moved to its track.
        await self.refused("edit_move_clip", {"item_id": self.sound(0).uid, "track_index": 2, "move_linked": False}, "A2「")

    async def test_a_track_that_is_not_there(self):
        """Resolve would make it. Nobody has seen it then."""
        self.ready()
        shot = self.item(-1)
        await self.refused("edit_move_clip", {"item_id": shot.uid, "track_index": 2}, "V2とA3 がまだありません")
        self.timeline.AddTrack("video")
        self.timeline.AddTrack("audio")
        await self.allowed("edit_move_clip", {"item_id": shot.uid, "track_index": 2, "start_frame": self.first + 900})
        self.assertEqual([len(track) for track in self.timeline.everything], [5, 1, 5, 6, 1])

    async def test_a_move_to_nowhere(self):
        self.ready()
        await self.refused("edit_move_clip", {"item_id": self.item().uid}, "指定がありません")


class RateTest(PlacingCase):
    async def test_material_on_the_other_side(self):
        """Rates like 29.97 stay with one another, and whole ones too: also 25 fps, which Resolve did place where it was asked to."""
        for name, fits in ((PROGRAMME, True), (INTERVIEW, True), ("ドローン_5994p.mov", True), (CINEMA, False), (FILM_25, False), (PHONE_30, False), ("映像のみ_50p.mov", False)):
            self.ready()
            args = {"clips": [name], "source_start_frame": 0, "source_end_frame": 24}
            await (self.allowed("edit_add_clips", args, name) if fits else self.refused("edit_add_clips", args, "またぐ", name))
            other = self.resolve.open.pool.CreateEmptyTimeline("別の設定")  # follows the project, like most
            other.SetSettings({"useCustomSettings": "1", "timelineFrameRate": "24"})
            self.resolve.open.current, args["record_frame"] = other, other.first
            await (self.allowed("edit_add_clips", args, name) if not fits else self.refused("edit_add_clips", args, "またぐ", name))

    async def test_a_clip_that_is_already_on_the_wrong_timeline(self):
        """Somebody else has put it there. This app leaves it where it is, also when only its sound is on the other side."""
        self.ready()
        shot = self.put(900, 24, clip=CINEMA)
        await self.refused("edit_move_clip", {"item_id": shot.uid, "position_sec": 60}, f"「{CINEMA}」は 24 fps")
        mixed = self.item(0)
        sound = self.put(2000, 24, clip=FILM_25, mediaType=2)
        mixed.mates.add(sound.uid)
        await self.refused("edit_move_clip", {"item_id": mixed.uid, "position_sec": 60}, f"「{FILM_25}」は 25 fps")
        await self.allowed("edit_move_clip", {"item_id": mixed.uid, "position_sec": 60, "move_linked": False})

    async def test_a_rate_that_cannot_be_read(self):
        """Offline media, or a clip whose material is gone. The timeline can be the one that tells none."""
        for given in ("", None, "—"):
            self.ready()
            self.without_rate(PROGRAMME, given)
            await self.refused("edit_add_clips", {"clips": [PROGRAMME]}, "fps を読み取れない", given)
            await self.refused("edit_move_clip", {"item_id": self.item().uid, "position_sec": 60}, "fps を読み取れない", given)
        self.ready()
        for x in (self.item(), self.sound()):
            x.clip, x.mates = None, set()
        await self.refused("edit_move_clip", {"item_id": self.item().uid, "position_sec": 60}, "fps を確かめられません")
        for given in ("", None, "0"):
            self.ready()
            self.timeline.settings["timelineFrameRate"] = given
            shot = self.item().uid
            for name, args in (("edit_add_clips", {"clips": [PROGRAMME], "record_frame": self.first + 900}), ("edit_move_clip", {"item_id": shot, "start_frame": self.first + 900})):
                with self.subTest(name, rate=given):
                    self.connection.before_script = lambda script: ToolResult(True, self.read_without_rate(script))
                    await self.refused(name, args, "読み取れず")

    def without_rate(self, name, given):
        clip = self.source(name)
        told = clip.GetClipProperty
        clip.GetClipProperty = lambda key=None: {**told(), "FPS": given} if key is None else {**told(), "FPS": given}.get(key, "")

    def read_without_rate(self, script):
        """The timeline as it is, only without its rate: the stand-in needs one to count with."""
        given, self.timeline.settings["timelineFrameRate"] = self.timeline.settings["timelineFrameRate"], 59.94
        try:
            answer = self.connection._script(script)
        finally:
            self.timeline.settings["timelineFrameRate"] = given
        for holder in (answer["result"], (answer["result"] or {}).get("timeline") if isinstance(answer["result"], dict) else None):
            if isinstance(holder, dict) and isinstance(holder.get("format"), dict):
                holder["format"]["timelineFrameRate"] = given
        return answer

    async def test_material_without_a_rate_of_its_own(self):
        """Sound files go anywhere. Resolve gives the rate of the project for them, which is 24 here."""
        self.ready()
        project = self.resolve.open
        project.pool.root.clips.append(Sound(project, "曲.wav", "2"))
        self.source("曲.wav").rate = Rate.parse("24")
        await self.allowed("edit_add_clips", {"clips": ["曲.wav"], "record_frame": self.first + 900})
        await self.allowed("edit_move_clip", {"item_id": self.timeline.audio[0][-1].uid, "start_frame": self.first + 1100})

    async def test_stills(self):
        """Nobody has seen yet what Resolve does with them. It quit once while a script dealt with some, so they are asked for nothing special either."""
        for fps in ("24", "29.97"):  # the rate of the timeline does not make them fit
            self.ready()
            still, asked = Clip("題字.png", fps, 1, "00:00:00:00", (1920, 1080), audio=()), []
            for name in ("GetAudioMapping", "GetMarkInOut", "ExportFrame", "GetTranscription"):
                setattr(still, name, lambda *_, name=name: asked.append(name))
            self.resolve.open.pool.root.clips.append(still)
            lying = Item("video", still, self.first + 900, self.first + 960, 0, 60)
            lying.timeline = self.timeline
            self.timeline.video[0].append(lying)
            for tool, args in (
                ("edit_add_clips", {"clips": [still.name], "record_frame": self.first + 1200}),
                ("edit_add_clips", {"clips": [still.name], "record_frame": self.first + 1200, "source_start_frame": 0, "source_end_frame": 48, "media_type": "video"}),
                ("edit_add_clips", {"clips": [PROGRAMME, still.uid], "record_frame": self.first + 1200, "source_start_frame": 0, "source_end_frame": 48}),
                ("edit_move_clip", {"item_id": lying.uid, "start_frame": self.first + 1200}),
                ("timeline_create", {"name": "題字だけ", "clips": [still.name], "fps": float(fps)}),
                ("studio_build_timeline", {"clip_id": still.uid, "name": "題字だけ", "cuts": [{"start_tc": "00:00:00:00", "end_tc": "00:00:00:01"}]}),
            ):
                await self.refused(tool, args, "は静止画です", (fps, tool))
            self.assertEqual(asked, [], fps)

    async def test_titles(self):
        """Standard ones run at the rate of the timeline. Text+ looks like a clip whose material is lost, and nobody can tell."""
        for kind, fits in (("generator", True), ("video", False)):
            self.ready()
            title = Item(kind, None, self.first + 900, self.first + 960, 0, 60, "題")
            title.timeline = self.timeline
            self.timeline.video[0].append(title)
            args = {"item_id": title.uid, "start_frame": self.first + 1200}
            await (self.allowed("edit_move_clip", args) if fits else self.refused("edit_move_clip", args, "素材と結び付いていない"))


class UnseenTest(PlacingCase):
    """What the app cannot see, it does not touch."""

    def both(self):
        return ("edit_add_clips", {"clips": [PROGRAMME], "record_frame": self.first + 900}), ("edit_move_clip", {"item_id": self.item().uid, "start_frame": self.first + 900})

    def failing(self, *bodies):
        """Reading breaks off, for these scripts only."""
        marks = [body.strip().splitlines()[1] + "\n" + body.strip().splitlines()[2] for body in bodies]
        self.connection.before_script = lambda script: ToolResult(False, error="STUDIO:RENDERING") if any(mark in script for mark in marks) else None

    async def test_reading_fails(self):
        for body, tools in ((TIMELINE_ITEMS, (0, 1)), (FIND_CLIPS, (0,))):
            self.ready()
            self.failing(body)
            for n in tools:
                await self.refused(*self.both()[n], "読み取れず")

    async def test_only_a_part_was_read(self):
        self.ready()
        read = self.api.timeline_items

        async def a_part(*args, **more):
            return {**await read(*args, **more), "truncated": True}

        self.api.timeline_items = a_part
        for name, args in self.both():
            await self.refused(name, args, "読み取れず")

    async def test_without_the_server_that_reads(self):
        """The tools are not even offered then. A model that calls them all the same gets nowhere."""
        self.ready()
        tools = self.both()
        reading = self.connection.handlers.pop("run_script")
        rows = {row["name"]: row for row in self.agent.toolbox()}
        for name, args in tools:
            self.assertEqual((rows[name]["on"], rows[name]["enabled"], "確かめられない" in rows[name]["reason"]), (False, True, True))
            await self.refused(name, args, "確かめられない")
        self.assertTrue(rows["edit_trim_clip"]["on"], "other changes are asked for, with a warning")
        self.connection.handlers["run_script"] = reading
        self.assertTrue(all(row["on"] for row in self.agent.toolbox() if row["name"] in dict(tools)))

    async def test_sounds_that_cannot_be_counted(self):
        self.ready()
        clip = self.source(PROGRAMME)
        told = clip.GetClipProperty
        clip.GetClipProperty, clip.GetAudioMapping = lambda key=None: {**told(), "Audio Ch": ""}, lambda: ""
        args = {"clips": [PROGRAMME], "record_frame": self.first + 900}
        await self.refused("edit_add_clips", args, "音声が何本あるか")
        await self.allowed("edit_add_clips", {**args, "media_type": "video"})

    async def test_a_length_that_cannot_be_read(self):
        self.ready()
        clip = self.source(PROGRAMME)
        told = clip.GetClipProperty
        clip.GetClipProperty = lambda key=None: {**told(), "Frames": "", "Duration": ""}
        await self.refused("edit_add_clips", {"clips": [PROGRAMME], "record_frame": self.first + 900}, "長さを読み取れない")

    async def test_linked_clips_that_are_nowhere(self):
        self.ready()
        shot = self.item()
        shot.GetLinkedItems = lambda: [Item("audio", None, 0, 1, 0, 1)]
        args = {"item_id": shot.uid, "start_frame": self.first + 900}
        await self.refused("edit_move_clip", args, "リンクしたクリップの一部が見つからず")
        await self.allowed("edit_move_clip", {**args, "move_linked": False})

    async def test_material_that_is_not_clear(self):
        """Two with the same name. The server would refuse them as well, but not everything that is a name."""
        self.ready()
        twin = Clip(PROGRAMME, "29.97", 900, "00:00:00:00", (1920, 1080))
        self.resolve.open.pool.root.clips.append(twin)
        await self.refused("edit_add_clips", {"clips": [PROGRAMME], "record_frame": self.first + 900}, "同じ名前のものが複数")
        sent = await self.allowed("edit_add_clips", {"clips": [twin.uid], "record_frame": self.first + 900})
        self.assertEqual(sent["clips"], [twin.uid])


class AskingTest(PlacingCase):
    def four(self):
        clip = self.source(PROGRAMME).uid
        return {
            "edit_add_clips": {"clips": [PROGRAMME], "record_frame": self.first + 900},
            "edit_move_clip": {"item_id": self.item().uid, "start_frame": self.first + 900},
            "timeline_create": {"name": "新しい版", "clips": [PROGRAMME], "fps": 29.97},
            "studio_build_timeline": {"clip_id": clip, "name": "抜粋", "cuts": [{"start_tc": "01:00:00;00", "end_tc": "01:00:02;00"}]},
        }

    def test_all_of_them(self):
        self.ready()
        self.assertEqual(set(self.four()), ALWAYS_ASKED)

    async def test_every_setting_asks_and_a_no_sends_nothing(self):
        """Also the setting that leaves out most questions. A refusal, or a stop while the card is open, changes nothing at all."""
        for mode in MODES:
            for name in ALWAYS_ASKED:
                for stopped in (False, True):
                    with self.subTest(name, mode=mode, stopped=stopped):
                        self.ready(mode)
                        self.ask_for(name, self.four()[name])
                        card = await self.until_waiting()
                        self.assertNothingSent()
                        await self.agent.stop() if stopped else self.agent.approve(card["id"], False)
                        await self.finished()
                        self.assertEqual(card["state"], "skipped" if stopped else "denied")
                        self.assertNothingSent()
                        self.assertHistoryComplete()

    async def test_one_yes_is_for_one_call(self):
        """Two moves in one answer of the model. The second one is asked for again, and stays undone."""
        self.ready()
        calls = [("edit_move_clip", {"item_id": self.item(n).uid, "start_frame": self.first + 900 + 200 * n}) for n in (0, 1)]
        self.fake.replies = [{"text": "", "calls": calls}, "はい。"]
        self.agent.send("動かして")
        first = await self.until_waiting()
        self.agent.approve(first["id"], True)
        while first["state"] != "done":
            await asyncio.sleep(0.01)
        second = await self.until_waiting()
        self.assertNotEqual(first["id"], second["id"])
        self.agent.approve(second["id"], False)
        await self.finished()
        self.assertEqual(self.ran(), ["edit_move_clip"])

    async def test_what_is_sent_is_what_was_looked_at(self):
        self.ready()
        sent = await self.allowed("edit_add_clips", {"clips": [PROGRAMME.upper()], "position_tc": "01:00:15;00", "source_start_tc": "01:00:00;00", "source_end_tc": "01:00:01;00"})
        self.assertEqual(sent, {"clips": [self.source(PROGRAMME).uid], "track_index": 1, "record_frame": self.first + 900, "source_start_frame": 450, "source_end_frame": 480, "media_type": "all"})
        shot = self.item(0)
        sent = await self.allowed("edit_move_clip", {"item_id": shot.uid, "position_sec": 30})
        self.assertEqual(sent, {"item_id": shot.uid, "start_frame": self.first + 1798, "move_linked": True})


class MeanwhileTest(PlacingCase):
    """Between the question and the answer anything can happen in Resolve."""

    def calls(self):
        place = {"clips": [PROGRAMME], "record_frame": self.first + 900, "source_start_frame": 0, "source_end_frame": 60}
        return {"edit_add_clips": place, "edit_move_clip": {"item_id": self.item(0).uid, "start_frame": self.first + 900}}

    async def test_the_place_is_taken(self):
        """By one frame, at its end. On the track of the picture or on one of the sound."""
        for name in ("edit_add_clips", "edit_move_clip"):
            for kind, lane in ((1, 1), (2, 1), (2, 2)):
                self.ready()
                await self.undecided(name, self.calls()[name], lambda kind=kind, lane=lane: self.put(1018, 1, mediaType=kind, trackIndex=lane), "確認した後にタイムラインが変わった", (kind, lane))
            self.ready()
            await self.agent.reset()
            self.ask_for(name, self.calls()[name])
            card = await self.until_waiting()
            self.put(1020, 1)  # right behind it
            self.agent.approve(card["id"], True)
            await self.finished()
            self.assertEqual((card["state"], self.ran()), ("done", [name]), "what does not matter stops nothing")

    async def test_other_things_that_change(self):
        def longer():
            shot = self.item(0)
            shot.end += 2

        def locked():
            self.timeline.SetTrackLock("audio", 2, True)

        def another():
            self.resolve.open.current = self.resolve.open.timelines[0]

        def another_project():
            self.resolve.open = self.resolve.projects["別の番組"]

        def gone():
            del self.connection.handlers["run_script"]

        def unreadable():
            self.connection.before_script = lambda _: ToolResult(False, error="STUDIO:RENDERING")

        def without_rate():
            RateTest.without_rate(self, PROGRAMME, "")

        def deleted():
            self.timeline.DeleteClips([self.item(0), self.sound(0), self.timeline.audio[1][0]])

        def other_points():
            self.source(PROGRAMME).SetMarkInOut(100, 200)

        both = [(locked, "変わった"), (another, "変わったため"), (another_project, "変わったため"), (gone, "確かめられない"), (unreadable, "確かめられなくなった"), (without_rate, "変わった")]
        only = {"edit_add_clips": [(other_points, "変わった")], "edit_move_clip": [(longer, "変わった"), (deleted, "変わった")]}
        for name, more in only.items():
            for meanwhile, words in (*both, *more):
                with self.subTest(name, meanwhile=meanwhile.__name__):
                    self.ready()
                    args = self.calls()[name]
                    if meanwhile is other_points:
                        args = {"clips": [PROGRAMME], "record_frame": self.first + 900}
                    before = self.resolve.open
                    await self.undecided(name, args, meanwhile, words)
                    self.resolve.open = before

    async def test_only_the_last_look_fails(self):
        """The first questions after the answer still work: which timeline is open, and what the material is."""
        for name in ("edit_add_clips", "edit_move_clip"):
            self.ready()
            await self.undecided(name, self.calls()[name], lambda: UnseenTest.failing(self, TIMELINE_ITEMS), "読み取れなくなった")

    async def test_the_last_look_comes_right_before_the_command(self):
        """Nothing else is read in between, so that no time is lost."""
        for name in ("edit_add_clips", "edit_move_clip"):
            self.ready()
            await self.allowed(name, self.calls()[name])
            order = [tool if tool != "run_script" else "look" if "GetItemListInTrack(kind, i) or []):" in args["script"] and "GetLinkedItems" in args["script"] else "read" for tool, args in self.connection.calls]
            self.assertEqual(order[order.index(name) - 1], "look", order)


class NewTimelineTest(PlacingCase):
    """The tool of the server that makes a timeline with clips on it. It is off unless somebody turns it on."""

    def ready(self, *args, **more):
        super().ready(*args, **more)
        self.connection.handlers["timeline_create"] = (self.connection.handlers["timeline_create"][0], lambda **_: {"ok": True})

    async def test_material_and_rate_have_to_go_together(self):
        self.ready()
        sent = await self.allowed("timeline_create", {"name": "新", "clips": [PROGRAMME, INTERVIEW], "fps": 29.97})
        self.assertEqual(sent["clips"], [self.source(PROGRAMME).uid, self.source(INTERVIEW).uid])
        await self.allowed("timeline_create", {"name": "空", "fps": 24})
        for args, words in (
            ({"clips": [PROGRAMME], "fps": 30}, "またぐ"),
            ({"clips": [PROGRAMME, FILM_25], "fps": 29.97}, f"「{FILM_25}」は 25 fps"),
            ({"clips": [CINEMA]}, "またぐ"),  # at the rate of the project, which is 29.97
            ({"clips": ["無い.mov"], "fps": 24}, "見つからない"),
        ):
            await self.refused("timeline_create", {"name": "新", **args}, words)
        RateTest.without_rate(self, PROGRAMME, "")
        await self.refused("timeline_create", {"name": "新", "clips": [PROGRAMME], "fps": 29.97}, "fps を読み取れない")

    async def test_a_name_that_is_taken(self):
        self.ready()
        await self.refused("studio_build_timeline", {"clip_id": self.source(PROGRAMME).uid, "name": self.timeline.name, "cuts": [{"start_tc": "01:00:00;00", "end_tc": "01:00:02;00"}]}, "すでに")

    async def test_nothing_to_read_it_with(self):
        self.ready()
        reading = self.connection.handlers.pop("run_script")
        await self.refused("timeline_create", {"name": "新", "clips": [PROGRAMME], "fps": 29.97}, "読み取れず")
        self.connection.handlers["run_script"] = reading
        self.connection.before_script = lambda script: ToolResult(False, error="STUDIO:RENDERING") if FIND_CLIPS.strip().splitlines()[1] in script else None
        await self.refused("timeline_create", {"name": "新", "clips": [PROGRAMME], "fps": 29.97}, "確かめられない")

    async def test_the_project_changes_its_rate_meanwhile(self):
        self.ready()
        await self.undecided("timeline_create", {"name": "新", "clips": [PROGRAMME]}, lambda: self.resolve.open.settings.update({"timelineFrameRate": 24.0}), "またぐ")
        self.ready()
        await self.undecided("timeline_create", {"name": "新", "clips": [PROGRAMME]}, lambda: setattr(self.source(PROGRAMME), "name", "別.mxf"), "見つからない")
