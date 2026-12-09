"""Wrapper around the GitHub Copilot CLI in non-interactive (-p) mode with JSONL output."""
from __future__ import annotations

import json
import hashlib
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

from .config import FACTORY_ROOT, factory_env
from .metrics import MetricsRecorder, IO_ERRORS
from .util import IS_WINDOWS, kill_tree, log, merged_env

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
    operation_id: str | None = None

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
        add_dirs: Iterable[str] | None = None,
        deny: Iterable[str] = (),
        skill_dirs: list[str] | None = None,
        agent: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        timeout_min: float | None = None,
        env_extra: dict[str, str | None] | None = None,
        label: str = "",
        metrics_context: dict | None = None,
    ) -> AgentResult:
        """One Copilot call; with `session` it resumes that session, otherwise it starts a new one."""
        session_id = session or str(uuid.uuid4())
        log_path.parent.mkdir(parents=True, exist_ok=True)
        candidate = log_path
        while True:
            if candidate.exists() or any(candidate.with_suffix(suffix).exists()
                                         for suffix in (".usage.json", ".metrics.json")):
                candidate = log_path.with_name(log_path.stem + "-" + str(uuid.uuid4())[:12] + log_path.suffix)
                continue
            try:
                with candidate.open("x", encoding="utf-8"):
                    pass
                break
            except FileExistsError:
                continue
        log_path = candidate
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

        start = time.monotonic()
        recorder = MetricsRecorder(self.home)
        operation_id = recorder.start({
            **(metrics_context or {}), "step": "invocation", "session_id": session_id,
            "resumed": bool(session), "log_path": str(log_path), "usage_path": str(usage_path),
            "requested_model": model or self.cfg["copilot"]["model"],
            "maintenance": not (metrics_context or {}).get("run_id"),
        })
        recorder.receipt(operation_id)
        env["FACTORY_METRICS_PARENT"] = operation_id
        lines: list[str] = []
        kwargs: dict[str, Any] = {}
        if not IS_WINDOWS:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, **kwargs,
            )
        except BaseException:
            recorder.finish(operation_id, {"outcome": "interrupted", "causes": ["agent_exit"],
                                           "duration_seconds": time.monotonic() - start})
            recorder.close()
            raise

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
        except BaseException:
            recorder.close()
            raise
        reader.join(timeout=30)
        if not reader.is_alive() and proc.stdout is not None:
            proc.stdout.close()

        info = parse_events(lines)
        code = info["exit_code"] if info["exit_code"] is not None else proc.returncode
        if timed_out:
            code = 124
        usage = None
        usage_digest = None
        try:
            if usage_path.exists():
                data = usage_path.read_bytes()
                usage_digest = hashlib.sha256(data).hexdigest()
                usage = json.loads(data.decode("utf-8-sig"))
        except IO_ERRORS as exc:
            recorder.warn(f"{usage_path}: {exc}")
        duration = time.monotonic() - start
        recorder.observe(operation_id, {"source_kind": "usage", "source_identity": str(usage_path),
                                        "raw_usage": usage})
        recorder.finish(operation_id, {"process_exit": int(code or 0), "timed_out": timed_out,
                                       "duration_seconds": duration, "usage_observed": True,
                                       "usage_sha256": usage_digest,
                                       "causes": ["timeout"] if timed_out else ["agent_exit"] if code else []})
        recorder.close()
        return AgentResult(
            session_id=session_id, exit_code=int(code or 0), final_message=info["final"], log_path=log_path,
            usage=usage, skills_invoked=info["skills_invoked"], skills_loaded=info["skills_loaded"],
            tools_used=info["tools"], duration=duration, timed_out=timed_out, operation_id=operation_id,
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
