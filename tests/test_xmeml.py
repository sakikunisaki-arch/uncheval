import math
import unittest
import xml.etree.ElementTree as ET
from fractions import Fraction

from uncheval.jobs import JobError
from uncheval.resolve_api import Clip
from uncheval.timecode import Format, Rate
from uncheval.xmeml import file_url, timeline_xml

from .helpers import INTERVIEW, PROGRAMME, StudioCase


def material(fps="29.97", frames=20000, start_tc="00:59:45;00", tracks=(("mono", [1]), ("mono", [2])), inside=2, linked=None, **more):
    mapping = {str(n): {"type": kind, "channel_idx": numbers, "mute": False} for n, (kind, numbers) in enumerate(tracks, 1)}
    return Clip.from_raw({
        "id": "c", "name": "素材.mxf", "fps": fps, "frames": str(frames), "start_tc": start_tc, "resolution": "1920x1080", "path": r"X:\素材\素材.mxf",
        "audio_channels": str(inside), "audio_mapping": {"embedded_audio_channels": inside, "linked_audio": linked or {}, "track_mapping": mapping}, **more,
    })  # fmt: skip


class Cut:
    def __init__(self, start, end):
        self.start, self.end = start, end


def shape(fps, interlaced=False, drop=False):
    return Format.from_dict({"fps": fps, "width": 1920, "height": 1080, "interlaced": interlaced, "drop": drop})


def written(clip, cuts, fmt, start_tc="01:00:00:00", name="ダイジェスト"):
    return ET.fromstring(timeline_xml(name, clip, cuts, fmt, start_tc, clip.heard).split("<!DOCTYPE xmeml>")[1]).find("sequence")


def numbers(item, *tags):
    return tuple(int(item.findtext(tag)) for tag in tags)


class XmlTest(unittest.TestCase):
    def test_an_interlaced_broadcast_timeline(self):
        cuts = [Cut(1000, 1137), Cut(300, 390)]
        sequence = written(material(), cuts, shape("29.97", True, True), "01:00:00;00", "番組 & <30秒>\x07")
        self.assertEqual(sequence.findtext("name"), "番組 & <30秒>")
        self.assertEqual([sequence.findtext(p) for p in ("duration", "rate/timebase", "rate/ntsc")], ["227", "30", "TRUE"])
        self.assertEqual([sequence.findtext(f"timecode/{p}") for p in ("string", "frame", "displayformat")], ["01:00:00;00", "107892", "DF"])
        self.assertEqual(sequence.findtext("media/video/format/samplecharacteristics/fielddominance"), "upper")
        tracks = sequence.findall("media/video/track") + sequence.findall("media/audio/track")
        for track in tracks:
            self.assertEqual([numbers(i, "start", "end", "in", "out") for i in track.findall("clipitem")], [(0, 137, 1000, 1137), (137, 227, 300, 390)])
        self.assertEqual([t.findtext("outputchannelindex") for t in tracks], [None, "1", "2"])
        self.assertEqual([[i.findtext("sourcetrack/trackindex") for i in t.findall("clipitem")] for t in tracks[1:]], [["1", "1"], ["2", "2"]])

    def test_picture_and_sound_are_linked(self):
        sequence = written(material(), [Cut(0, 50), Cut(100, 150)], shape("29.97"))
        items = {i.get("id"): i for i in sequence.iter("clipitem")}
        self.assertEqual(len(items), 6)
        for item in items.values():
            mates = [link.findtext("linkclipref") for link in item.findall("link")]
            self.assertEqual((len(mates), item.get("id") in mates), (3, True))
            self.assertEqual({items[m].findtext("start") for m in mates}, {item.findtext("start")})

    def test_the_file_is_described_once_and_as_it_is(self):
        sequence = written(material(tracks=(("stereo", [1, 2]),), inside=8, sample_rate="96000"), [Cut(0, 50), Cut(100, 150)], shape("29.97"))
        first, *others = sequence.iter("file")
        self.assertEqual({(f.get("id"), len(f)) for f in others}, {(first.get("id"), 0)})
        self.assertEqual([first.findtext(p) for p in ("name", "pathurl", "duration")], ["素材.mxf", "file:///X:/%E7%B4%A0%E6%9D%90/%E7%B4%A0%E6%9D%90.mxf", "20000"])
        self.assertEqual([first.findtext(f"timecode/{p}") for p in ("string", "displayformat")], ["00:59:45;00", "DF"])
        self.assertEqual([first.findtext(f"media/{p}") for p in ("video/samplecharacteristics/width", "audio/channelcount", "audio/samplecharacteristics/samplerate")], ["1920", "8", "96000"])
        self.assertEqual(len(sequence.findall("media/audio/track")), 2, "only the channels that the clip plays")

    def test_places_of_files(self):
        for path, url in (
            (r"X:\番組 #2\A&B 100%.mxf", "file:///X:/%E7%95%AA%E7%B5%84%20%232/A%26B%20100%25.mxf"),
            (r"\\nas\share\a b.mov", "file://nas/share/a%20b.mov"),
            ("/Volumes/SSD/a b.mov", "file:///Volumes/SSD/a%20b.mov"),
        ):
            self.assertEqual(file_url(path), url)

    def test_sound(self):
        mono, eight = [("mono", [1])], [("mono", [n]) for n in range(1, 9)]
        for tracks, inside, linked, heard, outputs in (
            (mono, 1, None, [1], [None]),
            (eight, 8, None, list(range(1, 9)), ["1", "2"] * 4),
            ([("stereo", [2, 1]), ("mono", [3])], 4, None, [2, 1, 3], ["1", "2", None]),
            ([("stereo", [1, 2]), ("stereo", [3, 4])], 2, {"1": {"channels": 2}}, [1, 2], ["1", "2"]),
            ([], 0, None, [], []),
        ):
            clip = material(tracks=tracks, inside=inside, linked=linked)
            sequence = written(clip, [Cut(0, 50)], shape("29.97"))
            self.assertEqual((clip.heard, [t.findtext("outputchannelindex") for t in sequence.findall("media/audio/track")]), (heard, outputs))
        quiet = material()
        quiet.raw["audio_mapping"]["track_mapping"]["1"]["mute"] = True
        self.assertEqual(quiet.heard, [2])

    def test_no_picture_of_another_shot_between_two_frame_rates(self):
        """What a player shows that takes the frame of the material at the time of each frame of the timeline."""
        cuts = [Cut(1000, 1137), Cut(5003, 5090), Cut(101, 222), Cut(19923, 20000)]
        for source, target, counted_in in (("59.94", "29.97", "source"), ("29.97", "59.94", "source"), ("25", "29.97", "target"), ("50", "59.94", "target"), ("23.976", "29.97", "target"), ("24", "24", "source")):
            clip, fmt = material(source, start_tc="00:00:00:00"), shape(target)
            unit = {"source": clip.rate, "target": fmt.rate}[counted_in]
            at = 0
            for cut, item in zip(cuts, written(clip, cuts, fmt).findall("media/video/track/clipitem"), strict=True):
                self.assertEqual((item.findtext("rate/timebase"), item.findtext("rate/ntsc")), (str(unit.nominal), str(unit.ntsc).upper()))
                start, end, first, last, whole = numbers(item, "start", "end", "in", "out", "duration")
                shown = [math.floor((first / unit.exact + n / fmt.rate.exact) * clip.rate.exact) for n in range(end - start)]
                self.assertTrue(cut.start == shown[0] and shown[-1] < cut.end, (source, target, cut.start, cut.end, shown[0], shown[-1]))
                self.assertGreaterEqual(Fraction(last - first) / unit.exact, Fraction(end - start) / fmt.rate.exact, "no gap at the end")
                self.assertTrue(at == start and last <= whole)
                at = end


class ExportTest(StudioCase):
    async def exported(self, name=PROGRAMME, **changes):
        view = await self.finished_job("digest", name)
        if changes:
            self.jobs.configure(view["id"], changes)
        return view, await self.jobs.export(view["id"], "xml")

    async def test_the_cuts_of_the_plan(self):
        self.studio()
        view, (name, text, note) = await self.exported()
        self.assertEqual((name.endswith(".xml"), note), (True, ""))
        items = ET.fromstring(text.split("<!DOCTYPE xmeml>")[1]).findall("sequence/media/video/track/clipitem")
        self.assertEqual([numbers(i, "in", "out") for i in items], [(c["start"], c["end"]) for c in view["plan"]["cuts"]])
        self.assertEqual((numbers(items[0], "start"), numbers(items[-1], "end")), ((0,), (900,)))
        self.assertIn(file_url(self.source(PROGRAMME).path), text)

    async def test_dropped_parts_are_left_out(self):
        self.studio()
        view = await self.finished_job("sort", INTERVIEW)
        kept = [(b["cut_in"], b["cut_out"]) for b in view["blocks"] if b["stage"] != "drop" and not b["empty"]]
        self.assertLess(len(kept), len(view["blocks"]))
        _, text, _ = await self.jobs.export(view["id"], "xml")
        items = ET.fromstring(text.split("<!DOCTYPE xmeml>")[1]).findall("sequence/media/video/track/clipitem")
        self.assertEqual([numbers(i, "in", "out") for i in items], kept)

    async def test_a_job_from_before_looks_up_its_file(self):
        self.studio()
        view = await self.finished_job("digest")
        raw = self.jobs.get(view["id"])["clip_raw"]
        for key in ("path", "sample_rate"):
            del raw[key]
        self.connection.state = "absent"
        with self.assertRaisesRegex(JobError, "ファイルの場所"):
            await self.jobs.export(view["id"], "xml")
        self.connection.state = "ready"
        await self.jobs.export(view["id"], "xml")
        self.connection.state = "absent"
        self.assertIn(file_url(self.source(PROGRAMME).path), (await self.jobs.export(view["id"], "xml"))[1], "known from now on")

    async def test_what_cannot_be_written(self):
        self.studio()
        with self.assertRaisesRegex(JobError, "fps の素材から"):
            await self.exported(format={"fps": "25", "width": 1920, "height": 1080})
        for path in ("", r"X:\cg\shot_[0001-0240].dpx"):
            self.source(PROGRAMME).path = path
            with self.assertRaisesRegex(JobError, "CSV"):
                await self.exported()
        empty = await self.finished_job("digest", by_hand=True)
        with self.assertRaisesRegex(JobError, "カットがありません"):
            await self.jobs.export(empty["id"], "xml")

    async def test_linked_sound_is_mentioned(self):
        self.studio()
        view = await self.finished_job("digest")
        self.jobs.get(view["id"])["clip_raw"]["audio_mapping"]["linked_audio"] = {"1": {"channels": 2, "path": "X:\\a.wav"}}
        self.assertIn("別の音声ファイル", (await self.jobs.export(view["id"], "xml"))[2])


if __name__ == "__main__":
    unittest.main()
