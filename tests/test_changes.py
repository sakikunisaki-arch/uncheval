"""What the chat says beforehand has to be what happens. The stand-in behaves as measured with Resolve 21.1.2."""

import math
import random
import re

from uncheval import changes
from uncheval.changes import Board, foresee
from uncheval.config import AppConfig
from uncheval.i18n import set_language
from uncheval.mcp_bridge import ToolResult
from uncheval.resolve_api import Clip as ResolveClip
from uncheval.resolve_api import format_of_timeline
from uncheval.timecode import Format, day_frames, frames_to_tc

from .fakes.fake_resolve import Clip, Item, Sound
from .helpers import INTERVIEW, PROGRAMME, broadcast_timeline
from .test_agent import AgentCase


class ForecastCase(AgentCase):
    async def board(self, *about) -> Board:
        return Board(await self.api.timeline_items(await self.api.project_id(), None, links=True, about=about))

    async def foresee(self, name, **args):
        material = await self.api.find_clips(await self.api.project_id(), args["clips"]) if "clips" in args else []
        told = foresee(name, args, await self.board(*[args["item_id"]] if name == "edit_move_clip" else []), material)
        self.assertEqual("何も実行していません" in told.refusal, bool(told.refusal), "a refusal says that nothing was done")
        return told

    def act(self, name, args):
        return self.connection.handlers[name][1](**args)

    def clear(self, n):
        """Takes a clip away with all its sounds, so that a gap is left."""
        timeline = self.resolve.open.current
        timeline.DeleteClips([track[n] for track in timeline.video[:1] + timeline.audio])


class ForecastTest(ForecastCase):
    async def test_empty_track_and_unreadable_track_are_distinct(self):
        self.studio()
        await self.api.refresh()
        timeline = self.resolve.open.current
        timeline.AddTrack("video")
        self.assertIsNone(timeline.GetItemListInTrack("video", 2))
        picture = await self.agent._picture_of_timeline()
        self.assertEqual(picture["items"]["video2"]["rows"], [])
        timeline.GetUniqueId = lambda: None
        self.assertIsNone(await self.agent._picture_of_timeline())

    async def test_empty_track_requires_a_stable_count_and_timeline_id(self):
        for failure in ("count", "missing", "id"):
            with self.subTest(failure=failure):
                self.studio()
                await self.api.refresh()
                timeline = self.resolve.open.current
                timeline.AddTrack("video")
                read = timeline.GetItemListInTrack
                attempts = 0

                def lose_track(kind, index):
                    nonlocal attempts
                    if (kind, index) == ("video", 2):
                        attempts += 1
                        if attempts == 2:
                            if failure == "id":
                                timeline.GetUniqueId = lambda: "other"
                            else:
                                timeline.GetTrackCount = lambda kind: None if failure == "missing" else 1
                    return read(kind, index)

                timeline.GetItemListInTrack = lose_track
                self.assertIsNone(await self.agent._picture_of_timeline())
                self.assertEqual(attempts, 2)

    async def test_retry_before_treating_a_track_as_empty(self):
        self.studio()
        await self.api.refresh()
        timeline = self.resolve.open.current
        read = timeline.GetItemListInTrack
        replies = iter([None, read("video", 1)])
        timeline.GetItemListInTrack = lambda kind, i: next(replies) if (kind, i) == ("video", 1) else read(kind, i)
        picture = await self.agent._picture_of_timeline()
        self.assertEqual([x["id"] for x in picture["items"]["video1"]["rows"]], [x.uid for x in timeline.video[0]])

    async def test_subframe_audio_fits_exactly_after_moving(self):
        self.studio(fps="29.97")
        timeline = broadcast_timeline(self.resolve, count=2, interlaced=False)
        sound, neighbour = self.sound(0), self.sound(1)
        sound.start, sound.end = timeline.first + 10.5, timeline.first + 20.5
        neighbour.start = timeline.first + 110
        args = {"item_id": sound.uid, "move_linked": False}
        self.assertTrue((await self.foresee("edit_move_clip", **args, start_frame=timeline.first + 101)).refusal)
        told = await self.foresee("edit_move_clip", **args, start_frame=timeline.first + 100)
        self.assertEqual(told.refusal, "")
        before = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertTrue(self.act("edit_move_clip", told.send)["ok"])
        after = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertEqual((sound.start, sound.end), (timeline.first + 100, neighbour.start))
        self.assertIn("動いた", changes.differences(before, after)[0])

    async def test_unknown_linked_lock_is_refused_before_approval(self):
        self.studio(fps="29.97")
        self.resolve.open.current.GetIsTrackLocked = lambda kind, index: None if kind == "audio" else False
        told = await self.foresee("edit_trim_clip", item_id=self.item().uid, trim_end_frames=2)
        self.assertIn("ロック状態", told.refusal)
        for args in ({}, {"ripple": True}, {"delete_all_gaps": True}):
            told = await self.foresee("edit_delete_clips", item_ids=[self.item().uid], **args)
            self.assertIn("ロック状態", told.refusal)
        told = await self.foresee("edit_delete_clips", item_ids=[self.item().uid], with_linked=False)
        self.assertEqual(told.refusal, "")

    async def test_still_duration_is_not_a_speed_change(self):
        self.studio()
        shot = self.item()
        shot.clip = Clip("still.png", "24", 1, "00:00:00:00", (1920, 1080), audio=())
        shot.source, shot.source_end = 0, 1
        for name, args in (("edit_trim_clip", {"item_id": shot.uid, "trim_end_frames": 1}),
                           ("edit_delete_clips", {"item_ids": [shot.uid]})):
            told = await self.foresee(name, **args)
            self.assertEqual((told.refusal, told.retimed), ("", []))

    async def test_every_loss_is_announced(self):
        """Random changes on random timelines: whatever loses something without being named was announced, and no move does."""
        dice = random.Random(7)
        seen = {"hit": 0, "refused": 0, "free": 0, "locked": 0, "moved": 0, "in the way": 0, "rate": 0}
        for round_ in range(75):
            self.studio(fps="29.97" if round_ % 6 else "24")  # its clips run at 29.97
            if round_ % 2:
                broadcast_timeline(self.resolve)
            timeline = self.resolve.open.current
            timeline.AddTrack("video")
            if round_ % 3 == 0:  # a sound that lasts longer than its picture
                self.act("edit_trim_clip", {"item_id": self.sound(0).uid, "trim_end_frames": -10, "update_linked": False})
            if round_ % 5 == 4:
                timeline.SetTrackLock(*dice.choice([("video", 1), ("video", 2), ("audio", 1)]), True)
            for _ in range(6):
                board = await self.board()
                name, args = self.any_change(dice, board)
                told = await self.foresee(name, **args)
                before = {key: row["end"] - row["start"] for key, (_, row) in board.clips.items()}
                if "をまたぐ" in told.refusal or name == "edit_move_clip" and "まだありません" in told.refusal:
                    seen["rate" if "をまたぐ" in told.refusal else "refused"] += 1
                    continue  # Resolve would do these, one way or the other
                if name == "edit_move_clip" and "あるため、移動できません" in told.refusal:
                    seen["in the way"] += 1
                    to = {} if (at := board.position(args, "start_frame")) is None else {"start_frame": at}
                    self.assertFalse(self.act(name, {**{k: v for k, v in args.items() if k in ("item_id", "track_index", "move_linked")}, **to})["ok"])
                    self.assertEqual(board.tracks, (await self.board()).tracks)
                    continue
                if told.refusal:
                    seen["locked" if "ロックされている" in told.refusal else "refused"] += 1
                    # With these, what Resolve does is not what anybody means.
                    if not any(reason in told.refusal for reason in ("範囲を外れて", "何もない", "より前には", "より前へ", "タイムラインの始まりにある", "量が 0")):
                        answer = self.act(name, told.send)
                        self.assertFalse(self.done(name, args, told, answer, board, await self.board()), (name, args, told.refusal))
                        if answer["ok"]:
                            break  # only a part of it happened, or in another place
                    continue
                answer = self.act(name, told.send)
                now = await self.board()
                self.assertTrue(self.done(name, args, told, answer, board, now), (name, args, told.send, answer))
                after = {key: row["end"] - row["start"] for key, (_, row) in now.clips.items()}
                named = {*(args.get("item_ids") or []), args.get("item_id"), *told.along}
                lost = {key for key, length in before.items() if key not in named and after.get(key, 0) < length}
                seen["hit" if lost else "moved" if name == "edit_move_clip" else "free"] += 1
                self.assertFalse(lost and name in ("edit_move_clip", "edit_add_clips", "edit_trim_clip"), (name, args))
                self.assertEqual(lost, set(told.hit), (name, args))
                self.assertEqual({key: (row["start"], row["end"]) for key, (_, row) in now.clips.items() if key in told.ends}, told.ends, (name, args, told.send))
                self.assertEqual(bool(told.hit), any(word in "".join(told.warnings) for word in ("上書き", "切り取られます", "一緒に消え")), told.warnings)
        self.assertGreater(min(seen.values()), 9, f"the dice have to reach every case: {seen}")

    def done(self, name, args, told, answer, old, new):
        """Whether the call did all that was asked. Resolve calls it a success when it did only a part."""
        if name == "edit_trim_clip" and told.refusal:
            before, after = (board.clips[args["item_id"]][1] for board in (old, new))
            return answer["ok"] and (before["start"], before["end"]) != (after["start"], after["end"])
        if not answer["ok"] or name != "edit_add_clips":
            return answer["ok"] and not set(args.get("item_ids") or []) & set(new.clips)
        kinds = [args.get("media_type") != other for other in ("audio", "video")]
        wanted = sum(kinds[0] + len(self.source(ref).audio) * kinds[1] for ref in args["clips"])
        return len(new.clips.keys() - old.clips.keys()) == wanted and self.as_asked(answer, args, told)

    def as_asked(self, answer, args, told):
        """Whether the clips lie where they should, in their full length."""
        timeline, at = self.resolve.open.current, told.send.get("record_frame")
        if at is None:  # it was refused for another reason than the place
            return True
        for ref, row in zip(args["clips"], answer["items"], strict=True):
            clip = self.source(ref)
            count = args.get("source_end_frame", clip.frames) - args.get("source_start_frame", 0)
            length = int(count * timeline.counts_per(clip)) if not timeline.interlaced else count * 2
            if (row["start_frame"], row["end_frame"]) != (at, at + length):
                return False
            at += length
        return True

    def any_change(self, dice, board):
        clips = [key for key, (_, row) in board.clips.items() if row["type"] != "transition"]
        length = board.end - board.start
        tool = dice.choice(["edit_move_clip", "edit_trim_clip", "edit_delete_clips", "edit_add_clips", "edit_add_clips", "timeline_manage_track"]) if clips else "edit_add_clips"
        where = dice.choice(
            [
                {"position_sec": round(dice.uniform(-1, 1.3 * length / float(board.format.count_rate.exact)), 2)},
                {"record_frame" if tool == "edit_add_clips" else "start_frame": board.start + dice.randint(-20, max(20, int(length * 1.3)))},
                {"position_tc": board.at(board.start + dice.randint(0, max(1, int(length * 1.3))))},
            ]
        )
        if tool == "edit_move_clip":
            track = dice.choice([{}, {}, {"track_index": dice.randint(1, 2)}])
            return tool, {"item_id": dice.choice(clips), **where, **track, **dice.choice([{}, {"move_linked": False}])}
        if tool == "edit_trim_clip":
            by = dice.choice([{"trim_end_frames": dice.randint(-90, 90)}, {"trim_start_sec": round(dice.uniform(-2, 2), 2)}, {"trim_start_frames": dice.randint(-40, 40), "trim_end_sec": round(dice.uniform(-1, 1), 2)}])
            return tool, {"item_id": dice.choice(clips), **by, **dice.choice([{}, {"update_linked": False}])}
        if tool == "edit_delete_clips":
            rest = {**dice.choice([{}, {"with_linked": False}]), **dice.choice([{}, {}, {"delete_all_gaps": True}])}
            return tool, {"item_ids": dice.sample(clips, min(len(clips), dice.randint(1, 2))), "ripple": dice.random() < 0.5, **rest}
        if tool == "timeline_manage_track":
            count = len([track for track in board.tracks if track.startswith("video")])
            return tool, dice.choice([{"action": "add", "track_type": "video"}, *[{"action": "delete", "track_type": "video", "track_index": dice.randint(1, count)}] * 2])
        name = PROGRAMME if board.unit == 2 else INTERVIEW if board.format.rate.ntsc else "シネマ_24p.mov"
        first = dice.randint(0, 3000)
        part = dice.choice([{}, {"source_start_frame": first, "source_end_frame": first + dice.randint(5, 200)}])
        rest = {**dice.choice([{}, {"track_index": dice.randint(1, 3)}]), **dice.choice([{}, {"media_type": "video"}, {"media_type": "audio"}])}
        return tool, {"clips": [name] * dice.choice([1, 1, 2]), **dice.choice([{}, where, where]), **part, **rest}

    async def test_trimming_a_split_edit(self):
        """The sound begins before its picture. Both are trimmed by the same amount, so the lead stays."""
        self.studio()
        self.resolve.open.current.AddTrack("video")
        board = await self.board()
        shot, before = board.tracks["video1"][1], board.tracks["video1"][0]
        self.assertTrue(self.act("edit_trim_clip", {"item_id": before["id"], "trim_end_frames": 24})["ok"])
        sound = shot["linked"][0]
        self.assertTrue(self.act("edit_trim_clip", {"item_id": sound, "trim_start_frames": -24, "update_linked": False})["ok"])
        for item, by in ((shot["id"], 10), (sound, 10), (shot["id"], -10)):
            told = await self.foresee("edit_trim_clip", item_id=item, trim_start_frames=by)
            self.assertEqual({key: start for key, (start, _) in told.ends.items()}, {shot["id"]: shot["start"] + by, sound: shot["start"] - 24 + by})
            self.assertEqual((told.hit, bool(told.refusal)), ([], False) if by > 0 else ([before["linked"][0]], True))

        # A zero is not sent. The end is where the picture ends, for both.
        told = await self.foresee("edit_trim_clip", item_id=shot["id"], trim_start_frames=0, trim_end_frames=10)
        self.assertEqual((told.send, told.warnings), ({"item_id": shot["id"], "trim_end_frames": 10}, []))
        self.act("edit_trim_clip", told.send)
        now = await self.board()
        self.assertEqual({key: (now.clips[key][1]["start"], now.clips[key][1]["end"]) for key in told.ends}, told.ends)
        self.assertIn("量が 0", (await self.foresee("edit_trim_clip", item_id=shot["id"], trim_start_frames=0)).refusal)

        told = await self.foresee("edit_trim_clip", item_id=shot["id"], trim_start_frames=10, update_linked=False)
        self.assertEqual((list(told.ends), told.warnings), ([shot["id"]], []), "the way to leave the sound as it is")

    async def test_moving_a_split_edit_to_the_start(self):
        """The sound begins 24 frames earlier. There has to be room for it, or nothing is moved at all."""
        self.studio(fps="29.97")
        self.clear(0)
        self.act("edit_add_clips", {"clips": ["縦動画_30p.mp4"], "record_frame": self.resolve.open.current.first + 9000, "source_start_frame": 0, "source_end_frame": 24, "media_type": "video"})
        board = await self.board()
        shot = board.tracks["video1"][0]
        sound = next(key for key in shot["linked"])
        self.assertTrue(self.act("edit_trim_clip", {"item_id": sound, "trim_start_frames": -24, "update_linked": False})["ok"])
        told = await self.foresee("edit_move_clip", item_id=shot["id"], start_frame=board.start + 23)
        self.assertRegex(told.refusal, "^先に始まるリンクしたクリップ（A1「.*01:00:00:24 から後ろを指定するか")
        self.assertFalse(self.act("edit_move_clip", {"item_id": shot["id"], "start_frame": board.start + 23})["ok"])
        for args in ({"start_frame": board.start + 24}, {"start_frame": board.start, "move_linked": False}):
            self.assertEqual((await self.foresee("edit_move_clip", item_id=shot["id"], **args)).refusal, "")
        told = await self.foresee("edit_move_clip", item_id=shot["id"], start_frame=board.start + 24)
        self.assertTrue(self.act("edit_move_clip", told.send)["ok"])
        self.assertEqual((await self.board()).clips[sound][1]["start"], board.start)

    async def test_a_clip_gets_no_longer_than_its_material(self):
        self.studio()
        timeline = self.resolve.open.current
        whole = self.source("シネマ_24p.mov")
        self.act("edit_add_clips", {"clips": [whole.name], "source_start_frame": 20, "source_end_frame": whole.frames - 40, "record_frame": timeline.GetEndFrame() + 100})
        last = timeline.video[0][-1]
        told = await self.foresee("edit_trim_clip", item_id=last.uid, trim_start_frames=-30, trim_end_frames=-30)
        self.assertEqual((told.send["trim_start_frames"], told.send["trim_end_frames"]), (-20, -30))
        self.assertEqual((told.warnings, told.rows["trim_start"][1][:8]), (['先頭は素材の始まりまで 0"20 しかのばせません（指定は 1"06）。'], '0"20 のばす'))
        self.act("edit_trim_clip", told.send)
        self.assertEqual((last.GetLeftOffset(), last.GetRightOffset()), (0, 10))
        told = await self.foresee("edit_trim_clip", item_id=last.uid, trim_start_sec=-1)
        self.assertEqual(told.refusal, "先頭は素材の始まりにあるため、のばせません。何も実行していません。")
        # Resolve would let the first clip begin before the timeline does.
        first = timeline.video[0][0]
        self.assertGreater(first.GetLeftOffset(), 30)
        self.assertIn("先頭はタイムラインの始まりにあるため", (await self.foresee("edit_trim_clip", item_id=first.uid, trim_start_frames=-30)).refusal)

    async def test_the_last_frame_of_the_material_can_be_used(self):
        """Resolve gives what is left as 6039.999999999994 frames, which must not count as one frame less."""
        for interlaced in (False, True):
            self.studio()
            broadcast_timeline(self.resolve, interlaced=interlaced)
            last = self.item(-1)
            rest, end = last.GetRightOffset(), last.end
            self.assertLess(last.GetRightOffset(True), rest)
            told = await self.foresee("edit_trim_clip", item_id=last.uid, trim_end_frames=-rest)
            self.assertEqual((told.warnings, told.send["trim_end_frames"], told.ends[last.uid][1]), ([], -rest, end + rest), interlaced)
            self.assertTrue(self.act("edit_trim_clip", told.send)["ok"])
            self.assertEqual((last.end, last.GetRightOffset()), (end + rest, 0))

    async def test_linked_clips_that_cannot_follow(self):
        """Every linked clip has to do what the others do. What only one of them cannot, none does."""
        self.studio()
        board = await self.board()
        shot = board.tracks["video1"][1]
        sound = shot["linked"][0]
        self.act("edit_trim_clip", {"item_id": sound, "trim_end_frames": shot["end"] - shot["start"] - 10, "update_linked": False})
        told = await self.foresee("edit_trim_clip", item_id=shot["id"], trim_start_frames=10)
        self.assertRegex(told.refusal, "^リンクした A1「.*が残らない指定です。V1 だけをトリムするときは")
        self.assertFalse(self.act("edit_trim_clip", told.send)["ok"])
        self.assertEqual((await self.foresee("edit_trim_clip", item_id=shot["id"], trim_start_frames=9)).refusal, "")
        self.clear(0)
        self.assertTrue(self.act("edit_move_clip", {"item_id": sound, "start_frame": board.start + 5, "move_linked": False})["ok"])
        for at, begins in ((5, 'リンクした A1 がタイムラインの始まりに届くため、先頭は 0"05 しかのばせません（指定は 0"06）。'), (0, "リンクした A1 がタイムラインの始まりに届くため、先頭はのばせません。")):
            told = await self.foresee("edit_trim_clip", item_id=shot["id"], trim_start_frames=-6)
            self.assertEqual((told.warnings[0], bool(told.refusal)), (begins, not at))
            self.assertIn("V1 だけを", told.refusal or told.warnings[1])
            if at:
                self.assertTrue(self.act("edit_trim_clip", told.send)["ok"])
                self.assertEqual((await self.board()).clips[sound][1]["start"], board.start)

    async def test_linked_sound_without_more_material(self):
        """The sound was taken from another place of the material, where less of it is left."""
        self.studio()
        timeline, whole = self.resolve.open.current, self.source("シネマ_24p.mov")
        self.act("edit_add_clips", {"clips": [whole.name], "source_start_frame": 100, "source_end_frame": 200, "record_frame": timeline.GetEndFrame() + 100})
        shot = timeline.video[0][-1]
        sound = shot.GetLinkedItems()[0]
        self.act("edit_trim_clip", {"item_id": sound.uid, "trim_start_frames": -88, "update_linked": False})
        told = await self.foresee("edit_trim_clip", item_id=shot.uid, trim_start_frames=-30)
        self.assertRegex(told.warnings[0], '^リンクした A1 の素材の残りが足りないため、先頭は 0"12 しかのばせません（指定は 1"06）。$')
        self.assertEqual((told.send["trim_start_frames"], told.ends[sound.uid][0]), (-12, sound.start - 12))
        self.assertTrue(self.act("edit_trim_clip", told.send)["ok"])
        self.assertEqual((sound.GetLeftOffset(), shot.GetLeftOffset()), (0, 88))
        self.assertRegex((await self.foresee("edit_trim_clip", item_id=shot.uid, trim_start_frames=-30)).refusal, "^リンクした A1 の素材の残りが足りないため、先頭はのばせません。")
        self.assertEqual((await self.foresee("edit_trim_clip", item_id=shot.uid, trim_start_frames=-30, update_linked=False)).send["trim_start_frames"], -30)

    async def test_a_trim_of_material_at_another_rate(self):
        """23.976p on 59.94p: half a frame is left over. The tool server takes care of it."""
        self.studio()
        timeline = broadcast_timeline(self.resolve, count=1, interlaced=False)
        self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": self.source(INTERVIEW), "startFrame": 401, "endFrame": 461}])
        shot = self.item(1)
        self.assertEqual((round(shot.GetLeftOffset(True), 3), shot.start - timeline.first), (1002.5, 120))
        self.clear(0)
        for args, ends in (({"trim_start_frames": 10}, (10, 0)), ({"trim_end_frames": 20}, (0, -20)), ({"trim_start_frames": -30}, (-30, 0)), ({"trim_end_frames": -8}, (0, 8))):
            before = shot.start, shot.end
            told = await self.foresee("edit_trim_clip", item_id=shot.uid, **args)
            self.assertEqual(told.send, {"item_id": shot.uid, **args})
            self.assertTrue(self.act("edit_trim_clip", told.send)["ok"])
            self.assertEqual((shot.start - before[0], shot.end - before[1], (shot.start, shot.end)), (*ends, told.ends[shot.uid]), args)

    async def test_both_ends_at_once(self):
        """The end that gets longer goes first, so that something is always left of a short clip."""
        self.studio()
        timeline = broadcast_timeline(self.resolve, length=10)  # 20 fields each
        shot, before = self.item(1), self.item(0)
        told = await self.foresee("edit_trim_clip", item_id=shot.uid, trim_start_frames=-12, trim_end_frames=24)
        self.assertIn("トリムできません", told.refusal)
        self.assertIn(before.uid, told.hit)
        original = (await self.board()).tracks
        self.assertFalse(self.act("edit_trim_clip", told.send)["ok"])
        self.assertEqual((await self.board()).tracks, original)
        self.clear(0)
        self.assertTrue(self.act("edit_trim_clip", told.send)["ok"])
        self.assertEqual((shot.start, shot.end), (timeline.first + 8, timeline.first + 16))
        shot = self.item(2)
        self.assertIn("を全部削る指定です", (await self.foresee("edit_trim_clip", item_id=shot.uid, trim_start_frames=20)).refusal)
        told = await self.foresee("edit_trim_clip", item_id=shot.uid, trim_start_frames=20, trim_end_frames=-40)
        self.assertIn("トリムできません", told.refusal)
        self.assertEqual(len(told.hit), 6, "two clips behind it, with two sounds each")
        original = (await self.board()).tracks
        self.assertFalse(self.act("edit_trim_clip", told.send)["ok"])
        self.assertEqual((await self.board()).tracks, original)

    async def test_retimed_and_reversed_clips_are_flagged_but_still_editable(self):
        self.studio(fps="29.97")
        broadcast_timeline(self.resolve, count=1)
        shot, sound = self.item(0), self.sound(0)
        self.assertEqual((await self.foresee("edit_trim_clip", item_id=shot.uid, trim_end_frames=2)).warnings, [])
        sound.source_end = sound.source - 30
        for tool, args in (("edit_trim_clip", {"item_id": shot.uid, "trim_end_frames": 2}),
                           ("edit_move_clip", {"item_id": shot.uid, "position_sec": 10}),
                           ("edit_delete_clips", {"item_ids": [shot.uid]})):
            told = await self.foresee(tool, **args)
            self.assertEqual((told.refusal, told.retimed), ("", [sound.uid]))
            self.assertIn(sound.name, told.warnings[-1])
        told = await self.foresee("edit_trim_clip", item_id=shot.uid, trim_end_frames=2, update_linked=False)
        self.assertEqual(told.retimed, [])

    async def test_linked_clips_on_one_track(self):
        """Longer by the same length, one would cover the other."""
        self.studio()
        one, other = self.item(0), self.item(1)
        one.mates.add(other.uid)
        told = await self.foresee("edit_trim_clip", item_id=one.uid, trim_end_frames=-10)
        self.assertRegex(told.refusal, "^リンクしたクリップどうし.*重なります。V1 だけをトリムするときは")
        self.assertEqual((await self.foresee("edit_trim_clip", item_id=one.uid, trim_end_frames=10)).refusal, "")

        board = await self.board()
        board.clips[one.uid][1]["start"] += 30
        board.clips[one.uid][1]["end"] -= 15
        board.clips[one.uid][1]["linked"] = [other.uid]
        args = {"item_id": one.uid, "trim_start_frames": -10, "trim_end_frames": -10}
        self.assertIn("リンクしたクリップどうし", foresee("edit_trim_clip", args, board, []).refusal)
        board.clips[one.uid][1]["linked"] = ["missing"]
        self.assertIn("見つからない", foresee("edit_trim_clip", args, board, []).refusal)

    async def test_fields_are_kept_together(self):
        """Half a frame less makes picture and sound end in different places."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        told = await self.foresee("edit_trim_clip", item_id=self.item().uid, trim_end_frames=5)
        self.assertEqual((told.send["trim_end_frames"], told.rows["trim_end"][1]), (6, '0"03 削る（01:00:03;27 まで）'))
        self.assertTrue(self.act("edit_trim_clip", told.send)["ok"])
        self.assertEqual([x.end for x in (self.item(), self.sound())], [timeline.first + 234] * 2)
        told = await self.foresee("edit_move_clip", item_id=self.item(5).uid, position_sec=20.0)
        self.assertEqual((told.send["start_frame"] - timeline.first, "position_sec" in told.send), (1198, False))
        self.assertIn("01:00:19;29", told.rows["to"][1], "20 seconds are 599.4 frames")

    async def test_places_and_material_by_timecode(self):
        """What an editor says: this part of the material, at that place."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        end = frames_to_tc(timeline.GetEndFrame() // 2, Format.from_dict((await self.board()).format.to_dict()).rate, True)
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME], position_tc=end.replace(";", ":"), source_start_tc="01:00:00;00", source_end_tc="01:00:02;00")
        self.assertEqual(told.refusal, "")
        sent = {"clips": [self.source(PROGRAMME).uid], "track_index": 1, "record_frame": timeline.GetEndFrame(), "source_start_frame": 450, "source_end_frame": 510, "media_type": "all"}
        self.assertEqual(told.send, sent, "the id of what was looked at, and nothing left to the defaults of the server")
        self.assertEqual(told.rows["range"][1], '01:00:00;00 – 01:00:02;00（2"00）')
        self.assertTrue(self.act("edit_add_clips", told.send)["ok"])
        for wrong, reason in (
            ({"position_tc": "01:00:10;45"}, "無いタイムコード"),
            ({"position_tc": "00:00:10:00"}, "より前には置けません"),
            ({"source_start_tc": "05:00:00;00"}, "範囲を外れて"),
            ({"clips": [PROGRAMME, PROGRAMME], "source_start_tc": "01:00:00;00"}, "1本だけ"),
        ):
            self.assertIn(reason, (await self.foresee("edit_add_clips", **{"clips": [PROGRAMME], **wrong})).refusal, wrong)

    async def test_material_outside_of_its_range_tells_what_to_check(self):
        """A start timecode changed on import moves what a timecode means, but not what a frame number means."""
        self.studio()
        broadcast_timeline(self.resolve)
        material = await self.api.find_clips(await self.api.project_id(), [PROGRAMME])
        board = await self.board()
        by_tc, by_frame = {"source_start_tc": "05:00:00;00"}, {"source_start_frame": 7200, "source_end_frame": 7300}
        for language, hint, end in (
            ("ja", "素材の開始タイムコードが、読み込み時に変わっていないか確認してください。", "何も実行していません。"),
            ("en", " Check that the clip's start timecode was not changed on import.", " Nothing was changed."),
        ):
            set_language(language)
            told = [foresee("edit_add_clips", {"clips": [PROGRAMME], **part}, board, material).refusal for part in (by_tc, by_frame)]
            self.assertTrue(told[0].endswith(hint + end), told[0])
            self.assertTrue(told[1].endswith(end), told[1])
            self.assertNotIn(hint.strip(), told[1])

    async def test_the_times_of_the_transcript_place_the_same_frames(self):
        """Also for a clip that begins at 00:59:45;00: the start counts once, and no pause is added."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        clip = await self.clip(PROGRAMME)
        read = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id}, 100_000)
        _, _, lines = await self.agent.studio._material(clip.id)
        end = (await self.board()).at(timeline.GetEndFrame())
        for row, line in list(zip(read.data["lines"].splitlines(), lines, strict=True))[:8]:
            _, first, last, *_ = row.split("|")
            told = await self.foresee("edit_add_clips", clips=[PROGRAMME], position_tc=end, source_start_tc=first, source_end_tc=last)
            self.assertEqual((told.refusal, told.send["source_start_frame"], told.send["source_end_frame"]), ("", line.start, line.end), row)

    async def test_material_over_midnight_by_timecode(self):
        """10 seconds before midnight are 300 frames at 29.97 DF, and 600 at 59.94 DF."""
        for name, second in ((PROGRAMME, 30), ("ドローン_5994p.mov", 60)):
            self.studio()
            self.recorded(name, "23:59:50;00")
            broadcast_timeline(self.resolve)
            for start, end, seconds in (("23:59:52;00", "23:59:55;00", (2, 5)), ("23:59:58;00", "00:00:02;00", (8, 12)), ("00:00:05;00", "00:00:10;00", (15, 20))):
                with self.subTest(clip=name, start=start):
                    told = await self.foresee("edit_add_clips", clips=[name], media_type="video", source_start_tc=start, source_end_tc=end)
                    self.assertEqual(told.refusal, "")
                    self.assertEqual((told.send["source_start_frame"], told.send["source_end_frame"]), (seconds[0] * second, seconds[1] * second))
                    self.assertTrue(told.rows["range"][1].startswith(f"{start} – {end}"), told.rows["range"])

    async def test_material_up_to_its_end_at_midnight(self):
        self.studio()
        source = self.source(PROGRAMME)
        first = day_frames(source.rate, True) - source.frames
        self.recorded(PROGRAMME, frames_to_tc(first, source.rate, True))
        broadcast_timeline(self.resolve)
        part = {"clips": [PROGRAMME], "source_start_tc": "23:59:58;00"}
        told = await self.foresee("edit_add_clips", **part, source_end_tc="00:00:00;00")
        self.assertEqual(told.refusal, "")
        self.assertEqual((told.send["source_start_frame"], told.send["source_end_frame"]), (source.frames - 60, source.frames))
        self.assertIn("範囲を外れて", (await self.foresee("edit_add_clips", **part, source_end_tc="00:00:00;01")).refusal)
        for wrong in ("24:00:00;00", "-00:00:00;00", "-00:00:01;00"):
            refusal = (await self.foresee("edit_add_clips", **part, source_end_tc=wrong)).refusal
            self.assertIn("24:00:00:00 未満", refusal, wrong)
            self.assertNotIn("。。", refusal)

    async def test_material_of_a_day_is_placed_by_frame_only(self):
        self.studio()
        source = self.source(PROGRAMME)
        self.recorded(PROGRAMME, source.start_tc, day_frames(source.rate, True))
        broadcast_timeline(self.resolve)
        by_tc = {"clips": [PROGRAMME], "source_start_tc": "01:00:00;00", "source_end_tc": "01:00:02;00"}
        refusal = (await self.foresee("edit_add_clips", **by_tc)).refusal
        self.assertRegex(refusal, "24時間以上.*行番号.*コマ番号")
        self.assertTrue(refusal.endswith("指定してください。何も実行していません。"), refusal)
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME], source_start_frame=450, source_end_frame=510)
        self.assertEqual((told.refusal, told.send["source_start_frame"], told.send["source_end_frame"]), ("", 450, 510))
        material = await self.api.find_clips(await self.api.project_id(), [PROGRAMME])
        board = await self.board()
        set_language("en")
        refusal = foresee("edit_add_clips", by_tc, board, material).refusal
        self.assertTrue(refusal.endswith("of edit_add_clips). Nothing was changed."), refusal)

    async def test_material_that_does_not_fit_the_rate_is_refused(self):
        """Resolve placed other pictures than asked for, and froze with one of these timelines."""
        self.studio(fps="24")
        whole, others = ["シネマ_24p.mov", "街歩き_25i.mxf", "縦動画_30p.mp4", "映像のみ_50p.mov"], [PROGRAMME, INTERVIEW, "ドローン_5994p.mov", "HDV_2997p.mov"]
        for fits, not_these in ((whole, others), (others, whole)):
            for name in (*fits, *not_these):
                self.assertEqual("応答しなくなったり" in (await self.foresee("edit_add_clips", clips=[name])).refusal, name in not_these, name)
            self.assertIn(f"「{not_these[0]}」", (await self.foresee("edit_add_clips", clips=[fits[0], not_these[0]])).refusal, "one is enough")
            broadcast_timeline(self.resolve)
        self.assertIn("ノンドロップフレームの fps（24・25・30・48・50・60）", (await self.foresee("edit_add_clips", clips=["シネマ_24p.mov"])).refusal)

    async def test_what_placing_cannot_do(self):
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        first = timeline.first
        cases = [
            ({"record_frame": first + 130}, "「島の灯台_PGM.mxf」 01:00:02;00 – 01:00:04;00"),
            ({"track_index": 3}, "V3とA3 がまだありません"),
            ({"track_index": 3, "media_type": "audio"}, "A3 がまだありません"),
            ({"source_start_frame": 7200, "source_end_frame": 7300}, "コマ番号では 0〜7200"),
            ({"source_start_frame": 200, "source_end_frame": 100}, "範囲を外れて"),
        ]
        for more, reason in cases:
            told = await self.foresee("edit_add_clips", clips=[PROGRAMME], **more)
            self.assertIn(reason, told.refusal, more)
        timeline.DeleteClips([self.item(1)])  # the sound stays
        part = {"clips": [PROGRAMME], "record_frame": first + 120, "source_start_frame": 0, "source_end_frame": 60}
        self.assertIn("media_type を video", (await self.foresee("edit_add_clips", **part)).refusal)
        self.assertEqual((await self.foresee("edit_add_clips", **part, media_type="video")).refusal, "")

    async def test_a_gap_that_is_too_short(self):
        """Resolve would cut the clip off without a word, or put it somewhere else."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        self.clear(1)
        at = {"position_tc": "01:00:02;00", "source_start_frame": 0}
        for clips, end in (([PROGRAMME], 90), ([PROGRAMME, PROGRAMME], 31)):
            told = await self.foresee("edit_add_clips", clips=clips, **at, source_end_frame=end)
            self.assertIn('空いているのは 01:00:04;00 まで（2"00）です', told.refusal, clips)
        for clips, end in (([PROGRAMME], 60), ([PROGRAMME, PROGRAMME], 30)):
            told = await self.foresee("edit_add_clips", clips=clips, **at, source_end_frame=end)
            self.assertEqual((told.refusal, told.send["record_frame"]), ("", timeline.first + 120), clips)

    async def test_every_sound_track_needs_room(self):
        """A programme file with four mono tracks takes A1 to A4, and one taken track is enough to go wrong."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        self.source(PROGRAMME).audio = ["mono"] * 4
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME])
        self.assertEqual((told.refusal, told.rows["track_index"][1]), ("", "V1・A1・A2・A3・A4（A3・A4 は新しくできます）"))
        music = self.source("街歩き_25i.mxf")
        self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": music, "startFrame": 0, "endFrame": 25, "recordFrame": timeline.first + 900, "trackIndex": 2, "mediaType": 2}])
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME], record_frame=timeline.first + 720, source_start_frame=0, source_end_frame=300)
        self.assertIn("A2「街歩き_25i.mxf」", told.refusal)
        self.assertIn("media_type を video", told.refusal)

    async def test_without_a_position_clips_go_behind_the_last_one_on_their_track(self):
        """Resolve took the end of the timeline one time and the end of the track the next."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        timeline.AddTrack("video")
        self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": self.item().clip, "startFrame": 0, "endFrame": 60, "recordFrame": timeline.first + 1200, "trackIndex": 2, "mediaType": 1}])
        for more, at in (({}, 720), ({"track_index": 2, "media_type": "video"}, 1320)):
            told = await self.foresee("edit_add_clips", clips=[PROGRAMME], **more)
            self.assertEqual(told.send["record_frame"] - timeline.first, at, more)
        timeline.AddTrack("video")
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME], track_index=3, media_type="video")
        self.assertIn("V3 にはまだ何もない", told.refusal)
        self.assertIn("先頭なら 01:00:00;00", told.refusal)
        timeline.video, timeline.audio = [[]], [[]]
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME])
        self.assertEqual((told.refusal, told.send["record_frame"], told.rows["to"][1]), ("", timeline.first, "01:00:00;00（先頭）"))

    async def test_sound_files(self):
        """They have a length, in the rate of the project."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        self.resolve.open.pool.root.clips.append(Sound(self.resolve.open, "曲.wav", "10"))
        told = await self.foresee("edit_add_clips", clips=["曲.wav"])
        self.assertEqual((told.refusal, told.warnings, told.rows["track_index"][1]), ("", [], "A1"))
        told = await self.foresee("edit_add_clips", clips=["曲.wav"], record_frame=timeline.first + 60)
        self.assertIn("置けません", told.refusal)
        self.clear(1)
        gap = {"record_frame": timeline.first + 120}
        told = await self.foresee("edit_add_clips", clips=["曲.wav"], **gap)
        self.assertIn('空いているのは 01:00:04;00 まで（2"00）', told.refusal, "ten seconds do not fit into two")
        told = await self.foresee("edit_add_clips", clips=["曲.wav"], **gap, source_start_tc="00:00:03:00", source_end_tc="00:00:05:00")
        self.assertEqual((told.refusal, told.warnings, told.rows["range"][1]), ("", [], '00:00:03:00 – 00:00:05:00（2"00）'))
        self.assertEqual((told.send["source_start_frame"], told.send["source_end_frame"]), (72, 120))
        self.assertIn("範囲を外れて", (await self.foresee("edit_add_clips", clips=["曲.wav"], **gap, source_start_tc="00:00:10:12")).refusal)
        self.assertIn("映像がありません", (await self.foresee("edit_add_clips", clips=["曲.wav"], media_type="video")).refusal)
        self.resolve.open.pool.root.clips.append(Clip("無音.mov", "29.97", 300, "00:00:00:00", (1920, 1080), audio=()))
        self.assertIn("音声がありません", (await self.foresee("edit_add_clips", clips=["無音.mov"], media_type="audio")).refusal)

    async def test_the_length_of_a_sound_file(self):
        """Resolve writes it in the rate of the open timeline, and gives the rate of the project as that of the file.

        It leaves out what is less than a count. Here that needs room too, and of a whole file nobody knows how much it is.
        """
        for setting_up in (broadcast_timeline, lambda resolve: resolve.open.current):
            for seconds in ("10", "10.02", "3.21", "7.9", "61.7"):
                self.studio()
                timeline = setting_up(self.resolve)
                self.resolve.open.pool.root.clips += [Sound(self.resolve.open, "曲.wav", seconds)]
                append, sound, at = self.resolve.open.pool.AppendToTimeline, self.source("曲.wav"), timeline.GetEndFrame()
                for args, sent in (({}, {}), ({"source_start_tc": "00:00:01:00", "source_end_tc": "00:00:02:12"}, {"startFrame": 24, "endFrame": 60})):
                    placed = append([{"mediaPoolItem": sound, "recordFrame": at, **sent}])[0]
                    length = placed.end - at
                    timeline.DeleteClips([placed])
                    self.assertEqual(length, int((1.5 if args else float(seconds)) * float(timeline.rate.exact)))
                    needed = math.ceil(1.5 * timeline.rate.exact) if args else length + 1
                    for room, fits in ((needed, True), (needed - 1, False)):
                        wall = append([{"mediaPoolItem": sound, "startFrame": 0, "endFrame": 24, "recordFrame": at + room}])[0]
                        told = await self.foresee("edit_add_clips", clips=["曲.wav"], record_frame=at, **args)
                        self.assertEqual((told.warnings, "置けません" in told.refusal), ([], not fits), (seconds, args, room, told.refusal))
                        timeline.DeleteClips([wall])

    async def test_all_of_a_sound_file_as_a_range(self):
        """A range has whole frames in the rate of the project, so it can end a little earlier than the file."""
        whole = {"source_start_frame": 0, "source_end_frame": 240}
        for args, points, length, needed in (({}, None, 600, 601), (whole, None, 599, 600), ({}, (0, 239), 599, 600)):
            self.studio()
            timeline = broadcast_timeline(self.resolve)
            self.resolve.open.pool.root.clips += [Sound(self.resolve.open, "曲.wav", "10.02")]
            sound, at = self.source("曲.wav"), timeline.GetEndFrame()
            for room, fits in ((needed - 1, False), (needed, True)):
                wall = self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": sound, "startFrame": 0, "endFrame": 24, "recordFrame": at + room}])[0]
                if points:
                    sound.SetMarkInOut(*points)
                told = await self.foresee("edit_add_clips", clips=["曲.wav"], record_frame=at, **args)
                self.assertEqual("置けません" in told.refusal, not fits, (args, points, room, told.refusal))
                if fits:
                    self.assertTrue(self.act("edit_add_clips", told.send)["ok"])
                    self.assertEqual([x.end - at for x in timeline.audio[0] if x.start == at], [length])
                timeline.DeleteClips([wall])

    def test_lengths_as_measured(self):
        """Ten seconds of sound in a project at 24 fps, and two of them, on timelines at other rates in Resolve 21.1.2.10."""
        size = {"timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080"}
        measured = (  # rate, drop frame, interlaced, the length that it shows, and how many counts were placed
            ("24.0", "0", "0", "00:00:10:00", 240, 48), ("23.976", "0", "0", "00:00:09:23", 239, 47), ("29.97", "1", "0", "00:00:09;29", 299, 59),
            ("59.94", "1", "1", "00:00:09;59", 599, 119), ("50.0", "0", "1", "00:00:10:00", 500, 100), ("59.94", "1", "0", "00:00:09;59", 599, 119),
        )  # fmt: skip
        for fps, drop, interlaced, shown, *counts in measured:
            fmt = format_of_timeline({**size, "timelineFrameRate": fps, "timelineDropFrameTimecode": drop, "timelineInterlaceProcessing": interlaced}).to_dict()
            clip = ResolveClip.from_raw({"id": "s", "name": "s.wav", "fps": "24.0", "frames": "", "start_tc": "00:00:00:00", "duration": shown, "duration_fps": fps, "audio_channels": "2", "audio_mapping": {"track_mapping": {"1": {"type": "stereo"}}}})
            even = fps in ("24.0", "50.0")
            for length, needed, part in zip(counts, (counts[0] + 1, counts[1] + (not even)), ({}, {"source_start_frame": 24, "source_end_frame": 72}), strict=True):
                self.assertGreaterEqual(needed, length)
                for room, fits in ((needed, True), (needed - 1, False)):  # what is left of a count needs room as well
                    wall = {"id": "w", "name": "w", "type": "audio", "start": 90000 + room, "end": 99000}
                    board = Board({"items": {"audio1": {"locked": False, "rows": [wall]}}, "format": fmt, "start": 90000, "end": 99000})
                    told = foresee("edit_add_clips", {"clips": ["s"], "record_frame": 90000, **part}, board, [clip])
                    self.assertEqual("置けません" in told.refusal, not fits, (fps, interlaced, room, told.refusal))

    async def test_in_and_out_points(self):
        """Without a range Resolve places what lies between them, the last frame included. A range that is given counts more."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        clip, other = self.source(PROGRAMME), self.source("HDV_2997p.mov")
        self.clear(1)
        gap, end = {"record_frame": timeline.first + 120}, timeline.GetEndFrame()
        self.assertIn("置けません", (await self.foresee("edit_add_clips", clips=[PROGRAMME], **gap)).refusal)
        clip.SetMarkInOut(450, 509)
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME], **gap)
        self.assertEqual((told.refusal, told.warnings, told.rows["range"][1]), ("", [], 'イン点からアウト点まで 01:00:00;00 – 01:00:02;00（2"00）'))
        self.assertEqual((told.send["source_start_frame"], told.send["source_end_frame"]), (450, 510), "the server cannot check a length that only Resolve knows")
        self.assertTrue(self.act("edit_add_clips", told.send)["ok"])
        self.assertEqual((self.item(1).start - timeline.first, self.item(1).end - timeline.first), (120, 240))
        for more, begins in (({"source_start_frame": 0}, "00:59:45;00 – "), ({"source_start_tc": "01:00:01;00"}, "01:00:01;00 – ")):
            told = await self.foresee("edit_add_clips", clips=[PROGRAMME], **more)
            self.assertTrue(told.rows["range"][1].startswith(begins), told.rows["range"][1])
            self.assertEqual(told.send["source_end_frame"], clip.frames, "to the end, not to the Out point")

        told = await self.foresee("edit_add_clips", clips=[PROGRAMME, other.name, PROGRAMME])
        self.assertEqual((told.refusal, [line[:3] for line in told.rows["range"][1].splitlines()]), ("", ["イン点", "全体 ", "イン点"]))
        self.assertNotIn("source_start_frame", told.send, "they cannot share one range")
        self.assertTrue(self.act("edit_add_clips", told.send)["ok"])
        self.assertEqual([(x.start - end) / 2 for x in timeline.video[0][-3:]] + [(timeline.GetEndFrame() - end) / 2], [0, 60, 60 + other.frames, 120 + other.frames])

    async def test_points_for_several_clips_in_front_of_others(self):
        """The server does not know the lengths then, and refuses unless only the last one has points."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        self.clear(1)
        self.source(PROGRAMME).SetMarkInOut(450, 479)
        self.resolve.open.pool.root.clips.append(Clip("短い.mov", "29.97", 30, "00:00:00:00", (1920, 1080)))
        gap = {"record_frame": timeline.first + 120}
        for clips, fits in (([PROGRAMME, PROGRAMME], False), ([PROGRAMME, "短い.mov"], False), (["短い.mov", PROGRAMME], True)):
            told = await self.foresee("edit_add_clips", clips=clips, **gap)
            self.assertEqual("1本ずつ" in told.refusal, not fits, told.refusal)
            before = len(timeline.video[0])
            self.assertEqual((self.act("edit_add_clips", told.send if fits else {"clips": clips, **gap})["ok"], len(timeline.video[0]) - before), (fits, 2 * fits), clips)

    async def test_points_of_the_picture_and_of_the_sound(self):
        """Each can have its own. Resolve then places the two apart, and no single range says the same."""
        self.studio()
        broadcast_timeline(self.resolve)
        clip = self.source(PROGRAMME)
        whole = f"00:59:45;00 – {(await self.api.find_clips(await self.api.project_id(), [PROGRAMME]))[0].tc(clip.frames)}"
        clip.SetMarkInOut(450, 509, "video")
        told = await self.foresee("edit_add_clips", clips=[PROGRAMME])
        self.assertIn(f"（映像は 01:00:00;00 – 01:00:02;00、音声は {whole}）", told.refusal)
        for kind, text in (("video", "イン点からアウト点まで 01:00:00;00 – 01:00:02;00"), ("audio", f"全体 {whole}")):
            told = await self.foresee("edit_add_clips", clips=[PROGRAMME], media_type=kind)
            self.assertEqual((told.refusal, told.rows["range"][1].split("（")[0]), ("", text))
            self.assertTrue(self.act("edit_add_clips", told.send)["ok"])
        self.assertEqual((await self.foresee("edit_add_clips", clips=[PROGRAMME], source_start_frame=450, source_end_frame=510)).refusal, "")
        clip.audio = []  # without a sound there is nothing that could differ
        self.assertEqual((await self.foresee("edit_add_clips", clips=[PROGRAMME])).refusal, "")

    async def test_markers_in_the_time_that_goes(self):
        """Resolve pulls those in a gap onto what was in front of it, where they replace others. Markers behind it only move along."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        behind = [240, 300, 400, 500]
        for frame, name in ((0, "頭"), (60, "前"), (180, "中"), *((n, "後") for n in behind)):
            timeline.AddMarker(frame, "Blue", name, "", 1)
        ripple = {"item_ids": [self.item(1).uid, self.sound(1).uid], "ripple": True}
        told = await self.foresee("edit_delete_clips", **ripple)
        self.assertEqual(told.rows["markers"], ("詰める所のマーカー", "01:00:03;00 Blue 中"))
        self.assertIn("マーカーが 1 個あります", told.warnings[-1])
        self.assertNotIn("markers", (await self.foresee("edit_delete_clips", item_ids=ripple["item_ids"])).rows, "nothing closes up")
        self.clear(1)
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual(told.rows["markers"][1], "01:00:03;00 Blue 中")
        before = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertTrue(self.act("edit_delete_clips", told.send)["ok"])
        after = await self.api.timeline_items(await self.api.project_id(), None)
        lines = [line for line in changes.differences(before, after) if "マーカー" in line]
        self.assertEqual(lines, ["消去したマーカー: 01:00:01;00 Blue 前", '動いたマーカー: 01:00:03;00 から後ろの 5 個が 2"00 前へ'])
        self.assertEqual({n: about["name"] for n, about in timeline.markers.items()}, {0: "頭", 60: "中", **{n - 120: "後" for n in behind}})
        self.assertEqual([line for line in changes.differences(after, after) if "マーカー" in line], [])
        del timeline.markers[0]
        timeline.AddMarker(10, "Red", "新", "", 1)
        last = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertEqual(changes.differences(after, last), ["消去したマーカー: 01:00:00;00 Blue 頭", "増えたマーカー: 01:00:00;05 Red 新"])
        for frame in (190, 200):  # a clip that only begins later takes no marker along
            timeline.AddMarker(frame, "Blue", "後", "", 1)
        before = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertTrue(self.act("edit_trim_clip", {"item_id": self.item(1).uid, "trim_start_frames": 10})["ok"])
        self.assertNotIn("マーカー", "".join(changes.differences(before, await self.api.timeline_items(await self.api.project_id(), None))))

    async def test_markers_where_only_a_locked_track_goes_on(self):
        """Resolve takes that time away along with the gaps. No clip moves for it, so it is no gap for people."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        for frame, name in ((180, "中"), (300, "絵"), (660, "最後"), (900, "後ろ")):
            timeline.AddMarker(frame, "Blue", name, "", 1)
        self.clear(1)
        last = {"item_ids": [self.item(-1).uid], "delete_all_gaps": True}
        told = await self.foresee("edit_delete_clips", **last)
        self.assertEqual((told.rows["markers"][1], "末尾" in "".join(told.warnings)), ("01:00:03;00 Blue 中", False), "the last clip leaves no gap")
        del timeline.markers[660]
        timeline.AddTrack("video")
        end = timeline.GetEndFrame()
        timeline.place(Item("generator", None, end - 60, end + 120, 0, 0, "題字"), timeline.video[1])
        timeline.SetTrackLock("video", 2, True)
        for ripple, told in ((False, "マーカーが 1 個あります。"), (True, "マーカーが 2 個あります（V2 だけが続く末尾の分も含みます）。")):
            self.assertIn(told, (await self.foresee("edit_delete_clips", **last, ripple=ripple)).warnings[1], "with ripple all that is behind it comes forward first")
        timeline.SetTrackLock("video", 2, False)
        timeline.AddMarker(760, "Blue", "末尾", "", 1)
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual((told.rows["markers"][1], "末尾" in "".join(told.warnings)), ("01:00:03;00 Blue 中", False), "the title moves along")
        for kind, n in (("video", 2), ("audio", 1)):
            timeline.SetTrackLock(kind, n, True)
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual(told.rows["delete_all_gaps"][1], '1 か所（合計 2"00）')
        self.assertEqual(told.rows["markers"][1].splitlines(), ["01:00:03;00 Blue 中", "01:00:12;20 Blue 末尾"])
        self.assertIn("マーカーが 2 個あります（V2 だけが続く末尾の分も含みます）。", told.warnings[1])
        self.assertIn("マーカーが 3 個あります（V2・A1 だけが続く末尾の分も含みます）。", (await self.foresee("edit_delete_clips", **last, ripple=True)).warnings[1])
        before = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertTrue(self.act("edit_delete_clips", told.send)["ok"])
        self.assertEqual({about["name"]: n for n, about in timeline.markers.items()}, {"中": 60, "絵": 180, "末尾": 520, "後ろ": 660})
        lines = changes.differences(before, await self.api.timeline_items(await self.api.project_id(), None))
        self.assertEqual(
            [line for line in lines if "マーカー" in line],
            [
                "動いたマーカー: 01:00:03;00 Blue 中 → 01:00:01;00",
                "動いたマーカー: 01:00:05;00 Blue 絵 → 01:00:03;00",
                "動いたマーカー: 01:00:12;20 Blue 末尾 → 01:00:08;20",
                "動いたマーカー: 01:00:15;00 Blue 後ろ → 01:00:11;00",
            ],
        )
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual((told.refusal, told.warnings), ("すき間はありません。何も実行していません。", []), "nothing but the end is left")
        self.clear(1)
        for n in (520, 660):
            del timeline.markers[n]
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual((told.rows["markers"][1], "末尾" in "".join(told.warnings)), ("01:00:03;00 Blue 絵", False), "it does not matter then")

    async def test_markers_keep_their_pictures(self):
        """All that are not announced do, unless one that is announced lands on them."""
        dice, seen = random.Random(3), {"announced": 0, "kept": 0, "replaced": 0, "at the end": 0}
        for round_ in range(90):
            self.studio()
            timeline = broadcast_timeline(self.resolve, count=8)
            for n in sorted(dice.sample(range(8), dice.choice([0, 1, 2])), reverse=True):
                self.clear(n)
            held = 0
            if round_ % 4:  # a title on a locked track, which may go on when everything else is over
                timeline.AddTrack("video")
                held = timeline.first + dice.randrange(700, 1400, 10)
                timeline.place(Item("generator", None, held - 200, held, 0, 0, "題字"), timeline.video[1])
                timeline.SetTrackLock("video", 2, True)
            for n in dice.sample(range(0, timeline.GetEndFrame() - timeline.first, 20), 24):
                timeline.AddMarker(n, "Blue", f"m{n}", "", 1)
            named = {"item_ids": [x.uid for x in dice.sample(timeline.video[0], dice.randint(1, 2))], "ripple": dice.random() < 0.7} if round_ % 3 else {}
            told = await self.foresee("edit_delete_clips", **named, **({"delete_all_gaps": True} if not named or dice.random() < 0.7 else {}))
            if told.refusal:
                continue
            stay = [x for x in timeline.video[0] if x.uid not in named.get("item_ids", [])]
            on = lambda n: next(((x.uid, timeline.first + n - x.start) for x in stay if x.start <= timeline.first + n < x.end), None)  # noqa: E731
            old, last = {about["name"]: on(n) for n, about in timeline.markers.items()}, max(stay[-1].end, held) - timeline.first
            announced = {line.split()[-1] for line in told.rows.get("markers", ("", ""))[1].splitlines()}
            self.assertEqual([name for name in announced if old[name]], [], round_)
            if told.send.get("delete_all_gaps"):
                self.assertLessEqual({name for name, place in old.items() if place is None and int(name[1:]) < last}, announced, round_)
            self.assertTrue(self.act("edit_delete_clips", told.send)["ok"])
            new = {about["name"]: on(n) for n, about in timeline.markers.items()}
            self.assertEqual([name for name, place in old.items() if not place and name not in announced and new.get(name)], [], round_)
            if not named.get("ripple"):  # and those that are announced do not just go along behind the last clip
                self.assertEqual([name for name in announced if name in new and not new[name]], [], round_)
            seen["at the end"] += "V2 だけが続く末尾" in "".join(told.warnings)
            for name in [name for name, place in old.items() if place and name not in announced]:
                if name in new:
                    self.assertEqual(new[name], old[name], (round_, name))
                else:
                    self.assertIn(old[name], [new[other] for other in announced & new.keys()], (round_, name))
                seen["kept" if name in new else "replaced"] += 1
            seen["announced"] += len(announced)
        self.assertGreater(min(seen.values()), 20, seen)

    async def test_locked_tracks(self):
        """Resolve leaves them as they are, does the rest, and calls it a success."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        timeline.SetTrackLock("audio", 1, True)
        shot, sound = self.item(1).uid, self.sound(1).uid
        both = (
            ("edit_move_clip", {"item_id": shot, "position_sec": 100}),
            ("edit_trim_clip", {"item_id": shot, "trim_end_frames": 10}),
            ("edit_add_clips", {"clips": [PROGRAMME]}),
            ("edit_delete_clips", {"item_ids": [shot, sound]}),
            ("edit_clip_properties", {"item_id": sound, "enabled": False}),
            ("edit_add_transition", {"item_id": sound, "duration_frames": 10}),
        )
        for name, args in both:
            self.assertIn("A1 がロックされているため", (await self.foresee(name, **args)).refusal, name)
        self.assertIn("トラックを消せません", (await self.foresee("timeline_manage_track", action="delete", track_type="audio", track_index=1)).refusal)
        for (name, args), alone in zip(both, ({"move_linked": False}, {"update_linked": False}, {"media_type": "video"}), strict=False):
            self.assertEqual((await self.foresee(name, **args, **alone)).refusal, "", f"{name} without the sound")
        self.assertEqual((await self.foresee("edit_clip_properties", item_id=sound, fade_out_frames=10)).refusal, "", "a fade works on a locked track")

        told, other = await self.foresee("edit_delete_clips", item_ids=[shot]), timeline.audio[1][1].uid
        self.assertEqual((told.along, told.send["item_ids"]), ([other], [shot, other]))
        self.assertEqual([line[:2] for line in told.rows["linked"][1].splitlines()], ["A2", "（一", "A1", "（残"])
        self.assertEqual(told.warnings, ["A1 はロックされているため、リンクしたクリップがそこに残ります。"])
        self.assertEqual((await self.foresee("edit_delete_clips", item_ids=[shot], with_linked=False)).warnings, [], "it was meant to stay")
        told = await self.foresee("edit_delete_clips", item_ids=[shot], ripple=True)
        self.assertEqual((told.hit, len(told.warnings), "前へも動きません" in told.warnings[0]), ([], 1, True))
        self.assertTrue(self.act("edit_delete_clips", told.send)["ok"])
        self.assertEqual([x.start - timeline.first for x in (self.item(1), self.sound(1))], [120, 120])
        self.assertEqual([len(track) for track in (*timeline.video, *timeline.audio)], [5, 6, 5])

    async def test_closing_all_gaps(self):
        """Only time without anything on any track goes. Locked tracks do not count, and do not move along."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual((told.rows["delete_all_gaps"][1], told.refusal), ("すき間はありません", "すき間はありません。何も実行していません。"))
        told = await self.foresee("edit_delete_clips", item_ids=[self.item(4).uid], delete_all_gaps=True)
        self.assertEqual(told.rows["delete_all_gaps"][1], '1 か所（合計 2"00）', "the gap that this very call leaves")
        self.clear(1)
        timeline.DeleteClips([self.item(2)])  # its sound stays, so this is no gap
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual((told.rows["delete_all_gaps"][1], told.warnings, told.refusal), ('1 か所（合計 2"00）', ["どのトラックにも何もない時間が、タイムライン全体で詰まります。"], ""))
        for n in (1, 2):
            timeline.SetTrackLock("audio", n, True)
        told = await self.foresee("edit_delete_clips", delete_all_gaps=True)
        self.assertEqual((told.rows["delete_all_gaps"][1], told.warnings[1][:16]), ('2 か所（合計 4"00）', "ただし A1・A2 は、ロックさ"))
        end = self.item(-1).end
        self.assertTrue(self.act("edit_delete_clips", told.send)["ok"])
        self.assertEqual((end - self.item(-1).end, self.sound(-1).end), (240, end))

    async def test_gaps_that_a_deletion_leaves(self):
        """With ripple the time of the clips goes with them, and only gaps elsewhere are left. A transition goes with its clip and fills nothing."""
        dice, seen = random.Random(11), {"none": 0, "some": 0, "transitions": 0}
        for round_ in range(60):
            self.studio()
            timeline = broadcast_timeline(self.resolve, count=8)
            timeline.AddTrack("video")
            for n in sorted(dice.sample(range(8), dice.choice([0, 0, 1, 2])), reverse=True):
                self.clear(n)
            if round_ % 3 == 0:  # something on another track that reaches into the next shot
                self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": self.item(1).clip, "startFrame": 0, "endFrame": 45, "recordFrame": self.item(1).start + 30, "trackIndex": 2, "mediaType": 1}])
            if round_ % 2:
                for sound in list(timeline.audio[0]):
                    seen["transitions"] += bool(sound.AddTransition({"type": "Cross Fade +3 dB", "category": "audio", "position": "end", "alignment": "center", "duration": 12}))
            if round_ % 5 == 4:
                timeline.SetTrackLock("audio", 2, True)
            args = {"item_ids": [x.uid for x in dice.sample(timeline.video[0], dice.randint(1, 2))], "ripple": dice.random() < 0.6}
            told, board = await self.foresee("edit_delete_clips", **args, delete_all_gaps=True), await self.board()
            self.assertTrue(self.act("edit_delete_clips", {k: v for k, v in told.send.items() if k != "delete_all_gaps"})["ok"])
            used = {n for track in timeline.open_tracks for x in track for n in range(round(x.start), round(x.end))}
            free = {*range(timeline.first, max(used))} - used
            wanted = f"{sum(n - 1 not in free for n in free)} か所（合計 {board.length(len(free))}）" if free else "すき間はありません"
            self.assertEqual((told.rows["delete_all_gaps"][1], "delete_all_gaps" in told.send, told.refusal), (wanted, bool(free), ""), (round_, args))
            seen["some" if free else "none"] += 1
        self.assertGreater(min(seen.values()), 9, seen)

    async def test_two_gaps_that_become_one(self):
        """What lies within the time that ripple cuts out vanishes, and no longer parts the gaps on both sides."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        timeline.AddTrack("video")
        for n in (3, 1):
            self.clear(n)
        shot = self.item(1)
        self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": shot.clip, "startFrame": 0, "endFrame": 20, "recordFrame": shot.start + 30, "trackIndex": 2, "mediaType": 1}])
        for ripple, gaps in ((False, '2 か所（合計 5"10）'), (True, '1 か所（合計 4"00）')):
            told = await self.foresee("edit_delete_clips", item_ids=[shot.uid], ripple=ripple, delete_all_gaps=True)
            self.assertEqual((told.rows["delete_all_gaps"][1], len(told.hit)), (gaps, int(ripple)))

    async def test_the_last_track_cannot_go(self):
        self.studio()
        for kind, name in (("video", "映像"), ("audio", "音声")):
            told = await self.foresee("timeline_manage_track", action="delete", track_type=kind, track_index=1)
            self.assertIn(f"最後の{name}トラック", told.refusal)
            self.assertFalse(self.act("timeline_manage_track", told.send)["ok"])

    async def test_clips_that_are_not_in_the_picture(self):
        """The server says so itself. But nothing is moved that nobody has seen, and material has to be known."""
        self.studio()
        for name, args in (("edit_trim_clip", {"item_id": "x", "trim_end_sec": 1}), ("edit_delete_clips", {"item_ids": ["x", self.item().uid]})):
            self.assertEqual((await self.foresee(name, **args)).refusal, "", name)
        self.assertIn("見つかりません", (await self.foresee("edit_move_clip", item_id="x", position_sec=1)).refusal)
        self.assertIn("「無い.mov」 が見つからない", (await self.foresee("edit_add_clips", clips=[PROGRAMME, "無い.mov"])).refusal)


class ChatTest(ForecastCase):
    async def test_server_readback_failure_stops_later_edits(self):
        self.full(mode="auto")
        name = "edit_trim_clip"
        info, run = self.connection.handlers[name]

        def lost(**args):
            self.assertTrue(run(**args)["ok"])
            return {"ok": False, "error": "Readback failed", "uncertain": True}

        self.connection.handlers[name] = (info, lost)
        shot = self.item()
        end = shot.end
        call = self.call(name, item_id=shot.uid, trim_end_frames=2)
        self.fake.replies = [call, call, "確認してください。"]
        await self.say("末尾を削って")
        self.assertEqual(self.ran(), [name])
        self.assertEqual(shot.end, end - 2)
        first, second = self.entries("tool")
        self.assertEqual((first["state"], second["state"]), ("uncertain", "skipped"))
        self.assertIn("実行済みの可能性", first["summary"])

    async def test_read_only_refusal_says_nothing_was_changed(self):
        data = {"ok": False, "error_type": "PermissionError"}
        text = changes.setback(data, None, False)
        self.assertIn("読み取り専用", text)
        self.assertIn("変更していません", text)
    def full(self, *replies, mode="always", **more):
        self.studio(**more)
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode=mode, tool_profile="full", enabled_tools=["timeline_create"])
        self.fake.replies = [*replies]

    def call(self, tool, /, **args):
        return {"text": "", "calls": [(tool, args)]}

    async def answer(self, text="お願いします", approved=True):
        self.agent.send(text)
        card = await self.until_waiting()
        shown = {**card, "rows": [dict(row) for row in card["rows"]]}
        self.agent.approve(card["id"], approved)
        await self.agent._task
        return shown, self.entries("tool")[-1]

    async def test_overwriting_is_refused_before_approval_in_every_mode(self):
        for mode in ("auto", "destructive", "always"):
            self.full(mode=mode)
            original = (await self.board()).tracks
            self.fake.replies = [self.call("edit_trim_clip", item_id=self.item().uid, trim_start_sec=-3), "中止しました。"]
            await self.say("のばして")
            entry = self.entries("tool")[0]
            self.assertEqual((entry["state"], self.ran()), ("failed", []))
            self.assertIn("のばした先に", entry["summary"])
            self.assertIn("V1「島の灯台_PGM.mxf」", entry["summary"])
            self.assertEqual((await self.board()).tracks, original)

    async def test_speed_is_refused_even_when_bundled(self):
        for args in ({"speed_percent": 0}, {"speed_percent": 50, "zoom_x": 2}, {"ripple_on_speed": True}):
            self.full()
            tool = "edit_clip_properties"
            told = await self.foresee(tool, item_id=self.item().uid, **args)
            self.assertIn("速度変更", told.refusal)
            self.fake.replies = [self.call(tool, item_id=self.item().uid, **args), "中止しました。"]
            await self.say("速度を変えて")
            self.assertEqual((self.entries("tool")[0]["summary"], self.ran()), (told.refusal, []))

    async def test_a_retimed_clip_gets_a_warning_before_an_automatic_trim(self):
        self.full(mode="auto")
        shot = self.item()
        shot.source_end = shot.source + 100
        self.fake.replies = [self.call("edit_trim_clip", item_id=shot.uid, trim_end_frames=2), "中止しました。"]
        card, _ = await self.answer(approved=False)
        self.assertIn("速度変更", card["warnings"][-1])
        self.assertIn(shot.name, card["warnings"][-1])
        self.assertEqual(self.ran(), [])

    async def test_a_trim_that_costs_nothing_runs_without_asking_in_auto_mode(self):
        self.full(mode="auto")
        self.fake.replies = [self.call("edit_trim_clip", item_id=self.item().uid, trim_end_sec=3), "削りました。"]
        await self.say("削って")
        self.assertEqual((self.entries("tool")[0]["state"], self.entries("tool")[0]["risk"]), ("done", "edit"))

    async def test_deleting_takes_the_sound_along(self):
        """The server leaves it behind, which nobody means who asks for a shot to go."""
        for more, left in (({}, 2), ({"with_linked": False}, 3), ({"ripple": True}, 2)):
            self.full()
            sound = self.sound().uid
            self.fake.replies = [self.call("edit_delete_clips", item_ids=[self.item().uid], **more), "消しました。"]
            card, _ = await self.answer()
            timeline = self.resolve.open.current
            self.assertEqual((len(timeline.video[0]), len(timeline.audio[0])), (2, left), more)
            self.assertEqual(sound in card["items"], left == 2, more)
            sent = next(args for name, args in self.connection.calls if name == "edit_delete_clips")
            self.assertNotIn("with_linked", sent)

    async def test_ripple_names_what_it_cuts_on_other_tracks(self):
        self.full()
        timeline = self.resolve.open.current
        timeline.AddTrack("video")
        shot = self.item()
        self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": shot.clip, "startFrame": 0, "endFrame": 90, "recordFrame": shot.start + 24, "trackIndex": 2, "mediaType": 1}])
        title = timeline.video[1][0]
        self.fake.replies = [self.call("edit_delete_clips", item_ids=[shot.uid], ripple=True), "消しました。"]
        card, after = await self.answer()
        self.assertEqual(card["hits"], [title.uid])
        self.assertIn("V2「", next(row["value"] for row in card["rows"] if row["label"] == "切り取られるクリップ"))
        self.assertIn("全トラックから切り取られ", " ".join(card["warnings"]))
        self.assertTrue(any(line.startswith("消去: V2") for line in after["changes"]))

    async def test_ripple_with_a_sound_that_begins_earlier(self):
        """A split edit: the time of the picture goes, and what the sound has before it stays."""
        self.full()
        shot, sound = self.item(1), self.sound(1)
        self.sound(0).end -= 24
        sound.start, sound.source = sound.start - 24, sound.source - 24
        told = await self.foresee("edit_delete_clips", item_ids=[shot.uid], ripple=True)
        self.assertEqual((told.along, told.hit, "linked" in told.rows), ([], [sound.uid], False))
        length = sound.end - sound.start
        self.assertTrue(self.act("edit_delete_clips", told.send)["ok"])
        left = [x for x in self.resolve.open.current.audio[0] if x.end - x.start == 24]
        self.assertEqual((len(left), length > 24), (1, True))
        self.assertIn("一緒に消えます", (await self.foresee("edit_delete_clips", item_ids=[self.item(1).uid])).rows["linked"][1], "without ripple the whole sound goes")

    async def test_titles_and_subtitles(self):
        """They have no material behind them, but they are lost just the same."""
        self.full()
        timeline, shot = self.resolve.open.current, self.item(1)
        timeline.AddTrack("video")
        timeline.AddTrack("subtitle")
        for track, kind, name in ((timeline.video[1], "generator", "Text+"), (timeline.subtitle[0], "subtitle", "これは字幕です")):
            title = Item(kind, None, shot.start + 12, shot.end - 12, 0, shot.end - shot.start - 24, name)
            title.timeline = timeline
            track.append(title)
        for title in (timeline.video[1][0], timeline.subtitle[0][0]):
            told = await self.foresee("edit_trim_clip", item_id=title.uid, trim_end_frames=5)
            self.assertIn("をトリムできません", told.refusal)
            self.assertFalse(self.act("edit_trim_clip", told.send)["ok"])
        fusion = Item("video", None, timeline.GetEndFrame() + 10, timeline.GetEndFrame() + 58, 0, 48, "Text+")
        fusion.timeline = timeline
        timeline.video[1].append(fusion)
        self.assertEqual((await self.foresee("edit_trim_clip", item_id=fusion.uid, trim_end_frames=5)).refusal, "")
        self.assertIn("置いたときより長くはできません", (await self.foresee("edit_trim_clip", item_id=fusion.uid, trim_end_frames=-5)).refusal)
        timeline.video[1].remove(fusion)
        told = await self.foresee("edit_delete_clips", item_ids=[shot.uid], ripple=True)
        self.assertEqual(sorted(told.rows["hit"][1].split("」")[0] for told.rows["hit"] in [(0, line) for line in told.rows["hit"][1].splitlines()]), ["ST1「これは字幕です", "V2「Text+"])
        told = await self.foresee("timeline_manage_track", action="delete", track_type="subtitle", track_index=1)
        self.assertEqual((told.refusal, len(told.hit)), ("", 1), "unlike picture and sound, the last one can go")
        before = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertTrue(self.act("timeline_manage_track", told.send)["ok"])
        self.assertTrue(timeline.video[1][0].SetClipEnabled(False))
        found = changes.differences(before, await self.api.timeline_items(await self.api.project_id(), None))
        self.assertEqual([line.split("」")[0] for line in found], ["消去したトラック: ST1", "消去: ST1「これは字幕です", "無効になった: V2「Text+"])

    async def test_a_refusal_reaches_the_model_and_nothing_runs(self):
        self.full(self.call("edit_add_clips", clips=[INTERVIEW]), "置けませんでした。")
        await self.say("置いて")
        self.assertEqual((self.entries("tool")[0]["state"], self.ran()), ("failed", []))
        self.assertIn("23.976 fps、タイムラインは 24p", self.agent.messages[-2]["content"])

    async def test_a_new_timeline_with_material_that_does_not_fit(self):
        self.full(self.call("timeline_create", name="新", clips=[INTERVIEW], fps=24), self.call("timeline_create", name="新", clips=[INTERVIEW]), "できませんでした。")
        await self.say("作って")
        self.assertEqual([(e["state"], "応答しなくなったり" in e["summary"]) for e in self.entries("tool")], [("failed", True)] * 2)
        self.assertEqual(self.ran(), [])

    async def test_deleting_material_says_where_it_is_used(self):
        clip = "島の灯台_PGM.mxf"
        self.full()
        self.source(clip).used, uid = 3, self.source(clip).uid
        self.fake.replies = [self.call("mediapool_delete_clips", clips=[uid, "街歩き_25i.mxf"], confirm=True), "消しませんでした。"]
        card, _ = await self.answer(approved=False)
        rows = {row["label"]: row["value"] for row in card["rows"]}
        self.assertEqual(rows["対象（2 件）"], f"{clip}\n街歩き_25i.mxf", "names, not ids")
        self.assertEqual(rows["タイムラインで使用中"], f"{clip}（3 か所）")
        self.assertIn("「メディア オフライン」になります", " ".join(card["warnings"]))
        self.assertEqual(self.ran(), [])

    async def test_deleting_a_timeline_from_the_media_pool(self):
        """There a timeline looks like any other clip."""
        self.full(self.call("mediapool_delete_clips", clips=["本編_v2"], confirm=True), "消しませんでした。")
        edit = Clip("本編_v2", "24", 2400, "01:00:00:00", (1920, 1080))
        edit.timeline = self.resolve.open.current
        self.resolve.open.pool.root.clips.append(edit)
        card, _ = await self.answer(approved=False)
        self.assertEqual({row["label"]: row["value"] for row in card["rows"]}["このうちタイムライン"], "本編_v2")
        self.assertIn("編集の内容がなくなります", " ".join(card["warnings"]))

    async def test_a_timeline_that_changed_while_the_card_was_open(self):
        """What was allowed is what the card said, not whatever it would mean now."""
        self.full()
        self.fake.replies = [self.call("edit_trim_clip", item_id=self.item(2).uid, trim_end_sec=-1), "確認します。"]
        self.agent.send("のばして")
        card = await self.until_waiting()
        self.assertEqual(card["hits"], [])
        self.resolve.open.pool.AppendToTimeline([{"mediaPoolItem": self.source("シネマ_24p.mov"), "startFrame": 0, "endFrame": 90, "recordFrame": self.item(2).end + 5}])
        self.agent.approve(card["id"], True)
        await self.agent._task
        self.assertEqual((card["state"], self.ran()), ("skipped", []))
        self.assertIn("確認した後にタイムラインが変わった", card["summary"])

    async def test_a_timeline_that_cannot_be_read(self):
        """Nobody can say what a change does to the other clips, so it is asked for in every mode."""
        for name, more, runs in (("edit_trim_clip", {"trim_end_sec": 1}, True), ("edit_markers", {"action": "add", "position_tc": "01:15:00:00"}, False)):
            self.full(mode="auto")
            self.fake.replies = [self.call(name, **({"item_id": self.item().uid} if runs else {}), **more), "変えました。"]
            read = self.api.timeline_items

            async def a_part(*args, read=read, **more):
                return {**await read(*args, **more), "truncated": True}

            self.api.timeline_items = a_part
            if runs:
                card, after = await self.answer()
                self.assertIn("読み取れないため", " ".join(card["warnings"]))
                self.assertEqual((after["state"], after["changes"]), ("done", None))
            else:
                await self.say("印を付けて")
                self.assertIn("タイムコードでは位置を指定できません", self.entries("tool")[0]["summary"])
                self.assertEqual(self.ran(), [])

    async def test_the_buttons_go_as_soon_as_one_is_pressed(self):
        """Between the click and the change the timeline is read once more, which takes a moment with a long one."""
        self.full(fps="29.97")
        self.fake.replies = [self.call("edit_move_clip", item_id=self.item().uid, position_sec=900), "動かしました。"]
        self.agent.send("動かして")
        card, seen, checking = await self.until_waiting(), [], self.agent._moved

        async def looking(where):
            seen.append(card["state"])
            return await checking(where)

        self.agent._moved = looking
        self.agent.approve(card["id"], True)
        await self.agent._task
        self.assertEqual((seen, card["state"]), (["preparing"], "done"))

    async def test_an_error_of_the_server_in_plain_words(self):
        self.full(mode="auto")
        self.fake.replies = [self.call("edit_trim_clip", item_id=self.item().uid, trim_end_sec=1), "できませんでした。"]
        self.connection.handlers["edit_trim_clip"] = (self.connection.handlers["edit_trim_clip"][0], lambda **_: {"ok": False, "error": "type NoneType doesn't define __round__ method"})
        await self.say("削って")
        entry = self.entries("tool")[0]
        self.assertEqual((entry["state"], "受け付けませんでした" in entry["summary"], "NoneType" in f"{entry}{self.agent.messages}"), ("failed", True, False))

    async def test_what_an_error_of_the_server_means(self):
        """Its words are English and for the model. The card says what they mean and what has changed, and keeps them one click away."""
        self.full(mode="auto")
        trim, words = self.connection.handlers["edit_trim_clip"], "Locked: video 1. Nothing was changed."
        refused, failed = {"ok": False, "error": words, "error_type": "ValueError"}, {"ok": False, "error": words}
        still = "タイムラインは変わっていません。"
        cases = [
            ("edit_trim_clip", lambda **_: refused, "この指定では実行できないため、サーバーが断りました。" + still),
            ("edit_trim_clip", lambda **_: {**refused, "error_type": "ResolveNotFoundError"}, "指定された対象が、Resolve に見つかりません。" + still),
            ("edit_trim_clip", lambda **_: failed, "Resolve がこの操作を受け付けませんでした。" + still),
            ("edit_trim_clip", lambda **_: {**failed, "error_type": "KeyError"}, "サーバーでエラーが起きました。" + still),
            ("edit_trim_clip", lambda **a: {**trim[1](**a), **failed}, "実行しましたが、頼んだとおりになりませんでした。変わったのは、次の所です。"),
            ("mediapool_create_bin", lambda **_: refused, "この指定では実行できないため、サーバーが断りました。"),
            ("mediapool_create_bin", lambda **_: failed, "Resolve が受け付けなかったか、頼んだとおりになりませんでした。どうなったかは、Resolve の画面で確かめてください。"),
            ("mediapool_create_bin", lambda **_: {"error": words}, "サーバーでエラーが起きました。どうなったかは、Resolve の画面で確かめてください。"),
            ("mediapool_create_bin", lambda **_: ToolResult(False, words, words), "サーバーでエラーが起きました。どうなったかは、Resolve の画面で確かめてください。"),
            ("mediapool_list_clips", lambda **_: {**refused, "error_type": "ResolveNotFoundError"}, "指定された対象が、Resolve に見つかりません。"),
            ("mediapool_list_clips", lambda **_: failed, "読み取れませんでした。"),
        ]
        given = {"edit_trim_clip": {"item_id": self.item().uid, "trim_end_sec": 1}, "mediapool_create_bin": {"name": "選び"}, "mediapool_list_clips": {}}
        for name, answer, meaning in cases:
            await self.agent.reset()
            self.connection.handlers[name] = (self.connection.handlers[name][0], answer)
            self.fake.replies = [self.call(name, **given[name]), "できませんでした。"]
            await self.say("お願いします")
            card = self.entries("tool")[0]
            self.assertEqual((card["state"], card["summary"], card["told"]), ("failed", meaning, words))
            self.assertEqual(bool(card["changes"]), "次の所" in meaning)
            self.assertIn(words, next(m["content"] for m in self.agent.messages if m["role"] == "tool"), "the model needs the reason")
        self.connection.handlers["edit_trim_clip"] = (trim[0], lambda **_: {"ok": False})
        await self.agent.reset()
        self.fake.replies = [self.call("edit_trim_clip", **given["edit_trim_clip"]), "できませんでした。"]
        await self.say("お願いします")
        self.assertEqual((self.entries("tool")[0]["told"], still in self.entries("tool")[0]["summary"]), ("", True), "there are no words to show")

    async def test_no_gap_to_close(self):
        """Asked for along with a deletion, it must not make a failure of it. On its own there is nothing to do."""
        self.full(self.call("edit_delete_clips", item_ids=[""], ripple=True, delete_all_gaps=True), "消しました。")
        self.fake.replies[0] = self.call("edit_delete_clips", item_ids=[self.item(-1).uid], ripple=True, delete_all_gaps=True)
        card, after = await self.answer()
        self.assertIn(("すき間もすべて詰める", "すき間はありません"), [(row["label"], row["value"]) for row in card["rows"]])
        self.assertNotIn("何もない時間", " ".join(card["warnings"]))
        self.assertEqual((after["state"], after["summary"], len(self.resolve.open.current.video[0])), ("done", "", 2))
        self.fake.replies = [self.call("edit_delete_clips", delete_all_gaps=True), "ありませんでした。"]
        await self.say("すき間も詰めて")
        self.assertEqual((self.entries("tool")[-1]["state"], self.entries("tool")[-1]["summary"]), ("failed", "すき間はありません。何も実行していません。"))
        self.assertEqual(len(self.ran("edit_delete_clips")), 1)

    async def test_a_deletion_is_approved_once(self):
        """The server wants a model to confirm it. A person has just done that, and models forget it."""
        for more in ({}, {"confirm": True}, {"confirm": False}):
            self.full(self.call("mediapool_delete_clips", clips=["街歩き_25i.mxf"], **more), "消しました。")
            card, after = await self.answer()
            self.assertNotIn("confirm", [row["key"] for row in card["rows"]])
            self.assertEqual(after["state"], "done", after["summary"])
            with self.assertRaises(LookupError):
                self.source("街歩き_25i.mxf")

    async def test_without_a_timeline_there_is_nothing_to_edit(self):
        self.full(self.call("edit_add_clips", clips=[PROGRAMME]), "開いてください。")
        self.resolve.open.current = None
        await self.say("置いて")
        self.assertRegex(self.entries("tool")[0]["summary"], "開いているタイムラインがありません.*何も実行していません")

    async def test_success_that_the_comparison_cannot_show(self):
        """A colour is not compared. Saying "nothing changed" would make the model do it again."""
        self.full(self.call("edit_markers", action="add", position_tc="01:00:02:00", name="確認"), self.call("timeline_manage_track", action="add", track_type="video"), "付けました。", mode="auto")
        self.connection.handlers["edit_clip_properties"] = (self.connection.handlers["edit_clip_properties"][0], lambda **_: {"ok": True, "applied": {"set_clip_color": True}})
        self.fake.replies.insert(2, self.call("edit_clip_properties", item_id=self.item().uid, clip_color="Teal"))
        await self.say("印を付けて")
        marker, track, colour = self.entries("tool")
        self.assertEqual(marker["changes"], ["増えたマーカー: 01:00:02:00 Blue 確認"])
        self.assertEqual(track["changes"], ["増えたトラック: V2"])
        self.assertEqual((colour["changes"], colour["summary"]), (None, ""))
        self.assertNotIn("変化はありません", " ".join(m["content"] for m in self.agent.messages if m["role"] == "tool"))


#: Clips on V1 and A1, a title on a locked V2, and where Resolve 21.1.2 took each marker when the gaps were closed (2026-12-26). None: gone.
CLOSED = {
    "one gap": ([(0, 100), (200, 300)], None, {0: None, 50: None, 99: None, 100: 0, 101: 1, 150: 50, 199: 99, 200: 100, 250: 150, 299: 199, 300: 200, 350: 250}),
    "one at the start": ([(100, 200), (300, 400)], None, {0: None, 50: None, 99: None, 100: 0, 150: None, 201: 1, 250: 50, 299: 99, 300: 100, 350: 150, 450: 250}),
    "in front of an earlier one": ([(0, 80), (90, 100), (160, 260)], None, {10: 10, 85: 75, 95: 85, 105: 45, 115: 55, 125: 65, 148: 78, 156: 86, 200: 130, 300: 230}),
    "three": ([(0, 60), (70, 80), (110, 115), (200, 260)], None, {5: 5, 75: None, 90: 50, 112: 72, 120: 35, 150: 55, 190: 65, 230: 105, 280: 155}),
    "with a ripple delete": ([(0, 100), (100, 200), (300, 400)], None, {50: 50, 120: 20, 180: 80, 230: 30, 260: 60, 290: 90, 350: 150, 420: 220}),
    "beside the title": ([(0, 100), (200, 300)], (60, 240), {10: None, 50: None, 110: 10, 150: 50, 190: 90, 210: 110, 250: 150, 350: 250}),
    "the title ends last": ([(0, 100), (200, 300)], (240, 400), {10: None, 50: None, 110: 10, 150: 50, 190: 90, 210: 110, 250: None, 350: 150}),
}


#: The same with markers that all look the same: clips, a title and whether its track is locked, which clips are deleted with ripple, and what to say.
EIGHT = [(n, n + 120) for n in range(0, 960, 120)]
HEADS = {0: 0, 120: 120, 240: None, 360: 240, 480: 360, 600: None, 720: 480, 840: 600, 1000: 760, 1240: 1000}
ALIKE = {
    "each clip keeps its own": (EIGHT, None, False, (2, 5), HEADS),
    "beside a title that stays": (EIGHT, (300, 700), True, (2, 5), HEADS),
    "beside a title that is cut": (EIGHT, (300, 700), False, (2, 5), HEADS),
    "some stay where they are": ([(0, 240), (240, 360), (360, 480)], None, False, (1,), {250: 250, 300: None, 360: 240, 420: 300}),
    "gaps": ([EIGHT[n] for n in (0, 1, 3, 4, 6, 7)], None, False, (), HEADS),
    "gaps beside a title": ([EIGHT[n] for n in (0, 1, 3, 4, 6, 7)], (300, 700), True, (), HEADS),
    "from the end": ([(0, 100), (200, 300)], (240, 400), True, (), {150: 50, 350: 150}),
    "in front of an earlier gap": ([(0, 160), (180, 200), (320, 520)], None, False, (), {206: 86, 220: 100, 248: 128}),
    "before the start": ([(100, 200), (210, 220), (300, 400)], None, False, (), {50: None, 225: 45}),
}


class DifferenceTest(ForecastCase):
    def lay(self, clips, title=None, locked=False, **more):
        """Clips on V1 and A1, from count to count, and a title on V2."""
        self.studio()
        timeline = broadcast_timeline(self.resolve, count=0, **more)
        timeline.AddTrack("video")
        for track, spans in ((timeline.video[0], clips), (timeline.audio[0], clips), (timeline.video[1], [title] if title else [])):
            for start, end in spans:
                timeline.place(Item("generator", None, timeline.first + start, timeline.first + end, 0, 0, "x"), track)
        for shot in timeline.video[1]:
            shot.uid = "title"
        timeline.SetTrackLock("video", 2, locked)
        return timeline

    async def about_markers(self, change):
        """What the list of changes says about markers. Several that went as far in one line are counted by the length."""
        before = await self.api.timeline_items(await self.api.project_id(), None)
        change()
        after = await self.api.timeline_items(await self.api.project_id(), None)
        gone, moved, many = [], [], {}
        for line in changes.differences(before, after):
            if found := re.fullmatch(r"消去したマーカー: (\S+) Blue (\S+)", line):
                gone.append((found[1], found[2]))
            elif found := re.fullmatch(r"動いたマーカー: (\S+) Blue (\S+) → (\S+)", line):
                moved.append((found[1], found[2], found[3]))
            elif found := re.fullmatch(r"動いたマーカー: \S+ から後ろの (\d+) 個が (\S+) 前へ", line):
                many[found[2]] = int(found[1])
            else:
                self.assertNotIn("マーカー", line)
        return gone, moved, many, Board(after)

    def check_markers(self, said, where, name="m{}"):
        """Whether this is what became of them: from which place to which, or None."""
        gone, moved, many, board = said
        at = lambda n: board.at(board.start + n)  # noqa: E731
        self.assertEqual(gone, [(at(n), name.format(n)) for n, to in where.items() if to is None])
        moves = {(at(n), name.format(n), at(to)): board.length(n - to) for n, to in where.items() if to not in (None, n)}
        self.assertEqual([line for line in moved if line not in moves], [])
        rest = [length for line, length in moves.items() if line not in moved]
        self.assertEqual({length: rest.count(length) for length in rest}, many)

    async def test_markers_as_measured(self):
        """One that only moved is not gone and new, wherever it went."""
        for name, (clips, title, where) in CLOSED.items():
            with self.subTest(name):
                timeline = self.lay(clips, title, True, interlaced=False)
                for n in where:
                    timeline.AddMarker(n, "Blue", f"m{n}", "", 1)
                cut = [track[1] for track in (timeline.video[0], timeline.audio[0])] if "ripple" in name else []
                said = await self.about_markers(lambda: (timeline.DeleteClips(cut, True), timeline.DeleteGaps()))  # noqa: B023
                now = {about["name"]: n for n, about in timeline.markers.items()}
                self.assertEqual({n: now.get(f"m{n}") for n in where}, where, "the stand-in does as Resolve does")
                self.check_markers(said, where)

    async def test_markers_that_look_the_same(self):
        """A clip that is still there has kept its marker. Which of the others are gone cannot be told, only how many."""
        for name, (clips, title, locked, cut, where) in ALIKE.items():
            with self.subTest(name):
                timeline = self.lay(clips, title, locked, interlaced=False)
                for n in where:
                    timeline.AddMarker(n, "Blue", "確認", "", 1)
                cut = [track[n] for n in cut for track in (timeline.video[0], timeline.audio[0])]

                def change():
                    timeline.DeleteClips(cut, True) if cut else timeline.DeleteGaps()  # noqa: B023
                    for shot in timeline.video[1]:  # noqa: B023
                        shot.uid = "title"  # nobody knows whether the rest of a clip is still the same one for Resolve

                said = await self.about_markers(change)
                self.assertEqual(sorted(timeline.markers), sorted(to for to in where.values() if to is not None), "this is where they are")
                self.check_markers(said, where, "確認")

    async def test_markers_without_clips(self):
        timeline = self.lay([])
        gone, moved, many, board = await self.about_markers(lambda: None)
        self.assertEqual((gone, moved, many), ([], [], {}))
        before = await self.api.timeline_items(await self.api.project_id(), None)
        timeline.AddMarker(60, "Blue", "確認", "", 1)
        after = await self.api.timeline_items(await self.api.project_id(), None)
        self.assertEqual(changes.differences(before, after), ["増えたマーカー: 01:00:01;00 Blue 確認"])
        self.assertEqual(changes.differences(after, before), ["消去したマーカー: 01:00:01;00 Blue 確認"])

    async def test_markers_at_random(self):
        """The same with clips that are deleted as well, with ripple or without, and with locked tracks."""
        dice, seen = random.Random(5), {"gone": 0, "alone": 0, "together": 0, "locked": 0, "ripple": 0, "alike": 0}
        for round_ in range(90):
            self.studio()
            timeline = broadcast_timeline(self.resolve, count=8, interlaced=dice.random() < 0.5)
            for n in sorted(dice.sample(range(8), dice.choice([0, 1, 2, 3])), reverse=True):
                self.clear(n)
            if round_ % 2:
                timeline.AddTrack("video")
                end = timeline.first + dice.randrange(300, 1300, 10)
                timeline.place(Item("generator", None, end - 200, end, 0, 0, "題字"), timeline.video[1])
                timeline.SetTrackLock(*dice.choice([("video", 2), ("audio", 1)]), True)
            alike, ripple = round_ % 5 == 4, dice.random() < 0.5
            for n in dice.sample(range(0, 1400, 20), 24):
                timeline.AddMarker(n, "Blue", "確認" if alike else f"m{n}", "", 1)
            items = [x for k in dice.sample(range(len(timeline.video[0])), dice.choice([0, 1, 2])) for x in (timeline.video[0][k], *(track[k] for track in timeline.audio))]
            on = lambda n: next(((x.uid, timeline.first + n - x.start) for x in timeline.video[0] if x.start <= timeline.first + n < x.end), None)  # noqa: E731, B023
            old, under = dict(timeline.markers), {n: on(n) for n in timeline.markers}
            said = await self.about_markers(lambda: (items and timeline.DeleteClips(items, ripple), (not items or dice.random() < 0.7) and timeline.DeleteGaps()))
            if alike:
                self.assertEqual(len(said[0]), len(old) - len(timeline.markers), round_)
                still = {on(n) for n in timeline.markers} - {None}
                self.assertEqual([at for at, _ in said[0] if at in {said[3].at(timeline.first + n) for n, place in under.items() if place in still}], [], round_)
            else:
                now = {about["name"]: n for n, about in timeline.markers.items()}
                self.check_markers(said, {n: now.get(about["name"]) for n, about in sorted(old.items())})
            for key, count in (("gone", len(said[0])), ("alone", len(said[1])), ("together", len(said[2])), ("locked", len(timeline.locked)), ("ripple", bool(items) and ripple), ("alike", alike)):
                seen[key] += count
        self.assertGreater(min(seen.values()), 15, seen)

    async def test_markers_stay_when_a_clip_is_moved(self):
        """Even if there is one that looks the same at the place where the clip has gone."""
        self.studio()
        timeline = broadcast_timeline(self.resolve)
        for n in (130, 1090):
            timeline.AddMarker(n, "Blue", "確認", "", 1)
        shot = self.item(1).uid
        gone, moved, many, board = await self.about_markers(lambda: self.act("edit_move_clip", {"item_id": shot, "position_sec": 18.018}))
        self.assertEqual((board.clips[shot][1]["start"] - board.start, gone, moved, many), (1080, [], [], {}))

    async def test_closing_a_gap_is_one_line(self):
        self.studio()
        broadcast_timeline(self.resolve, count=30)
        before = await self.api.timeline_items(await self.api.project_id(), None)
        self.act("edit_delete_clips", {"item_ids": [self.item(3).uid, self.sound(3).uid], "ripple": True})
        after = await self.api.timeline_items(await self.api.project_id(), None)
        lines = changes.differences(before, after)
        moved = [line for line in lines if line.startswith("動いた")]
        self.assertEqual(len(moved), 1, lines)
        self.assertRegex(moved[0], r'^動いた: 01:00:08;00 から後ろの \d+ クリップ（V1・A1.*）が 2"00 前へ$')
        self.assertEqual(changes.differences(before, before), [])
