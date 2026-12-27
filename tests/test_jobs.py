import asyncio
import csv
import io
import itertools
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from uncheval import prompts
from uncheval import resolve_scripts as scripts
from uncheval.jobs import JobError, Jobs, JobStore
from uncheval.mcp_bridge import ToolResult
from uncheval.resolve_api import ScriptFailure

from .fakes.fake_resolve import Clip, Sound
from .fakes.llm_server import answer_by_rule
from .helpers import INTERVIEW, PROGRAMME, StudioCase

SILENT = "映像のみ_50p.mov"  # no transcript


class DigestTest(StudioCase):
    async def test_from_reading_to_a_measured_timeline(self):
        self.studio()
        view = await self.finished_job("digest", seconds=30)
        self.assertEqual((view["state"], view["error"], view["plan"]["difference"]), ("ready", None, 0))
        self.assertEqual(view["plan"]["cuts"][0]["role"], "導入")
        shown = await self.jobs.preview(view["id"])
        self.assertEqual(shown["errors"], [])
        done = await self.jobs.build(view["id"], shown["ticket"])
        self.assertEqual((done["build"]["ok"], done["build"]["outdated"], len(self.resolve.open.timelines)), (True, False, 2))
        self.jobs.edit_plan(view["id"], [{"id": c["id"]} for c in view["plan"]["cuts"][1:]])
        self.assertTrue(self.jobs.view(view["id"])["build"]["outdated"], "the plan has changed since")
        after = await self.jobs.discard(view["id"], done["build"]["timeline"]["id"])
        self.assertEqual((after["build"], [t.name for t in self.resolve.open.timelines]), (None, ["本編_納品版"]))
        self.assertEqual(self.resolve.open.current.name, "本編_納品版", "the timeline that was open before is open again")

    async def test_nothing_is_built_that_was_not_shown(self):
        self.studio()
        view = await self.finished_job("digest")
        shown = await self.jobs.preview(view["id"])
        cuts = view["plan"]["cuts"]
        self.jobs.edit_plan(view["id"], [{"id": c["id"]} for c in reversed(cuts)])
        with self.assertRaisesRegex(JobError, "内容が変わりました"):
            await self.jobs.build(view["id"], shown["ticket"])
        self.assertEqual(len(self.resolve.open.timelines), 1)

    async def test_the_line_under_the_progress_bar_is_english(self):
        self.studio()
        told, ticks = [], itertools.count(1)
        self.hub.publish = lambda topic, **news: told.append(((news.get("job") or {}).get("step") or {}).get("detail"))
        with mock.patch("uncheval.jobs.time", SimpleNamespace(time=time.time, strftime=time.strftime, monotonic=lambda: next(ticks))):
            await self.finished_job("digest")
        shown = " / ".join(filter(None, told))
        self.assertTrue(shown.isascii(), shown)
        for words in (r"Waiting for the model", r"Thinking \(~[\d,]+ tokens\)", r"Writing the answer \(~[\d,]+ tokens\)", r"Extracting stills"):
            self.assertRegex(shown, words)

    async def test_the_model_sees_only_parts_that_fit(self):
        self.studio(context=6000)
        view = await self.finished_job("digest")
        self.assertEqual((view["state"], view["error"]), ("ready", None))
        self.assertGreater(len(self.fake.requests), 2)

    async def test_without_a_model_the_work_goes_on_by_hand(self):
        self.studio(loaded=False)
        view = await self.finished_job("digest")
        self.assertEqual((view["state"], view["error"]["code"]), ("ready", "choose"))
        self.assertGreater(len(view["lines"]), 20)
        speech = [x for x in view["lines"] if x["kind"] == "speech"]
        for line in speech[:3]:
            view = self.jobs.add_cut(view["id"], line_from=line["n"], line_to=line["n"])
        view = self.jobs.add_cut(view["id"], frame=3600, position=1)
        self.assertEqual([c["kind"] for c in view["plan"]["cuts"]], ["speech", "picture", "speech", "speech"])
        shown = await self.jobs.preview(view["id"])
        self.assertTrue((await self.jobs.build(view["id"], shown["ticket"]))["build"]["ok"])

    async def test_by_hand_never_asks_the_model(self):
        self.studio()
        view = await self.finished_job("digest", by_hand=True)
        self.assertEqual((view["state"], view["error"], self.fake.requests), ("ready", None, []))

    async def test_material_that_is_no_film(self):
        self.studio()
        project = self.resolve.open
        project.pool.root.clips += [Clip("題字.png", "24", 1, "00:00:00:00", (1920, 1080), audio=()), Sound(project, "曲.wav", "2")]
        for name, why in (("題字.png", "静止画は、まだ扱えません"), ("曲.wav", "映像のない素材は、まだ扱えません")):
            for kind in ("digest", "sort"):
                with self.assertRaisesRegex(JobError, why):
                    await self.jobs.create(kind, self.source(name).uid, {})
        self.assertEqual(self.jobs.list(), [])

    async def test_a_model_that_cannot_compose_still_gives_a_plan(self):
        self.studio(vision=False)
        self.fake.replies = [answer_by_rule, answer_by_rule, "だめ", "だめ"]
        view = await self.finished_job("digest")
        self.assertEqual(view["error"], None)
        self.assertGreater(len(view["plan"]["cuts"]), 2)
        self.assertTrue(any("並びを決められなかった" in w for w in view["warnings"]))
        self.studio([answer_by_rule, answer_by_rule, {"status": 500, "body": {"error": "crashed"}}], vision=False)
        view = await self.finished_job("digest")
        self.assertGreater(len(view["plan"]["cuts"]), 2, "the minutes spent on reading are not lost")

    async def test_the_whole_is_summed_up_before_any_cut_is_chosen(self):
        self.studio(vision=False)
        view = await self.finished_job("digest", brief="結末は明かさない")
        self.assertEqual((view["error"], view["warnings"][1:]), (None, []))
        kinds = [next(iter(r["response_format"]["json_schema"]["schema"]["properties"])) for r in self.fake.requests]
        self.assertEqual((kinds[0], kinds[-1], set(kinds[1:-1])), ("summary", "order", {"picks"}))
        asked = [r["messages"][1]["content"] for r in self.fake.requests]
        speech = [x["text"] for x in view["lines"] if x["kind"] == "speech"]
        self.assertTrue(all(text in asked[0] for text in speech), "all that is said, in one go")
        self.assertIn("結末は明かさない", asked[0])
        outline = view["outline"]
        for later in asked[1:]:
            for words in (outline["summary"], outline["theme"], *(p["tells"] for p in outline["parts"])):
                self.assertIn(words, later)
        self.assertIn("（構成1の話）", asked[-1], "which candidate tells which part")
        self.assertIn(outline["parts"][0]["tells"], view["plan"]["cuts"][0]["reason"])

    async def test_a_scene_of_the_summary_is_found_and_shown(self):
        """The summary spoke of a shot, the words and the picture were there, and no cut had it."""
        scene, words = "驚きのある数字", "百倍を超えました"

        def careless(payload):
            """A model that names the scene, forgets it in the outline and in the first search, and leaves it out of the order."""
            shape, last = str(payload.get("response_format")), payload["messages"][-1]["content"]
            reply = answer_by_rule(payload)
            answer = json.loads(reply["text"])
            if "'scenes'" in shape:
                answer = {**answer, "scenes": [scene], "parts": answer["parts"][:2] + answer["parts"][-1:]}
            elif "'pictures'" in shape:
                hints = [p["text"] for p in last if p["type"] == "text"][1:]
                for picture, hint in zip(answer["pictures"], hints, strict=True):
                    picture["parts"] = [3, 99] if words in hint and picture["picture"] else []
            elif "'picks'" in shape and "番を伝えられる場所だけ" not in last:
                answer["picks"] = [p for p in answer["picks"] if p["reason"] != scene]
            elif "'order'" in shape:
                self.assertIn("構成3の", last)
                numbers = [int(row.split("|")[0]) for row in last.splitlines() if "構成3の" in row]
                answer["order"] = [o for o in answer["order"] if o["c"] not in numbers]
            return {"text": json.dumps(answer, ensure_ascii=False)}

        for vision in (True, False):
            with self.subTest(vision=vision):
                self.studio([careless] * 99, vision=vision)
                view = await self.finished_job("digest")
                self.assertEqual((view["error"], view["plan"]["difference"]), (None, 0))
                self.assertEqual([p["tells"] for p in view["outline"]["parts"]][2], scene)
                labels = [r["messages"][1]["content"] for r in self.fake.requests]
                self.assertTrue(any("構成案の 3 番を伝えられる場所だけ" in x for x in labels if isinstance(x, str)))
                held = [cut for cut in view["plan"]["cuts"] if 3 in cut["parts"]]
                spoken = next(x for x in view["lines"] if words in x["text"])
                self.assertTrue(held and all(abs(cut["start"] - spoken["start"]) < 25 * 30 for cut in held), held)
                self.assertFalse([w for w in view["warnings"] if "構成のうち" in w])
                self.assertTrue({p for cut in view["plan"]["cuts"] for p in cut["parts"]} <= {1, 2, 3, 4})

    async def test_a_part_without_any_place_is_named(self):
        def dreaming(payload):
            reply = answer_by_rule(payload)
            if "'scenes'" in str(payload.get("response_format")):
                answer = json.loads(reply["text"])
                reply["text"] = json.dumps({**answer, "scenes": ["空を飛ぶ灯台"]}, ensure_ascii=False)
            return reply

        self.studio([dreaming] * 99, vision=False)
        view = await self.finished_job("digest")
        self.assertTrue(any("「空を飛ぶ灯台」は、合う場面が見つからない" in w for w in view["warnings"]), view["warnings"])

    @mock.patch("uncheval.jobs.WHOLE_TOKENS", 500)
    async def test_a_long_programme_is_summed_up_by_ranges(self):
        self.studio(vision=False)
        view = await self.finished_job("digest")
        asked = [r["messages"][1]["content"] for r in self.fake.requests]
        kinds = [next(iter(r["response_format"]["json_schema"]["schema"]["properties"])) for r in self.fake.requests]
        notes = kinds.count("note")
        self.assertGreater(notes, 1)
        self.assertEqual(kinds[notes], "summary")
        speech = [x["text"] for x in view["lines"] if x["kind"] == "speech"]
        self.assertTrue(all(any(text in part for part in asked[:notes]) for text in speech), "nothing is left out")
        self.assertIn(f"範囲 {notes}: 灯台の話の一部", asked[notes])
        self.studio(["だめ", "だめ"], vision=False)
        view = await self.finished_job("digest")
        self.assertTrue(view["outline"])
        self.assertTrue(any("要約に入っていません" in w for w in view["warnings"]), view["warnings"])

    async def test_without_a_summary_the_strongest_words_are_chosen(self):
        self.studio(["だめ", '{"summary": "話", "parts": []}'], vision=False)
        view = await self.finished_job("digest")
        self.assertEqual((view["error"], view["outline"]), (None, None))
        self.assertGreater(len(view["plan"]["cuts"]), 2)
        self.assertTrue(any("要約なしで" in w for w in view["warnings"]), view["warnings"])
        self.assertNotIn("構成案:", self.fake.requests[-1]["messages"][1]["content"])

    async def test_one_unreadable_answer_does_not_end_the_work(self):
        unread = lambda payload: "だめ" if "picks" in str(payload.get("response_format")) else answer_by_rule(payload)  # noqa: E731
        self.studio([unread] * 3, context=2500, vision=False)
        view = await self.finished_job("digest")
        self.assertEqual(view["error"], None)
        self.assertGreater(len(view["plan"]["cuts"]), 2)
        self.assertTrue(any("候補を選んでいません" in w for w in view["warnings"]), view["warnings"])

    async def test_without_a_transcript_the_pictures_decide(self):
        self.studio()
        view = await self.finished_job("digest", SILENT, seconds=10)
        self.assertEqual((view["error"], view["heard"], view["plan"]["difference"], {c["kind"] for c in view["plan"]["cuts"]}), (None, False, 0, {"picture"}))
        self.assertTrue(all(c["reason"] != "画は未評価" for c in view["plan"]["cuts"]))
        self.assertEqual(view["warnings"], [], "a normal way to work, and the model has put them in order")
        self.assertTrue(all(c["reason"].startswith("画の強さ") for c in view["plan"]["cuts"]))
        asked = json.dumps([r["messages"][1:] for r in self.fake.requests], ensure_ascii=False)
        for words in ("テロップやタイトルを読めるときは", "話の内容は分かりません"):
            self.assertIn(words, asked)
        self.assertNotIn("語りなし", asked, "nobody listened")

    async def test_a_transcript_that_is_not_wanted_is_not_used(self):
        self.studio()
        view = await self.finished_job("digest", use_transcript=False)
        self.assertEqual((view["clip"]["sound"], self.hearing.asked), (True, []), "nobody listened")
        self.assertEqual((view["error"], view["heard"], {x["kind"] for x in view["lines"]}, {c["kind"] for c in view["plan"]["cuts"]}), (None, False, {"silence"}, {"picture"}))
        self.assertNotIn("灯台", json.dumps([r["messages"][1:] for r in self.fake.requests], ensure_ascii=False).replace("島の灯台_PGM.mxf", ""), "what is said never reaches the model")
        shown = await self.jobs.preview(view["id"])
        self.assertTrue((await self.jobs.build(view["id"], shown["ticket"]))["build"]["ok"])

    async def test_neither_words_nor_pictures_give_something_to_begin_with(self):
        self.studio(vision=False)
        for name, params in ((SILENT, {}), (PROGRAMME, {"use_transcript": False})):
            view = await self.finished_job("digest", name, seconds=20, **params)
            cuts, whole = view["plan"]["cuts"], view["clip"]["frames"]
            self.assertEqual((view["state"], view["error"], view["plan"]["difference"], len(cuts)), ("ready", None, 0, 5))
            for n, cut in enumerate(cuts):
                self.assertTrue(n / 5 <= (cut["start"] + cut["end"]) / 2 / whole <= (n + 1) / 5, "one from each fifth of the material")
            self.assertEqual(len([w for w in view["warnings"] if "仮の案" in w and "話の内容も画も見ていない" in w]), 1)
        self.assertEqual(self.fake.requests, [], "there is nothing to ask the model")

    async def test_ratings_that_cannot_be_read_do_not_end_the_work(self):
        self.studio(["分かりません。"] * 40)
        view = await self.finished_job("digest", SILENT, seconds=20)
        self.assertEqual((view["error"], len(view["plan"]["cuts"])), (None, 5))
        self.assertTrue(any("画の評価を読み取れなかった" in w and "仮の案" in w for w in view["warnings"]))

    async def test_changing_ones_mind_about_the_transcript(self):
        self.studio()
        view = await self.finished_job("digest")
        job, cuts = view["id"], [(c["start"], c["end"]) for c in view["plan"]["cuts"]]
        for wanted, kinds in ((False, {"silence"}), (True, {"speech", "silence"})):
            self.jobs.configure(job, {"params": {"use_transcript": wanted}})
            self.jobs.start(job, by_hand=True)
            await self.jobs._tasks[job]
            view = self.jobs.view(job)
            self.assertEqual((view["heard"], {x["kind"] for x in view["lines"]}), (wanted, kinds))
            self.assertEqual([(c["start"], c["end"]) for c in view["plan"]["cuts"]], cuts, "the cuts stay where they were")

    async def test_a_second_run_can_be_undone_and_keeps_the_timeline_on_record(self):
        self.studio()
        view = await self.finished_job("digest")
        job = view["id"]
        rows = [{"id": c["id"]} for c in view["plan"]["cuts"]]
        mine = self.jobs.edit_plan(job, rows[2:])["plan"]["cuts"]
        await self.jobs.build(job, (await self.jobs.preview(job))["ticket"])
        self.jobs.get(job)["outline"] = first = {**view["outline"], "summary": "前の要約"}
        self.jobs.start(job)
        await self.jobs._tasks[job]
        again = self.jobs.view(job)
        self.assertNotEqual(again["plan"]["cuts"], mine)
        self.assertEqual(again["outline"], view["outline"])
        self.assertEqual((again["build"]["ok"], again["build"]["outdated"]), (True, True), "the timeline still exists in Resolve")
        before = self.jobs.undo(job)
        self.assertEqual((before["plan"]["cuts"], before["outline"]), (mine, first), "the summary goes with its cuts")
        self.assertEqual(self.jobs.undo(job, back=False)["outline"], view["outline"])

    async def test_fades_are_set_in_frames_of_the_timeline(self):
        self.studio()
        view = await self.finished_job("digest")
        job, params = view["id"], view["params"]
        self.assertEqual((params["crossfade_frames"], params["fade_out_frames"]), (8, 20))
        self.jobs.configure(job, {"params": {"crossfade_frames": "5", "fade_out_frames": "12"}})
        shown = {c["label"]: c["value"] for c in (await self.jobs.preview(job))["changes"]}
        self.assertEqual((shown["音のつなぎ"], shown["末尾"]), ("編集点ごとに 6 フレームのクロスフェード", "音声を 12 フレームでフェードアウト"))
        for wrong in ({"crossfade_frames": -1}, {"fade_out_frames": 601}, {"fade_out_frames": ""}):
            with self.assertRaises(JobError, msg=str(wrong)):
                self.jobs.configure(job, {"params": wrong})

    async def test_an_older_digest_with_fades_in_seconds(self):
        self.studio()
        view = await self.finished_job("digest")
        saved = self.jobs.get(view["id"])
        for key in ("crossfade_frames", "fade_out_frames"):
            del saved["params"][key]
        saved["params"].update(crossfade_seconds=0.5, fade_out_seconds=1.0)
        self.jobs.store.save(saved)
        params = Jobs(self.api, self.llm, self.hub, self.hearing).view(view["id"])["params"]
        self.assertEqual((params["crossfade_frames"], params["fade_out_frames"], "crossfade_seconds" in params), (16, 30, False))

    async def test_a_transcript_made_later_is_read(self):
        self.studio()
        view = await self.finished_job("digest", SILENT)
        job, cuts = view["id"], view["plan"]["cuts"]
        self.jobs.start(job)
        await self.jobs._tasks[job]
        self.assertFalse(self.jobs.view(job)["heard"])
        clip = self.source(SILENT)
        clip.audio, clip.script = ["stereo"], [("A", "いま文字起こしをしました。", 1.0), ("", "", 6.0), ("A", "二つ目の話です。", 1.0)]
        self.jobs.start(job, by_hand=True)
        await self.jobs._tasks[job]
        view = self.jobs.view(job)
        self.assertIn("いま文字起こしをしました。", [line["text"] for line in view["lines"]])
        self.assertEqual((view["warnings"], view["heard"]), ([], True))
        lines = {line["n"]: line for line in view["lines"]}
        self.assertEqual([(c["start"], c["end"]) for c in view["plan"]["cuts"]], [(c["start"], c["end"]) for c in cuts], "the cuts stay where they were")
        for cut in view["plan"]["cuts"]:
            self.assertTrue(lines[cut["line_from"]]["cell_start"] < cut["core_end"] and lines[cut["line_to"]]["cell_end"] > cut["core_start"], "and point at the new lines")

    async def test_loud_captions_do_not_win_and_are_pointed_out(self):
        self.studio()
        view = await self.finished_job("digest", "映像のみ_50p.mov", seconds=10)
        candidates = self.jobs.get(view["id"])["candidates"]
        strong = [c for c in candidates if (c["text_strength"] or 0) >= 2]
        self.assertTrue(strong)
        for c in strong:
            self.assertLess(c["score"], 1 + c["picture"] + (c["picture"] == 3) or 2)
        for cut in view["plan"]["cuts"]:
            candidate = next(c for c in candidates if c["line_from"] == cut["line_from"])
            self.assertEqual(any("テロップ" in n for n in cut["notes"]), (candidate["text_strength"] or 0) >= 2)

    async def test_format_and_length_can_be_changed(self):
        self.studio()
        view = await self.finished_job("digest", INTERVIEW, seconds=20)
        self.assertEqual(view["format"]["label"], "3840×2160 23.976p")
        self.jobs.configure(view["id"], {"format": {"fps": "29.97", "width": 1920, "height": 1080, "drop": True}, "start_tc": "10:00:00.00"})
        self.assertEqual(self.jobs.view(view["id"])["start_tc"], "10:00:00;00")
        for wrong in ({"format": {"fps": "7", "width": 1, "height": 1}}, {"params": {"seconds": 0}}, {"params": {"seconds": "abc"}}, {"start_tc": "99:99:99:99"}, {"params": {"audio": "loud"}}):
            with self.assertRaises(JobError, msg=str(wrong)):
                self.jobs.configure(view["id"], wrong)


class SortingTest(StudioCase):
    async def test_three_stages_with_reasons_and_nothing_lost(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        blocks = view["blocks"]
        self.assertEqual({b["stage"] for b in blocks}, {"keep", "check", "drop"})
        for b in blocks:
            if b["stage"] == "drop":
                self.assertTrue(b["reason"] != "なし" and b["why"] and b["confidence"] >= 70, b)
            if b["reason"] == "言い直し" and b["stage"] == "drop":
                self.assertTrue(b["twin"])
                twin = view["lines"][b["same_as"] - 1]
                self.assertEqual(b["why"], f"{twin['tc']} で言い直している", "line numbers mean nothing outside of the app")
        self.assertEqual((blocks[0]["cut_in"], blocks[-1]["cut_out"]), (0, view["clip"]["frames"]))

    async def test_people_decide_and_a_second_run_respects_it(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        dropped = next(b for b in view["blocks"] if b["stage"] == "drop")
        view = self.jobs.decide(view["id"], [(dropped["line_from"], dropped["line_to"])], "keep")
        self.assertEqual(view["summary"]["restored"], 1)
        self.jobs.start(view["id"])
        await self.jobs._tasks[view["id"]]
        again = self.jobs.view(view["id"])
        block = next(b for b in again["blocks"] if b["line_from"] <= dropped["line_from"] <= b["line_to"])
        self.assertEqual((block["stage"], block["human"]), ("keep", True))
        self.assertIsNone(again["build"])

    async def test_only_the_chosen_rows_are_decided(self):
        """Rows hidden by the filter lie between the chosen ones. They must not change."""
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        drops = [(b["line_from"], b["line_to"]) for b in view["blocks"] if b["stage"] == "drop"]
        self.assertGreater(len(drops), 1)
        before = {b["id"]: b for b in view["blocks"] if b["stage"] != "drop"}
        view = self.jobs.decide(view["id"], drops, "drop")
        self.assertEqual({b["id"]: b for b in view["blocks"] if b["stage"] != "drop"}, before)
        self.assertEqual(sum(b["human"] for b in view["blocks"]), len(drops))
        self.assertEqual(sum(b["human"] for b in self.jobs.undo(view["id"])["blocks"]), 0)

    async def test_dropping_the_take_that_was_to_stay(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        failed = next(b for b in view["blocks"] if b["reason"] == "言い直し" and b["stage"] == "drop")

        def stage(view):
            return next(b["stage"] for b in view["blocks"] if b["line_from"] <= failed["line_from"] <= b["line_to"])

        changed = self.jobs.decide(view["id"], [(failed["same_as"], failed["same_as"])], "drop")
        self.assertEqual(stage(changed), "check", "otherwise both takes would be gone")
        self.assertEqual(self.jobs.undo(view["id"])["blocks"], view["blocks"], "one step back for one decision")
        self.jobs.undo(view["id"], back=False)
        self.jobs.start(view["id"])
        await self.jobs._tasks[view["id"]]
        self.assertEqual(stage(self.jobs.view(view["id"])), "check", "also after the model was asked again")

    async def test_pictures_with_wrong_numbers(self):
        """Some models count from zero, some repeat a number. Neither may move a rating to another picture."""
        def shifted(change):
            def answer(payload):
                reply = answer_by_rule(payload)
                body = json.loads(reply["text"]) if reply.get("text", "").startswith("{") else {}
                if "pictures" in body:
                    reply["text"] = json.dumps({"pictures": change(body["pictures"])}, ensure_ascii=False)
                return reply
            return answer

        async def ratings(change):
            self.studio([shifted(change)] * 9)
            view = await self.finished_job("sort", SILENT)
            return [(b["line_from"], b["line_to"], b["stage"], b["picture"]) for b in view["blocks"]], view["warnings"]

        right, _ = await ratings(lambda rows: rows)
        self.assertEqual((await ratings(lambda rows: [{**r, "n": r["n"] - 1} for r in rows]))[0], right, "counted from zero")
        mixed, warnings = await ratings(lambda rows: [{**r, "n": n} for n, r in enumerate([*rows, rows[0]])])
        self.assertEqual({stage for _, _, stage, _ in mixed}, {"check"}, "numbers that cannot be told apart")
        self.assertTrue(any("読めませんでした" in w for w in warnings))
        dark = [{"picture": 0, "text": 0, "what": "暗い"}]
        once, _ = await ratings(lambda rows: [{"n": 1, **dark[0]}, {"n": 1, **dark[0]}])
        self.assertNotIn("drop", {stage for _, _, stage, _ in once}, "the same picture twice is one opinion")

    async def test_decisions_survive_a_transcript_made_later(self):
        self.studio()
        view = await self.finished_job("sort", SILENT, by_hand=True)
        self.jobs.decide(view["id"], [(1, 3)], "drop")
        clip = self.source(SILENT)
        clip.audio, clip.script = ["stereo"], [("A", "話しています。", 0.5)] * 12
        self.jobs.start(view["id"], by_hand=True)
        await self.jobs._tasks[view["id"]]
        after = self.jobs.view(view["id"])
        self.assertGreater(len(after["lines"]), 12)
        end = view["lines"][2]["cell_end"]
        for line in after["lines"]:
            self.assertEqual(line["human"], line["cell_end"] <= end, line)

    async def test_an_unreadable_answer_leaves_its_lines_undecided(self):
        self.studio(["だめ", "だめ"], vision=False)
        view = await self.finished_job("sort", INTERVIEW)
        self.assertEqual({b["stage"] for b in view["blocks"]}, {"check"})
        self.assertTrue(any("読めませんでした" in w for w in view["warnings"]))

    async def test_trouble_with_pictures_keeps_what_the_words_have_shown(self):
        def stages(view):
            return {b["stage"] for b in view["blocks"]}

        self.studio([answer_by_rule, "だめ", "だめ", "だめ", "だめ"])
        view = await self.finished_job("sort", INTERVIEW)
        self.assertEqual((view["error"], stages(view)), (None, {"keep", "check", "drop"}))
        self.assertTrue(any("画の確認" in w and "読めませんでした" in w for w in view["warnings"]), view["warnings"])

        self.studio([answer_by_rule, *[{"status": 400, "body": {"error": "images are not supported"}}] * 3])
        view = await self.finished_job("sort", INTERVIEW)
        self.assertEqual((view["error"], stages(view)), (None, {"keep", "check", "drop"}))
        self.assertTrue(any("画の確認を 0 /" in w for w in view["warnings"]), view["warnings"])

        self.studio()
        with mock.patch.object(self.api, "frames", side_effect=ScriptFailure("Resolve が応答しません。")):
            view = await self.finished_job("sort", INTERVIEW)
        self.assertEqual((view["error"], stages(view)), (None, {"keep", "check", "drop"}))
        self.assertTrue(any("Resolve が応答しません" in w for w in view["warnings"]), view["warnings"])

    async def test_stopping_at_the_pictures_keeps_what_the_words_have_shown(self):
        self.studio([answer_by_rule, {"text": "", "wait": 30}])
        job = await self.jobs.create("sort", (await self.clip(INTERVIEW)).id, {})
        self.jobs.start(job["id"])
        async with asyncio.timeout(10):
            while len(self.fake.requests) < 2:
                await asyncio.sleep(0.01)
        await self.jobs.stop(job["id"])
        view = self.jobs.view(job["id"])
        self.assertEqual((view["state"], view["error"]["code"]), ("ready", "stopped"))
        self.assertEqual({b["stage"] for b in view["blocks"]}, {"keep", "check", "drop"})
        self.assertTrue(any("画は確認していません" in w for w in view["warnings"]))

    async def test_silence_only_goes_after_it_was_seen(self):
        def dropped_silence(view):
            silent = {x["n"] for x in view["lines"] if x["kind"] == "silence"}
            return [b for b in view["blocks"] if b["stage"] == "drop" and silent & set(range(b["line_from"], b["line_to"] + 1))]

        self.studio(vision=False)
        self.assertEqual(dropped_silence(await self.finished_job("sort", INTERVIEW)), [])
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        for block in dropped_silence(view):
            self.assertIsNotNone(block["picture"], block)

    async def test_neither_words_nor_pictures_leave_everything_open(self):
        for vision, params in ((False, {}), (True, {"use_vision": False})):
            self.studio(vision=vision)
            view = await self.finished_job("sort", INTERVIEW, use_transcript=False, **params)
            self.assertEqual((view["error"], view["heard"], {b["stage"] for b in view["blocks"]}, self.fake.requests), (None, False, {"check"}, []))
            self.assertEqual([w for w in view["warnings"] if "見分けていません" in w], view["warnings"])

    async def test_a_clip_without_speech_is_judged_by_its_pictures(self):
        self.studio()
        view = await self.finished_job("sort", "映像のみ_50p.mov")
        self.assertEqual(view["error"], None)
        self.assertTrue(all(b["picture"] is not None for b in view["blocks"]))
        self.assertGreater(len({b["stage"] for b in view["blocks"]}), 1, [(b["stage"], b["picture"]) for b in view["blocks"]])

    async def test_the_review_timeline_keeps_dropped_parts_disabled(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        shown = await self.jobs.preview(view["id"], "review")
        done = await self.jobs.build(view["id"], shown["ticket"], "review")
        self.assertTrue(done["build"]["ok"], done["build"]["checks"])
        items = self.resolve.open.current.video[0]
        self.assertEqual(sum(x.end - x.start for x in items), view["clip"]["frames"], "the whole clip is still there")
        self.assertEqual([x.enabled for x in items], [b["stage"] != "drop" for b in view["blocks"]])
        marks = self.resolve.open.current.markers.values()
        self.assertTrue(all("要確認" in m["name"] or "外す候補" in m["name"] for m in marks))
        # The note names the place in the material, so a marker is still useful after moving things.
        self.assertEqual([m["note"].splitlines()[0] for m in marks], [f"素材 {b['source_in']} – {b['source_out']}" for b in view["blocks"] if b["stage"] != "keep"])

    async def test_the_short_version_leaves_them_out(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        shown = await self.jobs.preview(view["id"], "short")
        with self.assertRaises(JobError):  # shown for one kind, built as the other
            await self.jobs.build(view["id"], shown["ticket"], "review")
        done = await self.jobs.build(view["id"], shown["ticket"], "short")
        self.assertTrue(done["build"]["ok"])
        self.assertEqual(len(self.resolve.open.current.video[0]), sum(b["stage"] != "drop" for b in view["blocks"]))

    async def test_a_drop_that_is_all_margin(self):
        """Somebody drops a short piece, and the margins on both sides leave nothing of it."""
        self.studio()
        view = await self.finished_job("sort", INTERVIEW, by_hand=True)
        job, line, clip = view["id"], view["lines"][3], self.jobs._clip(view | {"clip_raw": self.jobs.get(view["id"])["clip_raw"]})
        seconds = (line["cell_end"] - line["cell_start"]) / clip.rate.nominal

        async def dropped(margin):
            self.jobs.configure(job, {"params": {"handle_seconds": margin}})
            view = self.jobs.decide(job, [(4, 4)], "drop")
            return view, next(b for b in view["blocks"] if b["stage"] == "drop"), (await self.jobs.preview(job, "review"))["warnings"]

        view, block, told = await dropped(seconds / 2 + 0.2)
        self.assertEqual((block["empty"], view["summary"]["remaining_frames"]), (True, clip.frames))
        self.assertEqual((block["source_in"], block["source_out"]), (clip.tc(line["cell_start"]), clip.tc(line["cell_end"])), "the place it is about")
        self.assertIn("外す候補のうち 1 か所は、前後ののりしろ", told[0])
        self.assertIn("のりしろで埋まり、外れない", self.jobs.export(job)[1])

        view, block, told = await dropped(seconds / 4)
        self.assertEqual((block["empty"], [t for t in told if "のりしろ" in t]), (False, []))
        self.assertLess(view["summary"]["remaining_frames"], clip.frames)

    async def test_comparing_with_a_finished_edit(self):
        self.studio()
        view = await self.finished_job("sort", PROGRAMME)
        finished = self.resolve.open.timelines[0]
        result = (await self.jobs.compare(view["id"], finished.uid))["comparison"]
        self.assertEqual((result["timeline"], result["used_ranges"], result["used_length"]), ("本編_納品版", 3, "1'06\"00"))
        self.assertIsNone(self.jobs.decide(view["id"], [(1, 6)], "drop")["comparison"], "the old result says nothing about the new decisions")
        self.assertGreater((await self.jobs.compare(view["id"], finished.uid))["comparison"]["lost_rate"], 0)
        other = await self.finished_job("sort", INTERVIEW)
        with self.assertRaisesRegex(JobError, "使われていません"):
            await self.jobs.compare(other["id"], finished.uid)

    async def test_sorting_by_hand(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW, by_hand=True)
        view = self.jobs.decide(view["id"], [(1, 4)], "drop")
        self.assertEqual([(b["stage"], b["line_from"]) for b in view["blocks"]], [("drop", 1), ("check", 5)])


class OwnPromptTest(StudioCase):
    """What the user wrote in the settings, on top of the instructions that the app has."""

    def systems(self) -> list[str]:
        return [r["messages"][0]["content"] for r in self.fake.requests]

    async def test_every_question_of_a_job_has_it(self):
        for kind, name, words, others in (("digest", PROGRAMME, "余韻のある画を必ず入れる", "笑い声は残す"), ("sort", INTERVIEW, "笑い声は残す", "余韻のある画を必ず入れる")):
            self.studio()
            self.config.digest_prompt, self.config.sorting_prompt, self.config.system_prompt = " 余韻のある画を必ず入れる\n", "笑い声は残す", "報告は短く"
            view = await self.finished_job(kind, name)
            self.assertIsNone(view["error"])
            systems = self.systems()
            self.assertGreater(len(systems), 1)
            self.assertTrue(all(s.endswith(f":\n{words}") for s in systems), kind)
            self.assertTrue(any(s.startswith(prompts.PICTURES) for s in systems), "also when it looks at pictures")
            self.assertFalse(any(others in s or "報告は短く" in s for s in systems), kind)
            self.assertNotIn("own_prompt", view)

    async def test_without_it_nothing_is_added(self):
        self.studio()
        self.config.digest_prompt = " \n "
        await self.finished_job("digest")
        self.assertIn(prompts.DIGEST_OUTLINE, self.systems())
        self.assertIn(prompts.DIGEST_COMPOSE, self.systems())

    async def test_a_change_counts_from_the_next_run_on(self):
        def meddling(payload):
            self.config.digest_prompt = "後から書いた"
            return answer_by_rule(payload)

        self.studio([meddling])
        self.config.digest_prompt = "初めに書いた"
        view = await self.finished_job("digest")
        self.assertTrue(all("初めに書いた" in s and "後から書いた" not in s for s in self.systems()))
        self.fake.requests.clear()
        self.jobs.start(view["id"])
        await self.jobs._tasks[view["id"]]
        self.assertTrue(self.systems() and all("後から書いた" in s and "初めに書いた" not in s for s in self.systems()))

    async def test_a_long_one_leaves_less_room_for_the_transcript(self):
        self.studio(vision=False, context=4000)
        await self.finished_job("digest")
        before = len(self.fake.requests)
        self.studio(vision=False, context=4000)
        self.config.digest_prompt = "余韻のある画を必ず入れる。" * 150
        view = await self.finished_job("digest")
        self.assertIsNone(view["error"])
        self.assertGreater(len(self.fake.requests), before)


class UndoTest(StudioCase):
    async def test_every_change_by_hand_can_be_undone_and_repeated(self):
        self.studio()
        job = (first := await self.finished_job("digest"))["id"]
        states = [first["plan"]["cuts"]]
        rows = [{"id": c["id"]} for c in first["plan"]["cuts"]]
        states.append(self.jobs.edit_plan(job, rows[1:])["plan"]["cuts"])
        states.append(self.jobs.edit_plan(job, rows[:0:-1], fit=True)["plan"]["cuts"])
        states.append(self.jobs.add_cut(job, line_from=3)["plan"]["cuts"])
        for expected in reversed(states[:-1]):
            self.assertEqual(self.jobs.undo(job)["plan"]["cuts"], expected)
        with self.assertRaises(JobError):
            self.jobs.undo(job)
        for expected in states[1:]:
            view = self.jobs.undo(job, back=False)
            self.assertEqual(view["plan"]["cuts"], expected)
        self.assertEqual((view["can_undo"], view["can_redo"]), (True, False))

    async def test_decisions(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        before = view["blocks"]
        self.jobs.decide(view["id"], [(1, 9)], "keep")
        self.jobs.decide(view["id"], [(5, 12)], "drop")
        self.jobs.undo(view["id"])
        self.assertEqual(self.jobs.undo(view["id"])["blocks"], before)
        self.jobs.decide(view["id"], [(2, 2)], "check")
        with self.assertRaises(JobError):  # a new change ends the line of undone ones
            self.jobs.undo(view["id"], back=False)


class KeepingTest(StudioCase):
    async def test_jobs_survive_a_restart(self):
        self.studio()
        view = await self.finished_job("digest")
        again = Jobs(self.api, self.llm, self.hub, self.hearing)
        self.assertEqual(again.view(view["id"])["plan"], self.jobs.view(view["id"])["plan"])

    async def test_a_job_from_before_a_setting_existed(self):
        self.studio()
        view = await self.finished_job("digest")
        saved = self.jobs.get(view["id"])
        del saved["params"]["use_transcript"], saved["heard"], saved["speech"]
        saved["clip_raw"]["transcript"] = {"segments": 40, "language": "ja"}  # of Resolve
        self.jobs.store.save(saved)
        again = Jobs(self.api, self.llm, self.hub, self.hearing)
        self.assertEqual((again.view(view["id"])["params"]["use_transcript"], again.view(view["id"])["heard"]), (True, True))
        self.assertEqual(again.view(view["id"])["plan"], view["plan"])

    async def test_a_job_interrupted_by_closing_can_be_continued(self):
        self.studio()
        view = await self.finished_job("digest")
        path = Path(self.home) / "jobs" / f"{view['id']}.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**saved, "state": "building"}), encoding="utf-8")
        job = Jobs(self.api, self.llm, self.hub, self.hearing).view(view["id"])
        self.assertEqual((job["state"], job["error"]["code"]), ("ready", "build"), "asking the model again would not help")
        path.write_text(json.dumps({**saved, "state": "working"}), encoding="utf-8")
        self.assertEqual(Jobs(self.api, self.llm, self.hub, self.hearing).view(view["id"])["error"]["code"], "interrupted")

    async def test_broken_files_and_strange_ids(self):
        self.studio()
        folder = Path(self.home) / "jobs"
        folder.mkdir()
        (folder / "20260101-000000-aaaaaa.json").write_text("{", encoding="utf-8")
        self.assertEqual(Jobs(self.api, self.llm, self.hub, self.hearing).list(), [])
        for bad in ("../config", "x/../../y", "", "UPPER-CASE"):
            with self.assertRaises(JobError, msg=bad):
                JobStore().load(bad)

    async def test_another_project_is_open(self):
        self.studio()
        view = await self.finished_job("digest")
        self.resolve.open = self.resolve.projects["別の番組"]
        with self.assertRaisesRegex(Exception, "プロジェクトが"):
            await self.jobs.preview(view["id"])

    async def test_stopping(self):
        self.studio([{"text": "", "wait": 30}])
        job = await self.jobs.create("digest", (await self.clip()).id, {})
        self.jobs.start(job["id"])
        async with asyncio.timeout(10):
            while not self.fake.requests:
                await asyncio.sleep(0.01)
        with self.assertRaisesRegex(JobError, "実行中"):
            self.jobs.configure(job["id"], {"params": {"seconds": 10}})
        await self.jobs.stop(job["id"])
        view = self.jobs.view(job["id"])
        self.assertEqual((view["state"], view["error"]["code"], self.jobs.busy), ("ready", "stopped", False))

    async def test_deleting_a_job_leaves_resolve_alone(self):
        self.studio()
        view = await self.finished_job("digest")
        await self.jobs.build(view["id"], (await self.jobs.preview(view["id"]))["ticket"])
        await self.jobs.delete(view["id"])
        self.assertEqual((self.jobs.list(), len(self.resolve.open.timelines)), ([], 2))


class DamagedFileTest(StudioCase):
    async def test_one_damaged_file_does_not_stop_the_app(self):
        self.studio()
        view = await self.finished_job("digest")
        folder = JobStore().folder
        (folder / "cut-off.json").write_text('{"id": "cut-', encoding="utf-8")
        (folder / "list.json").write_text("[1, 2]", encoding="utf-8")
        whole = json.loads((folder / f"{view['id']}.json").read_text(encoding="utf-8"))
        (folder / "old-one.json").write_text(json.dumps({**{k: v for k, v in whole.items() if k != "clip_raw"}, "id": "old-one"}), encoding="utf-8")
        self.assertEqual([job["id"] for job in Jobs(self.api, self.llm, self.hub, self.hearing).list()], [view["id"]])
        self.assertEqual(len(list(folder.glob("*.json"))), 4, "nothing is thrown away")


class TargetTest(StudioCase):
    async def test_another_length_than_wanted_is_said_before_building(self):
        self.studio()
        view = await self.finished_job("digest")
        self.assertFalse([w for w in (await self.jobs.preview(view["id"]))["warnings"] if "目標" in w])
        self.jobs.configure(view["id"], {"params": {"seconds": 31}})
        self.assertIn("目標の 31 秒より 1\"00 短くなっています", " ".join((await self.jobs.preview(view["id"]))["warnings"]))
        self.jobs.configure(view["id"], {"params": {"seconds": 29}})
        self.assertIn("目標の 29 秒より 1\"00 長くなっています", " ".join((await self.jobs.preview(view["id"]))["warnings"]))


class NoChangeTest(StudioCase):
    async def test_doing_nothing_is_not_a_step_to_undo(self):
        self.studio()
        view = await self.finished_job("digest")
        self.assertFalse(self.jobs.edit_plan(view["id"], [{"id": c["id"], "start": c["start"], "end": c["end"], "locked": c["locked"], "role": c["role"]} for c in view["plan"]["cuts"]])["can_undo"])
        view = await self.finished_job("sort", INTERVIEW)
        row = (view["blocks"][0]["line_from"], view["blocks"][0]["line_to"])
        self.assertFalse(self.jobs.decide(view["id"], [row], None)["can_undo"], "there was no decision to take back")
        self.assertTrue(self.jobs.decide(view["id"], [row], "keep")["can_undo"])
        self.jobs.decide(view["id"], [row], "keep")
        self.assertFalse(self.jobs.undo(view["id"])["can_undo"], "the same decision twice is one step")


class BuildRecordTest(StudioCase):
    """The app must always know what it left in Resolve."""

    async def built(self):
        self.studio()
        view = await self.finished_job("digest")
        return await self.jobs.build(view["id"], (await self.jobs.preview(view["id"]))["ticket"])

    async def test_a_failed_second_build_does_not_forget_the_first(self):
        first = await self.built()
        self.jobs.configure(first["id"], {"name": "二つ目"})
        ticket = (await self.jobs.preview(first["id"]))["ticket"]
        self.resolve.open.rendering = True
        second = await self.jobs.build(first["id"], ticket)
        self.assertEqual((second["error"]["code"], second["build"], second["leftovers"]), ("build", first["build"], []))
        self.resolve.open.rendering = False

        def fail(script):
            return ToolResult(False, error="素材がオフラインです。") if scripts.BUILD_FILL in script else None

        self.connection.before_script = fail
        third = await self.jobs.build(first["id"], ticket)
        self.connection.before_script = None
        left = third["leftovers"][0]["timeline"]
        self.assertEqual((third["build"], left["name"]), (first["build"], "二つ目"))

        self.jobs.configure(first["id"], {"name": "別の名前"})
        fourth = await self.jobs.build(first["id"], (await self.jobs.preview(first["id"]))["ticket"])
        self.assertEqual((fourth["build"]["timeline"]["name"], fourth["leftovers"]), ("別の名前", third["leftovers"]), "a success does not hide what is left")
        with self.assertRaisesRegex(JobError, "この作業で作成した"):
            await self.jobs.discard(first["id"], self.resolve.open.timelines[0].uid)
        after = await self.jobs.discard(first["id"], left["id"])
        self.assertEqual((after["build"], after["leftovers"]), (fourth["build"], []))
        self.assertNotIn(left["name"], [t.name for t in self.resolve.open.timelines])

    async def test_a_timeline_that_was_already_removed_in_resolve(self):
        first = await self.built()
        self.resolve.open.timelines.pop()
        self.resolve.open.current = self.resolve.open.timelines[0]
        self.assertIsNone((await self.jobs.discard(first["id"], first["build"]["timeline"]["id"]))["build"])
        self.assertEqual(len(self.resolve.open.timelines), 1)

    async def test_closing_while_building(self):
        self.studio()
        view = await self.finished_job("digest")
        ticket = (await self.jobs.preview(view["id"]))["ticket"]

        def close(script):
            if scripts.BUILD_FILL in script:
                raise asyncio.CancelledError

        self.connection.before_script = close
        with self.assertRaises(asyncio.CancelledError):
            await self.jobs.build(view["id"], ticket)
        self.connection.before_script = None
        again = Jobs(self.api, self.llm, self.hub, self.hearing)
        job = again.view(view["id"])
        self.assertIn("作成中に終了", job["error"]["message"])
        self.assertEqual((job["state"], job["error"]["code"], job["build"]), ("ready", "build", None))
        left = job["leftovers"][0]["timeline"]
        self.assertEqual(left["name"], self.resolve.open.timelines[-1].name)
        after = await again.discard(view["id"], left["id"])
        self.assertEqual((after["leftovers"], after["error"], len(self.resolve.open.timelines)), ([], None, 1))


class ExportTest(StudioCase):
    async def test_a_long_block_is_written_out_in_full(self):
        self.studio(vision=False)
        view = await self.finished_job("sort")
        view = self.jobs.decide(view["id"], [(1, len(view["lines"]))], "keep")
        self.assertEqual(len(view["blocks"]), 1)
        spoken = [line["text"] for line in view["lines"] if line["text"]]
        self.assertGreater(len("".join(spoken)), 600)
        text = self.jobs.export(view["id"])[1]
        self.assertEqual([part for part in spoken if part not in text], [])

    async def test_csv(self):
        self.studio()
        view = await self.finished_job("digest")
        name, text = self.jobs.export(view["id"])
        self.assertTrue(name.endswith(".csv") and text.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(text[1:])))
        self.assertEqual(len(rows), 1 + len(view["plan"]["cuts"]))


if __name__ == "__main__":
    unittest.main()
