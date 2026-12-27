import asyncio
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from uncheval import hearing, hearing_worker
from uncheval.hearing import Hearing, HearingError

from .helpers import INTERVIEW, PROGRAMME, HomeCase, StudioCase

PROCESS = Path(__file__).with_name("fakes") / "hearing_process.py"


def alive(pid):
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        code = ctypes.c_ulong()
        found = bool(handle) and ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
        return bool(found)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class ProcessTest(HomeCase, unittest.IsolatedAsyncioTestCase):
    """With a real process that behaves like the worker."""

    def setUp(self):
        super().setUp()
        self.hearing, self.seen = Hearing(), []
        for name, value in (("problem", lambda: ""), ("_command", lambda: [sys.executable, str(PROCESS)])):
            patch = mock.patch.object(self.hearing, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def file(self, name):
        path = Path(self.home, name)
        path.write_text("x", encoding="ascii")
        return str(path)

    def progress(self, share, text):
        self.seen.append((share, text))

    async def test_what_is_heard_and_how_it_goes(self):
        heard = await self.hearing.listen(self.file("a.mov"), self.progress)
        self.assertEqual((heard.seconds, heard.segments), (10.0, [[1.0, 2.0, "灯台です。", [[1.0, 2.0, "灯台です。"]]]]))
        self.assertEqual(self.seen, [(0.0, "Reading the sound"), (0.0, "Loading Whisper (GPU)"), (0.0, "Reading the sound (50%)"), (0.5, "Transcribing 0:05 of 0:10 (GPU)")])

    async def test_the_same_file_is_listened_to_once(self):
        path = self.file("a.mov")
        self.assertIsNone(self.hearing.known(path))
        first = await self.hearing.listen(path)
        with mock.patch.object(self.hearing, "_transcribe", side_effect=AssertionError):
            self.assertIs(await self.hearing.listen(path), first)
            self.assertFalse(self.hearing.folder.exists(), "only for as long as the app is open")
            await self.hearing.listen(path, keep=True)
            self.assertEqual((await Hearing().listen(path)).segments, first.segments, "also after the app was closed")
        self.hearing.forget(first.key)
        self.assertEqual((self.hearing.known(path), list(self.hearing.folder.iterdir())), (None, []))

    async def test_a_file_that_was_written_again_is_another_one(self):
        path = self.file("a.mov")
        before = (await self.hearing.listen(path, keep=True)).key
        Path(path).write_text("longer", encoding="ascii")
        self.assertIsNone(self.hearing.known(path))
        self.assertNotEqual((await self.hearing.listen(path)).key, before)

    async def test_a_damaged_result_is_made_again(self):
        path = self.file("a.mov")
        heard = await self.hearing.listen(path, keep=True)
        self.hearing._file(heard.key).write_text("{", encoding="ascii")
        self.assertIsNone(Hearing().known(path))

    async def test_a_card_that_ends_the_process(self):
        with self.assertLogs("uncheval.hearing", "WARNING"):
            heard = await self.hearing.listen(self.file("crash.mov"), self.progress)
        self.assertEqual(len(heard.segments), 1)
        self.assertIn("(CPU)", self.seen[-1][1])

    async def test_what_goes_wrong_is_said(self):
        for name, words in (("dies_no_card.mov", "途中で終わりました"), ("dies.mov", "途中で終わりました"), ("refused.mov", "開けません。")):
            with self.assertRaisesRegex(HearingError, words), self.assertLogs("uncheval.hearing") if "dies" in name else mock.MagicMock():
                await self.hearing.listen(self.file(name))
        for path, words in (("", "ひとつのファイル"), (str(Path(self.home, "gone.mov")), "見つかりません")):
            with self.assertRaisesRegex(HearingError, words):
                await self.hearing.listen(path)
        self.assertEqual(len((await self.hearing.listen(self.file("a.mov"))).segments), 1, "and the next one is heard again")

    async def test_stopping_ends_the_process(self):
        path = self.file("endless.mov")
        task = asyncio.create_task(self.hearing.listen(path, self.progress))
        while not any("Transcribing" in text for _, text in self.seen):
            await asyncio.sleep(0.02)
        pid = int(Path(path).read_text(encoding="ascii"))
        self.assertTrue(alive(pid))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(alive(pid))
        self.assertFalse(self.hearing._one.locked())


class PartsTest(HomeCase):
    def test_what_is_missing_is_said(self):
        hub = Path(self.home, "hub")
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(hub)}), mock.patch("importlib.util.find_spec") as found:
            found.return_value = None
            self.assertEqual(Hearing().problem(), hearing.NO_PARTS)
            found.return_value = object()
            self.assertEqual(Hearing().problem(), hearing.NO_MODEL)
            folder = hub / "models--Systran--faster-whisper-large-v3" / "snapshots" / "1"
            folder.mkdir(parents=True)
            (folder / "model.bin").touch()
            self.assertEqual(Hearing().problem(), hearing.NO_MODEL, "half a download")
            (folder / "tokenizer.json").touch()
            self.assertEqual((Hearing().problem(), hearing.model_folder()), ("", folder))

    def test_the_parts_load(self):
        """faster-whisper does not name every part it needs, so that they are installed says too little."""
        done = subprocess.run([sys.executable, "-I", "-c", "import faster_whisper, av"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_worker_notices_the_end_of_the_app(self):
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as app:
            watch = threading.Thread(target=hearing_worker.wait_for_the_end_of, args=(app.pid,), daemon=True)
            watch.start()
            time.sleep(0.3)
            self.assertTrue(watch.is_alive())
            app.communicate(b"\n")
            watch.join(5)
            self.assertFalse(watch.is_alive())

    def test_which_channels_belong_together(self):
        for counts, groups in (
            ([], []),
            ([1], [[(0, [0])]]),
            ([2], [[(0, [0, 1])]]),
            ([1, 1], [[(0, [0]), (1, [0])]]),
            ([1, 1, 1, 1], [[(0, [0]), (1, [0])], [(2, [0]), (3, [0])]]),
            ([2, 2], [[(0, [0, 1])], [(1, [0, 1])]]),
            ([4], [[(0, [0, 1])], [(0, [2, 3])]]),
            ([6], [[(0, [0, 1, 2])], [(0, [3, 4, 5])]]),
        ):
            self.assertEqual(hearing_worker.channel_groups(counts), groups, counts)


class InJobsTest(StudioCase):
    async def test_two_jobs_listen_once_and_the_last_one_takes_it_along(self):
        self.studio()
        first, second = [await self.finished_job(kind, by_hand=True) for kind in ("digest", "sort")]
        kept = self.hearing.folder
        self.assertEqual((first["heard"], second["heard"], len(self.hearing.asked), len(list(kept.iterdir()))), (True, True, 1, 1))
        await self.jobs.delete(first["id"])
        self.assertEqual(len(list(kept.iterdir())), 1, "the other one still rests on it")
        await self.jobs.delete(second["id"])
        self.assertEqual(list(kept.iterdir()), [], "what is said in the material does not stay behind")

    async def test_when_nothing_can_be_written_down_the_pictures_are_left(self):
        self.studio()
        self.hearing.trouble = hearing.NO_PARTS
        view = await self.finished_job("digest")
        self.assertEqual((view["error"], view["heard"], {c["kind"] for c in view["plan"]["cuts"]}), (None, False, {"picture"}))
        self.assertEqual([w for w in view["warnings"] if "文字起こし" in w], [f"文字起こしを使っていません。{hearing.NO_PARTS}"])
        self.hearing.trouble = ""
        self.jobs.start(view["id"], by_hand=True)
        await self.jobs._tasks[view["id"]]
        self.assertTrue(self.jobs.view(view["id"])["heard"], "tried again the next time")

    async def test_a_part_of_a_file_is_not_given_the_words_of_the_whole(self):
        self.studio()
        with mock.patch.object(self.hearing, "_transcribe", mock.AsyncMock(return_value={"seconds": 900.0, "segments": [[1, 2, "別の所の話です。", []]]})):
            view = await self.finished_job("digest", INTERVIEW)
            clip = view["clip"]["id"]
            read = await self.agent.studio.call("studio_read_transcript", {"clip_id": clip})
        self.assertEqual((view["heard"], read.ok), (False, False))
        self.assertTrue(any("時刻を合わせられません" in w for w in view["warnings"]), view["warnings"])

    async def test_the_chat_looks_without_listening_but_uses_what_is_there(self):
        self.studio()
        clip = {"clip_id": (await self.clip(PROGRAMME)).id}
        self.assertTrue((await self.agent.studio.call("studio_look", {**clip, "lines": [1]})).ok)
        self.assertEqual(self.hearing.asked, [], "looking at a picture must not take minutes")
        await self.finished_job("digest", by_hand=True)
        read = await self.agent.studio.call("studio_read_transcript", clip)
        self.assertEqual((read.ok, len(self.hearing.asked)), (True, 1))

    async def test_the_chat_says_why_there_are_no_words(self):
        self.studio()
        self.hearing.trouble = hearing.NO_MODEL
        read = await self.agent.studio.call("studio_read_transcript", {"clip_id": (await self.clip()).id})
        self.assertFalse(read.ok)
        self.assertRegex(read.error, r"large-v3）が、このパソコンにありません）。studio_look")


if __name__ == "__main__":
    unittest.main()
