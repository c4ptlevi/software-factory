"""Thin GitHub Copilot CLI runner with deny-tools, redaction, and session timebound clamping."""
from __future__ import annotations

from contextlib import nullcontext, suppress
import json
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import ui
from .config import factory_env
from .util import IS_WINDOWS, kill_tree, log, merged_env, redact

_REASON_HEAD_RE = re.compile(r"\*\*([^*\n]{3,80})\*\*")
_TRANSIENT_ERR_RE = re.compile(
    r"network fetch failed|failed to fetch oauth|error sending request|connection reset"
    r"|temporary failure|service unavailable|bad gateway|gateway timeout|\b50[234]\b"
    r"|econnreset|enotfound|etimedout|failed native model http",
    re.I,
)

_CHEAT_TOOL_RE = re.compile(
    r"^(?:github-mcp-server|githubiq|web_fetch|web_search|lexical_code_search|semantic_code_search)\b", re.I,
)
_CHEAT_ARG_RE = re.compile(
    r"github\.com/[^/\s\"']+/[^/\s\"']+/pull|api\.github\.com|patch-diff\.githubusercontent\.com"
    r"|refs/pull/|\bgh\s+pr\b|\bgit\s+(?:fetch|pull|ls-remote)\b",
    re.I,
)


@dataclass
class AgentResult:
    exit_code: int
    last_message: str
    duration_sec: float
    timed_out: bool = False
    events_path: Path | None = None
    stderr: str = ""
    tool_calls: list[str] = field(default_factory=list)
    cheat_hits: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cheat_hits


def resolve_copilot(cmd: str) -> str | None:
    return shutil.which(cmd) or (shutil.which(cmd + ".cmd") if IS_WINDOWS else None)


def build_command(cfg: dict, *, agent: str | None = None, model: str | None = None,
                  reasoning_effort: str | None = None, workdir: Path | None = None,
                  extra_dirs: list[Path] | None = None) -> list[str]:
    cop = cfg["copilot"]
    exe = resolve_copilot(cop["command"]) or cop["command"]
    args = [exe, "--output-format", "json", "--silent"]
    if agent:
        args += ["--agent", agent]
    eff_model = model or cop["model"]
    if eff_model:
        args += ["--model", eff_model]
    eff_reason = reasoning_effort or cop["reasoning_effort"]
    if eff_reason:
        args += ["--reasoning-effort", eff_reason]
    if cop["allow_all_tools"]:
        args.append("--allow-all-tools")
    if cop["allow_all_paths"]:
        args.append("--allow-all-paths")
    for tool in cop["deny_tools"]:
        args += ["--deny-tool", tool]
    for d in ([workdir] if workdir else []) + (extra_dirs or []):
        args += ["--add-dir", str(d)]
    args += list(cop["extra_args"])
    return args


def _parse_event(line: str, tool_calls: list[str], echo: bool, cheat_hits: list[str] | None = None,
                 *, state: dict | None = None, workdir: Path | None = None,
                 spinner: ui.Spinner | None = None) -> str | None:
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(ev, dict):
        return None
    etype, data = ev.get("type", ""), ev.get("data") or {}
    st = state if state is not None else {}
    if etype == "session.model_change":
        if m := data.get("newModel"):
            st["model"] = str(m)
        if e := data.get("reasoningEffort"):
            st["effort"] = str(e)
    elif etype == "assistant.turn_start":
        st["reason_buf"] = ""
        if spinner:
            spinner.set("Thinking...")
    elif etype == "assistant.reasoning_delta" and spinner:
        buf = (st.get("reason_buf", "") + str(data.get("deltaContent") or ""))[-300:]
        st["reason_buf"] = buf
        heads = _REASON_HEAD_RE.findall(buf)
        if heads:
            spinner.set(f"Thinking · {heads[-1].strip()}")
    elif etype == "tool.execution_start":
        name = str(data.get("toolName") or data.get("name") or "tool")
        target = ui.format_tool_target(name, data, workdir)
        tool_calls.append(name)
        if cheat_hits is not None:
            m = _CHEAT_TOOL_RE.search(name) or _CHEAT_ARG_RE.search(json.dumps(data, ensure_ascii=False))
            if m:
                cheat_hits.append(f"{name}: {m.group(0)}")
        cid = str(data.get("toolCallId") or f"{name}:{len(tool_calls)}")
        st.setdefault("active", {})[cid] = (name, target, time.monotonic())
        if spinner:
            spinner.bump_tools(f"{name} {target}".strip())
            spinner.set(f"{name} {ui.glyph('·', '-')} {target}" if target else name)
            spinner.maybe_heartbeat()
        elif echo and not data.get("toolCallId"):
            ui.tool_result(name, target, True, 0.0)
    elif etype == "tool.execution_complete":
        cid = str(data.get("toolCallId") or "")
        info = st.get("active", {}).pop(cid, None)
        if echo and info:
            name, target, t0 = info
            ui.tool_result(name, target, bool(data.get("success", True)), time.monotonic() - t0)
        if spinner:
            spinner.set("Thinking...")
            spinner.maybe_heartbeat()
    elif etype == "assistant.message":
        content = data.get("content") or ""
        if content:
            if echo:
                ui.commentary(str(content))
            return str(content)
    elif etype == "result":
        changes = (ev.get("usage") or {}).get("codeChanges")
        if isinstance(changes, dict):
            st["code_changes"] = changes
    return None


def run_agent(prompt: str, cfg: dict, workdir: Path, *, agent: str | None = None,
              model: str | None = None, reasoning_effort: str | None = None,
              timeout_sec: float | None = None, events_path: Path | None = None,
              extra_dirs: list[Path] | None = None, stage_label: str = "",
              heartbeat_sec: float = 600.0, remaining_fn=None) -> AgentResult:
    """Invoke Copilot CLI in `workdir` with prompt on stdin, transient infra retry, redaction, and timeout clamping."""
    cmd = build_command(cfg, agent=agent, model=model, reasoning_effort=reasoning_effort,
                        workdir=workdir, extra_dirs=extra_dirs)
    total_timeout = timeout_sec if timeout_sec is not None else float(cfg["copilot"]["phase_timeout_min"]) * 60.0
    if total_timeout <= 0:
        return AgentResult(124, "", 0.0, timed_out=True, events_path=events_path, stderr="session timebound reached")

    env = merged_env(factory_env(cfg))
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS else {"start_new_session": True}
    max_retries = max(0, int(cfg["copilot"]["infra_retries"]))
    base_delay = max(0.0, float(cfg["copilot"]["infra_retry_backoff_sec"]))
    deadline = time.monotonic() + total_timeout

    def _once(timeout: float) -> AgentResult:
        start = time.time()
        proc = subprocess.Popen(cmd, cwd=str(workdir), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **group)
        assert proc.stdin and proc.stdout and proc.stderr
        timed_out, err_chunks = [False], []
        timer = threading.Timer(timeout, lambda: (timed_out.__setitem__(0, True), kill_tree(proc.pid)))
        timer.daemon = True
        timer.start()
        def _safe(fn):
            with suppress(OSError):
                fn()
        feed = threading.Thread(target=_safe, args=(lambda: (proc.stdin.write(prompt), proc.stdin.close()),), daemon=True)
        drain = threading.Thread(target=_safe, args=(lambda: err_chunks.append(proc.stderr.read()),), daemon=True)
        feed.start(); drain.start()

        echo, tool_calls, cheat_hits, last_message, raw_lines = bool(cfg["copilot"]["echo"]), [], [], "", []
        ev_state: dict = {"model": model or cfg["copilot"].get("model"),
                          "effort": reasoning_effort or cfg["copilot"].get("reasoning_effort")}
        if events_path:
            events_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            spin_ctx = (ui.Spinner("Starting agent...", prefix=stage_label or agent or "agent",
                                   heartbeat_sec=heartbeat_sec, remaining_fn=remaining_fn)
                        if echo else nullcontext())
            with spin_ctx as spin, (events_path.open("w", encoding="utf-8") if events_path else nullcontext()) as ev_fp:
                for raw in proc.stdout:
                    clean = redact(raw.rstrip("\r\n"))
                    raw_lines.append(clean)
                    if ev_fp:
                        ev_fp.write(clean + "\n"); ev_fp.flush()
                    if msg := _parse_event(clean, tool_calls, echo, cheat_hits, state=ev_state, workdir=workdir, spinner=spin):
                        last_message = msg
        finally:
            proc.wait(); timer.cancel(); feed.join(timeout=2.0); drain.join(timeout=2.0)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                with suppress(OSError):
                    s.close()

        dur = time.time() - start
        if echo:
            ui.stage_footer(dur, len(tool_calls), ev_state.get("code_changes"),
                            model=ev_state.get("model"), effort=ev_state.get("effort"))
        stderr_text = redact("".join(err_chunks))
        if cheat_hits:
            stderr_text = f"Anti-cheat violation (PR/remote lookup blocked): {'; '.join(cheat_hits)}\n{stderr_text}".strip()
        return AgentResult(124 if timed_out[0] else proc.returncode, last_message or "\n".join(raw_lines).strip(),
                           dur, timed_out=timed_out[0], events_path=events_path, stderr=stderr_text,
                           tool_calls=tool_calls, cheat_hits=cheat_hits)

    for attempt in range(max_retries + 1):
        if (rem := deadline - time.monotonic()) <= 0:
            return AgentResult(124, "", total_timeout, timed_out=True, events_path=events_path, stderr="session timebound reached")
        res = _once(rem)
        transient = (not res.ok and not res.timed_out and not res.cheat_hits and not res.tool_calls
                     and bool(_TRANSIENT_ERR_RE.search(f"{res.stderr}\n{res.last_message}")))
        delay = min(base_delay * (2 ** attempt), max(0.0, deadline - time.monotonic() - 1.0))
        if not transient or attempt >= max_retries or delay <= 0:
            return res
        log(f"Transient CLI error in {stage_label or agent or 'agent'}; retrying in {delay:.1f}s ({attempt + 1}/{max_retries})", level="warning")
        time.sleep(delay)
    raise AssertionError("unreachable")
