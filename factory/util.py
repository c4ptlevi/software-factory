"""Small stdlib helpers shared by the factory modules (proofkit's helpers are reused, not duplicated)."""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import proofkit as _pk
from .console import LogLevel, color_enabled, style

IS_WINDOWS = os.name == "nt"
read_json, tail, kill_tree = _pk.read_json, _pk.tail, _pk.kill_tree  # one implementation, shared with the proof kit


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-")[:30].rstrip("-") or "task"
    return f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{slug}"


def log(msg: str, *, level: LogLevel = "info") -> None:
    label = {"info": "INFO", "stage": "STAGE", "success": "OK", "warning": "WARN", "error": "FAIL"}[level]
    text = f"[factory {_dt.datetime.now():%H:%M:%S}] [{label}] {msg}"
    enabled = color_enabled()
    print(re.sub(r"[^\r\n]+", lambda row: style(row[0], level, enabled=enabled), text), flush=True)


def first_line(text: str, limit: int = 72) -> str:
    return next((s for s in (ln.strip().lstrip("#").strip() for ln in text.splitlines()) if s), "task")[:limit]


def python_exe() -> str:
    return sys.executable or "python"


def read_text(path: Path | str, default: str | None = None) -> str | None:
    p = Path(path)
    # utf-8-sig drops the BOM Windows PowerShell 5.1 adds (`Set-Content -Encoding utf8`).
    return p.read_text(encoding="utf-8-sig", errors="replace") if p.exists() else default


def write_text(path: Path | str, text: str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, p)
    return p


def write_json(path: Path | str, obj: Any) -> Path:
    return write_text(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def append_jsonl(path: Path | str, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def extract_json(text: str | None) -> Any:
    """Best-effort: a JSON object from free text (fenced block, else the outermost {...})."""
    if not text:
        return None
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    for candidate in blocks + ([text[start:end + 1]] if 0 <= start < end else []):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    return None


@dataclass
class CmdResult:
    code: int
    out: str
    err: str
    duration: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


def run_cmd(args: list[str] | str, cwd: Path | str | None = None, env: dict[str, str] | None = None,
            timeout: float | None = None, input_text: str | None = None) -> CmdResult:
    """Run a command with stdout and stderr kept apart (git/gh need both); kills the tree on timeout."""
    start = time.time()
    proc = subprocess.Popen(args, cwd=str(cwd) if cwd else None, env=env, shell=isinstance(args, str),
                            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", **({} if IS_WINDOWS else {"start_new_session": True}))
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        return CmdResult(proc.returncode, out or "", err or "", time.time() - start)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        out, err = proc.communicate()
        return CmdResult(124, out or "", err or "", time.time() - start, True)


def merged_env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env
