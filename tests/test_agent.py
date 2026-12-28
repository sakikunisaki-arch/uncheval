import asyncio
import json
import re
import unittest
from unittest import mock

from uncheval import resolve_scripts as scripts
from uncheval.agent import ChatError
from uncheval.config import AppConfig
from uncheval.i18n import set_language
from uncheval.llm import message_tokens
from uncheval.mcp_bridge import ToolResult
from uncheval.timecode import day_frames, tc_to_frames

from .helpers import INTERVIEW, PROGRAMME, StudioCase, broadcast_timeline

LOOK = {"text": "", "calls": [("timeline_get_overview", {})]}


class AgentCase(StudioCase):
    def ran(self, name=None):
        """Tool calls that reached the server (the app's own scripts not counted)."""
        return [n for n, _ in self.connection.calls if n != "run_script" and name in (None, n)]

    def item(self, n=1):
        return self.resolve.open.current.video[0][n]

    def sound(self, n=1):
        return self.resolve.open.current.audio[0][n]

    def recorded(self, name, start_tc, frames=None):
        """Gives a clip another start timecode, and another length."""
        source = self.source(name)
        source.start_tc, source.first = start_tc, tc_to_frames(start_tc, source.rate, source.drop)
        source.frames = frames or source.frames
        return source

    def delete(self, n=1, **more):
        return {"text": "", "calls": [("edit_delete_clips", {"item_ids": [self.item(n).uid], **more})]}

    async def until_waiting(self):
        for _ in range(200):
            waiting = [e for e in self.entries("tool") if e["state"] == "waiting"]
            if waiting:
                return waiting[0]
            await asyncio.sleep(0.01)
        self.fail(f"no approval was asked for: {self.agent.entries}")

    def assertHistoryComplete(self):
        """Every call has exactly one result right behind it. Servers refuse anything else."""
        messages = self.agent.messages
        for i, m in enumerate(messages):
            wanted = [c["id"] for c in m.get("tool_calls") or []]
            self.assertEqual([x.get("tool_call_id") for x in messages[i + 1 : i + 1 + len(wanted)]], wanted)


class TurnTest(AgentCase):
    async def test_reads_then_answers(self):
        self.studio()
        await self.say("いまの状態は？")
        self.assertIn("灯台プロジェクト", self.entries("assistant")[-1]["text"])
        self.assertEqual(self.entries("tool")[0]["state"], "done")
        self.assertFalse(self.agent.running)
        self.assertHistoryComplete()

    async def test_a_change_waits_shows_names_and_reports_what_changed(self):
        self.studio()
        self.studio([LOOK, self.delete(), "消しました。"])
        self.fake.replies[1] = self.delete()
        self.agent.send("2番目を消して")
        card = await self.until_waiting()
        self.assertEqual(self.ran("edit_delete_clips"), [])
        clip = self.item()
        self.assertEqual(card["rows"][0]["value"], f"V1「{clip.name}」 01:00:16:00 – 01:00:36:00（20\"00）", "the place on the timeline, not seconds")
        self.assertEqual((card["items"], card["verb"]), ([clip.uid, self.sound().uid], "削除する"))
        self.assertIn("本編_納品版", card["target"])
        self.agent.approve(card["id"], True)
        await self.agent._task
        card = self.entries("tool")[-1]
        self.assertEqual((card["state"], len(self.resolve.open.current.video[0])), ("done", 2))
        self.assertEqual(len([c for c in card["changes"] if c.startswith("消去")]), 2, "picture and sound")
        self.assertIn("changed", json.loads(self.agent.messages[-2]["content"]))

    async def test_linked_sound_is_named_before_the_approval(self):
        cases = [
            ("edit_delete_clips", lambda v, a: {"item_ids": [v]}, "一緒に消えます"),
            ("edit_delete_clips", lambda v, a: {"item_ids": [v], "ripple": True}, "一緒に消えます"),
            ("edit_delete_clips", lambda v, a: {"item_ids": [v], "with_linked": False}, "残ります"),
            ("edit_delete_clips", lambda v, a: {"item_ids": [v, a]}, ""),
            ("edit_move_clip", lambda v, a: {"item_id": v, "position_sec": 500}, "一緒に動きます"),
            ("edit_move_clip", lambda v, a: {"item_id": v, "position_sec": 500, "move_linked": False}, ""),
            ("edit_trim_clip", lambda v, a: {"item_id": v, "trim_end_sec": 1}, "同じ長さだけトリムされます"),
        ]
        for name, arguments, told in cases:
            self.studio(fps="29.97")
            self.fake.replies = [{"text": "", "calls": [(name, arguments(self.item().uid, self.sound().uid))]}, "はい。"]
            self.agent.send("お願いします")
            card = await self.until_waiting()
            text = next((row["value"] for row in card["rows"] if row["label"] == "リンクしたクリップ"), "")
            self.assertEqual(("A1「島の灯台_PGM.mxf」 01:00:16:00" in text, told in text and bool(text)), (bool(told), bool(told)), (name, text))
            self.agent.approve(card["id"], False)
            await self.agent._task

    async def test_a_server_that_trims_in_the_old_way(self):
        """Version 0.1 let the ends of linked clips jump to the same frame, which the card would not say."""
        for version, state in (("0.1.0", "failed"), ("0.2.0", "done"), ("", "done"), ("1.0", "done")):
            self.studio()
            self.config, self.connection.server_version = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto"), version
            self.fake.replies = [{"text": "", "calls": [("edit_trim_clip", {"item_id": self.item().uid, "trim_end_sec": 1})]}, "はい。"]
            await self.say("トリムして")
            self.assertEqual((self.entries("tool")[0]["state"], len(self.ran())), (state, int(state == "done")), version)

    async def test_refusing(self):
        self.studio()
        two = self.delete(1)
        two["calls"] += self.delete(2)["calls"]
        self.fake.replies = [LOOK, two, "分かりました。"]
        self.agent.send("消して")
        self.agent.approve((await self.until_waiting())["id"], False)
        await self.agent._task
        self.assertEqual([e["state"] for e in self.entries("tool")], ["done", "denied", "skipped"])
        self.assertEqual(self.ran("edit_delete_clips"), [])
        self.assertHistoryComplete()

    async def test_after_a_failure_later_changes_in_the_same_answer_do_not_run(self):
        """The first version created nothing and then placed the clips on whatever was open."""
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto", tool_profile="full")
        self.fake.replies = [{"text": "", "calls": [("edit_add_clips", {"clips": ["x"]}), ("edit_trim_clip", {"item_id": self.item().uid, "trim_end_sec": 1}), ("mediapool_list_clips", {})]}, "失敗しました。"]
        await self.say("並べて")
        self.assertEqual([e["state"] for e in self.entries("tool")], ["failed", "skipped", "done"])
        self.assertEqual(self.ran("edit_trim_clip"), [])

    async def test_broken_arguments_do_not_run(self):
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto")
        self.fake.replies = [{"text": "", "calls": [("edit_trim_clip", '{"item_id": "a", "trim_st')]}, "直します。"]
        await self.say("トリムして")
        self.assertEqual((self.entries("tool")[0]["state"], self.ran()), ("failed", []))

    async def test_a_cut_off_answer_does_not_run(self):
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto")
        reply = self.delete()
        self.fake.replies = [{**reply, "finish": "length"}]
        await self.say("消して")
        self.assertEqual((self.ran(), self.entries("notice")[-1]["code"], self.agent.can_continue), ([], "length", True))

    async def test_thinking_until_the_limit_is_not_an_empty_answer(self):
        self.studio([{"thinking": "うーん" * 50, "finish": "length"}])
        await self.say("？")
        self.assertIn("考えている途中", self.entries("notice")[-1]["text"])
        self.assertTrue(self.agent.can_continue)

    async def test_the_same_call_again_and_again(self):
        self.studio([LOOK] * 10)
        await self.say("見て")
        self.assertEqual((len(self.ran()), self.entries("notice")[-1]["code"]), (3, "loop"))

    async def test_the_step_limit_can_be_continued(self):
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", max_steps=2)
        self.fake.replies = [LOOK, {"text": "", "calls": [("mediapool_list_clips", {})]}, "見終わりました。"]
        await self.say("見て")
        self.assertEqual((self.entries("notice")[-1]["code"], self.agent.can_continue), ("steps", True))
        self.agent.resume()
        await self.agent._task
        self.assertEqual(self.entries("assistant")[-1]["text"], "見終わりました。")
        self.assertHistoryComplete()

    async def test_tools_that_are_never_offered(self):
        self.studio([{"text": "", "calls": [("run_script_unsafe", {"script": "x"})]}, "できません。"])
        await self.say("実行して")
        self.assertEqual((self.entries("tool")[0]["state"], self.ran()), ("failed", []))
        offered = {t["function"]["name"] for t in self.fake.requests[0]["tools"]}
        self.assertFalse(offered & {"run_script", "run_script_unsafe", "timeline_create"})

    async def test_calls_written_as_text_need_approval_too(self):
        self.studio()
        body = json.dumps({"name": "edit_delete_clips", "arguments": {"item_ids": [self.item().uid]}})
        self.fake.replies = [f"<tool_call>{body}</tool_call>", "はい。"]
        self.agent.send("消して")
        card = await self.until_waiting()
        self.agent.approve(card["id"], False)
        await self.agent._task
        self.assertEqual(self.ran(), [])


class TargetTest(AgentCase):
    """A change may only go to the timeline that was open when it was decided."""

    def auto(self, *replies):
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto", tool_profile="full")
        self.fake.replies = [*replies]

    def trim(self, by=10):
        """A change that costs nothing else and is not asked for in this mode. For placing and moving there is test_placing.py."""
        return ("edit_trim_clip", {"item_id": self.item().uid, "trim_end_frames": by})

    async def test_after_waiting_for_a_build_the_target_is_checked_again(self):
        self.auto()
        self.fake.replies = [{"text": "", "calls": [self.trim()]}, "確認します。"]
        await self.api.writing.acquire()  # a build in one of the guided screens
        self.agent.send("削って")
        for _ in range(300):
            if any("待って" in e["summary"] for e in self.entries("tool")):
                break
            await asyncio.sleep(0.01)
        card = self.entries("tool")[0]
        self.assertEqual((card["state"], self.ran()), ("preparing", []), "waiting is not running")
        self.resolve.open.current = None  # the build has left another one open
        self.api.writing.release()
        await self.agent._task
        self.assertEqual((card["state"], self.ran()), ("skipped", []))
        self.assertIn("変わったため", card["summary"])

    async def test_a_target_that_cannot_be_read_any_more(self):
        self.studio()
        self.fake.replies = [LOOK, self.delete(), "確認します。"]
        self.agent.send("消して")
        card = await self.until_waiting()
        del self.connection.handlers["run_script"]
        self.agent.approve(card["id"], True)
        await self.agent._task
        self.assertEqual((card["state"], self.ran("edit_delete_clips")), ("skipped", []))

    async def test_an_unknown_target_is_said_and_asked_for_in_every_mode(self):
        self.auto()
        del self.connection.handlers["run_script"]
        self.fake.replies = [{"text": "", "calls": [self.trim()]}, "はい。"]
        self.agent.send("削って")
        card = await self.until_waiting()
        self.assertIn("確認できません", "".join(card["warnings"]))
        self.agent.approve(card["id"], True)
        await self.agent._task
        self.assertEqual(self.ran(), ["edit_trim_clip"])

    async def test_nothing_changes_after_any_failure_in_the_same_answer(self):
        for first in (("timeline_switch", {"name": "ありません"}), ("no_such_tool", {}), ("timeline_get_overview", '{"include')):
            self.auto()
            self.fake.replies = [{"text": "", "calls": [first, self.trim()]}, "確認します。"]
            await self.say("切り替えて削って")
            self.assertEqual([e["state"] for e in self.entries("tool")], ["failed", "skipped"], first)
            self.assertEqual(self.ran("edit_trim_clip"), [], first)

    async def test_a_damaged_call_in_the_text_is_reported_and_not_guessed(self):
        self.auto('<tool_call>{"name": "edit_add_clips", "arguments": {"clips": ["x"], "position_sec": 12', "直します。")
        await self.say("入れて")
        self.assertEqual((self.entries("tool")[0]["state"], self.ran()), ("failed", []))
        self.assertIn("壊れて", self.agent.messages[-2]["content"])
        for call in self.agent.messages[1]["tool_calls"]:
            json.loads(call["function"]["arguments"])  # servers refuse a conversation with broken arguments

    async def test_looking_after_every_change_is_not_a_loop(self):
        self.auto()
        steps = []
        for n in range(5):
            steps += [LOOK, {"text": "", "calls": [self.trim(10 + n)]}]
        self.fake.replies = [*steps, LOOK, "できました。"]
        await self.say("少しずつ削って")
        self.assertEqual((self.entries("notice"), len(self.ran("edit_trim_clip"))), ([], 5))

    async def test_the_same_change_again_and_again_is_a_loop(self):
        self.auto()
        self.fake.replies = [LOOK, {"text": "", "calls": [self.trim()]}] * 6
        await self.say("削って")
        self.assertEqual((self.entries("notice")[-1]["code"], len(self.ran("edit_trim_clip"))), ("loop", 3))


class InterruptionTest(AgentCase):
    async def test_stopping_while_waiting_for_approval(self):
        self.studio()
        self.fake.replies = [LOOK, self.delete(), "続けます。"]
        self.agent.send("消して")
        card = await self.until_waiting()
        await self.agent.stop()
        self.assertEqual((card["state"], self.agent.running, self.ran("edit_delete_clips")), ("skipped", False, []))
        self.assertHistoryComplete()
        with self.assertRaises(ChatError):
            self.agent.approve(card["id"], True)
        self.agent.resume()
        await self.agent._task
        self.assertEqual(self.entries("assistant")[-1]["text"], "続けます。")

    async def test_the_timeline_changed_while_the_question_was_open(self):
        self.studio()
        self.fake.replies = [LOOK, self.delete(), "確認します。"]
        self.agent.send("消して")
        card = await self.until_waiting()
        other = self.resolve.projects["別の番組"]
        self.resolve.open.current = None if not other.timelines else other.timelines[0]
        self.agent.approve(card["id"], True)
        await self.agent._task
        self.assertEqual((card["state"], self.ran("edit_delete_clips")), ("skipped", []))
        self.assertIn("変わったため", card["summary"])

    async def test_no_answer_from_resolve_is_called_uncertain(self):
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto")
        info, _ = self.connection.handlers["edit_trim_clip"]
        self.connection.handlers["edit_trim_clip"] = (info, lambda **_: ToolResult(False, error="90 秒待っても応答がありません。", uncertain=True))
        self.fake.replies = [{"text": "", "calls": [("edit_trim_clip", {"item_id": self.item().uid, "trim_end_sec": 1})]}, "確認します。"]
        await self.say("削って")
        self.assertEqual(self.entries("tool")[0]["state"], "uncertain")

    async def test_success_without_any_effect_is_noticed(self):
        self.studio()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode="auto")
        info, _ = self.connection.handlers["edit_trim_clip"]
        self.connection.handlers["edit_trim_clip"] = (info, lambda **_: {"ok": True})
        self.fake.replies = [{"text": "", "calls": [("edit_trim_clip", {"item_id": self.item().uid, "trim_end_sec": 1})]}, "あれ。"]
        await self.say("削って")
        self.assertIn("変化はありません", self.entries("tool")[0]["summary"])

    async def test_errors_keep_the_conversation_usable(self):
        self.studio([{"status": 500, "body": "oops"}, "もう大丈夫です。"])
        await self.say("一回目")
        self.assertEqual(self.entries("notice")[-1]["code"], "server")
        await self.say("二回目")
        roles = [m["role"] for m in self.fake.requests[-1]["messages"]]
        self.assertEqual(roles, ["system", "user"], "two user messages in a row become one")
        self.assertIn("一回目", self.fake.requests[-1]["messages"][1]["content"])

    async def test_a_new_conversation_stops_the_old_one(self):
        self.studio()
        self.fake.replies = [LOOK, self.delete()]
        self.agent.send("消して")
        await self.until_waiting()
        await self.agent.reset()
        self.assertEqual((self.agent.entries, self.agent.messages, self.agent.running), ([], [], False))

    async def test_without_resolve_only_talking_works(self):
        self.studio(["こんにちは。"])
        self.connection.state, self.connection.error = "failed", "起動直後に終了しました。"
        await self.say("やあ")
        self.assertEqual([n["code"] for n in self.entries("notice")], ["no_tools"])
        self.assertIn("起動直後に終了しました。", self.entries("notice")[0]["text"])
        self.assertNotIn("tools", self.fake.requests[0])


class LongConversationTest(AgentCase):
    async def test_old_results_make_room(self):
        self.studio(context=12000)
        self.agent.messages = []
        for n in range(12):
            self.agent.messages += [
                {"role": "user", "content": f"質問{n}"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{n}", "type": "function", "function": {"name": "timeline_get_overview", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": f"c{n}", "content": "結果" * 600},
                {"role": "assistant", "content": f"答え{n}"},
            ]
        self.fake.replies = ["了解。"]
        await self.say("最後の質問")
        sent = self.fake.requests[0]["messages"]
        self.assertLess(message_tokens(sent), 12000 * 0.62)
        self.assertIn("最後の質問", sent[-1]["content"])
        self.assertEqual(sent[1]["role"], "user")
        for i, m in enumerate(sent):
            for call in m.get("tool_calls") or []:
                self.assertEqual(sent[i + 1].get("tool_call_id"), call["id"])
        self.assertEqual(len(self.agent.messages), 50, "the conversation itself is kept whole")

    async def test_one_retry_with_less_when_the_server_says_too_long(self):
        self.studio([{"status": 400, "body": {"error": "exceeds the available context size"}}, "短くしました。"])
        await self.say("やあ")
        self.assertEqual((self.entries("assistant")[-1]["text"], len(self.fake.requests)), ("短くしました。", 2))


class StudioToolsTest(AgentCase):
    async def test_a_digest_by_conversation(self):
        for context, first in ((8192, "V1 に"), (32768, "00:59:45;")):  # a short context forgets the first page
            self.studio(context=context)
            await self.build_by_conversation(first)

    async def build_by_conversation(self, first):
        self.agent.send("4カットの抜粋を作って")
        card = await self.until_waiting()
        self.assertEqual(card["name"], "studio_build_timeline")
        text = json.dumps(card, ensure_ascii=False)
        for expected in ("1920×1080 59.94i DF", first, "V1 に 4 カット", "既存のタイムライン 1 本"):
            self.assertIn(expected, text)
        self.agent.approve(card["id"], True)
        await self.agent._task
        self.assertEqual((card["state"], card["report"]["ok"]), ("done", True), card["summary"])
        self.assertEqual([t.name for t in self.resolve.open.timelines], ["本編_納品版", "灯台_抜粋"])

    async def test_building_is_always_shown_first(self):
        self.studio()
        clip = await self.clip()
        build = {"text": "", "calls": [("studio_build_timeline", {"clip_id": clip.id, "name": "x", "cuts": [{"from_line": 1}]})]}
        self.fake.replies = [build, "はい。"]
        self.agent.send("作って")
        self.agent.approve((await self.until_waiting())["id"], False)
        await self.agent._task
        self.assertEqual(len(self.resolve.open.timelines), 1)

    async def test_wrong_requests_are_answered_with_a_reason(self):
        self.studio()
        clip = await self.clip()
        cases = [
            ({"cuts": [{"from_line": 999}]}, "行番号"),
            ({"cuts": [{"start_tc": "00:10:00;00", "end_tc": "00:10:05;00"}]}, "範囲"),
            ({"cuts": [{"start_tc": "abc", "end_tc": "00:10:05;00"}]}, "タイムコード"),
            ({"cuts": [{"from_line": 1}], "name": "本編_納品版"}, "すでに"),
            ({"cuts": [{"from_line": 1}], "length_seconds": 300}, "足して"),
        ]
        for more, expected in cases:
            result = await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": "新", **more})
            self.assertFalse(result.ok)
            self.assertIn(expected, result.error)
        self.assertEqual(len(self.resolve.open.timelines), 1)

    async def test_the_card_lists_every_cut(self):
        self.studio()
        clip = await self.clip()
        cuts = [{"start_tc": clip.tc(n * 40), "end_tc": clip.tc(n * 40 + 30)} for n in range(45)]
        card = await self.agent.studio.explain("studio_build_timeline", {"clip_id": clip.id, "name": "新", "cuts": cuts})
        listed = next(row["value"] for row in card["rows"] if row["label"] == "カット").splitlines()
        self.assertEqual([len(listed), listed[-1].split(".")[0]], [45, "45"])

    async def test_timecodes_and_lines_can_be_mixed(self):
        self.studio()
        clip = await self.clip()
        cuts = [{"start_tc": "01:00:00:00", "end_tc": "01:00:02;15"}, {"from_line": 1, "to_line": 1}]
        result = await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": "新", "cuts": cuts})
        self.assertTrue(result.ok and result.data["verified"], result)
        first = self.resolve.open.current.video[0][0]
        self.assertEqual((first.source - clip.start_frame, first.source_end - first.source), (450, 75))

    async def spoken(self, clip, room=100_000):
        """What the chat reads of a clip: the rows with speech, and the lines behind them."""
        read = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id}, room)
        rows = [row.split("|", 4) for row in read.data["lines"].splitlines()]
        _, _, lines = await self.agent.studio._material(clip.id)
        return [(row, lines[int(row[0]) - 1]) for row in rows if lines[int(row[0]) - 1].kind == "speech"]

    async def built(self, clip, name, *cuts):
        """The frames of the source that lie on a new timeline."""
        result = await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": name, "cuts": list(cuts)})
        self.assertTrue(result.ok and result.data["verified"], result)
        return [(item.source - clip.start_frame, item.source_end - clip.start_frame) for item in self.resolve.open.current.video[0]]

    async def test_cuts_by_the_times_of_the_transcript_are_exact(self):
        """They used to be cut to whole seconds, and In and Out came up to a second too early."""
        for name in ("シネマ_24p.mov", INTERVIEW, PROGRAMME, "HDV_2997p.mov", "街歩き_25i.mxf"):
            with self.subTest(clip=name):
                self.studio()
                clip = await self.clip(name)
                chosen = (await self.spoken(clip))[:6]
                self.assertTrue(any((clip.start_frame + line.start) % clip.rate.nominal for _, line in chosen), "not all on a whole second")
                found = await self.built(clip, "時刻", *({"start_tc": row[1], "end_tc": row[2]} for row, _ in chosen))
                self.assertEqual(found, [(line.start, line.end) for _, line in chosen], "no frame off, and no pause added")

    async def test_cuts_by_line_keep_a_pause_inside_of_the_clip(self):
        self.studio()
        clip = await self.clip("シネマ_24p.mov")
        row, line = (await self.spoken(clip))[1]
        [(start, end)] = await self.built(clip, "行", {"from_line": int(row[0])})
        self.assertEqual(line.start - start, 5, "0.2 seconds")
        self.assertGreaterEqual(end, line.end)
        for at, before in ((0.0, 0), (0.1, 2)):
            with mock.patch("tests.fakes.hearing.say", lambda script, seconds, at=at: [[at, at + 2, script[0][1], []]]):
                self.source(clip.name).script = [("A", f"{at} 秒から始まる話です。", 1.0)]  # another text is listened to anew
                self.agent.studio._lines.clear()
                [(start, _)] = await self.built(clip, f"先頭 {at}", {"from_line": (await self.spoken(clip))[0][1].n})
                self.assertEqual((start, (await self.spoken(clip))[0][1].start), (0, before))

    async def test_cuts_before_during_and_after_midnight(self):
        """29.97 and 59.94 are drop-frame here."""
        for name in ("シネマ_24p.mov", "HDV_2997p.mov", "ドローン_5994p.mov"):
            with self.subTest(clip=name):
                self.studio()
                second = self.recorded(name, "23:59:50:00").rate.nominal
                clip = await self.clip(name)
                cuts = [("23:59:52:00", "23:59:55:00"), ("23:59:58:00", "00:00:02:00"), ("00:00:05:00", "00:00:10:00")]
                found = await self.built(clip, "深夜", *({"start_tc": a, "end_tc": b} for a, b in cuts))
                self.assertEqual(found, [(2 * second, 5 * second), (8 * second, 12 * second), (15 * second, 20 * second)])

    async def test_a_cut_up_to_the_end_at_midnight(self):
        for name in ("シネマ_24p.mov", "HDV_2997p.mov", "ドローン_5994p.mov"):
            with self.subTest(clip=name):
                self.studio()
                second = self.source(name).rate.nominal
                self.recorded(name, "23:59:50:00", 10 * second)
                clip = await self.clip(name)
                self.assertEqual(clip.tc(clip.frames).replace(";", ":"), "00:00:00:00")
                self.assertEqual(await self.built(clip, "零時", {"start_tc": "23:59:55:00", "end_tc": "00:00:00:00"}), [(5 * second, 10 * second)])
                late = {"clip_id": clip.id, "name": "後", "cuts": [{"start_tc": "23:59:55:00", "end_tc": "00:00:00:01"}]}
                self.assertIn("範囲", (await self.agent.studio.call("studio_build_timeline", late)).error)

    async def test_what_is_outside_of_a_clip_over_midnight(self):
        self.studio()
        self.recorded("シネマ_24p.mov", "23:59:50:00")
        clip = await self.clip("シネマ_24p.mov")
        cases = [
            ("23:59:49:23", "00:00:02:00", "素材の範囲"),
            ("00:00:02:00", "23:59:58:00", "素材の範囲"),
            ("23:59:58:00", "12:00:00:00", "素材の範囲"),
            ("-00:00:02:00", "00:00:02:00", "24:00:00:00 未満"),
            ("23:59:58:00", "24:00:00:00", "24:00:00:00 未満"),
            ("23:59:58:00", "24:00:02:00", "24:00:00:00 未満"),
        ]
        for start, end, expected in cases:
            result = await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": "新", "cuts": [{"start_tc": start, "end_tc": end}]})
            self.assertFalse(result.ok, (start, end))
            self.assertIn(expected, result.error)
            self.assertEqual("読み込み時に変わっていないか" in result.error, expected == "素材の範囲", result.error)
        self.assertEqual(len(self.resolve.open.timelines), 1)

    async def test_a_cut_outside_of_the_clip_tells_what_to_check(self):
        """With a start of 00:00:00:00 set on import, none of the times that people know fit."""
        self.studio()
        self.recorded("シネマ_24p.mov", "00:00:00:00")
        clip = await self.clip("シネマ_24p.mov")
        asked = {"clip_id": clip.id, "name": "新", "cuts": [{"start_tc": "23:59:52:00", "end_tc": "23:59:55:00"}]}
        for language, expected in (
            ("ja", "を外れています。素材の開始タイムコードが、読み込み時に変わっていないか確認してください。"),
            ("en", "). Check that the clip's start timecode was not changed on import."),
        ):
            set_language(language)
            self.assertIn(expected, (await self.agent.studio.call("studio_build_timeline", asked)).error)

    async def test_a_clip_of_a_day_is_cut_by_line_only(self):
        self.studio()
        source = self.source("シネマ_24p.mov")
        self.recorded(source.name, source.start_tc, day_frames(source.rate))
        clip = await self.clip(source.name)
        cut = {"start_tc": clip.tc(48), "end_tc": clip.tc(96)}
        result = await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": "時刻", "cuts": [cut]})
        self.assertFalse(result.ok)
        self.assertRegex(result.error, "24時間以上.*行番号.*コマ番号")
        self.assertEqual(len(self.resolve.open.timelines), 1)
        [(start, end)] = await self.built(clip, "行", {"from_line": 1})
        self.assertTrue(0 <= start < end <= clip.frames)

    async def test_without_a_start_timecode_lines_are_the_way(self):
        self.studio()
        source = self.source("シネマ_24p.mov")
        source.start_tc, source.first = "", 0
        clip = await self.clip("シネマ_24p.mov")
        for room in (700, 100_000):
            read = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id}, room)
            self.assertTrue(all(row.split("|")[1:3] == ["不明", "不明"] for row in read.data["lines"].splitlines()))
            self.assertIn("行番号で指定", read.data["note"])
            self.assertEqual("from_line=" in read.data["note"], room == 700)
        row, line = (await self.spoken(clip))[1]
        [(start, _)] = await self.built(clip, "行", {"from_line": int(row[0])})
        self.assertEqual(line.start - start, 5)

    async def test_a_transcript_made_during_the_conversation(self):
        self.studio()
        clip = await self.clip("映像のみ_50p.mov")
        self.assertFalse((await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id})).ok)
        self.source(clip.name).audio = ["stereo"]
        self.source(clip.name).script = [("A", "いま文字起こしをしました。", 1.0)]
        result = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id})
        self.assertTrue(result.ok, result.error)

    async def test_reading_and_looking(self):
        self.studio()
        clip = await self.clip()
        page = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id, "count": 5})
        self.assertIn("from_line=6", page.data["note"])
        found = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id, "search": "四十二人"})
        self.assertIn("四十二人", found.data["lines"])
        looked = await self.agent.studio.call("studio_look", {"clip_id": clip.id, "lines": [1, 2, 500]})
        self.assertEqual(len(looked.images), 2)
        checked = await self.agent.studio.call("studio_check_timeline", {"name": "本編_納品版"})
        self.assertEqual(len(checked.data["tracks"]["video1"]), 3)

    async def test_crossfades_of_the_sound_are_told(self):
        """A model that saw only the clips said that there were no crossfades."""
        self.studio()
        clip = await self.clip()
        cuts = [{"start_tc": clip.tc(n * 60), "end_tc": clip.tc(n * 60 + 40)} for n in range(3)]
        for language, expected in (("ja", "音のクロスフェード: 2 か所"), ("en", "Audio crossfades: 2")):
            set_language(language)
            built = await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": language, "cuts": cuts})
            self.assertIn(expected, built.data["checks"])
            checked = await self.agent.studio.call("studio_check_timeline", {"name": language})
            self.assertEqual(checked.data["transitions"], {"video1": 0, "audio1": 2})
            self.assertEqual({name: len(rows) for name, rows in checked.data["tracks"].items()}, {"video1": 3, "audio1": 3}, "clips only, as before")
        end = checked.data["tracks"]["video1"][-1]["start_tc"]
        later = await self.agent.studio.call("studio_check_timeline", {"name": "en", "from_tc": end})
        self.assertEqual(later.data["transitions"], {"video1": 0, "audio1": 2}, "of the whole timeline, wherever the reading starts")

    async def test_transitions_are_not_counted_from_a_part(self):
        self.studio()
        read = self.api.timeline_items

        async def a_part(*args, **more):
            return {**await read(*args, **more), "truncated": True}

        self.api.timeline_items = a_part
        checked = await self.agent.studio.call("studio_check_timeline", {})
        self.assertIsNone(checked.data["transitions"])
        self.assertIn("途中まで", checked.data["note"])

    async def test_a_clip_without_a_transcript_is_chosen_by_its_pictures(self):
        self.studio()
        clip = {"clip_id": (await self.clip("映像のみ_50p.mov")).id}
        told = (await self.agent.studio.call("studio_read_transcript", clip)).error
        self.assertRegex(told, r"文字起こしがありません（聞き取れる発話がない）。.*studio_look に行番号（1〜12。")
        self.assertEqual(len((await self.agent.studio.call("studio_look", {**clip, "lines": [1, 6, 12]})).images), 3)
        built = await self.agent.studio.call("studio_build_timeline", {**clip, "name": "画だけ", "cuts": [{"from_line": 1}, {"from_line": 12}]})
        self.assertTrue(built.ok and built.data["verified"], built)

    async def test_the_whole_transcript_can_be_read_page_by_page(self):
        """Checked on what the model receives, with a short and with a long context."""
        for context in (8192, 32768):
            self.studio(context=context)
            clip = await self.clip()
            seen, following, pages = [], 1, 0
            while following:
                self.fake.replies = [{"text": "", "calls": [("studio_read_transcript", {"clip_id": clip.id, "from_line": following})]}, "読みました。"]
                await self.say("読んで")
                sent = json.loads([m for m in self.fake.requests[-1]["messages"] if m["role"] == "tool"][-1]["content"])["result"]
                rows = sent["lines"].splitlines()
                self.assertTrue(all(row.count("|") >= 3 for row in rows), "no half lines")
                seen += [int(row.split("|")[0]) for row in rows]
                more = re.search(r"from_line=(\d+)", sent.get("note", ""))
                following, pages = int(more[1]) if more else 0, pages + 1
                self.assertLess(pages, 9)
            self.assertEqual(seen, list(range(1, sent["total_lines"] + 1)))

    async def test_material_too_long_for_a_conversation(self):
        self.studio()
        clip = await self.clip()
        small, large = [(await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id}, room)).data["note"] for room in (700, 5000)]
        self.assertIn("「ダイジェスト」", small)
        self.assertEqual(large, "")

    async def test_nothing_found_is_said(self):
        self.studio()
        clip = await self.clip()
        for args, wanted in (({"search": "ありえない言葉"}, "ありえない言葉"), ({"from_line": 900}, "全 ")):
            result = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id, **args})
            self.assertIn(wanted, result.data["note"])

    async def test_a_long_timeline_can_be_read_to_its_end(self):
        self.studio(context=8192)
        clip = await self.clip()
        cuts = [{"start_tc": clip.tc(n * 60), "end_tc": clip.tc(n * 60 + 40)} for n in range(100)]
        self.assertTrue((await self.agent.studio.call("studio_build_timeline", {"clip_id": clip.id, "name": "長い", "cuts": cuts})).ok)
        found, following, pages = {}, None, 0
        while pages == 0 or following:
            self.fake.replies = [{"text": "", "calls": [("studio_check_timeline", {"name": "長い", **({"from_tc": following} if following else {})})]}, "確認しました。"]
            await self.say("確認して")
            sent = json.loads([m for m in self.fake.requests[-1]["messages"] if m["role"] == "tool"][-1]["content"])["result"]
            for name, rows in sent["tracks"].items():
                self.assertTrue(all(isinstance(row, dict) for row in rows), "nothing left out by the general shortening")
                found.setdefault(name, {}).update({row["item_id"]: row for row in rows})
            more = re.search(r"from_tc=([\d:;]+)", sent.get("note", ""))
            following, pages = more and more[1], pages + 1
            self.assertLess(pages, 30)
        self.assertGreater(pages, 1)
        self.assertEqual({name: len(rows) for name, rows in found.items()}, {"video1": 100, "audio1": 100})
        self.assertFalse((await self.agent.studio.call("studio_check_timeline", {"name": "長い", "from_tc": "あ"})).ok)

    async def test_the_playhead_goes_to_the_frame_that_was_meant(self):
        """The app works out the timecode: servers differ for drop-frame, and scripts number fields where people number frames."""
        self.studio()
        self.config.tool_profile = "full"
        self.fake.replies = [{"text": "", "calls": [("edit_playhead", {"offset_sec": 630})]}, "動かしました。"]
        await self.say("10分30秒を見せて")
        self.assertEqual([args for name, args in self.connection.calls if name == "edit_playhead"], [{"timecode": "01:10:30:00"}])
        broadcast_timeline(self.resolve)
        self.fake.replies = [{"text": "", "calls": [("edit_playhead", {"timecode": "01:00:04;20"}), ("edit_playhead", {"offset_sec": 1.0}), ("edit_playhead", {"timecode": "01:00:04;45"})]}, "動かしました。"]
        await self.say("4秒20を見せて")
        self.assertEqual([args["timecode"] for name, args in self.connection.calls if name == "edit_playhead"][1:], ["01:00:04;40", "01:00:01;00"], "fields 0 to 59, like Resolve")
        first, _, wrong = self.entries("tool")[-3:]
        self.assertIn('"current_timecode":"01:00:04;20"', first["result"], "and back again")
        self.assertEqual((first["rows"][0]["value"], wrong["state"]), ("01:00:04;20", "failed"))

    async def test_pictures_reach_a_model_that_sees_and_only_that(self):
        for vision in (True, False):
            self.studio(vision=vision)
            clip = await self.clip()
            self.fake.replies = [{"text": "", "calls": [("studio_look", {"clip_id": clip.id, "lines": [1]})]}, "見ました。"]
            await self.say("見せて")
            sent = json.dumps(self.fake.requests[-1]["messages"])
            self.assertEqual("image_url" in sent, vision)
            self.assertEqual(len(self.entries("tool")[0]["images"]), 1, "the user sees it in both cases")

    async def test_another_project_gives_other_material(self):
        self.studio()
        clip = await self.clip()
        self.resolve.open = self.resolve.projects["別の番組"]
        result = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip.id})
        self.assertFalse(result.ok)
        self.assertEqual(self.hearing.asked, [])


if __name__ == "__main__":
    unittest.main()
