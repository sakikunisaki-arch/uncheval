import unittest

from uncheval.resolve_api import Clip
from uncheval.timecode import STANDARD_RATES, Format, Rate, day_frames, frames_to_tc, length_label, length_to_frames, parse_resolution, seconds_to_frames, tc_to_frames


class RateTest(unittest.TestCase):
    def test_reads_what_resolve_and_people_write(self):
        cases = {"29.97 DF": "29.97", "23.98": "23.976", 23.976: "23.976", "59.940": "59.94", 25: "25", "119.88": "119.88", "29,97": "29.97", 47.952: "47.952"}
        for value, label in cases.items():
            self.assertEqual(Rate.parse(value).label, label, value)

    def test_odd_rates_are_kept_and_have_a_standard_neighbour(self):
        phone = Rate.parse(29.83)
        self.assertFalse(phone.is_standard)
        self.assertEqual(phone.nearest_standard().label, "29.97")

    def test_rejects_nonsense(self):
        for value in (None, "", "abc", 0, 5000):
            with self.assertRaises(ValueError):
                Rate.parse(value)


class TimecodeTest(unittest.TestCase):
    def test_round_trip_in_every_standard_rate(self):
        for label in STANDARD_RATES:
            rate = Rate.parse(label)
            for drop in {False, rate.supports_drop}:
                for frame in [*range(0, 4000, 7), 17982, 17983, 107892, 215784, rate.nominal * 86000]:
                    text = frames_to_tc(frame, rate, drop)
                    self.assertEqual(tc_to_frames(text, rate, drop), frame, (label, drop, text))

    def test_values_measured_in_resolve(self):
        self.assertEqual(tc_to_frames("01:00:00;00", Rate.parse(29.97)), 107892)
        self.assertEqual(tc_to_frames("01:00:00;00", Rate.parse(59.94)), 215784)
        self.assertEqual(frames_to_tc(1800, Rate.parse(29.97), True), "00:01:00;02")

    def test_a_new_day_starts_at_zero(self):
        for label, drop, last in (("25", False, "23:59:59:24"), ("29.97", True, "23:59:59;29"), ("59.94", True, "23:59:59;59"), ("23.976", False, "23:59:59:23")):
            rate = Rate.parse(label)
            end = tc_to_frames(last, rate, drop)
            self.assertEqual([frames_to_tc(end + n, rate, drop)[:8] for n in (0, 1, 2 * rate.nominal + 1)], ["23:59:59", "00:00:00", "00:00:02"], label)

    def test_rejects_timecode_that_cannot_exist(self):
        with self.assertRaises(ValueError):
            tc_to_frames("00:00:00:25", Rate.parse(25))
        with self.assertRaises(ValueError):
            tc_to_frames("hello", Rate.parse(25))

    def test_programme_length_is_counted_as_editors_do(self):
        self.assertEqual(length_to_frames(30, Rate.parse(29.97), True), 900)
        self.assertEqual(length_to_frames(30, Rate.parse(23.976)), 720)
        self.assertEqual(length_to_frames(60, Rate.parse(29.97), True), 1798)
        self.assertEqual(length_to_frames(1.4, Rate.parse(25)), 35)
        self.assertEqual(seconds_to_frames(1, Rate.parse(59.94)), 60)

    def test_labels(self):
        self.assertEqual(length_label(112, Rate.parse(25)), "4\"12")
        self.assertEqual(length_label(-1612, Rate.parse(25)), "-1'04\"12")
        self.assertEqual(length_label(25 * 3723 + 4, Rate.parse(25)), "1:02'03\"04")


class SourceTimecodeTest(unittest.TestCase):
    """From the timecode of a clip back to its frames, also when the clip runs past midnight."""

    def clip(self, fps, start_tc, frames):
        """Drop-frame if the start is written with a semicolon."""
        return Clip.from_raw({"id": "c", "name": "夜通し.mov", "fps": fps, "frames": frames, "start_tc": start_tc, "resolution": "1920x1080"})

    def test_length_of_a_day(self):
        for label, drop, frames in (("24", False, 2073600), ("23.976", False, 2073600), ("29.97", False, 2592000), ("29.97", True, 2589408), ("59.94", True, 5178816)):
            rate = Rate.parse(label)
            self.assertEqual(day_frames(rate, drop), frames, (label, drop))
            self.assertEqual(tc_to_frames("24:00:00:00", rate, drop), frames, (label, drop))

    def test_before_during_and_after_midnight(self):
        for fps, sep in (("23.976", ":"), ("24", ":"), ("25", ":"), ("29.97", ":"), ("29.97", ";"), ("59.94", ";")):
            with self.subTest(fps=fps, sep=sep):
                second = Rate.parse(fps).nominal
                clip = self.clip(fps, f"23:59:50{sep}00", 90 * second)
                for text, seconds in (("23:59:50", 0), ("23:59:52", 2), ("23:59:59", 9), ("00:00:00", 10), ("00:00:02", 12), ("00:00:45", 55)):
                    self.assertEqual(clip.offset(f"{text}{sep}00"), seconds * second, text)
                self.assertEqual([frame for frame in range(clip.frames + 1) if clip.offset(clip.tc(frame)) != frame], [])

    def test_drop_frame_counts_on_after_midnight(self):
        """No numbers are left out at midnight, and the first ones after it at one minute past."""
        for fps, last, first, frames in (("29.97", "23:59:59;29", "00:01:00;02", 2100), ("59.94", "23:59:59;59", "00:01:00;04", 4200)):
            clip = self.clip(fps, "23:59:50;00", 6000)
            midnight = 10 * clip.rate.nominal
            self.assertEqual([clip.offset(last), clip.offset("00:00:00;00"), clip.offset(first)], [midnight - 1, midnight, frames], fps)
            self.assertEqual(clip.offset(first.replace(";", ":")), frames, "models mix up the two")

    def test_a_clip_that_ends_at_midnight(self):
        for fps, start_tc, frames, end in (("25", "23:59:50:00", 250, "00:00:00:00"), ("29.97", "23:59:50;00", 300, "00:00:00;00")):
            clip = self.clip(fps, start_tc, frames)
            self.assertEqual((clip.tc(clip.frames), clip.offset(end)), (end, frames))

    def test_outside_of_the_clip_is_never_inside(self):
        clip = self.clip("25", "23:59:50:00", 500)
        for text in ("23:59:49:24", "00:00:10:01", "12:00:00:00"):
            self.assertGreater(clip.offset(text), clip.frames, text)

    def test_only_a_time_of_day_is_taken(self):
        for fps, start_tc in (("25", "23:59:50:00"), ("29.97", "23:59:50;00"), ("25", "00:00:00:00")):
            clip = self.clip(fps, start_tc, 500)
            for text in ("-00:00:01:00", "-00:00:00:00", " -00:00:01:00", "24:00:00:00", "24:00:05:00", "47:59:55:00"):
                with self.assertRaisesRegex(ValueError, "24:00:00:00 未満", msg=(fps, text)):
                    clip.offset(text)
            for text in ("", "abc", None, "00:00:00:30"):
                with self.assertRaises(ValueError, msg=(fps, text)):
                    clip.offset(text)

    def test_a_timecode_that_comes_twice_is_refused(self):
        for fps, start_tc, drop in (("25", "10:00:00:00", False), ("29.97", "10:00:00;00", True)):
            day = day_frames(Rate.parse(fps), drop)
            for frames in (day, day + 1000):
                with self.assertRaisesRegex(ValueError, "24時間以上.*行番号.*コマ番号"):
                    self.clip(fps, start_tc, frames).offset(start_tc)
            shorter = self.clip(fps, start_tc, day - 1)
            self.assertEqual([shorter.offset(shorter.tc(frame)) for frame in (0, 1, day - 1)], [0, 1, day - 1])


class FormatTest(unittest.TestCase):
    def test_interlaced_formats_count_fields(self):
        fmt = Format(Rate.parse(29.97), 1920, 1080, True, True)
        self.assertEqual((fmt.count_rate.label, fmt.label), ("59.94", "1920×1080 59.94i DF"))
        self.assertEqual(Format.from_dict(fmt.to_dict()), fmt)

    def test_rejects_impossible_formats(self):
        good = {"fps": "25", "width": 1920, "height": 1080}
        for wrong in ({"fps": "26"}, {"width": 0}, {"height": 1081}, {"fps": "50", "interlaced": True}):
            with self.assertRaises(ValueError, msg=str(wrong)):
                Format.from_dict({**good, **wrong})

    def test_drop_frame_only_where_it_exists(self):
        self.assertFalse(Format.from_dict({"fps": "25", "width": 1920, "height": 1080, "drop": True}).drop)

    def test_resolution(self):
        self.assertEqual(parse_resolution("3840x2160"), (3840, 2160))
        self.assertIsNone(parse_resolution(""))


if __name__ == "__main__":
    unittest.main()
