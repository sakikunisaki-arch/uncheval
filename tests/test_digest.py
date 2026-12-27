import random
import unittest

from uncheval.digest import cover, default_cut_count, fit, holders, make_plan, new_cut, outline_for_model, picture_candidate, read_order, read_outline, read_picks, quiet_near, shortlist, simple_order, speech_candidate, target_frames, update_cuts, without_overlaps
from uncheval.timecode import Format, Rate
from uncheval.transcript import Line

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
        answer = {"picks": [{"from": 3, "to": 2, "role": "導入", "score": 9, "reason": "あ" * 200}, {"from": 500, "to": 501}, {"from": "a"}, "junk", {"from": 7, "to": 7}]}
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

    def test_an_outline_needs_a_summary_and_parts(self):
        parts = [{"role": "変な役", "tells": " 島の灯台 "}, {"role": "締め"}, "junk", {"role": "締め", "tells": "余韻"}, {"role": "締め", "tells": "多すぎる"}]
        found = read_outline({"summary": "話", "theme": "主題", "parts": parts}, 2)
        self.assertEqual(found["parts"], [{"role": "話題", "tells": "島の灯台", "shows": ""}, {"role": "締め", "tells": "多すぎる", "shows": ""}], "the ending stays")
        self.assertIn("2. 締め: 多すぎる", outline_for_model(found))
        for bad in (None, [], "話", {"summary": "話"}, {"summary": "", "parts": parts}, {"summary": "話", "parts": "x"}):
            self.assertIsNone(read_outline(bad, 5), bad)
        self.assertEqual(outline_for_model(None), "")

    def test_parts_that_do_not_exist_are_not_kept(self):
        lines, c = material()
        answer = {"picks": [{"from": n, "to": n, "score": 3, "reason": "", "part": part} for n, part in ((1, 2), (2, 3), (3, -1))]}
        self.assertEqual([p.told for p in read_picks(answer, lines, 1, 10, c, 1, 2)], [[2], [], []])

    def test_no_part_of_the_outline_is_lost_to_stronger_words(self):
        lines, c = material()
        pool = [speech_candidate(n, lines, n, n, "話題", 5, "", c) for n in (1, 2, 3, 4, 5, 6)]
        weak = speech_candidate(8, lines, 8, 8, "締め", 1, "", c)
        weak.told = [2]
        pool[0].told, pool[1].told, pool[2].told = [1], [1], [1]
        self.assertEqual([x.n for x in shortlist([*pool, weak], 5)], [1, 2, 8, 3, 4])

    def test_every_scene_of_the_summary_gets_a_part(self):
        """The summary promised a slow motion shot, and no part of the outline asked for it."""
        def outline(most, *scenes, numbers=(0, 1, 0, 0)):
            parts = [{"role": "話題", "tells": f"話{n}", "shows": f"画{n}", "scene": scene} for n, scene in enumerate(numbers, 1)]
            return [p["tells"] for p in read_outline({"summary": "話", "theme": "", "scenes": list(scenes), "parts": parts}, most)["parts"]]

        self.assertEqual(outline(7, "走る馬", "スローの馬"), ["話1", "話2", "話3", "スローの馬", "話4"])
        self.assertEqual(outline(4, "走る馬", "スローの馬"), ["話1", "話2", "スローの馬", "話4"], "in place of one without a scene")
        self.assertEqual(outline(4, "a", "b", "c", "d", numbers=(0, 1, 2, 0)), ["話1", "話2", "話3", "話4"], "there is no room left")
        self.assertEqual(outline(7, "話2", "画3", "", numbers=(0, 0, 0, 0)), ["話1", "話2", "話3", "話4"], "it has a part already")
        self.assertIn("（画: 画1）", outline_for_model(read_outline({"summary": "話", "parts": [{"tells": "話1", "shows": "画1"}]}, 3)))

    def test_every_part_of_the_outline_gets_a_cut(self):
        lines, c = material()
        pool = [speech_candidate(i, lines, n, n, "話題", score, "", c) for i, (n, score) in enumerate(((1, 5), (3, 5), (9, 5), (12, 2), (20, 5)), 1)]
        opening, one, two, scene, closing = pool
        opening.told, scene.told, closing.told = [1], [2], [3]
        fitting = holders(pool, c)
        self.assertEqual(cover([opening, one, closing], pool, fitting, 7), [opening, scene, one, closing])
        self.assertEqual(cover([opening, one, closing], pool, fitting, 3), [opening, scene, closing], "in place of one that no part needs")
        self.assertEqual(cover([one, two], pool, {}, 1), [one, two], "without an outline the order is that of the model")
        cuts, _ = make_plan([opening, one, two, closing], pool, sum(x.end - x.start for x in (opening, scene, closing)) + 40, c, lines, 4)
        self.assertEqual({p for cut in cuts for p in cut.parts}, {1, 2, 3}, "what is too much is not what the outline needs")

    def test_a_picture_belongs_to_the_words_beside_it(self):
        """Horses are everywhere in a programme about horses. The slow motion is where it is spoken of."""
        lines, c = material(80)
        words = speech_candidate(1, lines, 40, 40, "話題", 3, "", c)
        words.told = [2]
        beside, elsewhere = picture_candidate(2, lines[41], lines[41].start + 9, c, score=2, reason=""), picture_candidate(3, lines[6], lines[6].start + 9, c, score=5, reason="")
        beside.shown = elsewhere.shown = [2]
        self.assertEqual(set(holders([words, beside, elsewhere], c)[2]), {2})
        self.assertEqual(set(holders([words, elsewhere], c)[2]), {1, 3}, "nothing is shown at that place")
        words.shown = [2]
        fitting = holders([words, beside, elsewhere], c)[2]
        self.assertEqual(max(fitting, key=fitting.get), 1, "words and picture together are the best")
        words.shown = []
        self.assertEqual([x.n for x in quiet_near([words], [x for x in lines if x.kind == "silence"], 9, c)], [42], "not those further away")

    def test_a_shorter_cut_before_a_part_is_lost(self):
        lines, c = material()
        long = sorted((speech_candidate(n, lines, n, n, "話題", 4, "", c) for n in range(1, 30) if n % 7), key=lambda x: x.start - x.end)[:4]
        for n, x in enumerate(long, 1):
            x.n, x.told, x.shown = n, [n], [n]
        short = picture_candidate(5, lines[long[1].line_from], lines[long[1].line_from].start, c, score=2, reason="")
        short.shown = [2]
        target = sum(x.end - x.start for x in long) - 30
        cuts, notes = make_plan(long, [*long, short], target, c, lines, 4)
        self.assertEqual({p for cut in cuts for p in cut.parts}, {1, 2, 3, 4})
        self.assertEqual([cut.kind for cut in cuts].count("picture"), 1, notes)

    def test_overlapping_candidates_tell_what_both_told(self):
        lines, c = material()
        a, b = speech_candidate(1, lines, 1, 3, "話題", 5, "", c), speech_candidate(2, lines, 2, 2, "話題", 3, "", c)
        a.told, b.told = [1], [2]
        self.assertEqual([x.told for x in without_overlaps([a, b])], [[1, 2]])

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
