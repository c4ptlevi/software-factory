"""Small stdlib helpers shared across the factory engine."""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from string import Template
import threading
from typing import Any

IS_WINDOWS = os.name == "nt"
REDACTED = "[REDACTED]"
_START = r"(?:(?<=\\[nrt])|\b)"
_CRED_NAME = r"((?:[A-Z][A-Z0-9_]*)?(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|ACCESS_KEY)[A-Z0-9_]*)"
SECRETS = (
    (re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)(?:[A-Za-z0-9+/=\s]|\\[nrt])+"), r"\1" + REDACTED),
    (re.compile(_START + r"(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{20,}|"
                r"AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})\b"), REDACTED),
    (re.compile(r"(?i)" + _START + r"(authorization\s*:\s*(?:bearer|token|basic)\s+)[A-Za-z0-9._~+/=-]{12,}"),
     r"\1" + REDACTED),
    (re.compile(_START + _CRED_NAME + r"(\s*[=:]\s*\\?[\"'])[^\s\"'\\]{8,}"), r"\1\2" + REDACTED),
    (re.compile(_START + _CRED_NAME + r"(\s*[=:]\s*)(?=[\w\-./+=]*\d)[\w\-./+=]{12,}"), r"\1\2" + REDACTED),
    (re.compile(r"(://[^/\s:@\"'\\]+:)[^/\s@\"'\\]{6,}@"), r"\1" + REDACTED + "@"),
)


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-")[:30].rstrip("-") or "task"
    return f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{slug}"


def log(msg: str, *, level: str = "info") -> None:
    from .ui import log_line
    log_line(msg, level=level)


def first_line(text: str, limit: int = 72) -> str:
    return next((s for s in (ln.strip().lstrip("#").strip() for ln in text.splitlines()) if s), "task")[:limit]


def read_text(path: Path | str, default: str | None = None) -> str | None:
    p = Path(path)
    return p.read_text(encoding="utf-8-sig", errors="replace") if p.exists() else default


def write_text(path: Path | str, text: str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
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


def tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else f"...(truncated {len(text) - limit} chars)\n{text[-limit:]}"


def redact(text: str) -> str:
    for rx, repl in SECRETS:
        text = rx.sub(repl, text)
    return text


def render(template_path: Path, **values: str) -> str:
    """Strict `$placeholder` template rendering — fails rather than leak a literal `$name`."""
    tmpl = Template(template_path.read_text(encoding="utf-8"))
    return tmpl.substitute({k: "" if v is None else str(v) for k, v in values.items()})


def extract_json(text: str | None) -> Any:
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


def kill_tree(pid: int) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:
        pass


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
    start = time.time()
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS else {"start_new_session": True}
    proc = subprocess.Popen(args, cwd=str(cwd) if cwd else None, env=env, shell=isinstance(args, str),
                            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", **group)
    out_buf, err_buf = [], []
    def _drain(stream, buf):
        with suppress(OSError):
            buf.append(stream.read())
    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
    t_out.start(); t_err.start()
    if input_text is not None and proc.stdin:
        def _feed():
            with suppress(OSError):
                proc.stdin.write(input_text); proc.stdin.close()
        threading.Thread(target=_feed, daemon=True).start()
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    timed_out = False
    try:
        while proc.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                kill_tree(proc.pid)
                break
            slice_sec = min(0.2, max(0.01, deadline - time.monotonic())) if deadline is not None else 0.2
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=slice_sec)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)
        t_out.join(timeout=2.0); t_err.join(timeout=2.0)
    except KeyboardInterrupt:
        kill_tree(proc.pid)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)
        raise
    finally:
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s:
                with suppress(OSError):
                    s.close()
    return CmdResult(124 if timed_out else (proc.returncode or 0), "".join(out_buf), "".join(err_buf),
                     time.time() - start, timed_out)


def sanitize_git_config_env(env: dict[str, str]) -> dict[str, str]:
    """Repack `GIT_CONFIG_*` pairs, dropping empty/orphaned entries that break Windows `git`."""
    raw = env.get("GIT_CONFIG_COUNT")
    if raw is None:
        return env
    try:
        cnt = int(raw)
    except ValueError:
        cnt = 0
    pairs = [(env.get(f"GIT_CONFIG_KEY_{i}", ""), env.get(f"GIT_CONFIG_VALUE_{i}", "")) for i in range(max(0, cnt))]
    valid = [(k, v) for k, v in pairs if k and v]
    for k in [k for k in env if k == "GIT_CONFIG_COUNT" or k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        env.pop(k, None)
    if valid:
        env["GIT_CONFIG_COUNT"] = str(len(valid))
        for i, (k, v) in enumerate(valid):
            env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def merged_env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key, value in (extra or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return sanitize_git_config_env(env)


def parse_frontmatter(text: str) -> tuple[dict[str, str] | None, str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", text, re.S)
    if not m:
        return None, text
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta, m.group(2)
