import unittest

from resolve_ai_studio.resolve_api import Clip
from resolve_ai_studio.transcript import build_lines, line_for_model, lines_without_transcript, longest_silences


def clip(fps="25", frames=5000, start="10:00:00:00", fields=False, drop=False):
    return Clip.from_raw({"id": "c", "name": "n", "fps": fps, "frames": frames, "start_tc": start, "resolution": "1920x1080", "counts_fields": fields, "drop": "1" if drop else "0"})


def segment(start, end, text, speaker="A", words=None):
    return [start, end, speaker, text, words or []]


class LinesTest(unittest.TestCase):
    def assertCovers(self, lines, c):
        self.assertEqual((lines[0].cell_start, lines[-1].cell_end), (0, c.frames))
        for a, b in zip(lines, lines[1:], strict=False):
            self.assertEqual(a.cell_end, b.cell_start)
            self.assertLessEqual(a.end, b.start)

    def test_speech_and_silence_cover_the_whole_clip(self):
        c = clip(frames=500)
        lines = build_lines(c, [segment("10:00:02:00", "10:00:04:00", "こんにちは。"), segment("10:00:10:00", "10:00:12:00", "始めましょう。", "B")])
        self.assertEqual([x.kind for x in lines], ["silence", "speech", "silence", "speech", "silence"])
        self.assertEqual((lines[1].start, lines[1].end), (50, 100))
        self.assertCovers(lines, c)

    def test_interlaced_clips_report_words_in_fields(self):
        c = clip("29.97", 3000, "00:59:45;00", fields=True, drop=True)
        # Two seconds in: frame 60 of the picture, 120 in the unit of the transcript.
        lines = build_lines(c, [segment("00:59:47;00", "00:59:48;30", "灯台です。")])
        self.assertEqual((lines[1].start, lines[1].end), (60, 105))

    def test_a_word_stretched_over_silence_is_shortened(self):
        c = clip()
        words = [["10:00:01:00", "10:00:01:10", "そして"], ["10:00:01:10", "10:00:25:00", "春"]]
        lines = build_lines(c, [segment("10:00:01:00", "10:00:25:00", "そして春", words=words)])
        self.assertLess(lines[0].end if lines[0].kind == "speech" else lines[1].end, 100)

    def test_overlapping_speakers_do_not_share_frames(self):
        c = clip()
        lines = build_lines(c, [segment("10:00:01:00", "10:00:05:00", "長い話をしています。"), segment("10:00:03:00", "10:00:07:00", "そうですね、はい。", "B")])
        self.assertCovers(lines, c)

    def test_long_speech_is_split_at_a_pause(self):
        c = clip()
        words = [[f"10:00:{s:02d}:00", f"10:00:{s:02d}:20", f"語{s}"] for s in range(1, 20)]
        lines = [x for x in build_lines(c, [segment("10:00:01:00", "10:00:20:00", "", words=words)]) if x.kind == "speech"]
        self.assertGreater(len(lines), 2)
        self.assertLessEqual(max(x.end - x.start for x in lines), 7 * 25)

    def test_recognition_errors_are_marked(self):
        c = clip()
        lines = build_lines(c, [segment("10:00:01:00", "10:00:03:00", "※※※※※※"), segment("10:00:05:00", "10:00:07:00", "あああああああああああ"), segment("10:00:09:00", "10:00:12:00", "普通の話です。")])
        self.assertEqual([bool(x.unreliable) for x in lines if x.kind == "speech"], [True, True, False])
        self.assertIn("聞き取り不確か", line_for_model(next(x for x in lines if x.unreliable), c))

    def test_retakes_are_linked(self):
        c = clip()
        lines = build_lines(c, [segment("10:00:01:00", "10:00:04:00", "私がこの仕事を始めたのは、三十年前の、あ。"), segment("10:00:06:00", "10:00:09:00", "私がこの仕事を始めたのは、三十年前の春でした。")])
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
        lines = build_lines(c, [segment("10:00:01:00", "10:00:04:00", "ここから三十秒、映像だけ。"), segment("10:00:37:00", "10:00:39:00", "戻りました。")])
        self.assertCovers(lines, c)
        self.assertEqual([x.end - x.start for x in lines if x.kind == "silence"][:4], [206, 206, 206, 207])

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

    def test_a_clip_that_passes_midnight(self):
        c = clip(start="23:59:58:00", frames=500)
        lines = build_lines(c, [segment("00:00:02:00", "00:00:04:00", "日付が変わりました。")])
        self.assertEqual(next(x for x in lines if x.kind == "speech").start, 100)


if __name__ == "__main__":
    unittest.main()
