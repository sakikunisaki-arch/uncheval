"""One of the two MCP servers is missing, goes away in the middle, or takes other arguments than this app expects.

Here they are separate connections: `self.connection` is the chat's tool server (UnCheval-DaVinci-MCP-Server), and
`self.official` the one that comes with Resolve and runs the scripts. Everything goes the whole way, from the
call of the model to what reaches a server. test_app.py does some of it with real processes.
"""

import asyncio
import copy
from dataclasses import replace
from unittest import mock

from uncheval import builder
from uncheval import resolve_scripts as scripts
from uncheval.config import AppConfig
from uncheval.contract import NEIGHBOURS
from uncheval.jobs import JobError
from uncheval.mcp_bridge import ScriptFailure, ToolInfo, ToolResult
from uncheval.studio_tools import TOOLS as STUDIO
from uncheval.tool_policy import OFF_BY_DEFAULT, PLACING, READ, VIEW, risk_of

from .helpers import PROGRAMME
from .test_placing import MODES, PlacingCase

CHANGING = [name for name in NEIGHBOURS if risk_of(name) != READ]
MAYBE, NOT_AGAIN = "実行済みの可能性があります", "送り直して"
LOST = "90 秒待っても、サーバーから応答がありませんでした。"


class ServerCase(PlacingCase):
    def studio(self, *args, **more):
        super().studio(*args, **{"apart": True, **more})

    def start(self, mode="auto", *replies):
        """Everything is there, and every tool is turned on."""
        self.ready(mode)
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", approval_mode=mode, tool_profile="full", enabled_tools=list(OFF_BY_DEFAULT))
        self.fake.replies = list(replies)
        self.before = self.picture()

    def missing(self):
        """As when the folder is not there at all: nothing was ever connected, so no tool is known."""
        self.connection.state, self.connection.error = "absent", "sibling MCP server（UnCheval-DaVinci-MCP-Server）がありません。"
        self.connection.handlers.clear()

    def dropped(self):
        """It was there, and its process has ended since."""
        self.connection.state, self.connection.error = "failed", "接続が切れました。"

    def every_call(self):
        """One sensible call of each tool that changes something."""
        shot, sound = self.item(1).uid, self.sound(1).uid
        calls = {
            "resolve_open_page": {"page": "edit"}, "resolve_save_project": {}, "timeline_switch": {"name": "本編_納品版"}, "edit_playhead": {"timecode": "01:00:01;00"},
            "mediapool_create_bin": {"name": "新しいビン"}, "mediapool_import_media": {"file_paths": ["新素材.mov"]}, "mediapool_move_clips": {"clips": [PROGRAMME], "target_bin_path": "Master"},
            "mediapool_update_clip": {"clip": PROGRAMME, "clip_color": "Orange"}, "mediapool_delete_clips": {"clips": [PROGRAMME]},
            "timeline_create": {"name": "新規"}, "timeline_manage_track": {"action": "add", "track_type": "video"},
            "edit_add_clips": {"clips": [PROGRAMME], "record_frame": self.first + 900, "source_start_frame": 0, "source_end_frame": 60}, "edit_move_clip": {"item_id": shot, "start_frame": self.first + 900},
            "edit_trim_clip": {"item_id": shot, "trim_end_frames": 10}, "edit_delete_clips": {"item_ids": [shot]}, "edit_clip_properties": {"item_id": shot, "opacity": 50},
            "edit_add_transition": {"item_id": shot}, "edit_markers": {"action": "add", "frame": 10}, "edit_ripple_delete_silence": {"item_id": sound},
        }  # fmt: skip
        self.assertEqual(set(calls), set(CHANGING))
        return calls

    def offered(self, request=-1):
        return {tool["function"]["name"] for tool in self.fake.requests[request].get("tools") or []}

    def scripts_sent(self, body):
        return sum(1 for name, given in self.official.calls if name == "run_script" and body in given["script"])

    async def turn(self, *replies, answer=True):
        """One request. Says how the cards ended, and answers every question the same way."""
        self.fake.replies = [r if isinstance(r, str) else {"text": "", "calls": [r]} for r in replies]
        known, asked = len(self.agent.entries), []
        self.agent.send("お願いします")
        for _ in range(500):
            for card in self.entries("tool"):
                if card["state"] == "waiting" and card["id"] not in asked:
                    asked.append(card["id"])
                    self.agent.approve(card["id"], answer)
            if not self.agent.running:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(self.agent.running)
        return [e for e in self.agent.entries[known:] if e["type"] == "tool"], len(asked)


class WithoutTest(ServerCase):
    """The chat's tool server is not there. (7a and 7b of what was asked for.)"""

    async def test_everything_else_works(self):
        self.start()
        self.missing()
        for kind, scope in (("digest", "review"), ("sort", "review"), ("sort", "short")):
            view = await self.finished_job(kind, **({"seconds": 12} if kind == "digest" else {}))
            self.jobs.configure(view["id"], {"name": f"{kind} {scope}"})
            shown = await self.jobs.preview(view["id"], scope)
            done = await self.jobs.build(view["id"], shown["ticket"], scope)
            self.assertEqual((done["error"], (done["build"] or {}).get("ok")), (None, True), (kind, scope))
        clip = await self.clip()
        cards, asked = await self.turn(
            ("studio_overview", {}), ("studio_read_transcript", {"clip_id": clip.id}), ("studio_look", {"clip_id": clip.id, "lines": [1]}), ("studio_check_timeline", {}),
            ("studio_build_timeline", {"clip_id": clip.id, "name": "抜粋", "cuts": [{"from_line": 1}, {"from_line": 3}]}), "作りました。",
        )  # fmt: skip
        self.assertEqual(([c["state"] for c in cards], asked), (["done"] * 5, 1), cards)
        self.assertEqual(self.connection.calls, [])

    async def test_the_reason_comes_before_the_answer(self):
        self.start()
        handlers = dict(self.connection.handlers)
        self.missing()
        await self.turn("はい。")
        [notice] = self.entries("notice")
        self.assertEqual(notice["code"], "limits")
        for words in ("クリップを配置", "クリップを移動", "クリップをトリム", "クリップを削除", "sibling MCP server（UnCheval-DaVinci-MCP-Server）がありません。"):
            self.assertIn(words, notice["text"])
        self.assertEqual(self.offered(), set(STUDIO))
        self.assertIn("UnCheval-DaVinci-MCP-Server）がありません", self.fake.requests[-1]["messages"][0]["content"])

        await self.turn("はい。")
        self.assertEqual(len(self.entries("notice")), 1, "said once")
        self.assertEqual(self.connection.tries, 2, "looked for again at the start of each turn")

        self.connection.handlers, self.connection.next_state = handlers, "ready"
        await self.turn("はい。")
        self.assertTrue(set(CHANGING) <= self.offered(), "it can be put there while the app is open")
        self.assertNotIn("いま使えない操作", self.fake.requests[-1]["messages"][0]["content"])
        self.connection.next_state = ""
        self.dropped()
        await self.turn("はい。")
        self.assertEqual([("接続が切れました" in n["text"]) for n in self.entries("notice")], [False, True], "another reason is said again")
        self.missing()
        await self.turn("はい。")
        self.assertEqual(len(self.entries("notice")), 3, "also when it follows the first one directly")

    async def test_every_operation_that_needs_it_stops_with_the_reason(self):
        for lose, words in ((self.missing, "UnCheval-DaVinci-MCP-Server）がありません"), (self.dropped, "接続が切れました")):
            self.start()
            calls = self.every_call()
            lose()
            rows = {row["name"]: row for row in self.agent.toolbox()}
            for name, args in calls.items():
                self.assertEqual((rows[name]["on"], rows[name]["usable"], words in rows[name]["reason"]), (False, False, True), name)
                await self.refused(name, args, words)

    async def test_it_goes_away_during_a_turn(self):
        """The model was offered the tools by then. It happens before the call arrives, or while the app reads the timeline."""
        for early, state in ((True, "failed"), (False, "skipped")):
            for back in (False, True):
                self.start()
                call = {"text": "", "calls": [("edit_trim_clip", self.every_call()["edit_trim_clip"])]}
                self.connection.next_state = "ready" if back else ""
                if not early:
                    self.official.before_script = lambda _: (setattr(self.official, "before_script", None), self.dropped())[1]
                self.fake.replies = [lambda _, early=early, call=call: (early and self.dropped(), call)[1], "はい。"]
                self.agent.send("削って")
                await self.finished()
                [card] = self.entries("tool")
                self.assertGreater(self.connection.tries, 0, "another try")
                if back:
                    self.assertEqual((card["state"], self.ran()), ("done", ["edit_trim_clip"]), card["summary"])
                    continue
                self.assertEqual((card["state"], "実行していません" in card["summary"], "接続が切れました" in card["summary"]), (state, True, True), card["summary"])
                self.assertNothingSent()

    async def test_it_goes_away_while_the_question_is_open(self):
        for back in (False, True):
            self.start("destructive")
            self.fake.replies = [{"text": "", "calls": [("edit_trim_clip", self.every_call()["edit_trim_clip"])]}, "はい。"]
            self.agent.send("削って")
            card = await self.until_waiting()
            self.dropped()
            self.connection.next_state = "ready" if back else ""
            self.agent.approve(card["id"], True)
            await self.finished()
            self.assertEqual((card["state"], len(self.ran())), (("done", 1) if back else ("skipped", 0)), card["summary"])
            if not back:
                self.assertIn("接続が切れました", card["summary"])
                self.assertNothingSent()

    async def test_unreadable_timeline_blocks_extensions_and_speed_before_approval(self):
        self.start()
        self.official.state, self.official.error = "absent", "未接続"
        for name, args, why in (
            ("edit_trim_clip", {"trim_end_frames": -1}, "のばす先"),
            ("edit_trim_clip", {"trim_start_sec": -1}, "のばす先"),
            ("edit_clip_properties", {"zoom_x": 2, "speed_percent": 50}, "速度変更"),
        ):
            [card], asked = await self.turn((name, {"item_id": self.item().uid, **args}), "中止しました。")
            self.assertEqual((card["state"], asked, self.ran(name)), ("failed", 0, []))
            self.assertIn(why, card["summary"])

    async def test_without_the_server_of_resolve(self):
        """Other changes are still possible, but only after a question that says what nobody can see."""
        self.start()
        calls = self.every_call()
        self.official.state, self.official.error = "absent", "DaVinci Resolve に付属するサーバーが見つかりません。"
        for name in ("edit_add_clips", "edit_move_clip"):
            await self.refused(name, calls[name], "付属するサーバーが見つかりません")
        for name in STUDIO:
            await self.agent.reset()
            [card], _ = await self.turn((name, {}), "はい。")
            self.assertEqual((card["state"], "付属するサーバーが見つかりません" in card["summary"]), ("failed", True), name)
        for name in set(CHANGING) - PLACING - {"timeline_create"}:
            if risk_of(name) == VIEW:  # shows something else, and changes nothing
                continue
            before = len(self.ran(name))
            [card], asked = await self.turn((name, calls[name]), "はい。", answer=False)
            self.assertEqual((card["state"], asked, len(self.ran(name))), ("denied", 1, before), name)
            self.assertIn("確認できません", "".join(card["warnings"]), name)
        [card], asked = await self.turn(("edit_trim_clip", calls["edit_trim_clip"]), "はい。")
        self.assertEqual((card["state"], asked), ("done", 1))
        with self.assertRaisesRegex(ScriptFailure, "付属するサーバーが見つかりません"):
            await self.api.clips("x")

    async def test_without_any_server(self):
        self.start()
        self.missing()
        self.official.state, self.official.error = "absent", "DaVinci Resolve に付属するサーバーが見つかりません。"
        await self.turn("こんにちは。")
        [notice] = self.entries("notice")
        self.assertEqual(notice["code"], "no_tools")
        self.assertIn("UnCheval-DaVinci-MCP-Server）がありません", notice["text"])
        self.assertIn("付属するサーバーが見つかりません", notice["text"])
        self.assertEqual((self.offered(), self.entries("assistant")[-1]["text"]), (set(), "こんにちは。"))
        await self.turn("はい。")
        self.assertEqual(len(self.entries("notice")), 1)

    async def test_all_tools_turned_off_is_another_reason(self):
        self.start()
        self.config = AppConfig(llm_base_url="http://127.0.0.1:1/v1", disabled_tools=[*NEIGHBOURS, *STUDIO])
        await self.turn("こんにちは。")
        self.assertIn("設定で、すべてのツールをオフにしています", self.entries("notice")[0]["text"])


class LostTest(ServerCase):
    """A change has been sent, and nobody hears how it ended. (7c)"""

    def lose(self, name, done=True):
        """The server carries it out, or not, and its answer never arrives."""
        info, act = self.connection.handlers[name]

        def silent(**given):
            if done:
                act(**given)
            return ToolResult(False, error=LOST, uncertain=True)

        self.connection.handlers[name] = (info, silent)

    async def test_it_is_said_and_never_sent_again(self):
        for mode in MODES:
            for done in (True, False):
                for name in ("edit_add_clips", "edit_move_clip", "edit_trim_clip", "edit_delete_clips", "edit_markers"):
                    with self.subTest(name, mode=mode, done=done):
                        self.start(mode)
                        args = self.every_call()[name]
                        self.lose(name, done)
                        [card], _ = await self.turn((name, args), "はい。")
                        self.assertEqual((card["state"], self.ran()), ("uncertain", [name]))
                        self.assertIn(MAYBE, card["summary"])
                        self.assertIn(LOST, card["summary"])
                        self.assertIn(NOT_AGAIN, card["summary"])
                        self.assertEqual(self.picture() != self.before, done)
                        if name != "edit_markers":  # what the comparison of the clips can show
                            self.assertEqual((bool(card["changes"]), "変化はありません" in card["summary"]), (done, not done))
                        told = self.agent.messages[-2]["content"]
                        self.assertIn(MAYBE, told)
                        self.assertIn("送り直さないでください", told)

    async def test_nothing_else_is_changed_in_this_turn(self):
        """Not even when the model asks for the same thing again, in the same answer or in the next one."""
        self.start()
        calls = self.every_call()
        trim, marker = ("edit_trim_clip", calls["edit_trim_clip"]), ("edit_markers", calls["edit_markers"])
        self.lose("edit_trim_clip", done=False)
        self.fake.replies = [{"text": "", "calls": [trim, trim, marker]}, {"text": "", "calls": [trim]}, {"text": "", "calls": [("studio_check_timeline", {})]}, {"text": "", "calls": [marker]}, "確かめてください。"]
        self.agent.send("削って")
        await self.finished()
        cards = self.entries("tool")
        self.assertEqual([c["state"] for c in cards], ["uncertain", "skipped", "skipped", "skipped", "done", "skipped"])
        self.assertEqual(self.ran(), ["edit_trim_clip"])
        self.assertIn("実行済みかどうか分からない", cards[3]["summary"])
        self.assertHistoryComplete()

    async def test_the_next_change_is_asked_for_in_every_mode(self):
        self.start("auto")
        calls = self.every_call()
        trim, marker = ("edit_trim_clip", calls["edit_trim_clip"]), ("edit_markers", calls["edit_markers"])
        act = self.connection.handlers["edit_trim_clip"]
        self.lose("edit_trim_clip")
        await self.turn(trim, "はい。")
        self.connection.handlers["edit_trim_clip"] = act
        for _ in range(2):  # a no leaves it open
            [card], asked = await self.turn(marker, "はい。", answer=False)
            self.assertEqual((card["state"], asked), ("denied", 1))
            self.assertIn("前の「クリップをトリム」は、実行済みの可能性があります", card["warnings"][0])
        self.assertEqual(self.ran(), ["edit_trim_clip"])
        [card], asked = await self.turn(("studio_check_timeline", {}), "はい。")
        self.assertEqual((card["state"], asked), ("done", 0), "looking is free")
        [card], asked = await self.turn(trim, "はい。")
        self.assertEqual((card["state"], asked), ("done", 1))
        [card], asked = await self.turn(marker, "はい。")
        self.assertEqual((card["state"], asked, card["warnings"]), ("done", 0, []), "a person has looked")

    async def test_going_on_after_it_asks_as_well(self):
        self.start("auto")
        trim = ("edit_trim_clip", self.every_call()["edit_trim_clip"])
        self.lose("edit_trim_clip")
        await self.turn(trim, "")
        self.fake.replies = [{"text": "", "calls": [trim]}, "はい。"]
        self.agent.resume()
        card = await self.until_waiting()
        self.assertIn(MAYBE, card["warnings"][0])
        self.agent.approve(card["id"], False)
        await self.finished()
        self.assertEqual(self.ran(), ["edit_trim_clip"])

    async def test_stopping_in_the_middle_of_a_change(self):
        self.start("auto")
        trim = ("edit_trim_clip", self.every_call()["edit_trim_clip"])
        real, working = self.connection.call, asyncio.Event()

        async def slow(*args, **more):
            await real(*args, **more)
            working.set()
            await asyncio.sleep(60)

        with mock.patch.object(self.connection, "call", slow):
            self.fake.replies = [{"text": "", "calls": [trim]}]
            self.agent.send("削って")
            await asyncio.wait_for(working.wait(), 5)
            await self.agent.stop()
        [card] = self.entries("tool")
        self.assertEqual((card["state"], MAYBE in card["summary"]), ("uncertain", True))
        self.assertHistoryComplete()
        [card], asked = await self.turn(trim, "はい。", answer=False)
        self.assertEqual((asked, self.ran()), (1, ["edit_trim_clip"]))
        self.assertIn(MAYBE, card["warnings"][0])

    async def test_a_new_conversation_starts_without_it(self):
        self.start("auto")
        marker = ("edit_markers", self.every_call()["edit_markers"])
        self.lose("edit_markers")
        await self.turn(marker, "はい。")
        await self.agent.reset()
        self.assertEqual((await self.turn(marker, "はい。"))[1], 0)

    async def test_a_lost_answer_to_a_question_is_no_alarm(self):
        """Nothing was changed, so nothing has to be looked at."""
        self.start("auto")
        self.lose("timeline_get_overview")
        [card], _ = await self.turn(("timeline_get_overview", {}), "はい。")
        self.assertEqual((card["state"], MAYBE in card["summary"], LOST in card["summary"]), ("failed", False, True))
        self.official.before_script = lambda _: ToolResult(False, error=LOST, uncertain=True)
        [card], _ = await self.turn(("studio_overview", {}), "はい。")
        self.assertEqual((card["state"], MAYBE in card["summary"], LOST in card["summary"]), ("failed", False, True))
        with self.assertRaises(ScriptFailure) as caught:
            await self.api.clips("x")
        self.assertEqual((caught.exception.uncertain, str(caught.exception)), (False, LOST))
        self.official.before_script = None
        self.assertEqual((await self.turn(("edit_markers", self.every_call()["edit_markers"]), "はい。"))[1], 0)

    async def test_a_command_that_never_left_is_not_called_so(self):
        self.start("auto")
        trim = ("edit_trim_clip", self.every_call()["edit_trim_clip"])
        with mock.patch.object(self.connection, "call", mock.AsyncMock(return_value=ToolResult(False, error="接続が切れました。", sent=False))):
            [card], _ = await self.turn(trim, "はい。")
        self.assertEqual((card["state"], MAYBE in card["summary"], "実行していません" in card["summary"]), ("failed", False, True))
        self.assertEqual((await self.turn(trim, "はい。"))[1], 0)

    async def test_building_from_the_chat(self):
        """The same through the server of Resolve: the timeline is there, and nobody knows whether the clips are."""
        self.start("auto")
        clip = await self.clip()
        build = ("studio_build_timeline", {"clip_id": clip.id, "name": "抜粋", "cuts": [{"from_line": 1}, {"from_line": 3}]})
        self.official.before_script = self.losing(scripts.BUILD_FILL)
        [card], _ = await self.turn(build, "はい。")
        self.assertEqual((card["state"], self.scripts_sent(scripts.BUILD_CREATE), self.scripts_sent(scripts.BUILD_FILL)), ("uncertain", 1, 1))
        for words in (MAYBE, NOT_AGAIN, "作りかけのタイムライン「抜粋」が残っています"):
            self.assertIn(words, card["summary"])
        [card], asked = await self.turn(("edit_markers", self.every_call()["edit_markers"]), "はい。")
        self.assertEqual((asked, MAYBE in card["warnings"][0]), (1, True))

    def losing(self, body, done=True):
        """The script is run, or not, and its answer never arrives."""
        def lost(script):
            if body in script:
                self.official.before_script = None
                if done:
                    self.official._script(script)
                return ToolResult(False, error=LOST, uncertain=True)
            return None

        return lost

    async def test_building_from_the_guided_screens(self):
        for body, done, words, left in (
            (scripts.BUILD_FILL, True, [MAYBE, NOT_AGAIN], True),
            (scripts.BUILD_AUDIO, True, [MAYBE, NOT_AGAIN], True),
            (scripts.BUILD_CREATE, True, ["空のタイムラインを作った所で止まっています"], True),  # it was looked at right away, so this is known
            (scripts.BUILD_CREATE, False, ["タイムラインは作成されていません"], False),
        ):
            with self.subTest(body[:40], done=done):
                self.start()
                view = await self.finished_job("digest", seconds=12)
                shown = await self.jobs.preview(view["id"])
                self.official.before_script = self.losing(body, done)
                stopped = await self.jobs.build(view["id"], shown["ticket"])
                self.assertEqual((stopped["build"], len(stopped["leftovers"]), self.scripts_sent(body)), (None, int(left), 1))
                for text in (LOST, *words):
                    self.assertIn(text, stopped["error"]["message"])
                self.assertEqual(MAYBE in stopped["error"]["message"], MAYBE in words)
                if left:
                    timeline = stopped["leftovers"][0]["timeline"]["id"]
                    self.official.before_script = self.losing(scripts.DISCARD, done=False)
                    with self.assertRaisesRegex((JobError, ScriptFailure), MAYBE):
                        await self.jobs.discard(view["id"], timeline)
                    await self.jobs.discard(view["id"], timeline)

    async def test_nobody_can_look_whether_it_was_created(self):
        self.start()
        view = await self.finished_job("digest", seconds=12)
        shown = await self.jobs.preview(view["id"])

        def gone(script):
            if scripts.BUILD_CREATE in script:
                self.official.before_script = lambda _: ToolResult(False, error="接続が切れました。", sent=False)
                return ToolResult(False, error=LOST, uncertain=True)
            return None

        self.official.before_script = gone
        with mock.patch.object(builder, "LOOK_AGAIN", (0, 0)):
            stopped = await self.jobs.build(view["id"], shown["ticket"])
        self.assertIn(MAYBE, stopped["error"]["message"])
        self.assertIn("作られていないか、確認してください", stopped["error"]["message"])
        self.assertEqual(self.scripts_sent(scripts.BUILD_CREATE), 1)


class OtherToolsTest(ServerCase):
    """The connected server does not take what this app expects. (7d)"""

    def differ(self, name, change=lambda schema: schema["properties"].update({"replace": {"type": "boolean", "default": False}})):
        info, act = self.connection.handlers[name]
        schema = copy.deepcopy(info.schema)
        change(schema)
        self.connection.handlers[name] = (replace(info, schema=schema), act)

    async def test_that_operation_is_off_and_the_others_are_not(self):
        for name in CHANGING:
            self.start()
            args = self.every_call()[name]
            self.differ(name)
            await self.refused(name, args, "引数が、このアプリの想定と違う")
            self.assertIn("replace", self.entries("tool")[-1]["summary"])
            self.assertEqual(set(CHANGING) - self.offered(), {name})
            row = next(row for row in self.agent.toolbox() if row["name"] == name)
            self.assertEqual((row["on"], row["usable"], "replace" in row["reason"]), (False, False, True))
            self.assertIn(row["label"], self.entries("notice")[0]["text"])

    async def test_one_that_is_missing_and_one_that_nobody_knows(self):
        self.start()
        args = self.every_call()["edit_move_clip"]
        del self.connection.handlers["edit_move_clip"]
        self.connection.handlers["edit_shift_everything"] = (ToolInfo("edit_shift_everything", "Moves everything.", {"type": "object", "properties": {}}), lambda: self.fail("must not be called"))
        await self.refused("edit_move_clip", args, "このツールがありません")
        await self.refused("edit_shift_everything", {}, "内容を知らないツール")
        self.assertFalse({"edit_move_clip", "edit_shift_everything"} & self.offered())

    async def test_reading_goes_on(self):
        self.start()
        self.differ("timeline_get_overview")
        [card], _ = await self.turn(("timeline_get_overview", {}), "はい。")
        self.assertEqual(card["state"], "done")

    async def test_another_server_is_there_when_the_answer_comes(self):
        """It was replaced and connected again while the question was open."""
        for name in ("edit_add_clips", "edit_move_clip", "edit_trim_clip", "edit_delete_clips", "mediapool_delete_clips"):
            self.start("always")
            self.fake.replies = [{"text": "", "calls": [(name, self.every_call()[name])]}, "はい。"]
            self.agent.send("お願いします")
            card = await self.until_waiting()
            self.differ(name)
            self.agent.approve(card["id"], True)
            await self.finished()
            self.assertEqual((card["state"], "想定と違う" in card["summary"]), ("skipped", True), name)
            self.assertNothingSent(name)

    async def test_a_server_of_resolve_that_runs_scripts_in_another_way(self):
        self.start()
        info, act = self.official.handlers["run_script"]
        self.official.handlers["run_script"] = (replace(info, schema={"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}), act)
        with self.assertRaisesRegex(ScriptFailure, "想定と違う"):
            await self.api.clips("x")
        self.official.handlers.clear()
        with self.assertRaisesRegex(ScriptFailure, "run_script"):
            await self.api.clips("x")
        self.assertEqual(self.official.calls, [])
