import random
import unittest

from resolve_ai_studio.digest import default_cut_count, fit, make_plan, new_cut, picture_candidate, read_order, read_picks, simple_order, speech_candidate, target_frames, update_cuts, without_overlaps
from resolve_ai_studio.timecode import Format, Rate
from resolve_ai_studio.transcript import Line

from .test_transcript import clip


def material(count=40, seed=1, rate=25):
    """Speech lines of 1 to 6 seconds with pauses, like a programme."""
    random.seed(seed)
    out, at = [], 10
    for n in range(1, count + 1):
        length = random.randint(rate, rate * 6)
        out.append(Line(n, at, at + length, f"文{n}。", kind="silence" if n % 7 == 0 else "speech", cell_start=at, cell_end=at + length))
        at += length + random.randint(2, rate)
    return out, clip(str(rate), frames=at + 50)


class PicksTest(unittest.TestCase):
    def test_answers_are_checked_against_the_lines(self):
        lines, c = material()
        answer = {"picks": [{"from": 3, "to": 2, "role": "導入", "score": 9, "reason": "x" * 200}, {"from": 500, "to": 501}, {"from": "a"}, "junk", {"from": 7, "to": 7}]}
        picks = read_picks(answer, lines, 1, 10, c, 1)
        self.assertEqual([(p.line_from, p.line_to, p.score, len(p.reason)) for p in picks], [(2, 3, 5, 60)])

    def test_very_long_ranges_keep_their_beginning(self):
        lines, c = material()
        pick = read_picks({"picks": [{"from": 1, "to": 40, "score": 3}]}, lines, 1, 40, c, 1)[0]
        self.assertEqual(pick.line_from, 1)
        self.assertLessEqual(pick.end - pick.start, 14 * 25)

    def test_the_stronger_of_two_overlapping_candidates_wins(self):
        lines, c = material()
        a, b = speech_candidate(1, lines, 1, 3, "話題", 2, "", c), speech_candidate(2, lines, 2, 2, "話題", 5, "", c)
        self.assertEqual([x.score for x in without_overlaps([a, b])], [5])

    def test_unknown_or_repeated_numbers_in_the_order(self):
        lines, c = material()
        pool = without_overlaps([speech_candidate(0, lines, n, n, "話題", 3, "", c) for n in (1, 2, 3)])
        order = read_order({"order": [{"c": 3, "role": "導入"}, {"c": 3}, {"c": 9}, {"c": 1, "role": "変な役"}]}, pool)
        self.assertEqual([(o.n, o.role) for o in order], [(3, "導入"), (1, "話題")])


class PlanTest(unittest.TestCase):
    def test_the_length_is_exact_for_many_materials_and_lengths(self):
        """Whenever the material allows it, the cuts add up to the wanted length to the frame."""
        exact = 0
        for seed in range(12):
            lines, c = material(60, seed)
            pool = without_overlaps([speech_candidate(0, lines, x.n, x.n, "話題", 1 + x.n % 5, "", c) for x in lines if x.kind == "speech"])
            for seconds in (10, 15, 30, 60, 90):
                target = seconds * 25
                cuts, notes = make_plan(simple_order(pool, default_cut_count(seconds)), pool, target, c, lines)
                total = sum(x.length for x in cuts)
                self.assertTrue(total == target or notes, (seed, seconds, total, target))
                exact += total == target
                for x in cuts:
                    self.assertTrue(0 <= x.start <= x.core_start < x.core_end <= x.end <= c.frames)
                    self.assertTrue(x.low <= x.start and x.end <= x.high, "a cut must not touch the next speech")
        self.assertEqual(exact, 60)

    def test_no_moment_is_shown_twice(self):
        """A long digest from short material: cuts grow, but never into each other."""
        close = 0
        for seed in range(10):
            lines, c = material(40, seed)
            pool = [speech_candidate(0, lines, x.n, x.n, "話題", 1 + x.n % 5, "", c) for x in lines if x.kind == "speech"]
            pool += [picture_candidate(0, x, (x.start + x.end) // 2, c, score=1 + x.n % 5, reason="") for x in lines if x.kind == "silence"]
            pool = without_overlaps(pool)
            for seconds in (20, 45, 75, 110):
                cuts, notes = make_plan(simple_order(pool, default_cut_count(seconds)), pool, seconds * 25, c, lines)
                self.assertTrue(sum(x.length for x in cuts) == seconds * 25 or notes)
                spans = sorted((x.start, x.end) for x in cuts)
                for (_, end), (start, _) in zip(spans, spans[1:], strict=False):
                    self.assertLessEqual(end, start, (seed, seconds))
                    close += start - end < 5
        self.assertGreater(close, 20, "the material has to be tight enough to test anything")

    def test_added_cuts_follow_the_order_of_the_source(self):
        lines, c = material()
        pool = without_overlaps([speech_candidate(0, lines, x.n, x.n, "話題", 3, "", c) for x in lines if x.kind == "speech"])
        opening, middle, closing = pool[20], pool[2], pool[1]  # an order that the model wanted
        cuts, notes = make_plan([opening, middle, closing], pool, 45 * 25, c, lines)
        self.assertGreater(len(cuts), 6)
        self.assertEqual((cuts[0].line_from, cuts[-1].line_from), (opening.line_from, closing.line_from))
        starts = [x.start for x in cuts[1:-1]]
        self.assertEqual(starts[starts.index(cuts[[x.line_from for x in cuts].index(middle.line_from)].start) :], sorted(s for s in starts if s >= middle.start - 50))
        only = make_plan([middle], pool, 30 * 25, c, lines)[0]
        self.assertEqual(only[0].line_from, middle.line_from)

    def test_a_cut_added_by_hand_leaves_its_neighbours_alone(self):
        lines, c = material()
        pause = next(x for x in lines if x.kind == "silence" and x.end - x.start > 90)
        first = new_cut([], speech_candidate(1, lines, pause.n - 1, pause.n - 1, "話題", 3, "", c), c)
        first.end = pause.start + 20  # it was stretched into the pause behind it
        added = new_cut([first], picture_candidate(2, pause, pause.start + 45, c, score=3, reason=""), c)
        self.assertLess(added.start - first.end, 19, "it takes the room that is left")
        self.assertGreaterEqual(added.start, first.end)
        self.assertEqual(fit([first, added], first.length + added.length, c), 0)
        self.assertLessEqual(first.end, added.start)

    def test_trims_by_hand_survive_fitting(self):
        lines, c = material()
        pool = without_overlaps([speech_candidate(0, lines, n, n, "話題", 3, "", c) for n in (1, 2, 3, 4, 5)])
        cuts, _ = make_plan(pool, pool, 450, c, lines)
        target = sum(x.length for x in cuts)
        wanted = [{"id": x.id} for x in reversed(cuts)]
        wanted[0].update(start=cuts[-1].start + 3, end=cuts[-1].end)
        changed = update_cuts(cuts, wanted, c)
        self.assertEqual((changed[0].id, changed[0].locked, changed[1].locked), (cuts[-1].id, True, False))
        start, end = changed[0].start, changed[0].end
        self.assertEqual(fit(changed, target, c), 0)
        self.assertEqual((changed[0].start, changed[0].end), (start, end))

    def test_the_screen_sends_the_old_lock_with_a_trim(self):
        lines, c = material()
        pool = without_overlaps([speech_candidate(0, lines, n, n, "話題", 3, "", c) for n in (1, 2, 3, 4, 5)])
        cuts, _ = make_plan(pool, pool, 450, c, lines)
        rows = [{"id": x.id, "start": x.start, "end": x.end, "locked": x.locked, "role": x.role} for x in cuts]
        rows[1]["end"] -= 5
        changed = update_cuts(cuts, rows, c)
        self.assertEqual([x.locked for x in changed][:3], [False, True, False], "a trim by hand is a decision")
        rows = [{"id": x.id, "start": x.start, "end": x.end, "locked": x.locked, "role": x.role} for x in changed]
        rows[1]["locked"] = False
        self.assertFalse(update_cuts(changed, rows, c)[1].locked, "unlocking still works")

    def test_impossible_edits_are_refused(self):
        lines, c = material()
        cuts, _ = make_plan([speech_candidate(1, lines, 1, 1, "話題", 3, "", c)], [], 100, c, lines)
        for row in ({"id": "c9"}, {"id": "c1", "start": 10, "end": 10}, {"id": "c1", "end": c.frames + 1}, {"id": "c1", "start": -1}):
            with self.assertRaises(ValueError, msg=str(row)):
                update_cuts([*cuts], [row], c)

    def test_new_cuts_get_new_ids(self):
        lines, c = material()
        cuts = [new_cut([], speech_candidate(1, lines, 1, 1, "話題", 3, "", c), c)]
        cuts.append(new_cut(cuts, picture_candidate(2, lines[6], lines[6].start, c, score=3, reason=""), c))
        self.assertEqual([x.id for x in cuts], ["c1", "c2"])

    def test_target_follows_both_rates(self):
        source = clip("23.976", 5000, "01:00:00:00")
        self.assertEqual(target_frames(30, Format(Rate.parse(23.976), 1920, 1080), source), 720)
        self.assertEqual(target_frames(30, Format(Rate.parse(25), 1920, 1080), source), 719)


if __name__ == "__main__":
    unittest.main()
