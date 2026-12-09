"""Semantic terminal primitives: exact model, live policy, and Windows VT adapter."""
from __future__ import annotations

import ctypes
import importlib
import io
import itertools
import os
import random
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support

PREFIX = {
    "info": "\x1b[34m", "stage": "\x1b[1;36m", "success": "\x1b[32m",
    "warning": "\x1b[33m", "error": "\x1b[1;31m", "tool": "\x1b[35m",
    "assistant": "\x1b[36m", "muted": "\x1b[2m",
}
RESET = "\x1b[0m"


def console():
    return importlib.import_module("factory.console")


def model_row(enabled, role, text):
    """Port of Spec.render flattened by Spec.bytes."""
    return PREFIX[role] + text + RESET if enabled and text != "" else text


class Output(io.StringIO):
    def __init__(self, tty=True):
        super().__init__()
        self.tty = tty

    def isatty(self):
        return self.tty


class PolicyTest(unittest.TestCase):
    def test_exact_boolean_model(self):
        api = console()
        cases = list(itertools.product((False, True), repeat=4))
        for tty, optout, dumb, capable in cases:
            with self.subTest(context=(tty, optout, dumb, capable)):
                self.assertIs(api.use_color(is_tty=tty, no_color=optout, term_dumb=dumb,
                                            ansi_capable=capable),
                              tty and not optout and not dumb and capable)
        print(f"policy and model agree on {len(cases)} cases")

    def test_current_destination_environment_and_early_optouts(self):
        api, stream = console(), Output()
        with patch.object(api, "_enable_windows_vt", return_value=True) as vt:
            for value, term, tty, expected in (
                (None, None, True, True), ("", None, True, True), ("0", None, True, False),
                ("1", None, True, False), (None, "DuMb", True, False),
                (None, "xterm", False, False), ("", "xterm", True, True),
            ):
                env = dict(os.environ)
                env.pop("NO_COLOR", None)
                env.pop("TERM", None)
                if value is not None:
                    env["NO_COLOR"] = value
                if term is not None:
                    env["TERM"] = term
                stream.tty = tty
                vt.reset_mock()
                with self.subTest(value=value, term=term, tty=tty), patch.dict(os.environ, env, clear=True):
                    self.assertIs(api.color_enabled(stream), expected)
                    if not expected or os.name != "nt":
                        vt.assert_not_called()
                    else:
                        vt.assert_called_once_with(stream)
            with patch.dict(os.environ, {"NO_COLOR": "", "TERM": "xterm", "FORCE_COLOR": "1"}):
                with redirect_stdout(Output(False)):
                    self.assertFalse(api.color_enabled())
                with redirect_stdout(Output(True)):
                    self.assertTrue(api.color_enabled())
                with patch.dict(os.environ, {"FORCE_COLOR": "0"}):
                    self.assertTrue(api.color_enabled(Output()))
                with patch.object(api, "_enable_windows_vt", return_value=False):
                    self.assertEqual(api.color_enabled(Output()), os.name != "nt")
        with patch.dict(os.environ, {"NO_COLOR": "", "TERM": ""}):
            bad = Mock()
            bad.isatty.side_effect = OSError("not a terminal")
            self.assertFalse(api.color_enabled(bad))
            bad.isatty.side_effect = RuntimeError("unrelated defect")
            with self.assertRaises(RuntimeError):
                api.color_enabled(bad)

    @unittest.skipUnless(os.name == "nt", "Windows API contract")
    def test_windows_real_handle_signatures_and_safe_capability_failures(self):
        import msvcrt

        api = console()
        self.addCleanup(importlib.reload, api)
        handle = 0x123456788765
        stream = Mock()
        stream.fileno.return_value = 7
        for old, get_ok, set_ok, expected in (
            (0x21, True, True, True), (0x25, True, False, True),
            (0x21, False, True, False), (0x21, True, False, False),
        ):
            def get_mode(actual, pointer):
                self.assertEqual(getattr(actual, "value", actual), handle)
                ctypes.cast(pointer, ctypes.POINTER(ctypes.c_ulong)).contents.value = old
                return int(get_ok)

            get = Mock(side_effect=get_mode)
            set_mode = Mock(return_value=int(set_ok))
            kernel = SimpleNamespace(GetConsoleMode=get, SetConsoleMode=set_mode)
            with self.subTest(old=old, get=get_ok, set=set_ok), \
                    patch.object(ctypes, "windll", SimpleNamespace(kernel32=kernel)), \
                    patch.object(ctypes, "WinDLL", return_value=kernel), \
                    patch.object(msvcrt, "get_osfhandle", return_value=handle) as get_handle:
                # Also supports implementations that cache the API binding at import.
                importlib.reload(api)
                self.assertIs(api._enable_windows_vt(stream), expected)
                get_handle.assert_called_once_with(7)
                self.assertEqual(ctypes.sizeof(get.argtypes[0]), ctypes.sizeof(ctypes.c_void_p))
                if get_ok and not old & 4:
                    actual, mode = set_mode.call_args.args
                    self.assertEqual(getattr(actual, "value", actual), handle)
                    self.assertEqual(getattr(mode, "value", mode), old | 4)
                    self.assertEqual(ctypes.sizeof(set_mode.argtypes[0]), ctypes.sizeof(ctypes.c_void_p))
                else:
                    set_mode.assert_not_called()
        importlib.reload(api)
        for exc in (OSError("unsupported"), ValueError("closed"), io.UnsupportedOperation("fileno")):
            stream.fileno.side_effect = exc
            self.assertFalse(api._enable_windows_vt(stream))
        stream.fileno.side_effect = RuntimeError("unrelated defect")
        with self.assertRaises(RuntimeError):
            api._enable_windows_vt(stream)
        self.assertFalse(api._enable_windows_vt(io.StringIO()))
        with open(os.devnull, "w") as redirected:
            self.assertFalse(api._enable_windows_vt(redirected))


class StyleTest(unittest.TestCase):
    def test_exact_row_model_generated_payloads_and_unicode(self):
        api, rng = console(), random.Random(20261209)
        payloads = ["", " ", "   ", "a", "';[]\\", "x" * 10000, "\u03bb\u4e2d e\u0301"]
        payloads += ["".join(chr(rng.randrange(32, 127)) for _ in range(rng.randrange(200)))
                     for _ in range(512)]
        count = 0
        for role, enabled, text in itertools.product(PREFIX, (False, True), payloads):
            got = api.style(text, role, enabled=enabled)
            self.assertEqual(got, model_row(enabled, role, text), (role, enabled, repr(text)))
            if enabled and text:
                self.assertEqual(got[len(PREFIX[role]):-len(RESET)], text)
            count += 1
        print(f"style and model agree on {count} cases")


if __name__ == "__main__":
    unittest.main()
