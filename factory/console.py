"""Dependency-free semantic styling for terminal rows."""
from __future__ import annotations

import ctypes
import os
import sys
from typing import Literal, TextIO

Role = Literal["info", "stage", "success", "warning", "error", "tool", "assistant", "muted"]
LogLevel = Literal["info", "stage", "success", "warning", "error"]

_PREFIX = {
    "info": "\x1b[34m",
    "stage": "\x1b[1;36m",
    "success": "\x1b[32m",
    "warning": "\x1b[33m",
    "error": "\x1b[1;31m",
    "tool": "\x1b[35m",
    "assistant": "\x1b[36m",
    "muted": "\x1b[2m",
}


def use_color(*, is_tty: bool, no_color: bool, term_dumb: bool, ansi_capable: bool) -> bool:
    return is_tty and not no_color and not term_dumb and ansi_capable


def _enable_windows_vt(stream: TextIO) -> bool:
    import msvcrt
    from ctypes import wintypes

    try:
        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        get_mode = kernel.GetConsoleMode
        get_mode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_mode.restype = wintypes.BOOL
        set_mode = kernel.SetConsoleMode
        set_mode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        set_mode.restype = wintypes.BOOL
        mode = wintypes.DWORD()
        if not get_mode(handle, ctypes.byref(mode)):
            return False
        return bool(mode.value & 0x0004 or set_mode(handle, mode.value | 0x0004))
    except (AttributeError, OSError, ValueError):
        return False


def color_enabled(stream: TextIO | None = None) -> bool:
    stream = sys.stdout if stream is None else stream
    no_color = bool(os.environ.get("NO_COLOR"))
    term_dumb = os.environ.get("TERM", "").lower() == "dumb"
    if no_color or term_dumb:
        return False
    try:
        is_tty = bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False
    if not is_tty:
        return False
    return use_color(is_tty=is_tty, no_color=no_color, term_dumb=term_dumb,
                     ansi_capable=os.name != "nt" or _enable_windows_vt(stream))


def style(text: str, role: Role, *, enabled: bool) -> str:
    return _PREFIX[role] + text + "\x1b[0m" if enabled and text else text
