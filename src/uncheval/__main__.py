"""Starts the application window."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import language_of_settings
from .i18n import set_language, tr


def _failed(text: str) -> int:
    """The app is started without a console. Without this message it would simply not appear."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "UnCheval", 0x10010)
    else:
        print(text, file=sys.stderr)
    return 1


def main() -> int:
    set_language(language_of_settings())
    parser = argparse.ArgumentParser(prog="uncheval", description=tr("DaVinci Resolve の編集をローカル LLM と進めるアプリ"))
    parser.add_argument("--shortcut", nargs="?", const=".", metavar="FOLDER", help=tr("Windows 用: 起動用のショートカットを作る"))
    parser.add_argument("--serve", type=int, metavar="PORT", help=tr("開発用: ウィンドウを出さず、画面を開くためのアドレスを表示する（0 で空きポート）"))
    args = parser.parse_args()
    if args.shortcut is not None:
        from .shortcut import create

        create(Path(args.shortcut))
        return 0
    try:
        from . import desktop

        return desktop.run_window() if args.serve is None else desktop.run_without_window(args.serve)
    except Exception as exc:
        logging.getLogger(__name__).exception("the app ended with an error")
        return _failed(tr("続けられない問題が起きました。\n{0}: {1}\n\n起動しないときは、start_win.bat（macOS は start_mac.command）を実行すると、必要な部品を確かめて入れ直します。", type(exc).__name__, exc))


if __name__ == "__main__":
    sys.exit(main())
