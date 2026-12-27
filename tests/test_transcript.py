import unittest

from uncheval.resolve_api import Clip
from uncheval.timecode import read_tc
from uncheval.transcript import Line, build_lines, line_for_chat, line_for_model, lines_without_transcript, longest_silences


def clip(fps="25", frames=5000, start="10:00:00:00", fields=False, drop=False):
    return Clip.from_raw({"id": "c", "name": "n", "fps": fps, "frames": frames, "start_tc": start, "resolution": "1920x1080", "counts_fields": fields, "drop": "1" if drop else "0"})


def segment(start, end, text, words=None):
    """In seconds from the first picture. Lines end 0.15 seconds (4 frames at 25 fps) after the last word."""
    return [start, end, text, words or []]


class LinesTest(unittest.TestCase):
    def assertCovers(self, lines, c):
        self.assertEqual((lines[0].cell_start, lines[-1].cell_end), (0, c.frames))
        for a, b in zip(lines, lines[1:], strict=False):
            self.assertEqual(a.cell_end, b.cell_start)
            self.assertLessEqual(a.end, b.start)

    def test_speech_and_silence_cover_the_whole_clip(self):
        c = clip(frames=500)
        lines = build_lines(c, [segment(2, 4, "こんにちは。"), segment(10, 12, "始めましょう。")])
        self.assertEqual([x.kind for x in lines], ["silence", "speech", "silence", "speech", "silence"])
        self.assertEqual((lines[1].start, lines[1].end), (50, 104))
        self.assertCovers(lines, c)

    def test_seconds_become_frames_of_the_clip(self):
        for fps, first, last in (("29.97", 60, 105), ("23.976", 48, 85), ("59.94", 120, 210), ("50", 100, 176)):
            c = clip(fps, 3000)
            line = build_lines(c, [segment(2.003, 3.35, "灯台です。")])[1]
            self.assertEqual((line.start, line.end), (first, last), fps)

    def test_a_line_lasts_a_little_longer_than_its_last_word(self):
        c = clip(frames=150)
        lines = [x for x in build_lines(c, [segment(1, 3, "続きます。"), segment(3.04, 4.5, "すぐ次です。"), segment(5, 5.96, "終わりです。")]) if x.kind == "speech"]
        self.assertEqual([(x.start, x.end) for x in lines], [(25, 76), (76, 117), (125, 150)], "but not into the next one, nor over the end")
        self.assertCovers(build_lines(c, [segment(1, 3, "続きます。"), segment(3.04, 4.5, "すぐ次です。")]), c)

    def test_a_word_stretched_over_silence_is_shortened(self):
        c = clip()
        words = [[1, 1.4, "そして"], [1.4, 25, "春"]]
        lines = build_lines(c, [segment(1, 25, "そして春", words=words)])
        self.assertLess(lines[0].end if lines[0].kind == "speech" else lines[1].end, 100)

    def test_overlapping_speakers_do_not_share_frames(self):
        c = clip()
        lines = build_lines(c, [segment(1, 5, "長い話をしています。"), segment(3, 7, "そうですね、はい。")])
        self.assertCovers(lines, c)

    def test_long_speech_is_split_at_a_pause(self):
        c = clip()
        words = [[s, s + 0.8, f"語{s}"] for s in range(1, 20)]
        lines = [x for x in build_lines(c, [segment(1, 20, "", words=words)]) if x.kind == "speech"]
        self.assertGreater(len(lines), 2)
        self.assertLessEqual(max(x.end - x.start for x in lines), 7 * 25)

    def test_recognition_errors_are_marked(self):
        c = clip()
        lines = build_lines(c, [segment(1, 3, "※※※※※※"), segment(5, 7, "あああああああああああ"), segment(9, 12, "普通の話です。")])
        self.assertEqual([bool(x.unreliable) for x in lines if x.kind == "speech"], [True, True, False])
        self.assertIn("聞き取り不確か", line_for_model(next(x for x in lines if x.unreliable), c))

    def test_retakes_are_linked(self):
        c = clip()
        lines = build_lines(c, [segment(1, 4, "私がこの仕事を始めたのは、三十年前の、あ。"), segment(6, 9, "私がこの仕事を始めたのは、三十年前の春でした。")])
        speech = [x for x in lines if x.kind == "speech"]
        self.assertEqual(speech[0].similar_to, speech[1].n)

    def test_without_a_transcript_there_are_even_steps(self):
        for seconds, longest in ((49, 5), (600, 5), (3600, 10)):
            c = clip(frames=seconds * 25 + 9)
            lines = lines_without_transcript(c)
            self.assertCovers(lines, c)
            self.assertLessEqual(max(x.end - x.start for x in lines), longest * 25)

    def test_a_long_silence_becomes_several_lines(self):
        c = clip(frames=2000)
        lines = build_lines(c, [segment(1, 4, "ここから三十秒、映像だけ。"), segment(37, 39, "戻りました。")])
        self.assertCovers(lines, c)
        self.assertEqual([x.end - x.start for x in lines if x.kind == "silence"][:4], [205, 205, 205, 206])

    def test_which_silences_are_looked_at_first(self):
        c = clip(frames=60 * 60 * 25)
        lines = lines_without_transcript(c)
        chosen = longest_silences(lines, 24, c)
        self.assertEqual(len({x.n for x in chosen}), 24)
        self.assertLess(chosen[0].start, c.frames * 0.05)
        self.assertGreater(chosen[-1].end, c.frames * 0.95, "the end of the clip counts as much as its beginning")
        lines[7].end += 500
        self.assertIn(lines[7], longest_silences(lines, 3, c))
        self.assertEqual(longest_silences(lines[:3], 24, c), lines[:3])


class ChatTimesTest(unittest.TestCase):
    """The chat cuts by the times that it reads, so they have to lead back to the very same frames."""

    def test_the_times_are_those_of_the_source_to_the_frame(self):
        c = clip("24", start="01:00:00:00")
        line = next(x for x in build_lines(c, [segment(21.9, 24.2, "灯台です。")]) if x.kind == "speech")
        self.assertEqual((line.start, line.end), (525, 585))
        self.assertEqual(line_for_chat(line, c), "4|01:00:21:21|01:00:24:09|2.5秒|灯台です。")
        self.assertEqual(line_for_model(line, c), "4|0:21|2.5秒|灯台です。", "jobs answer in line numbers and stay as short as they were")

    def test_they_lead_back_to_the_same_frames(self):
        for fps, start, drop in (
            ("24", "00:00:00:00", False), ("24", "10:00:00:00", False), ("23.976", "10:14:03:12", False), ("25", "09:00:00:00", False),
            ("29.97", "00:59:45;00", True), ("29.97", "00:59:45:00", False), ("59.94", "01:59:58;04", True), ("119.88", "10:00:00;00", True), ("17.5", "00:00:00:00", False),
        ):  # fmt: skip
            c = clip(fps, 200_000, start, drop=drop)
            second = c.rate.nominal
            spans = [(0, 1), (second - 1, second + 1), (22 * second - 1, 22 * second + 1), (60 * second - 1, 60 * second + 3), (100_000, 100_037), (c.frames - 1, c.frames)]
            for a, b in spans:
                with self.subTest(fps=fps, start=start, drop=drop, span=(a, b)):
                    _, first, last, *_ = line_for_chat(Line(1, a, b, "x"), c).split("|")
                    self.assertEqual(tuple(read_tc(tc, c.rate, c.drop) - c.start_frame for tc in (first, last)), (a, b))

    def test_speech_over_the_edge_of_a_second(self):
        c = clip("24", start="00:00:00:00")
        self.assertTrue(line_for_chat(Line(7, 527, 529, "はい"), c).startswith("7|00:00:21:23|00:00:22:01|"))

    def test_times_that_are_not_known_are_called_so(self):
        line = Line(3, 525, 585, "灯台です。")
        for start in ("", None, "abc"):
            c = clip("24", start=start)
            self.assertEqual((c.tc_known, line_for_chat(line, c)), (False, "3|不明|不明|2.5秒|灯台です。"), start)
        lost = Clip.of({"id": "c", "name": "n", "start_tc": "10:00:00:00"})
        self.assertEqual((lost.start_known, lost.tc_known), (True, False), "nothing is known without a frame rate")


if __name__ == "__main__":
    unittest.main()
