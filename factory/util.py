"""Small stdlib helpers shared by every factory module."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

IS_WINDOWS = os.name == "nt"
NEXT = "next"  # a stage handler's "continue with the next stage of the configured pipeline"


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str | None) -> _dt.datetime | None:
    if not ts:
        return None
    try:
        return _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def slugify(text: str, maxlen: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (slug[:maxlen].rstrip("-")) or "task"


def new_run_id(title: str) -> str:
    return f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{slugify(title, 30)}"


def log(msg: str) -> None:
    stamp = _dt.datetime.now().strftime("%H:%M:%S")
    print(f"[factory {stamp}] {msg}", flush=True)


# ---------------------------------------------------------------- files / json

def read_text(path: Path | str, default: str | None = None) -> str | None:
    p = Path(path)
    if not p.exists():
        return default
    # utf-8-sig drops the BOM Windows PowerShell 5.1 adds (`Set-Content -Encoding utf8`), which json.loads rejects.
    return p.read_text(encoding="utf-8-sig", errors="replace")


def write_text(path: Path | str, text: str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, p)
    return p


def read_json(path: Path | str, default: Any = None) -> Any:
    text = read_text(path)
    if text is None:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def write_json(path: Path | str, obj: Any) -> Path:
    return write_text(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def append_jsonl(path: Path | str, obj: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def extract_json(text: str | None) -> Any:
    """Best-effort: parse a JSON object from free text (fenced block or first {...})."""
    if not text:
        return None
    for block in re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S):
        try:
            return json.loads(block)
        except json.JSONDecodeError:
            continue
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return None


# ---------------------------------------------------------------- hashing

def normalized_bytes(data: bytes) -> bytes:
    """Text files are hashed with LF line endings so autocrlf checkouts verify identically."""
    if b"\0" in data:
        return data
    return data.replace(b"\r\n", b"\n")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path | str) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    return sha256_bytes(normalized_bytes(p.read_bytes()))


# ---------------------------------------------------------------- processes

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


def kill_tree(pid: int) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            os.killpg(os.getpgid(pid), 9)
    except Exception:
        pass


def run_cmd(
    args: list[str] | str,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = False,
    input_text: str | None = None,
) -> CmdResult:
    """Run a command (list = argv, str = shell) and capture text output; kills the tree on timeout."""
    shell = isinstance(args, str)
    start = time.time()
    kwargs: dict[str, Any] = {}
    if not IS_WINDOWS:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        args,
        cwd=str(cwd) if cwd else None,
        env=env,
        shell=shell,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )
    timed_out = False
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        out, err = proc.communicate()
    res = CmdResult(proc.returncode if not timed_out else 124, out or "", err or "", time.time() - start, timed_out)
    if check and not res.ok:
        shown = args if isinstance(args, str) else " ".join(args)
        raise RuntimeError(f"command failed ({res.code}): {shown}\n{res.err or res.out}")
    return res


def merged_env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env


def tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return "…(truncated)…\n" + text[-limit:]


def first_line(text: str, limit: int = 72) -> str:
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:limit]
    return "task"


def python_exe() -> str:
    return sys.executable or "python"


def uniq(items: Iterable[Any]) -> list[Any]:
    seen: set[Any] = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
