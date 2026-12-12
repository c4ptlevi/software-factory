"""Stdlib-only Copilot CLI-style terminal UI: colors, live spinner, run.log, heartbeats, and capped summaries."""
from __future__ import annotations

import datetime as _dt
import os
import re
import shutil
import sys
import textwrap
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_ACTIVE: "Spinner | None" = None
_VERBOSE = False
_LOG: Any = None
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;[^\x1b]*\x1b\\")
_FLOW_RE = re.compile(r"(->|-->|<-|<--|=>|==>|->>|──|╌╌|▶|◀|│|├|└|┌|┐|┘|─{3,}|\+--|\|[^|\n]+\|)")
_DECISION_HEAD_RE = re.compile(r"(?i)(decision|choice|alternative|option|trade|chosen|approach)")
_OVERVIEW_HEAD_RE = re.compile(r"(?i)(overview|summary|problem|root cause|symptom|fix|architect)")
_DIAG_HEAD_RE = re.compile(r"(?i)^diagrams?$")
_DIAG_LANGS = {"", "text", "txt", "ascii", "diagram", "flow", "sequence", "state", "mermaid"}
_BULLET_RE = re.compile(r"^(?:[-*•]|\d+\.)\s+")
_GOAL_STRIP_RE = re.compile(r"<!--.*?-->|</?untrusted-content[^>]*>", re.S | re.I)
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+)$", re.M)
_LINK_MARKER_RE = re.compile(r"^@@LINK@@([^|]+)\|(.*)$")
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


def _use_color() -> bool:
    return not os.environ.get("NO_COLOR") and (bool(os.environ.get("FORCE_COLOR")) or (_tty() and _VT_OK))


def style(text: str, *names: str) -> str:
    if not _use_color() or not names:
        return text
    codes = "".join(_ANSI.get(n, "") for n in names)
    return f"{codes}{text}{_ANSI['reset']}" if codes else text


def _osc8(url: str, label: str) -> str:
    return f"\x1b]8;;{url}\x1b\\{label}\x1b]8;;\x1b\\" if _use_color() else label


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


def _term_cols(default: int = 100) -> int:
    return max(24, shutil.get_terminal_size((default, 24)).columns)


def _box(title: str, lines: list[str], *, indent: str = "", rounded: bool = False) -> None:
    tl, tr, h, v, bl, br = (
        (glyph("╭", "+"), glyph("╮", "+"), glyph("─", "-"), glyph("│", "|"), glyph("╰", "+"), glyph("╯", "+"))
        if rounded else
        (glyph("┌", "+"), glyph("┐", "+"), glyph("─", "-"), glyph("│", "|"), glyph("└", "+"), glyph("┘", "+"))
    )
    avail = max(16, _term_cols() - len(indent) - 4)
    ttl = _clip(title, max(4, avail - 3))
    max_vis = max((len(_ANSI_RE.sub("", ln)) for ln in lines), default=0)
    inner = min(avail, max(len(ttl) + 3, max_vis))
    top = f"{tl}{h} {ttl} {h * max(1, inner - len(ttl) - 1)}{tr}"
    emit(f"{indent}{style(top, 'bold' if rounded else 'cyan', 'cyan')}")
    for ln in lines:
        vis = len(_ANSI_RE.sub("", ln))
        right = f"{' ' * (inner - vis)} {style(v, 'cyan')}" if vis <= inner else ""
        emit(f"{indent}{style(v, 'cyan')} {ln}{right}")
    emit(f"{indent}{style(f'{bl}{h * (inner + 2)}{br}', 'cyan')}")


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
                    cols = _term_cols()
                    el = fmt_dur(time.monotonic() - self._start)
                    tag = (f"[{self._prefix}] " if self._prefix else "") if cols >= 42 else ""
                    hint = " [s] status [v] verbose" if cols >= 88 else ""
                    body_max = cols - len(tag) - len(el) - len(hint) - 8
                    if body_max >= 6:
                        body = _clip(self._text, body_max)
                        _write(f"\r\x1b[2K  {style(frames[i % len(frames)], 'cyan')} {style(tag, 'bold', 'blue')}"
                               f"{style(body, 'dim')} {style(f'({el})', 'gray')}{style(hint, 'gray')}")
                    else:
                        _write(f"\r\x1b[2K {_clip(f'{frames[i % len(frames)]} ({el})', max(1, cols - 2))}")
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
    emit("")
    val_w = max(20, min(79, _term_cols() - 13))
    out: list[str] = []
    for k, v in rows:
        wrapped = textwrap.wrap(" ".join(str(v).split()), width=val_w, break_long_words=False, break_on_hyphens=False) or [""]
        out.append(f"{style(f'{k:<8}', 'dim')} {wrapped[0]}")
        out.extend(f"{' ' * 9}{ln}" for ln in wrapped[1:])
    _box(title, out, rounded=True)


def stage_header(stage: str, *, done: set[str], meta: str = "") -> None:
    base = stage.split(".")[0]
    parts = [style(f"{glyph('●', '*')} {s}", "bold", "cyan") if s == base else
             (style(f"{glyph('✓', '+')} {s}", "green") if s in done else style(f"{glyph('○', 'o')} {s}", "gray"))
             for s in ("design", "acceptance", "code", "verify", "compact-pr", "publish")]
    rail = f" {style(glyph('→', '->'), 'gray')} ".join(parts)
    head = f"{style(glyph('━━', '=='), 'cyan')} {style(stage, 'bold', 'white')}"
    tail_meta = style(f"  ({meta})", "gray") if meta else ""
    emit("")
    if _term_cols() < 96:
        emit(f"{head}{tail_meta}")
        emit(f"  {rail}")
    else:
        emit(f"{head}  {rail}{tail_meta}")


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
    cols = max(16, _term_cols(120) - 6)
    for ln in lns[: (6 if _VERBOSE else 1)]:
        emit(f"  {style(glyph('●', '*'), 'magenta')} {_clip(ln, cols)}")


def invocation(kind: str, name: str) -> None:
    emit(f"  {style(glyph('◆', '*'), 'magenta' if kind == 'skill' else 'blue')} {style(f'{kind}:', 'dim')} {style(name, 'bold', 'white')}")


def fmt_tokens(n: int | float) -> str:
    v = int(n or 0)
    return f"{v / 1_000_000:.1f}M" if v >= 1_000_000 else (f"{v / 1_000:.1f}k" if v >= 1_000 else str(v))


def fmt_usage_line(u: dict) -> str:
    if not isinstance(u, dict):
        return ""
    sep, up, dn = glyph("·", "|"), glyph("↑", "in "), glyph("↓", "out ")
    aic, pr = float(u.get("ai_credits") or 0.0), float(u.get("premium_requests") or 0.0)
    it, ot, cr = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0), int(u.get("cache_read_tokens") or 0)
    ttok = int(u.get("total_tokens") or (it + ot))
    bits = ([f"{aic:.1f} AIC"] if aic > 0 else []) + ([f"{pr:g} req"] if pr > 0 else [])
    if ttok > 0:
        cached = f" [{fmt_tokens(cr)} cached]" if cr else ""
        bits.append(f"{fmt_tokens(ttok)} tok ({up}{fmt_tokens(it)}{cached} / {dn}{fmt_tokens(ot)})" if (it and ot)
                    else f"{dn if ot else up}{fmt_tokens(ot or it)} tok")
    return f" {sep} ".join(bits)


def usage_summary(usage: dict) -> None:
    tot, phases = (usage.get("total"), usage.get("by_phase")) if isinstance(usage, dict) else (None, None)
    if not (isinstance(tot, dict) and phases and any(tot.get(k) for k in ("ai_credits", "premium_requests", "total_tokens", "duration_sec"))):
        return
    sep, up, dn = glyph("·", "|"), glyph("↑", "in "), glyph("↓", "out ")
    t_bits = ([f"total {fmt_dur(float(tot['total_elapsed_sec']))}"] if tot.get("total_elapsed_sec") is not None else [])
    t_bits += ([f"agent {fmt_dur(float(tot['duration_sec']))}"] if tot.get("duration_sec") else [])
    if uline := fmt_usage_line(tot):
        t_bits.append(uline)
    pw = max(len(str(p["phase"])) for p in phases)
    has_aic, has_pr, has_tok = float(tot.get("ai_credits") or 0) > 0, float(tot.get("premium_requests") or 0) > 0, int(tot.get("total_tokens") or 0) > 0
    lines = [f"[Total] {f' {sep} '.join(t_bits)}", "[By Phase]"]
    for p in phases:
        cols = [f"{p['phase']:<{pw}}", f"{int(p['sessions'])}x"]
        if p.get("duration_sec"):
            cols.append(f"{fmt_dur(float(p['duration_sec'])):>6}")
        if has_aic:
            cols.append(f"{float(p['ai_credits']):>6.1f} AIC ({float(p['credits_pct']):>4.1f}%)")
        if has_pr:
            cols.append(f"{float(p['premium_requests']):g} req" + ("" if has_aic else f" ({float(p['credits_pct']):>4.1f}%)"))
        if has_tok:
            it, ot = int(p.get("input_tokens") or 0), int(p.get("output_tokens") or 0)
            cols.append((f"{up}{fmt_tokens(it)}/{dn}{fmt_tokens(ot)}" if it else f"{dn}{fmt_tokens(ot)}") + f" ({float(p['tokens_pct']):>4.1f}% tok)")
        lines.append(f"- {'  '.join(cols)}")
    stage_summary("Usage & Phase Distribution", lines, max_lines=60, max_chars=8000)


def stage_footer(duration: float, tool_count: int, changes: dict | None = None, *,
                 model: str | None = None, effort: str | None = None,
                 skills: list[str] | None = None, mcps: list[str] | None = None,
                 usage: dict | None = None) -> None:
    bits = [fmt_dur(duration), f"{tool_count} tool{'s' if tool_count != 1 else ''}"]
    if model or effort:
        bits.append(f"{model or 'default'} (effort: {effort})" if effort else str(model))
    if isinstance(usage, dict):
        if float(usage.get("ai_credits") or 0) > 0:
            bits.append(f"{float(usage['ai_credits']):.1f} AIC")
        it, ot = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
        if it or ot:
            up, dn = glyph("↑", "in "), glyph("↓", "out ")
            bits.append(f"{up}{fmt_tokens(it)}/{dn}{fmt_tokens(ot)}" if it else f"{dn}{fmt_tokens(ot)}")
    if skills:
        bits.append(f"skills: {', '.join(skills)}")
    if mcps:
        bits.append(f"mcp: {', '.join(mcps)}")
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


def _clean_md(s: str) -> str:
    s = re.sub(r"``([^`]+)``|`([^`]+)`", lambda m: (m.group(1) or m.group(2) or "").strip(), s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", s)
    return s.strip()


def _brief(text: str, limit: int = 240) -> str:
    """Keep the first 1-2 sentences within limit visible chars (preserving inline markdown)."""
    s = " ".join(text.split())
    if len(_clean_md(s)) <= limit:
        return s
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z`(])", s)
    out = parts[0]
    for p in parts[1:]:
        if len(_clean_md(f"{out} {p}")) <= limit:
            out = f"{out} {p}"
        else:
            break
    if len(_clean_md(out)) <= limit:
        return out
    plain = _clean_md(out)
    cut = plain[: max(1, limit - 1)].rsplit(" ", 1)[0] if " " in plain[:limit] else plain[: max(1, limit - 1)]
    return cut.rstrip(" ,;:-") + glyph("…", "...")


def _style_inline(text: str) -> str:
    """Render inline **bold**, `code`, and *italic* as ANSI (or clean plain text under NO_COLOR)."""
    lead = text[: len(text) - len(text.lstrip(" "))]
    body = text[len(lead):]
    if not _use_color():
        return lead + _clean_md(body)
    toks: list[str] = []
    hold = lambda st: (toks.append(st), f"\x00S{len(toks) - 1}\x00")[1]
    s = re.sub(r"``([^`]+)``|`([^`]+)`", lambda m: hold(style((m.group(1) or m.group(2) or "").strip(), "cyan")), body)
    s = re.sub(r"\*\*([^*]+)\*\*", lambda m: hold(style(m.group(1).replace("\x00S", "\x00B"), "bold", "white")), s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", lambda m: hold(style(m.group(1), "dim")), s)
    for i, t in enumerate(toks):
        s = s.replace(f"\x00B{i}\x00", t + _ANSI["bold"] + _ANSI["white"]).replace(f"\x00S{i}\x00", t)
    return lead + s


def _mermaid_kind(lines: list[str]) -> str:
    h = lines[0].strip().lower() if lines else ""
    return "Sequence" if h.startswith("sequencediagram") else ("State" if h.startswith("statediagram") else ("Flowchart" if h.startswith(("flowchart", "graph")) else "Diagram"))


_M_NODE_RE = re.compile(
    r"""^([A-Za-z0-9_.]+)\s*(?:\(\[([^\]]+)\]\)|\(\(([^)]+)\)\)|\[\(([^)]+)\)\]|\{\{([^}]+)\}\}|\{([^}]+)\}|\[([^\]]+)\]|\(([^)]+)\))?$"""
)
_M_EDGE_RE = re.compile(
    r"""^\s*(.+?)\s*(?:--\s+([^->|]+?)\s+-->|-\.\s+([^.|]+?)\s+\.->|(-->|==>|-\.->|---|-\.-)(?:\|([^|]+)\|)?)\s*(.+?)\s*$"""
)
_M_SEQ_MSG_RE = re.compile(r"""^\s*([A-Za-z0-9_.]+)\s*(-->>|->>|-->|->|--x|-x|--\)|-\))[+-]?\s*([A-Za-z0-9_.]+)\s*:\s*(.*)$""")
_M_SEQ_PART_RE = re.compile(r"""^\s*(?:participant|actor)\s+([A-Za-z0-9_.]+)(?:\s+as\s+(.+))?$""", re.I)
_M_STATE_ALIAS_RE = re.compile(r"""^\s*state\s+"([^"]+)"\s+as\s+([A-Za-z0-9_.]+)\s*$""", re.I)
_M_STATE_EDGE_RE = re.compile(r"""^\s*(\[\*\]|[A-Za-z0-9_.]+)\s*-->\s*(\[\*\]|[A-Za-z0-9_.]+)(?:\s*:\s*(.*))?$""")


def _m_clean(txt: str) -> str:
    return re.sub(r"<br\s*/?>", " / ", txt.strip().strip('"').strip("'")).strip()


def _m_parse_node(raw: str, labels: dict[str, str], shapes: dict[str, str]) -> str:
    s = raw.strip()
    if s == "[*]":
        labels.setdefault("[*]", glyph("●", "*"))
        shapes["[*]"] = "dot"
        return "[*]"
    if not (m := _M_NODE_RE.match(s)):
        nid = re.sub(r"\W+", "_", s)[:24] or "n"
        labels.setdefault(nid, _m_clean(s))
        return nid
    nid = m.group(1)
    for idx, kind in ((2, "box"), (3, "box"), (4, "box"), (5, "dia"), (6, "dia"), (7, "box"), (8, "box")):
        if m.group(idx) is not None:
            labels[nid], shapes[nid] = _m_clean(m.group(idx)), kind
            return nid
    labels.setdefault(nid, nid)
    return nid


def _m_fmt_node(nid: str, labels: dict[str, str], shapes: dict[str, str]) -> str:
    lbl, kind = _clip(labels.get(nid, nid), 34), shapes.get(nid)
    if kind == "dot":
        return lbl
    if kind == "dia":
        return f"◇ {lbl}" if glyph("◇", "<") == "◇" else f"<{lbl}>"
    return f"[{lbl}]"


def _render_mermaid_sequence(lines: list[str]) -> list[str]:
    parts, aliases, events = [], {}, []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith(("%%", "sequenceDiagram", "autonumber", "activate ", "deactivate ")):
            continue
        if m := _M_SEQ_PART_RE.match(s):
            pid = m.group(1)
            if pid not in parts:
                parts.append(pid)
            aliases[pid] = _m_clean(m.group(2) or pid)
        elif m := _M_SEQ_MSG_RE.match(s):
            src, arrow, dst, msg = m.group(1), m.group(2), m.group(3), _m_clean(m.group(4))
            for p in (src, dst):
                if p not in parts:
                    parts.append(p)
                    aliases.setdefault(p, p)
            events.append(("msg", src, dst, arrow.startswith("--"), msg))
        elif re.match(r"(?i)^(alt|else|opt|loop|par|and|critical|note\b)", s):
            events.append(("note", _m_clean(s)))
    if not parts or not events:
        return []
    max_w = max(24, min(132, _term_cols() - 8))
    col_w = max(8, min(34, max_w // max(1, len(parts))))
    centers = [i * col_w + col_w // 2 for i in range(len(parts))]
    width = centers[-1] + col_w // 2 + 2
    bar, arr_r, arr_l, dash_s, dash_d = glyph("│", "|"), glyph("▶", ">"), glyph("◀", "<"), glyph("─", "-"), glyph("╌", ".")
    hdr, base = [" "] * width, [" "] * width
    for i, p in enumerate(parts):
        box = f"[{_clip(aliases.get(p, p), col_w - 2)}]"
        st = max(0, centers[i] - len(box) // 2)
        hdr[st : st + len(box)] = list(box[: max(0, width - st)])
        base[centers[i]] = bar
    out = ["".join(hdr).rstrip()]
    for ev in events:
        if ev[0] == "note":
            out.append(f"  {glyph('·', '-')} {_clip(ev[1], width - 4)}")
            continue
        _, src, dst, dashed, msg = ev
        si, di, ch = parts.index(src), parts.index(dst), (dash_d if dashed else dash_s)
        if si == di:
            out.append("".join(base[: centers[si] + 1]) + f"{ch}{arr_r} {_clip(msg, max(12, width - centers[si] - 4))}")
            continue
        lo, hi = min(centers[si], centers[di]), max(centers[si], centers[di])
        span = max(2, hi - lo - 1)
        lbl = _clip(msg, max(0, span - 3)) if span >= 5 else ""
        pad_l = (span - 1 - len(lbl)) // 2
        seg = (ch * pad_l) + lbl + (ch * max(0, span - 1 - len(lbl) - pad_l))
        seg = (seg + arr_r) if si < di else (arr_l + seg)
        row = list(base)
        row[lo + 1 : lo + 1 + len(seg)] = list(seg[: hi - lo - 1])
        out.append("".join(row).rstrip())
    return out


def _render_mermaid_graph(lines: list[str], *, state: bool = False) -> list[str]:
    labels, shapes, edges, order, subgraphs = {}, {}, [], [], []
    add_node = lambda n: order.append(n) if n not in order else None
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith(("%%", "flowchart", "graph ", "stateDiagram", "classDef ", "class ", "style ", "click ", "linkStyle ", "direction ", "end")):
            continue
        if s.lower().startswith("subgraph "):
            subgraphs.append(_m_clean(s[9:]))
            continue
        if state:
            if m := _M_STATE_ALIAS_RE.match(s):
                labels[m.group(2)] = _m_clean(m.group(1))
            elif m := _M_STATE_EDGE_RE.match(s):
                u, v = _m_parse_node(m.group(1), labels, shapes), _m_parse_node(m.group(2), labels, shapes)
                add_node(u); add_node(v); edges.append((u, v, _m_clean(m.group(3) or ""), False))
            continue
        rem, matched = s, False
        while m := _M_EDGE_RE.match(rem):
            matched = True
            lhs, lbl1, lbl_d, arrow, lbl2, rhs = m.group(1), m.group(2), m.group(3), m.group(4) or ("-.->" if m.group(3) else "-->"), m.group(5), m.group(6)
            nxt_m = re.search(r"\s+(?:--\s+[^->|]+?\s+-->|-\.\s+[^.|]+?\s+\.->|-->|==>|-\.->|---)", rhs)
            cur_rhs, tail = (rhs[: nxt_m.start()], rhs) if nxt_m else (rhs, "")
            u, v = _m_parse_node(lhs, labels, shapes), _m_parse_node(cur_rhs, labels, shapes)
            add_node(u); add_node(v); edges.append((u, v, _m_clean(lbl1 or lbl_d or lbl2 or ""), "-." in arrow))
            if not tail:
                break
            rem = tail
        if not matched:
            add_node(_m_parse_node(s, labels, shapes))
    if not edges:
        return [_m_fmt_node(n, labels, shapes) for n in order]
    adj, indeg = {}, {n: 0 for n in order}
    for u, v, lbl, dashed in edges:
        adj.setdefault(u, []).append((v, lbl, dashed))
        indeg[v] = indeg.get(v, 0) + 1
    roots = [n for n in order if indeg.get(n, 0) == 0] or [order[0]]
    out = [f"({', '.join(dict.fromkeys(subgraphs))})"] if subgraphs else []
    seen: set[str] = set()
    d_s, d_d, tip, ret = glyph("─", "-"), glyph("╌", "."), glyph("▶", ">"), glyph("↩", "<-")
    arr = lambda lbl, dashed: (f" {(d_d if dashed else d_s) * 2}"
                               + (f" {lbl} {(d_d if dashed else d_s) * 2}" if lbl else "") + f"{tip} ")

    def walk(node: str, prefix: str, edge_lbl: str = "", dashed: bool = False, is_last: bool = True, is_root: bool = False) -> None:
        branch = "" if is_root else (glyph("└─", "`-") if is_last else glyph("├─", "|-"))
        lead = "" if is_root else (f" {edge_lbl}{arr('', dashed)}" if edge_lbl else arr("", dashed))
        if node in seen:
            out.append(f"{prefix}{branch}{lead}{ret} {_m_fmt_node(node, labels, shapes)}")
            return
        chain, cur = [_m_fmt_node(node, labels, shapes)], node
        seen.add(cur)
        while len(adj.get(cur, [])) == 1:
            nxt, el, ed = adj[cur][0]
            seg = arr(el, ed) + (f"{ret} " if nxt in seen else "") + _m_fmt_node(nxt, labels, shapes)
            if len(prefix) + len(branch) + len(lead) + sum(len(x) for x in chain) + len(seg) > min(130, max(72, _term_cols() - 10)):
                break
            chain.append(seg)
            if nxt in seen:
                cur = ""
                break
            seen.add(nxt); cur = nxt
        out.append(f"{prefix}{branch}{lead}{''.join(chain)}")
        kids = adj.get(cur, []) if cur else []
        child_pfx = prefix + ("" if is_root else ("   " if is_last else f"{glyph('│', '|')}  "))
        for idx, (nxt, el, ed) in enumerate(kids):
            walk(nxt, child_pfx, el, ed, idx == len(kids) - 1, False)

    for n in roots + order:
        if n not in seen:
            walk(n, "", is_root=True)
    return out


def render_mermaid(lines: list[str]) -> list[str]:
    """Render common Mermaid diagrams (flowchart/graph, sequenceDiagram, stateDiagram) to crisp terminal diagrams."""
    non_empty = [ln for ln in lines if ln.strip() and not ln.strip().startswith("%%")]
    if not non_empty:
        return []
    head = non_empty[0].strip().lower()
    if head.startswith("sequencediagram"):
        return _render_mermaid_sequence(non_empty) or non_empty
    if head.startswith(("flowchart", "graph")):
        return _render_mermaid_graph(non_empty, state=False) or non_empty
    if head.startswith("statediagram"):
        return _render_mermaid_graph(non_empty, state=True) or non_empty
    return [ln.rstrip() for ln in non_empty]


def _format_md_table_row(s: str, cols: list[str], *, compact: bool = False) -> list[str]:
    raw = [c.strip() for c in s.strip().strip("|").split("|")]
    cells = [_clean_md(c) for c in raw]
    if not any(cells) or all(re.fullmatch(r"[-:\s]+", c) for c in cells):
        return []
    if not cols:
        return [" | ".join(c for c in cells if c)]
    if compact:
        choice, alt, why = _brief(raw[0], 260), (_clean_md(raw[1]) if len(raw) >= 2 else ""), (_brief(raw[2], 320) if len(raw) >= 3 else "")
        head = (f"{glyph('•', '-')} {choice}" if "**" in choice else f"{glyph('•', '-')} **{choice}**") + (f" *(vs {alt})*" if alt and len(alt) <= 72 else "")
        return [head, f"  *why:* {why}"] if why else [head]
    if len(cells) >= 3 and cells[0] and cells[1]:
        return [f"- {cells[0]} (vs {cells[1]}): {cells[2]}" if cells[2] else f"- {cells[0]} (vs {cells[1]})"]
    return [f"- {cells[0]}: {cells[1]}" if len(cells) >= 2 and cells[1] else f"- {cells[0]}"] if cells[0] else []


def extract_md_summary(
    md: str, *, max_lines: int = 200, ascii_diagrams: bool = True,
    html_path: Path | None = None, svg_count: int = 0,
) -> list[str]:
    diagrams, decisions, overview, fallback = [], [], [], []
    heading, mode, block, lang, tbl_cols = "", "", None, "", []
    after_diag, pending_diag, pending_target, dec_rows = False, None, None, 0
    is_hdr = lambda x: bool(x and x.startswith("[") and x.endswith("]"))

    def flush_diag(cap: str = "") -> None:
        nonlocal pending_diag, pending_target
        if pending_diag is not None and pending_target is not None:
            k = _mermaid_kind(pending_diag)
            pending_target.append(f"  {glyph('◈', '*')} **{k}** {glyph('—', '-')} {_brief(cap, 120)}" if cap else f"  {glyph('◈', '*')} **{k}** diagram *(rendered in visual doc)*")
        pending_diag, pending_target = None, None

    for raw in md.splitlines():
        s = raw.strip()
        if s.startswith("```"):
            if block is None:
                flush_diag()
                block, lang = [], (s[3:].strip().split()[:1] or [""])[0].lower()
            else:
                ne = [b for b in block if b.strip()]
                if ascii_diagrams:
                    ren = render_mermaid(ne) if lang == "mermaid" else (ne if lang in _DIAG_LANGS and any(_FLOW_RE.search(b) for b in ne) else [])
                    if ren:
                        if heading and f"[{heading}]" not in diagrams:
                            diagrams += (["", f"[{heading}]"] if diagrams else [f"[{heading}]"])
                        diagrams.extend(ren); after_diag = True
                elif lang == "mermaid" and ne:
                    pending_diag, pending_target = ne, (decisions if mode == "decision" else overview)
                block, lang = None, ""
        elif block is not None:
            block.append(raw.rstrip())
        elif s.startswith("#"):
            flush_diag()
            lvl, heading, tbl_cols, after_diag = len(s) - len(s.lstrip("#")), _clean_md(s.lstrip("#")), [], False
            if not ascii_diagrams and lvl == 1:
                mode = ""
            elif not ascii_diagrams and _DIAG_HEAD_RE.match(heading):
                mode = "overview"
            elif _DECISION_HEAD_RE.search(heading):
                mode = "decision"
                if decisions and is_hdr(decisions[-1]):
                    decisions.pop()
                if heading:
                    decisions += (["", f"[{heading}]"] if decisions and decisions[-1] else [f"[{heading}]"])
            elif _OVERVIEW_HEAD_RE.search(heading):
                mode = "overview"
                if not ascii_diagrams and not overview:
                    overview.append(f"[{heading}]")
            else:
                mode = ""
        elif s.startswith("|") and "|" in s[1:]:
            flush_diag()
            if not tbl_cols:
                cells = [_clean_md(c) for c in s.strip().strip("|").split("|")]
                if not all(re.fullmatch(r"[-:\s]+", c) for c in cells):
                    tbl_cols = cells
            elif mode == "decision" and (rows := _format_md_table_row(s, tbl_cols, compact=not ascii_diagrams)):
                if not ascii_diagrams and dec_rows:
                    decisions.append("")
                decisions.extend(rows); dec_rows += 1
        elif s:
            tbl_cols = []
            if ascii_diagrams and after_diag and not _BULLET_RE.match(s):
                diagrams.append(f"  {_clean_md(s)}"); after_diag = False; continue
            if pending_diag is not None and not _BULLET_RE.match(s):
                flush_diag(_clean_md(s)); continue
            after_diag = False; flush_diag()
            body = _BULLET_RE.sub("", s) if _BULLET_RE.match(s) else s
            if ascii_diagrams:
                item = f"- {_clean_md(body)}" if _BULLET_RE.match(s) else _clean_md(s)
                (decisions if mode == "decision" else overview if mode == "overview" else fallback).append(item) if (mode or _BULLET_RE.match(s)) else None
            elif mode == "overview":
                if not overview:
                    overview.append("[Overview]")
                overview.append(f"- {_brief(body, 360)}")
            elif mode == "decision":
                decisions.append(f"- {_brief(body, 280)}")
            elif _BULLET_RE.match(s) and len(fallback) < 12:
                fallback.append(f"- {_brief(body, 280)}")
    flush_diag()
    for sec in (decisions, overview):
        while sec and (not sec[-1] or is_hdr(sec[-1])):
            sec.pop()
    if ascii_diagrams and overview:
        overview = ["[Overview]", *overview]
    ordered = (diagrams, decisions, overview if (diagrams or decisions) else (overview or fallback)) if ascii_diagrams else (overview, decisions)
    parts = [p for p in ordered if p] or ([fallback] if fallback else [])
    out: list[str] = []
    for i, part in enumerate(parts):
        out += (["", *part] if i else part)
    if html_path is not None:
        note = f"  ({svg_count} Mermaid diagram{'s' if svg_count != 1 else ''} rendered as SVG)" if svg_count else "  (Mermaid diagrams rendered in browser)"
        out += ([""] if out else []) + ["[Visual Design Doc]", f"@@LINK@@{html_path.resolve().as_uri()}|{glyph('↗', '->')} {html_path}{note}"]
    return out


def extract_goal_summary(goal: str, *, max_lines: int = 8) -> list[str]:
    lines, fallback, in_code = [], [], False
    for raw in _GOAL_STRIP_RE.sub("", goal or "").splitlines():
        if not (s := raw.strip()):
            continue
        if s.startswith("```"):
            in_code = not in_code
        elif in_code or (not lines and s.startswith(("# ", "Issue:"))):
            fallback.append(raw.rstrip() if in_code else _clean_md(s.lstrip("#")))
        else:
            lines.append(f"[{_clean_md(s.lstrip('#'))}]" if s.startswith("#") else
                         ("- " + _clean_md(_BULLET_RE.sub("", s)) if _BULLET_RE.match(s) else _clean_md(s)))
            if len(lines) >= max_lines + 4:
                break
    while lines and lines[-1].startswith("[") and lines[-1].endswith("]"):
        lines.pop()
    return (lines or fallback)[: max_lines + 4]


def _wrap_ansi(styled: str, width: int, sub: str = "") -> list[str]:
    lead_n = len(styled) - len(styled.lstrip(" "))
    out, cur, vis, active = [], styled[:lead_n], lead_n, ""
    for w in styled[lead_n:].split(" "):
        wv = len(_ANSI_RE.sub("", w))
        sep = 1 if vis > (lead_n if not out else len(sub)) else 0
        if sep and vis + sep + wv > width:
            out.append(cur + (_ANSI["reset"] if active else ""))
            cur, vis = sub + active + w, len(sub) + wv
        else:
            cur, vis = cur + (" " if sep else "") + w, vis + sep + wv
        for seq in re.findall(r"\x1b\[[0-9;]*m", w):
            active = "" if seq == _ANSI["reset"] else active + seq
    return out + ([cur] if cur or not out else [])


def _style_summary_line(ln: str) -> str:
    if not ln:
        return ""
    if m := _LINK_MARKER_RE.match(ln):
        return _osc8(m.group(1), style(m.group(2), "bold", "cyan"))
    if ln.startswith("[") and ln.endswith("]"):
        return style(ln, "bold", "cyan")
    s = ln.lstrip(" ")
    if c := {"✓ ": "green", "+ ": "green", "✗ ": "red", "x ": "red", "! ": "yellow"}.get(s[:2]):
        return style(ln, c)
    if s.startswith(f"{glyph('◈', '*')} "):
        return ln[: len(ln) - len(s)] + style(glyph("◈", "*"), "magenta") + " " + _style_inline(s[2:])
    if _FLOW_RE.search(ln) and not s.startswith(("- ", "• ", "· ", "✓ ", "✗ ", "! ", "+ ", "x ")):
        return style(ln, "cyan")
    return _style_inline(ln)


def _wrap_line(ln: str, inner: int) -> list[str]:
    if not ln:
        return [""]
    styled = _style_summary_line(ln)
    plain = _ANSI_RE.sub("", styled)
    s = plain.lstrip(" ")
    is_bullet = s.startswith(("- ", "• ", "✓ ", "✗ ", "! ", "· ", "+ ", "x ", "◈ ", "* "))
    is_heading = s.startswith("[") and "] " in s and not re.search(r"\]\s*(?:──|╌╌|->|-->|→)", s)
    if len(plain) <= inner or "\x1b]8;;" in styled or (_FLOW_RE.search(plain) and not is_bullet and not is_heading):
        return [styled]
    return _wrap_ansi(styled, inner, " " * (len(plain) - len(s) + (2 if is_bullet else 0)))


def stage_summary(title: str, lines: list[str], *, max_lines: int = 200, max_chars: int = 24000) -> None:
    clean: list[str] = []
    for ln in lines:
        if ln is not None:
            r = ln.rstrip()
            if r.strip():
                clean.append(r)
            elif clean and clean[-1] != "":
                clean.append("")
    while clean and clean[-1] == "":
        clean.pop()
    if not clean:
        return
    inner = max(20, min(140, _term_cols() - 6))
    expanded = [w for ln in clean for w in _wrap_line(ln, inner)]
    kept, used = [], 0
    for txt in expanded:
        v = len(_ANSI_RE.sub("", txt))
        if len(kept) >= max_lines or (used + v + 1 > max_chars and kept):
            break
        kept.append(txt); used += v + 1
    while kept and kept[-1] == "":
        kept.pop()
    if (hidden := len(expanded) - len(kept)) > 0:
        kept.append(style(_clip(f"{glyph('…', '...')} (+{hidden} more line{'s' if hidden != 1 else ''}; full details in run.log)", inner), "dim"))
    _box(title, kept, indent="  ")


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

