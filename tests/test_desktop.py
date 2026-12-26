import ctypes
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from uncheval import desktop

from .helpers import HomeCase


class OnlyOneTest(HomeCase):
    def held(self, seconds: float) -> None:
        """Another copy of the app, which ends after a while."""
        ready = threading.Event()

        def other() -> None:
            self.other = desktop.OnlyOne()
            self.other.acquire()
            ready.set()
            time.sleep(seconds)
            if sys.platform != "win32":
                self.other._handle.close()

        thread = threading.Thread(target=other)
        thread.start()
        self.addCleanup(thread.join)
        self.assertTrue(ready.wait(5))

    def test_starting_again_while_the_last_window_is_closing(self):
        with mock.patch.object(desktop.OnlyOne, "_show_other", return_value=False):
            self.held(0.4)
            self.assertTrue(desktop.OnlyOne().acquire(patience=5), "the app has to open")

    def test_an_open_window_is_shown_instead_of_a_second_one(self):
        with mock.patch.object(desktop.OnlyOne, "_show_other", return_value=True) as shown:
            self.held(0.4)
            self.assertFalse(desktop.OnlyOne().acquire(patience=5))
        shown.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_the_window_of_a_folder_is_not_taken_for_the_app(self):
        """Explorer calls its window like the folder, here "uncheval"."""
        user = ctypes.windll.user32
        create = lambda title: user.CreateWindowExW(0, "Static", title, 0, 0, 0, 9, 9, None, None, None, None)  # noqa: E731 - never shown
        app = create("UnCheval of a test")
        folders = [create("uncheval of a test") for _ in range(2)]  # the last one made is the first one found
        self.assertTrue(app and all(folders))
        self.assertEqual(desktop._window_called("UnCheval of a test"), app)
        user.DestroyWindow(app)
        self.assertEqual(desktop._window_called("UnCheval of a test"), 0)
        for window in folders:
            user.DestroyWindow(window)

    def test_a_copy_that_hangs_does_not_block_for_ever(self):
        with mock.patch.object(desktop.OnlyOne, "_show_other", return_value=False):
            self.held(1.0)
            self.assertFalse(desktop.OnlyOne().acquire(patience=0.3))


class PlaceTest(HomeCase):
    SCREENS = SimpleNamespace(screens=[SimpleNamespace(x=0, y=0, width=2560, height=1080), SimpleNamespace(x=2560, y=0, width=1920, height=480)])

    def place(self, **saved):
        Path(self.home, "window.json").write_text(json.dumps(saved), encoding="utf-8")
        return desktop._geometry(self.SCREENS)

    def test_the_last_place_is_used_again(self):
        self.assertEqual(self.place(width=1600, height=900, x=100, y=50, maximized=True), {"width": 1600, "height": 900, "x": 100, "y": 50, "maximized": True})

    def test_a_screen_that_is_gone(self):
        found = self.place(width=1600, height=900, x=6000, y=50)
        self.assertNotIn("x", found, "the window would open where nobody sees it")
        self.assertEqual(found["width"], 1600)

    def test_nonsense_is_ignored(self):
        for saved in ({"width": 10, "height": 10, "x": 0, "y": 0}, {"width": "wide"}, {}):
            self.assertEqual(self.place(**saved), {"width": 1480, "height": 920})
        Path(self.home, "window.json").write_text("{", encoding="utf-8")
        self.assertEqual(desktop._geometry(self.SCREENS), {"width": 1480, "height": 920})


class ClosingTest(unittest.TestCase):
    def activity(self, *, building=False, writing=False, busy=False, running=False) -> str:
        backend = object.__new__(desktop.Backend)
        studio = SimpleNamespace(jobs=SimpleNamespace(building=building, busy=busy), api=SimpleNamespace(writing=SimpleNamespace(locked=lambda: writing)), agent=SimpleNamespace(running=running))
        backend.app = SimpleNamespace(state=SimpleNamespace(studio=studio))
        return backend.activity()

    def test_only_asks_when_something_would_be_lost(self):
        self.assertEqual(self.activity(), "")
        self.assertIn("書き込んでいる途中", self.activity(building=True, busy=True))
        self.assertIn("書き込んでいる途中", self.activity(writing=True, running=True))
        self.assertIn("中断します", self.activity(busy=True))
        self.assertIn("会話は残りません", self.activity(running=True))


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class ShortcutTest(HomeCase):
    def test_starts_without_a_console_and_belongs_to_the_window(self):
        from uncheval import shortcut

        path = shortcut.create(Path(self.home))
        self.assertEqual(path.name, "UnCheval.lnk")
        content = path.read_bytes().decode("utf-16-le", errors="ignore") + path.read_bytes()[1:].decode("utf-16-le", errors="ignore")
        for part in ("pythonw.exe", "-m uncheval", "icon.ico", shortcut.APP_ID):
            self.assertIn(part, content)
        self.assertEqual(shortcut.create(Path(self.home)), path, "again, over the old one")


if __name__ == "__main__":
    unittest.main()
