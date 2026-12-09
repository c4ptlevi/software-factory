"""Wrapper around the GitHub Copilot CLI in non-interactive (-p) mode with JSONL output."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .config import FACTORY_ROOT, factory_env
from .console import Role, color_enabled, style
from .util import IS_WINDOWS, kill_tree, log, merged_env, read_json

SKILL_EVENT_TYPES = ("skill.invoked",)  # observed in session-state logs; -p json output reports the skill tool call


@dataclass
class AgentResult:
    session_id: str
    exit_code: int
    final_message: str
    log_path: Path
    usage: dict | None = None
    skills_invoked: list[dict] = field(default_factory=list)
    skills_loaded: list[str] = field(default_factory=list)
    tools_used: dict[str, int] = field(default_factory=dict)
    duration: float = 0.0
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    @property
    def skill_names(self) -> list[str]:
        return sorted({s["name"] for s in self.skills_invoked})


def parse_events(lines: Iterable[str]) -> dict[str, Any]:
    """Extract final message, exit code, skills (loaded + invoked) and tool counts from Copilot JSONL events."""
    info: dict[str, Any] = {
        "final": "", "last": "", "exit_code": None, "skills_loaded": [], "skills_invoked": [],
        "tools": {}, "session_id": None, "events": 0,
    }
    seen_invocations: set[tuple[str, str]] = set()
    for raw in lines:
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        info["events"] += 1
        etype = ev.get("type", "")
        data = ev.get("data") or {}
        if etype == "session.start":
            info["session_id"] = data.get("sessionId") or info["session_id"]
        elif etype == "session.skills_loaded":
            info["skills_loaded"] = sorted({s.get("name") for s in data.get("skills", []) if s.get("name")})
        elif etype in SKILL_EVENT_TYPES:
            name = data.get("name")
            key = (name or "", ev.get("id") or str(data.get("invokedAtTurn")))
            if name and key not in seen_invocations:
                seen_invocations.add(key)
                info["skills_invoked"].append({
                    "name": name, "path": data.get("path"), "source": data.get("source"),
                    "via": etype, "ts": ev.get("timestamp"), "event_id": ev.get("id"),
                })
        elif etype == "tool.execution_start":
            tool = data.get("toolName") or "?"
            info["tools"][tool] = info["tools"].get(tool, 0) + 1
            if tool == "skill":
                args = data.get("arguments")
                name = args.get("skill") if isinstance(args, dict) else None
                if name:
                    info["skills_invoked"].append({
                        "name": name, "path": None, "source": "tool-call", "via": "tool.skill",
                        "ts": ev.get("timestamp"), "event_id": ev.get("id"),
                    })
        elif etype == "assistant.message":
            content = (data.get("content") or "").strip()
            if content:
                info["last"] = content
                if data.get("phase") == "final_answer":
                    info["final"] = content
        elif etype == "result":
            info["exit_code"] = ev.get("exitCode")
            info["session_id"] = ev.get("sessionId") or info["session_id"]
    # A skill seen through both the tool call and the skill.invoked event counts once per session.
    by_name: dict[str, dict] = {}
    for item in info["skills_invoked"]:
        cur = by_name.get(item["name"])
        if cur is None or (cur["via"] == "tool.skill" and item["via"] != "tool.skill"):
            by_name[item["name"]] = item
    info["skills_invoked"] = list(by_name.values())
    info["final"] = info["final"] or info["last"]
    return info


class CopilotRunner:
    def __init__(self, cfg: dict, home: Path, root: Path = FACTORY_ROOT):
        self.cfg = cfg
        self.home = home
        self.root = root

    # ------------------------------------------------------------------ command
    def base_command(self) -> tuple[list[str], bool]:
        cmd = self.cfg["copilot"]["command"]
        argv = list(cmd) if isinstance(cmd, list) else [cmd]
        resolved = shutil.which(argv[0]) or argv[0]
        argv[0] = resolved
        is_batch = IS_WINDOWS and resolved.lower().endswith((".cmd", ".bat"))
        return argv, is_batch

    @staticmethod
    def _safe_for_batch(arg: str) -> str:
        # cmd.exe re-parses .cmd shim arguments; quotes and % would break quoting.
        return arg.replace('"', "'").replace("%", " percent").replace("\n", " ")

    def default_skill_dirs(self) -> list[str]:
        return [str(self.home / "skills")]

    def build_argv(self, prompt: str, *, session_id: str, resume: bool, usage_path: Path, add_dirs: Iterable[str],
                   deny: Iterable[str], agent: str | None, model: str | None, reasoning_effort: str | None) -> list[str]:
        cc = self.cfg["copilot"]
        argv, is_batch = self.base_command()
        options = {"--resume" if resume else "--session-id": session_id, "--agent": None if resume else agent,
                   "--model": model or cc["model"], "--reasoning-effort": reasoning_effort or cc["reasoning_effort"],
                   "--max-ai-credits": cc["max_ai_credits_per_phase"], "--usage-output-file": usage_path}
        switches = {"--allow-all-tools": cc["allow_all_tools"], "--allow-all-paths": cc["allow_all_paths"]}
        argv += ["-p", prompt, "--output-format", "json", *(x for k, v in options.items() if v for x in (k, str(v))),
                 *(k for k, on in switches.items() if on), *(x for d in add_dirs for x in ("--add-dir", str(d))),
                 *(x for r in [*cc["deny_tools"], *deny] for x in ("--deny-tool", r)), *cc["extra_args"]]
        return [argv[0], *map(self._safe_for_batch, argv[1:])] if is_batch else argv

    # ------------------------------------------------------------------ run
    def run(
        self,
        prompt: str,
        *,
        cwd: Path,
        log_path: Path,
        session: str | None = None,
        new_session: str | None = None,
        add_dirs: Iterable[str] | None = None,
        deny: Iterable[str] = (),
        skill_dirs: list[str] | None = None,
        agent: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        timeout_min: float | None = None,
        env_extra: dict[str, str | None] | None = None,
        label: str = "",
        worktree: Path | None = None,
        run_dir: Path | None = None,
    ) -> AgentResult:
        """One Copilot call; with `session` it resumes that session, otherwise it starts one (id `new_session`)."""
        session_id = session or new_session or str(uuid.uuid4())
        log_path.parent.mkdir(parents=True, exist_ok=True)
        usage_path = log_path.with_suffix(".usage.json")
        argv = self.build_argv(
            prompt, session_id=session_id, resume=bool(session), usage_path=usage_path,
            add_dirs=[str(self.root), str(self.home)] if add_dirs is None else add_dirs, deny=deny, agent=agent,
            model=model, reasoning_effort=reasoning_effort)
        dirs = self.default_skill_dirs() if skill_dirs is None else skill_dirs
        skills_env = ",".join([*dirs, *filter(None, [os.environ.get("COPILOT_SKILLS_DIRS")])])
        env = merged_env({**factory_env(self.cfg), "COPILOT_SKILLS_DIRS": skills_env or None,
                          "FACTORY_ACTIVE": "1", **(env_extra or {})})
        timeout = 60 * (timeout_min or self.cfg["copilot"]["phase_timeout_min"])
        echo = self.cfg["copilot"]["echo"]
        log(f"copilot {'resume' if session else 'start'} {label or agent or ''} session={session_id[:8]}")
        worktree = worktree if worktree is not None else cwd
        if echo:
            try:
                width = _console_width()
                _print_console(_log_reference(log_path), width=width, limited=False)
                _print_console(f"wt: {worktree}", width=width, limited=False)
                if run_dir is not None:
                    _print_console(f"run: {run_dir}", width=width, limited=False)
            except Exception as exc:  # noqa: BLE001
                echo = False
                log(f"(echo disabled: {exc!r})", level="warning")

        start = time.time()
        lines: list[str] = []
        kwargs: dict[str, Any] = {}
        if not IS_WINDOWS:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, **kwargs,
        )

        def pump() -> None:
            assert proc.stdout is not None
            show = echo
            with log_path.open("w", encoding="utf-8") as fh:
                for line in proc.stdout:
                    # Keep draining no matter what: a reader that stops makes copilot block on a full pipe forever.
                    if _is_delta(line):
                        continue
                    fh.write(line)
                    fh.flush()
                    lines.append(line)
                    if show:
                        try:
                            _echo_event(line, worktree=worktree, run_dir=run_dir, log_path=log_path)
                        except Exception as exc:  # noqa: BLE001
                            show = False
                            log(f"(echo disabled: {exc!r})", level="warning")

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            log(f"phase timed out after {timeout / 60:.0f} min; killing copilot", level="error")
            kill_tree(proc.pid)
            proc.wait()
        reader.join(timeout=30)
        if not reader.is_alive() and proc.stdout is not None:
            proc.stdout.close()

        info = parse_events(lines)
        code = info["exit_code"] if info["exit_code"] is not None else proc.returncode
        if timed_out:
            code = 124
        return AgentResult(
            session_id=session_id, exit_code=int(code or 0), final_message=info["final"], log_path=log_path,
            usage=read_json(usage_path), skills_invoked=info["skills_invoked"], skills_loaded=info["skills_loaded"],
            tools_used=info["tools"], duration=time.time() - start, timed_out=timed_out,
        )


_DELTA_RX = re.compile(r'^\{"type":\s*"[\w.]+_delta"')
_PATCH_FILE_RX = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
_UPSTREAM_NOTICE_RX = re.compile(r"\[(?:Output truncated\.[^\r\n]*|Truncated [^\r\n]*)\]")


def _is_delta(line: str) -> bool:
    """Streaming token deltas (thousands per phase) carry nothing the factory uses."""
    return bool(_DELTA_RX.match(line))


def _display_roots(worktree: Path | None, run_dir: Path | None) -> list[tuple[str, re.Pattern[str], str]]:
    roots = []
    for alias, path in (("wt:", worktree), ("run:", run_dir)):
        if path is None:
            continue
        root = str(path)
        windows = bool(re.match(r"^[A-Za-z]:[\\/]|^[\\/]{2}", root))
        separators = "\\/" if windows else "/"
        root = root.rstrip(separators) or root[:1]
        pattern = "".join(r"[\\/]" if windows and c in separators else re.escape(c) for c in root)
        roots.append((root, alias, re.compile(pattern, re.I if windows else 0), separators))
    # Stable sorting gives the worktree priority when roots are equal.
    roots.sort(key=lambda item: len(item[0]), reverse=True)
    return [(alias, pattern, separators) for _, alias, pattern, separators in roots]


def _display_path(path: str, *, worktree: Path | None = None, run_dir: Path | None = None) -> str:
    for alias, pattern, separators in _display_roots(worktree, run_dir):
        match = pattern.match(path)
        if match:
            suffix = path[match.end():]
            if not suffix or suffix[0] in separators or match.group()[-1] in separators:
                if not suffix.strip(separators):
                    return alias
                return alias + (suffix if suffix[0] in separators else match.group()[-1] + suffix)
    return path


def _display_command(command: str, *, worktree: Path | None, run_dir: Path | None) -> str:
    for alias, pattern, separators in _display_roots(worktree, run_dir):
        def substitute(match: re.Match[str]) -> str:
            before = command[match.start() - 1] if match.start() else ""
            after = command[match.end():match.end() + 1]
            ends_in_separator = match.group()[-1] in separators
            if before and before not in " \t\r\n'\"=(":
                return match.group()
            if after and after not in separators + " \t\r\n'\";|&)" and not ends_in_separator:
                return match.group()
            # A root containing spaces is only unambiguous in a quoted span.
            if any(c.isspace() for c in match.group()) and before not in ("'", '"'):
                return match.group()
            if before in ("'", '"') and before not in command[match.end():]:
                return match.group()
            replacement = alias
            if ends_in_separator and after and after not in separators + " \t\r\n'\";|&)":
                replacement += match.group()[-1]
            return replacement

        command = pattern.sub(substitute, command)
    return command


def _visible(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    escapes = {"\n": r"\n", "\t": r"\t"}
    return re.sub(r"[\x00-\x1f\x7f]", lambda m: escapes.get(m[0], f"\\x{ord(m[0]):02x}"), text)


def _tool_hint(args: Any, *, worktree: Path | None = None, run_dir: Path | None = None) -> str:
    if isinstance(args, dict):
        primary = next((key for key in ("path", "command", "skill", "pattern") if args.get(key)), None)
        if primary is None:
            hint = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
        else:
            hint = str(args[primary])
            if primary == "path":
                hint = _display_path(hint, worktree=worktree, run_dir=run_dir)
            else:
                hint = _display_command(hint, worktree=worktree, run_dir=run_dir)
            remaining = {key: value for key, value in args.items() if key != primary}
            if remaining:
                hint += " " + json.dumps(remaining, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(args, str):  # custom tools (apply_patch) send raw text
        files = _PATCH_FILE_RX.findall(args)
        hint = (", ".join(_display_path(f.strip(), worktree=worktree, run_dir=run_dir) for f in files)
                if files else _display_command(args, worktree=worktree, run_dir=run_dir))
    else:
        hint = ""
    return _visible(hint)


def _layout_preview(text: str, *, prefix: str, width: int | None,
                    max_lines: int = 4) -> tuple[list[str], bool]:
    if width is None:
        return [prefix + text], False
    decoration = prefix[:min(len(prefix), max(0, width - 5))]
    columns = width - len(decoration)
    budget = max_lines * columns
    abbreviated = width >= 20 and len(text) > budget
    if abbreviated:
        head = (budget - 3 + 1) // 2
        tail = (budget - 3) // 2
        text = text[:head] + "..." + text[len(text) - tail:]
    rows = [decoration + text[i:i + columns] for i in range(0, len(text), columns)]
    return rows or [decoration], abbreviated


def _console_width(width: int | None = None, is_tty: bool | None = None) -> int | None:
    if not (sys.stdout.isatty() if is_tty is None else is_tty):
        return None
    if width is None:
        try:
            width = shutil.get_terminal_size(fallback=(80, 24)).columns
        except (OSError, ValueError):
            width = 80
    return width if width > 0 else 80


def _print_console(text: str, *, width: int | None, limited: bool = True, role: Role = "muted") -> bool:
    text = _visible(text)
    rows, abbreviated = _layout_preview(text, prefix="    ", width=width,
                                        max_lines=4 if limited else max(1, len(text)))
    enabled = color_enabled()
    print("\n".join(style(row, role, enabled=enabled) for row in rows), flush=True)
    return abbreviated


def _log_reference(log_path: Path | None) -> str:
    if log_path is None:
        return "received-event log unavailable"
    return f"received-event log (only received content saved): {log_path}"


def _echo_event(line: str, *, worktree: Path | None = None, run_dir: Path | None = None,
                log_path: Path | None = None, width: int | None = None, is_tty: bool | None = None) -> None:
    width = _console_width(width, is_tty)
    line = line.rstrip("\r\n")
    preview = None
    role: Role = "info"
    summary = False
    if not line.lstrip().startswith("{"):
        if line.strip():
            preview = f"| {line}"
    else:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        etype = ev.get("type")
        data = ev.get("data") or {}
        if etype == "tool.execution_start":
            role = "tool"
            args = data.get("arguments")
            hint = _tool_hint(args, worktree=worktree, run_dir=run_dir)
            preview = f"> {data.get('toolName')}: {hint}"
            summary = isinstance(args, str) and bool(_PATCH_FILE_RX.search(args))
        elif etype in SKILL_EVENT_TYPES:
            role = "success"
            preview = f"* skill loaded: {data.get('name')}"
        elif etype == "assistant.message":
            role = "assistant"
            content = data.get("content") or ""
            if content.strip():
                preview = f"~ {content}"
        elif etype == "tool.execution_complete":
            result = data.get("result") or {}
            notices = {}
            for field in ("content", "detailedContent"):
                content = result.get(field)
                if isinstance(content, str):
                    for row in content.splitlines():
                        if _UPSTREAM_NOTICE_RX.fullmatch(row.strip()):
                            notices[row.strip()] = None
            if notices:
                _print_console(f"[tool output truncated upstream] toolCallId={data.get('toolCallId') or 'unavailable'}",
                               width=width, limited=False, role="warning")
                for notice in notices:
                    _print_console(notice, width=width, limited=False, role="warning")
                _print_console(_log_reference(log_path), width=width, limited=False)
    if preview is not None:
        abbreviated = _print_console(preview, width=width, role=role)
        if abbreviated:
            _print_console("[factory display abbreviated]", width=width, limited=False, role="warning")
        if summary:
            _print_console("[factory argument summary]", width=width, limited=False, role="warning")
        if abbreviated or summary:
            _print_console(_log_reference(log_path), width=width, limited=False)
