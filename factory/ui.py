"""Stdlib-only Copilot CLI-style terminal UI: colors, live spinner, run.log, heartbeats, and capped summaries."""
from __future__ import annotations

import datetime as _dt
import os
import re
import shutil
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_ACTIVE: "Spinner | None" = None
_VERBOSE = False
_LOG: Any = None
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_FLOW_RE = re.compile(r"(->|-->|=>|│|├|└|┌|\+--|==>)")
_KEY_HEAD_RE = re.compile(r"(?i)(decision|design|flow|architect|root cause|chosen|approach|option|finding|risk|change|plan|summary)")
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+)$", re.M)
_ANSI = {"reset": "\x1b[0m", "bold": "\x1b[1m", "dim": "\x1b[2m", "red": "\x1b[31m", "green": "\x1b[32m",
         "yellow": "\x1b[33m", "blue": "\x1b[34m", "magenta": "\x1b[35m", "cyan": "\x1b[36m", "gray": "\x1b[90m", "white": "\x1b[97m"}


def _init_vt() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes
        k32, h, mode = ctypes.windll.kernel32, ctypes.windll.kernel32.GetStdHandle(-11), ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            k32.SetConsoleMode(h, mode.value | 0x0004)
        if hasattr(sys.stdout, "reconfigure") and sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        return True
    except Exception:
        return False


_VT_OK = _init_vt()


def _tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def glyph(uni: str, asc: str) -> str:
    return uni if "utf" in (getattr(sys.stdout, "encoding", "") or "").lower() else asc


def style(text: str, *names: str) -> str:
    if os.environ.get("NO_COLOR") or not names or (not os.environ.get("FORCE_COLOR") and not (_tty() and _VT_OK)):
        return text
    codes = "".join(_ANSI.get(n, "") for n in names)
    return f"{codes}{text}{_ANSI['reset']}" if codes else text


def fmt_dur(sec: float) -> str:
    s = max(0.0, float(sec))
    if s < 60:
        return f"{s:.1f}s"
    m, r = divmod(int(s), 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{r:02d}s"


def _clip(text: str, limit: int) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[: max(1, limit - 1)] + glyph("…", "...")


def set_log_file(path: Path | None) -> None:
    global _LOG
    with _LOCK:
        if _LOG is not None:
            with suppress(OSError):
                _LOG.close()
            _LOG = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            _LOG = path.open("a", encoding="utf-8")


def _wlog(line: str) -> None:
    if _LOG is not None and (clean := _ANSI_RE.sub("", line).rstrip()):
        with suppress(OSError):
            _LOG.write(f"[{_dt.datetime.now():%H:%M:%S}] {clean}\n")
            _LOG.flush()


def _write(text: str) -> None:
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        sys.stdout.write(text.encode(enc, "replace").decode(enc))


def emit(line: str, *, log: bool = True) -> None:
    with _LOCK:
        if _ACTIVE is not None and _ACTIVE.visible:
            _write("\r\x1b[2K")
        _write(line + "\n")
        sys.stdout.flush()
        if log:
            _wlog(line)


def _box(title: str, lines: list[str], *, indent: str = "", rounded: bool = False) -> None:
    tl, h, v, bl = (glyph("╭", "+"), glyph("─", "-"), glyph("│", "|"), glyph("╰", "+")) if rounded else (
        glyph("┌", "+"), glyph("─", "-"), glyph("│", "|"), glyph("└", "+"))
    w = min(84 if not rounded else 78, max(46, shutil.get_terminal_size((90, 24)).columns - len(indent) - 4))
    emit(f"{indent}{style(f'{tl}{h} {title} {h * max(2, w - len(title) - 4)}', 'bold' if rounded else 'cyan', 'cyan')}")
    for ln in lines:
        emit(f"{indent}{style(v, 'cyan')} {ln}")
    emit(f"{indent}{style(bl + h * (w - 1), 'cyan')}")


class Spinner:
    """Animated TTY status line with [s] status, [v] verbose toggle, and periodic 1-2 line heartbeats."""

    def __init__(self, text: str = "Working...", *, prefix: str = "", heartbeat_sec: float = 600.0,
                 remaining_fn: Any = None, unit: str = "tool"):
        self._text, self._prefix, self._hb_sec, self._rem_fn, self._unit = text, prefix, float(heartbeat_sec), remaining_fn, unit
        self._start = self._last_hb = time.monotonic()
        self._tools, self._recent, self._stop, self._thread, self.visible = 0, [], threading.Event(), None, False

    def set(self, text: str) -> None:
        with _LOCK:
            self._text = text

    def bump_tools(self, label: str = "") -> None:
        with _LOCK:
            self._tools += 1
            if label and (short := _clip(label, 34)) and (not self._recent or self._recent[-1] != short):
                self._recent = (self._recent + [short])[-3:]

    def emit_status(self, *, tag: str = "status") -> None:
        with _LOCK:
            rem = ""
            if callable(self._rem_fn):
                with suppress(Exception):
                    rem = f", {fmt_dur(self._rem_fn())} left"
            sep = glyph("·", "|")
            head = (f"  {style(glyph('⏱', '@'), 'cyan')} {style(f'{_dt.datetime.now():%H:%M}', 'gray')} "
                    f"{style(self._prefix or 'run', 'bold', 'cyan')} {sep} "
                    f"{tag}: elapsed {fmt_dur(time.monotonic() - self._start)}{rem} {sep} {self._tools} {self._unit}(s)")
            rec = f" {sep} recent: {', '.join(self._recent)}" if self._recent else ""
            detail = f"    {style(_clip(f'now: {_clip(self._text, 56)}{rec}', 108), 'dim')}"
        emit(head)
        emit(detail)

    def maybe_heartbeat(self) -> None:
        if self._hb_sec > 0 and (now := time.monotonic()) - self._last_hb >= self._hb_sec:
            self._last_hb = now
            self.emit_status(tag="update")

    def _handle_key(self, ch: str) -> None:
        global _VERBOSE
        if ch.lower() == "v":
            _VERBOSE = not _VERBOSE
            emit(f"  {style(glyph('·', '-'), 'cyan')} {style('verbose mode ' + ('ON' if _VERBOSE else 'OFF'), 'dim')}")
        elif ch.lower() == "s":
            self.emit_status(tag="status")

    def _loop(self) -> None:
        frames, i = glyph("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", "-\\|/"), 0
        while not self._stop.wait(0.12):
            if os.name == "nt" and _tty():
                with suppress(Exception):
                    if sys.stdin.isatty():
                        import msvcrt
                        if msvcrt.kbhit():
                            self._handle_key(msvcrt.getwch())
            self.maybe_heartbeat()
            with _LOCK:
                if _ACTIVE is self:
                    cols = shutil.get_terminal_size((100, 24)).columns
                    el, tag = fmt_dur(time.monotonic() - self._start), (f"[{self._prefix}] " if self._prefix else "")
                    hint = " [s] status [v] verbose" if cols >= 88 else ""
                    body = _clip(self._text, max(20, cols - len(tag) - len(el) - len(hint) - 10))
                    _write(f"\r\x1b[2K  {style(frames[i % len(frames)], 'cyan')} {style(tag, 'bold', 'blue')}"
                           f"{style(body, 'dim')} {style(f'({el})', 'gray')}{style(hint, 'gray')}")
                    sys.stdout.flush()
                    self.visible = True
            i += 1

    def __enter__(self) -> "Spinner":
        global _ACTIVE
        if _tty() and _VT_OK and not os.environ.get("NO_COLOR"):
            with _LOCK:
                _ACTIVE = self
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        global _ACTIVE
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.5)
        with _LOCK:
            if _ACTIVE is self:
                if self.visible:
                    _write("\r\x1b[2K")
                    sys.stdout.flush()
                self.visible, _ACTIVE = False, None


def log_line(msg: str, *, level: str = "info") -> None:
    ts = style(f"{_dt.datetime.now():%H:%M:%S}", "gray")
    icon, clr, bclr = {
        "stage": (glyph("▸", ">"), ("bold", "cyan"), ("bold",)),
        "success": (glyph("✓", "+"), ("bold", "green"), ()),
        "warning": ("!", ("bold", "yellow"), ("yellow",)),
        "error": (glyph("✗", "x"), ("bold", "red"), ("red",)),
    }.get(level, (glyph("·", "-"), ("gray",), ()))
    emit(f"{ts} {style(icon, *clr)} {style(msg, *bclr)}")


def banner(title: str, rows: list[tuple[str, str]]) -> None:
    w = min(78, max(44, shutil.get_terminal_size((80, 24)).columns - 4))
    emit("")
    _box(title, [f"{style(f'{k:<8}', 'dim')} {_clip(v, w - 12)}" for k, v in rows], rounded=True)


def stage_header(stage: str, *, done: set[str], meta: str = "") -> None:
    base = stage.split(".")[0]
    parts = [style(f"{glyph('●', '*')} {s}", "bold", "cyan") if s == base else
             (style(f"{glyph('✓', '+')} {s}", "green") if s in done else style(f"{glyph('○', 'o')} {s}", "gray"))
             for s in ("design", "acceptance", "code", "verify", "publish")]
    rail = f" {style(glyph('→', '->'), 'gray')} ".join(parts)
    emit("")
    emit(f"{style(glyph('━━', '=='), 'cyan')} {style(stage, 'bold', 'white')}  {rail}" + (style(f"  ({meta})", "gray") if meta else ""))


def tool_result(name: str, target: str, ok: bool, duration: float) -> None:
    _wlog(f"tool {'ok' if ok else 'FAIL'} {name}" + (f" {target}" if target else "") + f" ({fmt_dur(duration)})")
    if _LOG is not None and not _VERBOSE:
        return
    icon = style(glyph("✓", "+"), "green") if ok else style(glyph("✗", "x"), "bold", "red")
    detail = f"  {style(_clip(target, 76), 'dim')}" if target else ""
    emit(f"  {icon} {style(name, 'cyan' if ok else 'red')}{detail} {style(f'({fmt_dur(duration)})', 'gray')}", log=False)


def commentary(text: str) -> None:
    s = (text or "").strip()
    if not s or s.startswith(("{", "```")):
        return
    lns = [ln.strip() for ln in s.splitlines() if ln.strip()]
    for ln in lns[: (6 if _VERBOSE else 1)]:
        emit(f"  {style(glyph('●', '*'), 'magenta')} {_clip(ln, 140 if _VERBOSE else 120)}")


def stage_footer(duration: float, tool_count: int, changes: dict | None = None, *,
                 model: str | None = None, effort: str | None = None) -> None:
    bits = [fmt_dur(duration), f"{tool_count} tool{'s' if tool_count != 1 else ''}"]
    if model or effort:
        bits.append(f"{model or 'default'} (effort: {effort})" if effort else str(model))
    if isinstance(changes, dict) and (changes.get("linesAdded") or changes.get("linesRemoved")):
        add, dele, files = int(changes.get("linesAdded") or 0), int(changes.get("linesRemoved") or 0), len(changes.get("filesModified") or [])
        diff_s = f"{style(f'+{add}', 'green')}/{style(f'-{dele}', 'red')}"
        bits.append(f"{diff_s} ({files} file{'s' if files != 1 else ''})" if files else diff_s)
    emit(f"  {style(glyph('└─', '`-'), 'gray')} {style(f' {glyph(chr(183), chr(124))} '.join(bits), 'dim')}")


def gate_bar(gates: list[tuple[str, bool, str]]) -> None:
    if not gates:
        return
    parts = [f"{n} {style(glyph('✓', '+'), 'green')}" if ok else
             f"{style(n, 'bold', 'red')} {style(glyph('✗', 'x'), 'bold', 'red')} {style(_clip(s, 56), 'red')}"
             for n, ok, s in gates]
    emit(f"  {style('gates:', 'dim')} {style(f' {glyph(chr(183), chr(124))} ', 'gray').join(parts)}")


def check_line(check_id: str, status: str, detail: str = "", *, tier: str = "", excerpt: list[str] | tuple[str, ...] = ()) -> None:
    sym, clr = {
        "pass": (glyph("✓", "+"), ("green",)), "fail": (glyph("✗", "x"), ("bold", "red")),
        "cached": (glyph("⚡", "*"), ("cyan",)), "retry": (glyph("↺", "~"), ("yellow",)),
        "skip": (glyph("⊘", "-"), ("gray",)),
    }.get(status, (glyph("·", "-"), ("gray",)))
    t = f"{style(f'[{tier}]', 'dim')} " if tier else ""
    emit(f"  {style(sym, *clr)} {t}{style(check_id, 'bold' if status == 'fail' else ('gray' if status == 'skip' else 'white'))}"
         + (f" {style(detail, 'gray')}" if detail else ""))
    for ln in excerpt[:2]:
        emit(f"    {style(glyph('↳', '>'), 'red')} {style(_clip(ln, 100), 'dim')}")


def extract_md_summary(md: str, *, max_lines: int = 12) -> list[str]:
    diagram, key_bits, fallback, in_key, block = [], [], [], False, None
    for raw in md.splitlines():
        s = raw.strip()
        if s.startswith("```"):
            if block is None:
                block = []
            else:
                if not diagram and (ne := [b for b in block if b.strip()]) and any(_FLOW_RE.search(b) for b in ne):
                    diagram = ne[:8]
                block = None
            continue
        if block is not None:
            block.append(raw.rstrip())
        elif s.startswith("#"):
            title = s.lstrip("#").strip()
            in_key = bool(_KEY_HEAD_RE.search(title))
            if in_key and title:
                if key_bits and key_bits[-1].startswith("[") and key_bits[-1].endswith("]"):
                    key_bits.pop()
                key_bits.append(f"[{title}]")
        elif s and (s.startswith(("-", "*", "•")) or re.match(r"^\d+\.\s", s)):
            (key_bits if in_key else fallback).append("- " + re.sub(r"^(?:[-*•]|\d+\.)\s+", "", s).strip())
        elif s and (in_key or (_FLOW_RE.search(s) and not diagram)) and len(key_bits) < max_lines:
            key_bits.append(s)
    out = (["[Flow]", *diagram] if diagram else []) + (key_bits or fallback)
    return out[:max_lines]


def stage_summary(title: str, lines: list[str], *, max_lines: int = 14, max_chars: int = 1200) -> None:
    clean = [ln.rstrip() for ln in lines if ln and ln.strip()]
    if not clean:
        return
    inner = min(84, max(46, shutil.get_terminal_size((90, 24)).columns - 6)) - 4
    kept, used = [], 0
    for ln in clean:
        if len(kept) >= max_lines:
            break
        txt = (ln[: max(1, inner - 1)] + glyph("…", "...") if len(ln) > inner else ln) if ln.startswith(" ") else _clip(ln, inner)
        if used + len(txt) + 1 > max_chars and kept:
            break
        kept.append(txt)
        used += len(txt) + 1
    if (hidden := len(clean) - len(kept)) > 0:
        kept.append(f"{glyph('…', '...')} (+{hidden} more line{'s' if hidden != 1 else ''}; full details in run.log)")
    styled = [style(ln, "bold", "white") if ln.startswith("[") and ln.endswith("]") else
              (style(ln, "cyan") if _FLOW_RE.search(ln) else ln) for ln in kept]
    _box(title, styled, indent="  ")


def _short(p: str, wd: Path | None) -> str:
    if wd:
        with suppress(Exception):
            return str(Path(p.strip()).resolve().relative_to(wd.resolve())).replace("\\", "/")
    return p.strip().replace("\\", "/")


def format_tool_target(name: str, data: dict, workdir: Path | None = None) -> str:
    args = data.get("arguments")
    if isinstance(args, str):
        files = [_short(m, workdir) for m in _PATCH_FILE_RE.findall(args)]
        return ", ".join(dict.fromkeys(files)) if files else _clip(args, 72)
    if not isinstance(args, dict):
        return str(data.get("toolTitle") or "")
    if name in ("view", "edit", "create") and args.get("path"):
        p, vr = _short(str(args["path"]), workdir), args.get("view_range")
        return f"{p}:{vr[0]}-{vr[1]}" if isinstance(vr, list) and len(vr) == 2 else p
    if name == "update_todo" and isinstance(args.get("todos"), str):
        done, todo = args["todos"].count("[x]"), args["todos"].count("[ ]")
        return f"{done}/{done + todo} todos" if done + todo else "todos"
    for k in ("description", "command", "pattern", "skill"):
        if args.get(k):
            return _clip(str(args[k]), 72)
    return next((_clip(v, 72) for v in args.values() if isinstance(v, str) and v.strip()), str(data.get("toolTitle") or ""))

