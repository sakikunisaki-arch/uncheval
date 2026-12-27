"""The application window. The interface runs in the system's own web view, not in a browser.

The window does not wait for Resolve or the model. The Python side listens on a free port
of this computer that changes with every launch, and only this window knows the token (see
security.py), so it cannot collide with other local tools.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    from ctypes import wintypes

import uvicorn

from .app import create_app
from .config import data_dir, write_atomic
from .i18n import tr
from .security import new_token
from .shortcut import APP_ID

log = logging.getLogger(__name__)

TITLE = "UnCheval"
BACKGROUND = "#1F1F1F"
WEBVIEW2_PAGE = "https://developer.microsoft.com/microsoft-edge/webview2/"
_FILES = {".csv": "CSV (*.csv)"}


def start_logging() -> Path:
    """A windowed program has no console, so everything goes to a file."""
    folder = data_dir() / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "app.log"
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


class Backend:
    """The local server in its own thread."""

    def __init__(self, port: int = 0) -> None:
        self.token = new_token()
        self.app = create_app(self.token)
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", port))
        self.port = self.socket.getsockname()[1]
        config = uvicorn.Config(self.app, log_config=None, access_log=False, timeout_graceful_shutdown=2)
        self.server = uvicorn.Server(config)
        self.failure = ""
        self._thread = threading.Thread(target=self._run, name="backend", daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    @property
    def studio(self) -> Any:
        return self.app.state.studio

    def _run(self) -> None:
        try:
            # Plain asyncio.run: child processes (the MCP servers) need the default loop on Windows.
            asyncio.run(self.server.serve(sockets=[self.socket]))
        except BaseException as exc:
            log.exception("backend stopped")
            self.failure = f"{type(exc).__name__}: {exc}"

    def start(self, timeout: float = 30) -> bool:
        self._thread.start()
        until = time.monotonic() + timeout
        while time.monotonic() < until and self._thread.is_alive():
            if self.server.started:
                return True
            time.sleep(0.02)
        self.failure = self.failure or tr("内部の処理が時間内に始まりませんでした。")
        return False

    def stop(self) -> None:
        """Ends the server and the MCP processes that it started."""
        self.server.should_exit = True
        self._thread.join(20)

    def activity(self) -> str:
        """What would be interrupted by closing now ('' = nothing)."""
        studio = getattr(self.app.state, "studio", None)
        if studio is None:
            return ""
        if studio.jobs.building or studio.api.writing.locked():
            return tr("Resolve に書き込んでいる途中です。いま閉じると、作りかけのタイムラインが残ることがあります。")
        if studio.jobs.busy:
            return tr("作業を実行中です。いま閉じると中断します（読み取った内容は残ります）。")
        if studio.agent.running:
            return tr("チャットの指示を実行中です。いま閉じると中断し、会話は残りません。")
        return ""


# -- Windows details ---------------------------------------------------------------------------


def _message(text: str, *, question: bool = False, owner: int = 0) -> bool:
    if sys.platform == "win32":
        flags = 0x31 if question else 0x10  # OK/Cancel + warning, or OK + error
        return ctypes.windll.user32.MessageBoxW(owner, text, TITLE, flags | 0x10000) == 1
    print(f"{TITLE}: {text}", file=sys.stderr or sys.__stderr__)
    return True


def _has_webview2() -> bool:
    import winreg

    client = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root, path in ((winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\{client}"), (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\{client}"), (winreg.HKEY_CURRENT_USER, rf"SOFTWARE\{client}")):
        try:
            with winreg.OpenKey(root, path) as key:
                if str(winreg.QueryValueEx(key, "pv")[0]) not in ("", "0.0.0.0"):
                    return True
        except OSError:
            continue
    return False


class OnlyOne:
    """One window per user. A second launch brings the first one to the front."""

    def __init__(self) -> None:
        self._handle: Any = None

    def acquire(self, patience: float = 30) -> bool:
        """False when another window is open. Waits while the last one is still closing."""
        until = time.monotonic() + patience
        while not self._take():
            if self._show_other() or time.monotonic() > until:
                return False
            time.sleep(0.1)
        return True

    def _take(self) -> bool:
        if sys.platform == "win32":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.restype, kernel.WaitForSingleObject.argtypes = wintypes.HANDLE, (wintypes.HANDLE, wintypes.DWORD)
            if self._handle is None:
                # The data folder is part of the name, so that a test copy can run next to the real one.
                self._handle = kernel.CreateMutexW(None, False, f"Local\\UnCheval-{hash_text(str(data_dir()).casefold())}")
            return kernel.WaitForSingleObject(self._handle, 0) in (0, 0x80)  # free, or left by a process that ended
        import fcntl

        if self._handle is None:
            path = data_dir() / "window.lock"
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = path.open("w")
        try:
            fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    @staticmethod
    def _show_other() -> bool:
        if sys.platform != "win32":
            return False
        user = ctypes.windll.user32
        window = _window_called(TITLE)
        if not window:
            return False
        user.ShowWindow(window, 9 if user.IsIconic(window) else 5)
        user.SetForegroundWindow(window)
        return True


def _window_called(title: str) -> int:
    """Windows compares titles without regard to case, and an Explorer window has the name of its folder for a title."""
    user, window = ctypes.windll.user32, 0
    text = ctypes.create_unicode_buffer(len(title) + 2)
    while window := user.FindWindowExW(None, window or None, None, title):
        user.GetWindowTextW(window, text, len(text))
        if text.value == title:
            break
    return window


def hash_text(text: str) -> int:
    value = 5381
    for char in text:
        value = (value * 33 + ord(char)) & 0xFFFFFFFF
    return value


def _dark_frame(window: Any) -> None:
    """Title bar in the colour of the interface, whatever theme Windows uses."""
    if sys.platform != "win32":
        return
    try:
        handle = window.native.Handle.ToInt32()
        red, green, blue = (int(BACKGROUND[i : i + 2], 16) for i in (1, 3, 5))
        for attribute, value in ((20, 1), (35, blue << 16 | green << 8 | red)):  # dark mode, caption colour
            data = ctypes.c_int(value)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, attribute, ctypes.byref(data), 4)
    except Exception:  # only looks are affected
        log.info("could not colour the title bar", exc_info=True)


def _flash(handle: int) -> None:
    """The taskbar button blinks until the window is opened. Nothing happens while it is in front."""

    class Info(ctypes.Structure):
        _fields_ = (("size", wintypes.UINT), ("window", wintypes.HWND), ("flags", wintypes.DWORD), ("count", wintypes.UINT), ("timeout", wintypes.DWORD))

    user = ctypes.windll.user32
    if user.GetForegroundWindow() != handle:
        user.FlashWindowEx(ctypes.byref(Info(ctypes.sizeof(Info), handle, 14, 0, 0)))  # taskbar, until it comes to the front


# -- window ------------------------------------------------------------------------------------


def _geometry(webview: Any) -> dict[str, Any]:
    """Size and place of the last session, if that place still exists."""
    size = {"width": 1480, "height": 920}
    try:
        saved = json.loads((data_dir() / "window.json").read_text(encoding="utf-8"))
        width, height = int(saved["width"]), int(saved["height"])
        if not (1000 <= width <= 8000 and 600 <= height <= 5000):
            return size
        size = {"width": width, "height": height, "maximized": bool(saved.get("maximized"))}
        x, y = int(saved["x"]), int(saved["y"])
        for screen in webview.screens:
            if screen.x <= x + 80 <= screen.x + screen.width - 80 and screen.y - 10 <= y <= screen.y + screen.height - 80:
                return {**size, "x": x, "y": y}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return size


def _remember(window: Any) -> None:
    try:
        maximized = sys.platform == "win32" and bool(ctypes.windll.user32.IsZoomed(window.native.Handle.ToInt32()))
        path = data_dir() / "window.json"
        if maximized and path.exists():  # keep the size to return to
            saved = {**json.loads(path.read_text(encoding="utf-8")), "maximized": True}
        else:
            saved = {"width": window.width, "height": window.height, "x": window.x, "y": window.y, "maximized": maximized}
        write_atomic(path, json.dumps(saved))
    except Exception:
        log.info("could not remember the window size", exc_info=True)


def _save_dialog(webview: Any, window: Any) -> Any:
    def ask(name: str) -> str | None:
        kind = _FILES.get(Path(name).suffix, "")
        found: list[Any] = []

        def show() -> None:
            found.append(window.create_file_dialog(webview.FileDialog.SAVE, save_filename=name, file_types=(kind,) if kind else ()))

        if sys.platform == "win32":  # file dialogs only work in the thread of the window
            from System import Func, Type

            window.native.Invoke(Func[Type](show))
        else:
            show()
        answer = found[0] if found else None
        return answer[0] if isinstance(answer, (tuple, list)) and answer else answer or None

    async def save(name: str, content: bytes) -> str | None:
        path = await asyncio.to_thread(ask, name)
        if not path:
            return None
        try:
            await asyncio.to_thread(Path(path).write_bytes, content)
        except OSError as exc:
            raise ValueError(tr("保存できませんでした: {0}", exc.strerror or exc)) from exc
        return str(path)

    return save


def run_window() -> int:
    only_one = OnlyOne()
    if not only_one.acquire():
        return 0
    log_file = start_logging()
    if sys.platform == "win32":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        if not _has_webview2():
            _message(tr("画面の表示に必要な Microsoft Edge WebView2 ランタイムが見つかりません。\n\n次のページから入手してインストールし、もう一度起動してください。\n{0}", WEBVIEW2_PAGE))
            return 1
    try:
        import webview
    except Exception:
        log.exception("pywebview is missing")
        _message(tr("画面を表示する部品（pywebview）を読み込めませんでした。\nプロジェクトのフォルダーで「uv sync」を実行してください。\n\n記録: {0}", log_file))
        return 1

    backend = Backend()
    if not backend.start():
        _message(tr("起動できませんでした。\n{0}\n\n記録: {1}", backend.failure, log_file))
        return 1

    window = webview.create_window(TITLE, backend.url, min_size=(1100, 680), background_color=BACKGROUND, text_select=True, **_geometry(webview))
    backend.studio.save_dialog = _save_dialog(webview, window)

    def closing() -> bool:
        doing = backend.activity()
        if doing:
            owner = window.native.Handle.ToInt32() if sys.platform == "win32" else 0
            if not _message(tr("{0}\n\n閉じますか？", doing), question=True, owner=owner):
                return False
        _remember(window)
        return True

    def shown() -> None:
        _dark_frame(window)
        if sys.platform == "win32":
            handle = window.native.Handle.ToInt32()
            backend.studio.hub.on_attention = lambda: _flash(handle)

    window.events.closing += closing
    window.events.shown += shown
    icon = Path(__file__).parent / "static" / "icon.ico"
    try:
        webview.start(gui="edgechromium" if sys.platform == "win32" else None, icon=str(icon), localization={"windows.fileFilter.allFiles": tr("すべてのファイル"), "global.cancel": tr("キャンセル")})
    finally:
        backend.stop()
    return 0


def run_without_window(port: int) -> int:
    """For developing the interface: prints an address to open in any browser."""
    logging.basicConfig(level=logging.WARNING)
    backend = Backend(port)
    if not backend.start():
        print(backend.failure, file=sys.stderr)
        return 1
    print(backend.url, flush=True)
    if os.environ.get("UNCHEVAL_URL_FILE"):
        Path(os.environ["UNCHEVAL_URL_FILE"]).write_text(backend.url, encoding="utf-8")
    try:
        while backend._thread.is_alive():
            time.sleep(0.3)
    except KeyboardInterrupt:
        backend.stop()
    return 0
