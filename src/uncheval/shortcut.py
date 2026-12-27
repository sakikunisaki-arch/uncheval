"""Creates the Windows shortcut that starts the app like any other program.

It carries the same application id as the window. That way Windows shows one taskbar button
for both, also when the shortcut is pinned there.
"""

from __future__ import annotations

import ctypes
import sys
import uuid
from pathlib import Path
from typing import Any

from .i18n import tr

NAME = "UnCheval"
APP_ID = "UnCheval.Window"
_SHELL_LINK = "00021401-0000-0000-C000-000000000046"
_ISHELL_LINK = "000214F9-0000-0000-C000-000000000046"
_IPROPERTY_STORE = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"
_IPERSIST_FILE = "0000010B-0000-0000-C000-000000000046"


class _Guid(ctypes.Structure):
    _fields_ = (("data", ctypes.c_byte * 16),)

    def __init__(self, text: str) -> None:
        super().__init__((ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le))


class _Key(ctypes.Structure):
    _fields_ = (("group", _Guid), ("number", ctypes.c_ulong))


class _Text(ctypes.Structure):
    """PROPVARIANT that holds a string."""

    _fields_ = (("kind", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3), ("text", ctypes.c_wchar_p), ("rest", ctypes.c_void_p))


class _Interface:
    """A COM pointer. Methods are called by their position in the interface."""

    def __init__(self, pointer: ctypes.c_void_p) -> None:
        self.pointer = pointer

    def call(self, position: int, *arguments: Any) -> None:
        table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        method = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *(type(a) for a in arguments))(table[position])
        method(self.pointer, *arguments)  # raises OSError when Windows reports a failure

    def other(self, name: str) -> _Interface:
        found = ctypes.c_void_p()
        self.call(0, ctypes.pointer(_Guid(name)), ctypes.pointer(found))
        return _Interface(found)


def create(folder: Path) -> Path:
    """Write the shortcut into the folder, replacing an older one."""
    text, number = ctypes.c_wchar_p, ctypes.c_int
    ole = ctypes.windll.ole32
    ole.CoInitialize(None)
    pointer = ctypes.c_void_p()
    ctypes.oledll.ole32.CoCreateInstance(ctypes.byref(_Guid(_SHELL_LINK)), None, 1, ctypes.byref(_Guid(_ISHELL_LINK)), ctypes.byref(pointer))
    link = _Interface(pointer)
    link.call(20, text(str(Path(sys.executable).with_name("pythonw.exe"))))  # SetPath
    link.call(11, text("-m uncheval"))  # SetArguments
    link.call(9, text(str(folder.resolve())))  # SetWorkingDirectory
    link.call(7, text(tr("DaVinci Resolve の編集をローカル LLM と進める")))  # SetDescription
    link.call(17, text(str(Path(__file__).parent / "static" / "icon.ico")), number(0))  # SetIconLocation
    store = link.other(_IPROPERTY_STORE)
    app_id = _Key(_Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5)
    store.call(6, ctypes.pointer(app_id), ctypes.pointer(_Text(31, text=APP_ID)))  # SetValue
    store.call(7)  # Commit
    path = folder.resolve() / f"{NAME}.lnk"
    link.other(_IPERSIST_FILE).call(6, text(str(path)), number(1))  # Save
    return path
