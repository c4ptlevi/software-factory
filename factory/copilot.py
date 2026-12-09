"""Wrapper around the GitHub Copilot CLI in non-interactive (-p) mode with JSONL output."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .config import FACTORY_ROOT, factory_env, get
from .util import IS_WINDOWS, kill_tree, log, merged_env, read_json

SKILL_EVENT_TYPES = ("skill.invoked", "skill.invoked_ref")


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
        cmd = get(self.cfg, "copilot.command", "copilot")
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

    def build_argv(
        self,
        prompt: str,
        *,
        agent: str | None,
        session_id: str,
        resume: bool,
        usage_path: Path | None,
        add_dirs: Iterable[str],
        deny: Iterable[str],
        model: str | None,
        effort: str | None,
    ) -> list[str]:
        argv, is_batch = self.base_command()
        argv += ["-p", prompt, "--output-format", "json"]
        argv += ["--resume", session_id] if resume else ["--session-id", session_id]
        if agent and not resume:
            argv += ["--agent", agent]
        if get(self.cfg, "copilot.allow_all_tools", True):
            argv.append("--allow-all-tools")
        if get(self.cfg, "copilot.allow_all_paths", False):
            argv.append("--allow-all-paths")
        for d in add_dirs:
            argv += ["--add-dir", str(d)]
        for rule in list(get(self.cfg, "copilot.deny_tools", [])) + list(deny):
            argv += ["--deny-tool", rule]
        model = model or get(self.cfg, "copilot.model")
        if model:
            argv += ["--model", model]
        effort = effort or get(self.cfg, "copilot.reasoning_effort")
        if effort:
            argv += ["--reasoning-effort", effort]
        credits = get(self.cfg, "copilot.max_ai_credits_per_phase")
        if credits:
            argv += ["--max-ai-credits", str(credits)]
        if usage_path:
            argv += ["--usage-output-file", str(usage_path)]
        argv += list(get(self.cfg, "copilot.extra_args", []))
        if is_batch:
            argv = [argv[0]] + [self._safe_for_batch(a) for a in argv[1:]]
        return argv

    # ------------------------------------------------------------------ run
    def run(
        self,
        prompt: str,
        *,
        cwd: Path,
        log_path: Path,
        agent: str | None = None,
        session_id: str | None = None,
        resume: bool = False,
        add_dirs: Iterable[str] | None = None,
        deny: Iterable[str] = (),
        skill_dirs: list[str] | None = None,
        model: str | None = None,
        effort: str | None = None,
        timeout_min: float | None = None,
        env_extra: dict[str, str | None] | None = None,
        label: str = "",
    ) -> AgentResult:
        session_id = session_id or str(uuid.uuid4())
        log_path.parent.mkdir(parents=True, exist_ok=True)
        usage_path = log_path.with_suffix(".usage.json")
        if add_dirs is None:
            add_dirs = [str(self.root), str(self.home)]
        argv = self.build_argv(
            prompt, agent=agent, session_id=session_id, resume=resume, usage_path=usage_path,
            add_dirs=add_dirs, deny=deny, model=model, effort=effort,
        )
        dirs = self.default_skill_dirs() if skill_dirs is None else skill_dirs
        existing = os.environ.get("COPILOT_SKILLS_DIRS")
        skills_env = ",".join([d for d in dirs] + ([existing] if existing else []))
        env = merged_env({**factory_env(self.cfg), "COPILOT_SKILLS_DIRS": skills_env or None,
                          "FACTORY_ACTIVE": "1", **(env_extra or {})})
        timeout = 60 * float(timeout_min or get(self.cfg, "copilot.phase_timeout_min", 60))
        echo = bool(get(self.cfg, "copilot.echo", True))
        log(f"copilot {'resume' if resume else 'start'} {label or agent or ''} session={session_id[:8]}")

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
                            _echo_event(line)
                        except Exception as exc:  # noqa: BLE001
                            show = False
                            log(f"(echo disabled: {exc!r})")

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            log(f"phase timed out after {timeout / 60:.0f} min; killing copilot")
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


def _is_delta(line: str) -> bool:
    """Streaming token deltas (thousands per phase) carry nothing the factory uses."""
    return bool(_DELTA_RX.match(line))


def _tool_hint(args: Any) -> str:
    if isinstance(args, dict):
        hint = args.get("path") or args.get("command") or args.get("skill") or args.get("pattern") or ""
    elif isinstance(args, str):  # custom tools (apply_patch) send raw text
        files = _PATCH_FILE_RX.findall(args)
        hint = ", ".join(f.strip() for f in files) if files else args
    else:
        hint = ""
    return str(hint).replace("\n", " ")[:100]


def _echo_event(line: str) -> None:
    line = line.strip()
    if not line.startswith("{"):
        if line:
            print(f"    | {line[:200]}", flush=True)
        return
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return
    etype = ev.get("type")
    data = ev.get("data") or {}
    if etype == "tool.execution_start":
        print(f"    > {data.get('toolName')}: {_tool_hint(data.get('arguments'))}", flush=True)
    elif etype in SKILL_EVENT_TYPES:
        print(f"    * skill loaded: {data.get('name')}", flush=True)
    elif etype == "assistant.message":
        content = (data.get("content") or "").strip().replace("\n", " ")
        if content:
            print(f"    ~ {content[:220]}", flush=True)
