import re
import unittest
from dataclasses import asdict

from resolve_ai_studio.sorting import (
    DEFAULTS, UNJUDGED, UNSEEN, Verdict, apply_pictures, apply_rules, carry_over, compare_with_edit, decide, effective_ranges, keep_one_take, make_blocks,
    places_to_look, read_verdicts, spare_unseen, summary, undecide,
)  # fmt: skip
from resolve_ai_studio.timecode import seconds_to_frames
from resolve_ai_studio.transcript import Line

from .test_transcript import clip

RATE = 25


def lines(count, seconds=4):
    size = seconds * RATE
    return [Line(n, (n - 1) * size, n * size, f"文{n}", cell_start=(n - 1) * size, cell_end=n * size) for n in range(1, count + 1)]


def drop(confidence=90, reason="段取り・雑談", **more):
    return Verdict("drop", reason, confidence, "根拠", **more)


KEEP = Verdict("keep", "なし", 90)


class ReadTest(unittest.TestCase):
    def test_only_lines_that_were_asked_about_count(self):
        got = read_verdicts({"items": [{"from": 1, "to": 9, "stage": "外す候補", "reason": "重複", "confidence": 80, "why": "x"}]}, 4, 6)
        self.assertEqual(sorted(got), [4, 5, 6])

    def test_two_answers_for_a_line_take_the_careful_one(self):
        items = [{"from": 1, "stage": s, "reason": "重複", "confidence": 80} for s in ("外す候補", "残す", "外す候補")]
        self.assertEqual(read_verdicts({"items": items}, 1, 1)[1].stage, "keep")

    def test_garbage_is_ignored(self):
        for answer in (None, {}, {"items": None}, {"items": "x"}, [1, "a", {"from": "x"}, {"from": 2, "to": 1, "stage": "残す"}, {"from": 1, "stage": "消す"}]):
            self.assertEqual(read_verdicts(answer, 1, 5), {}, answer)


class RulesTest(unittest.TestCase):
    """Every doubt has to end in "check". Losing a usable shot is the expensive mistake."""

    def rule(self, verdicts, rows=None):
        rows = rows or lines(4)
        return apply_rules(rows, verdicts, DEFAULTS, clip(frames=rows[-1].end))

    def test_lines_the_model_forgot(self):
        got = self.rule({1: KEEP})
        self.assertEqual((got[1].stage, got[2].stage, got[2].note), ("keep", "check", UNJUDGED))

    def test_low_confidence(self):
        self.assertEqual([self.rule({1: drop(c)})[1].stage for c in (69, 70)], ["check", "drop"])

    def test_no_reason(self):
        self.assertEqual(self.rule({1: drop(reason="なし")})[1].stage, "check")

    def test_unreliable_transcript(self):
        rows = lines(4)
        rows[0].unreliable = "同じ文字の連続"
        self.assertEqual(self.rule({1: drop()}, rows)[1].stage, "check")

    def test_a_retake_may_only_go_when_the_other_take_stays(self):
        cases = [(drop(reason="言い直し", same_as=2), KEEP, "drop"), (drop(reason="言い直し", same_as=2), drop(), "check"), (drop(reason="重複"), KEEP, "check"), (drop(reason="重複", same_as=1), KEEP, "check"), (drop(reason="重複", same_as=99), KEEP, "check")]
        for first, second, expected in cases:
            self.assertEqual(self.rule({1: first, 2: second})[1].stage, expected, first)
        self.assertEqual(self.rule({1: drop(reason="重複"), 2: KEEP})[1].note, "残る方のテイクが不明")

    def test_both_takes_pointing_at_each_other_are_not_both_lost(self):
        got = self.rule({1: drop(reason="重複", same_as=2), 2: drop(reason="重複", same_as=1)})
        self.assertIn("check", (got[1].stage, got[2].stage))

    def test_a_person_drops_the_take_that_was_to_stay(self):
        rows = lines(4)
        got = self.rule({1: drop(reason="言い直し", same_as=2), 2: KEEP, 3: drop(), 4: KEEP}, rows)
        decide(got, 2, 2, "drop")
        keep_one_take(rows, got)
        self.assertEqual([got[n].stage for n in range(1, 5)], ["check", "drop", "drop", "keep"])
        self.assertEqual(got[1].note, "もう一方のテイクも外す候補")
        undecide(got, 2, 2)
        keep_one_take(rows, got)
        self.assertEqual([got[n].stage for n in range(1, 5)], ["drop", "keep", "drop", "keep"], "the reason is back, and so is the suggestion")
        decide(got, 1, 2, "drop")
        keep_one_take(rows, got)
        self.assertEqual([got[n].stage for n in (1, 2)], ["drop", "drop"], "a person may drop both")

    def test_decisions_move_to_new_lines(self):
        """The transcript came later: other lines, the same material."""
        old, new = lines(4, 10), lines(10, 4)
        verdicts = {line.n: Verdict() for line in old}
        decide(verdicts, 2, 3, "drop")
        moved = carry_over(old, verdicts, new)
        self.assertEqual([n for n, v in moved.items() if v.human], [4, 5, 6, 7], "only lines that lie inside what was decided")
        self.assertEqual({v.stage for v in moved.values() if v.human}, {"drop"})
        self.assertEqual(carry_over(old, {}, new), {})


class PicturesTest(unittest.TestCase):
    """Words are judged by words, silence by pictures."""

    def run_on(self, kinds, verdicts, pictures, text=0, seconds=8, **params):
        """`kinds`: s(peech) or - (silence) for each line. `pictures`: the value of every still, by line."""
        rows, params = lines(len(kinds), seconds), {**DEFAULTS, **params}
        for row, kind in zip(rows, kinds, strict=True):
            row.kind = "speech" if kind == "s" else "silence"
        c = clip(frames=rows[-1].end)
        self.looks = places_to_look(rows, make_blocks(rows, verdicts, params, c), params, c, 96)
        value = lambda look: pictures.get(look.lines[0]) if isinstance(pictures, dict) else pictures  # noqa: E731
        seen = {i: [{"picture": value(look), "text": text, "what": "海"}] * len(look.frames) for i, look in enumerate(self.looks) if value(look) is not None}
        apply_pictures(rows, verdicts, self.looks, seen, params)
        return spare_unseen(rows, verdicts)

    def test_a_good_picture_saves_silence(self):
        got = self.run_on("s-s", {1: KEEP, 2: drop(reason="無音・待機"), 3: KEEP}, 2)
        self.assertEqual((got[2].stage, got[2].asked, got[2].picture, got[2].note), ("check", "drop", 2, "画に価値がありそう"))

    def test_a_loud_caption_does_not(self):
        got = self.run_on("s-s", {1: KEEP, 2: drop(reason="無音・待機"), 3: KEEP}, 1, text=3)
        self.assertEqual((got[2].stage, got[2].text_strength), ("drop", 3))
        got = self.run_on("s-s", {1: KEEP, 2: Verdict(), 3: KEEP}, 3, text=3)
        self.assertEqual(got[2].stage, "check")
        self.assertIn("テロップ", got[2].note)

    def test_silence_that_nobody_looked_at_stays(self):
        got = self.run_on("s-s", {1: KEEP, 2: drop(reason="無音・待機"), 3: KEEP}, None)
        self.assertEqual((got[2].stage, got[2].asked, got[2].note), ("check", "drop", UNSEEN))

    def test_pictures_alone_need_two_stills_that_agree(self):
        for kinds, pictures, expected in (("s-s", {2: 0}, "drop"), ("--s", {1: 0, 2: 0}, "drop"), ("--s", {1: 0, 2: 1}, "check"), ("s-s", {2: 2}, "keep")):
            verdicts = {n: Verdict(note=UNJUDGED) if k == "-" else KEEP for n, k in enumerate(kinds, 1)}
            self.assertEqual(self.run_on(kinds, verdicts, pictures)[kinds.index("-") + 1].stage, expected, (kinds, pictures))

    def test_the_wanted_confidence_counts_for_pictures_too(self):
        for wanted, expected in ((75, "drop"), (76, "check")):
            self.assertEqual(self.run_on("s-s", {1: KEEP, 2: Verdict(), 3: KEEP}, 0, min_confidence=wanted)[2].stage, expected)

    def test_words_are_never_lost_because_of_the_picture(self):
        for verdict in (Verdict(note=UNJUDGED), Verdict("check", "なし", 40), Verdict("check", "言い直し", 60, asked="drop", note="確信度が 70% 未満")):
            self.assertEqual(self.run_on("sss", {1: KEEP, 2: verdict, 3: KEEP}, 0)[2].stage, "check")

    def test_a_strong_picture_under_idle_talk(self):
        for picture, reason, expected in ((3, "段取り・雑談", "check"), (2, "段取り・雑談", "drop"), (3, "言い直し", "drop")):
            self.assertEqual(self.run_on("sss", {1: KEEP, 2: drop(reason=reason), 3: KEEP}, picture)[2].stage, expected, (picture, reason))

    def test_people_are_not_overruled(self):
        v = {1: KEEP, 2: drop(reason="無音・待機"), 3: KEEP}
        decide(v, 2, 2, "drop")
        self.assertEqual(self.run_on("s-s", v, 3)[2].stage, "drop")

    def test_a_long_silence_is_judged_piece_by_piece(self):
        """Ten minutes of waiting with one good moment: only that moment is saved."""
        rows = lines(60, 10)
        for row in rows:
            row.kind = "silence"
        verdicts, c = {row.n: Verdict(note=UNJUDGED) for row in rows}, clip(frames=rows[-1].end)
        looks = places_to_look(rows, make_blocks(rows, verdicts, DEFAULTS, c), DEFAULTS, c, 40)
        self.assertEqual(sum(len(x.frames) for x in looks), 40)
        self.assertLess(max(b.lines[0] - a.lines[0] for a, b in zip(looks, looks[1:], strict=False)), 3, "spread over the whole clip")
        good = looks[20].lines[0]
        apply_pictures(rows, verdicts, looks, {i: [{"picture": 3 if x.lines == [good] else 0, "text": 0, "what": ""}] for i, x in enumerate(looks)}, DEFAULTS)
        blocks = make_blocks(rows, spare_unseen(rows, verdicts), DEFAULTS, c)
        self.assertEqual(verdicts[good].stage, "keep")
        self.assertGreater(sum(b.end - b.start for b in blocks if b.stage == "drop"), c.frames * 0.9)

    def test_no_look_is_wasted_on_what_cannot_be_cut(self):
        self.run_on("s-s", {1: KEEP, 2: drop(reason="無音・待機"), 3: KEEP}, 1, seconds=2)
        self.assertEqual(self.looks, [])


class BlocksTest(unittest.TestCase):
    def blocks(self, stages, seconds=4):
        rows = lines(len(stages), seconds)
        verdicts = {n: drop() if s == "d" else Verdict("check", "なし", 50) if s == "c" else Verdict("keep", "なし", 90) for n, s in enumerate(stages, 1)}
        c = clip(frames=rows[-1].end)
        return rows, verdicts, c, make_blocks(rows, verdicts, DEFAULTS, c)

    def test_neighbours_merge_and_cover_everything(self):
        _, _, c, blocks = self.blocks("kkddck")
        self.assertEqual([(b.stage, b.line_from, b.line_to) for b in blocks], [("keep", 1, 2), ("drop", 3, 4), ("check", 5, 5), ("keep", 6, 6)])
        self.assertEqual((blocks[0].start, blocks[-1].end), (0, c.frames))

    def test_handles_come_from_the_dropped_side(self):
        _, _, c, blocks = self.blocks("kdk")
        self.assertEqual(effective_ranges(blocks, DEFAULTS, c), [(0, 125), (125, 175), (175, 300)])

    def test_ranges_never_overlap_or_leave_gaps(self):
        margin = seconds_to_frames(1.7, clip().rate)
        for stages in ("d", "dk", "kd", "dcd", "kdkdk", "ddcckd", "kDdk", "kdDdck", "Ddk", "kdD"):
            for seconds in (1, 2, 3, 6):
                rows, verdicts, c, _ = self.blocks(stages.lower(), seconds)
                for n, s in enumerate(stages, 1):
                    if s in "dD":  # decided by a person, so that short ones stay; D: for another reason
                        verdicts[n] = drop(reason="文脈上不要" if s == "D" else "重複")
                        decide(verdicts, n, n, "drop")
                blocks = make_blocks(rows, verdicts, DEFAULTS, c)
                ranges = effective_ranges(blocks, {**DEFAULTS, "handle_seconds": 1.7}, c)
                told = (stages, seconds, ranges)
                self.assertEqual((ranges[0][0], ranges[-1][1]), (0, c.frames))
                self.assertTrue(all(a <= b for a, b in ranges), told)
                for (_, b), (a, _) in zip(ranges, ranges[1:], strict=False):
                    self.assertEqual(a, b, told)
                # What goes is exactly the dropped stretch without its margins, or nothing.
                gone = {f for block, (a, b) in zip(blocks, ranges, strict=True) if block.stage == "drop" for f in range(a, b)}
                wanted = set()
                for stretch in re.finditer("d+", stages.lower()):
                    a, b = stretch.start() * seconds * 25, stretch.end() * seconds * 25
                    wanted |= set(range(a + margin * (a > 0), b - margin * (b < c.frames)))
                self.assertEqual(gone, wanted, told)

    def test_tiny_drops_are_not_worth_a_cut(self):
        _, _, _, blocks = self.blocks("kdk", 2)
        self.assertEqual((blocks[1].stage, blocks[1].suggested), ("check", "drop"))

    def test_a_person_may_drop_something_tiny(self):
        rows, verdicts, c, _ = self.blocks("kkk", 2)
        decide(verdicts, 2, 2, "drop")
        self.assertEqual(make_blocks(rows, verdicts, DEFAULTS, c)[1].stage, "drop")

    def test_a_marker_says_who_decided_and_why(self):
        def label(verdict, decided=""):
            rows, c = lines(3), clip(frames=300)
            verdicts = {1: KEEP, 2: Verdict(**asdict(verdict)), 3: KEEP}
            if decided:
                decide(verdicts, 2, 2, decided)
            return make_blocks(rows, verdicts, DEFAULTS, c)[1].label()

        maybe = Verdict("check", "なし", 50, "間として効くかも")
        self.assertEqual(label(maybe), ("要確認: 間として効くかも・確信度 50%", []))
        self.assertEqual(label(maybe, "drop"), ("外す候補: 人が判定", ["モデルの判定は「要確認」（間として効くかも）"]))
        self.assertEqual(label(drop(95)), ("外す候補: 段取り・雑談・確信度 95%", ["根拠"]))
        self.assertEqual(label(drop(95), "drop"), ("外す候補: 段取り・雑談・人が確認", ["根拠"]))
        self.assertEqual(label(Verdict("check", "無音・待機", 40, "根拠", 0, "drop", "確信度が 70% 未満")), ("要確認: 無音・待機・確信度 40%", ["根拠", "確信度が 70% 未満"]))
        # Without an opinion of the model, none is claimed.
        self.assertEqual(label(Verdict(note=UNJUDGED)), (f"要確認: {UNJUDGED}", []))
        for none in (Verdict(), Verdict(note=UNJUDGED)):
            self.assertEqual(label(none, "drop"), ("外す候補: 人が判定", []))

    def test_decisions_can_be_taken_back(self):
        rows, verdicts, c, before = self.blocks("kdck")
        decide(verdicts, 1, 4, "keep")
        after = make_blocks(rows, verdicts, DEFAULTS, c)
        self.assertEqual({b.stage for b in after}, {"keep"})
        self.assertEqual(summary(after, DEFAULTS, c)["restored"], 0 if len(after) == 1 and after[0].suggested != "drop" else 1)
        undecide(verdicts, 1, 4)
        self.assertEqual(make_blocks(rows, verdicts, DEFAULTS, c), before)

    def test_comparison_with_a_finished_edit(self):
        _, _, c, blocks = self.blocks("kdck")
        good = compare_with_edit(blocks, DEFAULTS, c, [(0, 100), (300, 400)])
        self.assertEqual((good["lost"], good["lost_rate"]), ([], 0.0))
        bad = compare_with_edit(blocks, DEFAULTS, c, [(100, 200)])
        self.assertEqual((bad["lost"][0]["id"], bad["lost_rate"]), ("b2", 50.0))
        self.assertGreater(compare_with_edit(blocks, DEFAULTS, c, [(200, 300)])["in_check_rate"], 0)
        self.assertIsNone(compare_with_edit(blocks, DEFAULTS, c, [])["lost_rate"])


if __name__ == "__main__":
    unittest.main()
