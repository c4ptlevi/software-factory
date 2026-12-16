"""Thin GitHub Copilot CLI runner with deny-tools, redaction, and session timebound clamping."""
from __future__ import annotations

from contextlib import nullcontext, suppress
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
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
_ANTI_CHEAT_EXTRA_ARGS = (
    "--disable-builtin-mcps",
    "--excluded-tools",
    "web_fetch",
    "web_search",
    "lexical_code_search",
    "semantic_code_search",
)
_ANTI_CHEAT_DENY_TOOLS = (
    "shell(git fetch)",
    "shell(git pull)",
    "shell(git ls-remote)",
    "shell(curl)",
    "shell(wget)",
    "shell(Invoke-WebRequest)",
    "shell(Invoke-RestMethod)",
    "shell(iwr)",
    "shell(irm)",
    "url(https://github.com)",
    "url(https://*.github.com)",
    "url(https://*.githubusercontent.com)",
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
    skills: list[str] = field(default_factory=list)
    mcps: list[str] = field(default_factory=list)
    telemetry: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cheat_hits


def resolve_copilot(cmd: str) -> str | None:
    return shutil.which(cmd) or (shutil.which(cmd + ".cmd") if IS_WINDOWS else None)


def build_command(cfg: dict, *, agent: str | None = None, model: str | None = None,
                  reasoning_effort: str | None = None, workdir: Path | None = None,
                  extra_dirs: list[Path] | None = None, resume_session: str | None = None) -> list[str]:
    cop = cfg["copilot"]
    exe = resolve_copilot(cop["command"]) or cop["command"]
    args = [exe, "--output-format", "json", "--silent"]
    if resume_session:
        args += ["--resume", resume_session]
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
    deny_tools = list(cop["deny_tools"]) + (list(_ANTI_CHEAT_DENY_TOOLS) if cop["anti_cheat"] else [])
    for tool in deny_tools:
        args += ["--deny-tool", tool]
    for d in ([workdir] if workdir else []) + (extra_dirs or []):
        args += ["--add-dir", str(d)]
    if cop["playwright"]:
        args += ["--additional-mcp-config", json.dumps({"mcpServers": {"playwright": cop["playwright_mcp"]}})]
    args += list(cop["extra_args"]) + (list(_ANTI_CHEAT_EXTRA_ARGS) if cop["anti_cheat"] else [])
    return args


def _record_inv(st: dict, key: str, val: str, echo: bool, kind: str) -> None:
    if val:
        if val not in (items := st.setdefault(key, [])):
            items.append(val)
        if echo:
            ui.invocation(kind, val)


def _detect_mcp(name: str, data: dict, args: dict, st: dict) -> str:
    if srv := data.get("mcpServerName"):
        t = data.get("mcpToolName") or name
        return f"{srv}/{t}" if t and t != srv else str(srv)
    if args.get("server") and name in ("read_resource", "skill"):
        return f"{args['server']}/read_resource" if name == "read_resource" else str(args["server"])
    if name.startswith("mcp__") and len(p := name.split("__", 2)) == 3:
        return f"{p[1]}/{p[2]}"
    return next((f"{s}/{name[len(s) + len(sep):]}" for s in (st.get("mcp_servers") or ())
                 for sep in ("-", "/", ":", "__") if name.startswith(s + sep)), "")


_TOK_MAP = (
    ("input_tokens", "inputTokens"),
    ("output_tokens", "outputTokens"),
    ("cache_read_tokens", "cacheReadTokens"),
)


def _apply_shutdown_usage(st: dict, data: dict) -> None:
    snap = data.get("accountingSnapshot") if isinstance(data.get("accountingSnapshot"), dict) else {}
    nano = data.get("totalNanoAiu") if data.get("totalNanoAiu") is not None else snap.get("totalNanoAiu")
    if nano is not None:
        st["ai_credits"] = max(float(st.get("ai_credits") or 0.0), float(nano) / 1e9)
    pr = data.get("totalPremiumRequests") if data.get("totalPremiumRequests") is not None else snap.get("totalPremiumRequestCost")
    if pr is not None:
        st["premium_requests"] = float(pr)
    mm = data.get("modelMetrics") or snap.get("modelMetrics")
    if isinstance(mm, dict) and mm:
        usages = [m["usage"] for m in mm.values() if isinstance(m, dict) and isinstance(m.get("usage"), dict)]
        totals = {dst: sum(int(u.get(src) or 0) for u in usages) for dst, src in _TOK_MAP}
        if any(totals.values()):
            st.update(totals)
            return
    td = data.get("tokenDetails") or snap.get("tokenDetails")
    if isinstance(td, dict) and td:
        g = lambda k: int((td.get(k) or {}).get("tokenCount") or 0) if isinstance(td.get(k), dict) else 0
        cr, out = g("cache_read"), g("output")
        inp = g("input") + cr + g("cache_write")
        if inp or out:
            st.update(input_tokens=inp, output_tokens=out, cache_read_tokens=cr)


_USAGE_KEYS = ("ai_credits", "premium_requests", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
_TIMEOUT_GRACE_SEC = 3.0


_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_FORK_SKIP = shutil.ignore_patterns("inuse.*", "*.lock", ".workspace-fork.lock")
_MC_KEYS = ("mc_task_id:", "mc_session_id:", "mc_last_event_id:")


def valid_session_id(sid: object) -> bool:
    """A session id safe to join under `session-state/` (no separators, dots, drive letters, or traversal)."""
    return isinstance(sid, str) and bool(_SESSION_ID_RE.fullmatch(sid))


def session_state_dir(sid: str, copilot_home: str | Path | None = None) -> Path:
    return Path(copilot_home or os.environ.get("COPILOT_HOME") or Path.home() / ".copilot") / "session-state" / str(sid)


def session_exists(sid: str | None, copilot_home: str | Path | None = None) -> bool:
    return valid_session_id(sid) and (session_state_dir(str(sid), copilot_home) / "events.jsonl").is_file()


def _rewrite_events_start(text: str, new_id: str) -> str:
    out = []
    for ln in text.splitlines(keepends=True):
        if '"session.start"' in ln:
            ev = json.loads(ln)
            if isinstance(ev, dict) and ev.get("type") == "session.start" and isinstance(ev.get("data"), dict):
                ev["data"]["sessionId"] = new_id
                ln = json.dumps(ev, ensure_ascii=False) + ("\n" if ln.endswith("\n") else "")
        out.append(ln)
    return "".join(out)


def fork_session(src_id: str, copilot_home: str | Path | None = None) -> str | None:
    """Clone local session `src_id` into a new resumable uuid4 session (source is only read); None on failure.

    The Copilot CLI's `/fork` is interactive-only, so the session directory is copied (minus lock files), its
    `workspace.yaml` id rewritten (remote `mc_*` links dropped), and the `session.start` sessionId rewritten.
    """
    if not session_exists(src_id, copilot_home):
        return None
    src = session_state_dir(src_id, copilot_home)
    new_id = str(uuid.uuid4())
    dst, tmp = src.parent / new_id, src.parent / f".fork-{new_id}"
    try:
        shutil.copytree(src, tmp, symlinks=True, ignore=_FORK_SKIP)
        ws = tmp / "workspace.yaml"
        if ws.is_file():
            lines = [f"id: {new_id}" if ln.startswith("id:") else ln
                     for ln in ws.read_text(encoding="utf-8").splitlines() if not ln.startswith(_MC_KEYS)]
            ws.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        ev = tmp / "events.jsonl"
        ev.write_text(_rewrite_events_start(ev.read_text(encoding="utf-8"), new_id), encoding="utf-8", newline="")
        os.replace(tmp, dst)
    except (OSError, ValueError) as e:
        log(f"Session fork of {src_id} failed: {e}", level="warning")
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    return new_id


def _read_usage_events(sid: str, copilot_home: str | Path | None = None, *, min_ts: float | None = None) -> dict:
    sf = session_state_dir(sid, copilot_home) / "events.jsonl"
    if not sf.is_file():
        return {}
    out: dict = {}
    with suppress(OSError, ValueError):
        for ln in reversed(sf.read_text(encoding="utf-8", errors="replace").splitlines()):
            if '"session.shutdown"' not in ln and '"session.usage_checkpoint"' not in ln:
                continue
            ev = json.loads(ln)
            if not isinstance(ev, dict) or ev.get("type") not in ("session.shutdown", "session.usage_checkpoint"):
                continue
            if min_ts is not None and (ts := ev.get("timestamp")):
                with suppress(ValueError):
                    from datetime import datetime
                    if datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp() < min_ts:
                        continue
            _apply_shutdown_usage(out, ev.get("data") or {})
            if ev.get("type") == "session.shutdown":
                break
    return out


def snapshot_session_usage(session_id: str | None, copilot_home: str | Path | None = None) -> dict:
    """Read cumulative session usage before a `--resume` invocation so per-invocation deltas can be computed."""
    return _read_usage_events(session_id, copilot_home) if session_id else {}


def enrich_session_usage(st: dict, copilot_home: str | Path | None = None, *,
                         baseline: dict | None = None, min_ts: float | None = None) -> None:
    """Merge token/credit breakdown from Copilot CLI's local `events.jsonl` (subtracting `baseline` for resumed turns)."""
    if not (sid := st.get("session_id")):
        return
    tot = _read_usage_events(str(sid), copilot_home, min_ts=min_ts)
    if not tot:
        return
    if baseline:
        for k in _USAGE_KEYS:
            if k in tot:
                delta = float(tot[k]) - float(baseline.get(k) or 0)
                st[k] = round(max(0.0, delta), 6) if isinstance(tot[k], float) else max(0, int(delta))
    else:
        st.update(tot)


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
    if etype in ("session.start", "session.model_change"):
        if sid := data.get("sessionId"):
            st["session_id"] = str(sid)
        if m := (data.get("newModel") or data.get("selectedModel")):
            st["model"] = str(m)
        if e := data.get("reasoningEffort"):
            st["effort"] = str(e)
    elif etype in ("session.usage_checkpoint", "session.shutdown"):
        _apply_shutdown_usage(st, data)
    elif etype == "session.compaction_complete" and data.get("success"):
        st["context_compactions"] = st.get("context_compactions", 0) + 1
    elif etype == "assistant.usage":
        for dst, src in _TOK_MAP:
            if data.get(src):
                st[dst] = int(st.get(dst) or 0) + int(data[src])
    elif etype.startswith("session.mcp_server"):
        srvs = [data.get("serverName")] + [s.get("name") or s.get("serverName") if isinstance(s, dict) else s for s in (data.get("servers") or [])]
        st.setdefault("mcp_servers", set()).update(str(s) for s in srvs if s)
    elif etype == "skill.invoked":
        skill = str(data.get("name") or data.get("skill") or "")
        _record_inv(st, "skills", skill, echo, "skill")
        if skill:
            st.setdefault("loaded_skills", []).append(skill)
    elif etype == "assistant.turn_start":
        st["turns"] = st.get("turns", 0) + 1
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
        args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
        # Compare consecutive requests locally; don't retain tool arguments in telemetry.
        key = hash((name, json.dumps(args, sort_keys=True))) if args and name != "read_powershell" else None
        if key is not None and key == st.get("last_tool_key"):
            st["repeat_calls"] = st.get("repeat_calls", 0) + 1
        st["last_tool_key"] = key
        if name == "skill":
            _record_inv(st, "skills", str(args.get("skill") or (f"{args.get('server')}:{args.get('uri')}" if args.get("uri") else target)), echo, "skill")
        if mcp := _detect_mcp(name, data, args, st):
            _record_inv(st, "mcps", mcp, echo, "mcp")
        if cheat_hits is not None:
            m = _CHEAT_TOOL_RE.search(name) or _CHEAT_ARG_RE.search(json.dumps(data, ensure_ascii=False))
            if m:
                cheat_hits.append(f"{name}: {m.group(0)}")
        cid = str(data.get("toolCallId") or f"{name}:{len(tool_calls)}")
        if name == "skill" and args.get("skill"):
            st.setdefault("pending_skills", {})[cid] = str(args["skill"])
        st.setdefault("active", {})[cid] = (name, target, time.monotonic())
        if spinner:
            spinner.bump_tools(f"{name} {target}".strip())
            spinner.set(f"{name} {ui.glyph('·', '-')} {target}" if target else name)
            spinner.maybe_heartbeat()
        elif echo and not data.get("toolCallId"):
            ui.tool_result(name, target, True, 0.0)
    elif etype == "tool.execution_complete":
        if isinstance(data.get("success"), bool):
            st["tool_results"] = st.get("tool_results", 0) + 1
            st["tool_errors"] = st.get("tool_errors", 0) + int(not data["success"])
        cid = str(data.get("toolCallId") or "")
        info = st.get("active", {}).pop(cid, None)
        skill = st.get("pending_skills", {}).pop(cid, None)
        if skill and data.get("success") is True:
            st.setdefault("loaded_skills", []).append(skill)
        if echo and info:
            name, target, t0 = info
            ui.tool_result(name, target, bool(data.get("success", True)), time.monotonic() - t0)
        if spinner:
            spinner.set("Thinking...")
            spinner.maybe_heartbeat()
    elif etype == "assistant.message":
        for dst, src in _TOK_MAP[:2]:
            if data.get(src):
                st[dst] = int(st.get(dst) or 0) + int(data[src])
        content = data.get("content") or ""
        if content:
            for name, reason in re.findall(r"(?m)^Skill skip: ([a-z0-9-]+) - ([^\r\n]+)", str(content)):
                if reason.strip():
                    st.setdefault("skill_skips", {})[name] = reason.strip()[:200]
            if echo:
                ui.commentary(str(content))
            return str(content)
    elif etype == "result":
        u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        for k, v in (("session_id", ev.get("sessionId")), ("exit_code", ev.get("exitCode")),
                     ("premium_requests", u.get("premiumRequests")), ("api_duration_ms", u.get("totalApiDurationMs")),
                     ("session_duration_ms", u.get("sessionDurationMs")), ("code_changes", u.get("codeChanges"))):
            if v is not None:
                st[k] = v
        if u.get("totalNanoAiu") is not None:
            st["ai_credits"] = max(float(st.get("ai_credits") or 0.0), float(u["totalNanoAiu"]) / 1e9)
        for dst, src in _TOK_MAP:
            if u.get(src) is not None:
                st[dst] = int(u[src])
    return None


def run_agent(prompt: str, cfg: dict, workdir: Path, *, agent: str | None = None,
              model: str | None = None, reasoning_effort: str | None = None,
              timeout_sec: float | None = None, events_path: Path | None = None,
              extra_dirs: list[Path] | None = None, stage_label: str = "",
              heartbeat_sec: float = 600.0, remaining_fn=None, resume_session: str | None = None) -> AgentResult:
    """Invoke Copilot CLI in `workdir` with prompt on stdin, transient infra retry, redaction, and timeout clamping.

    With `resume_session` the CLI continues that session (`--resume`) and usage is billed as the delta over the
    session's cumulative totals before this invocation.
    """
    cmd = build_command(cfg, agent=agent, model=model, reasoning_effort=reasoning_effort,
                        workdir=workdir, extra_dirs=extra_dirs, resume_session=resume_session)
    total_timeout = timeout_sec if timeout_sec is not None else float(cfg["copilot"]["phase_timeout_min"]) * 60.0
    if total_timeout <= 0:
        return AgentResult(124, "", 0.0, timed_out=True, events_path=events_path, stderr="session timebound reached")

    env = merged_env(factory_env(cfg))
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS else {"start_new_session": True}
    max_retries = max(0, int(cfg["copilot"]["infra_retries"]))
    base_delay = max(0.0, float(cfg["copilot"]["infra_retry_backoff_sec"]))
    deadline = time.monotonic() + total_timeout

    def _once(timeout: float) -> AgentResult:
        baseline = snapshot_session_usage(resume_session, env.get("COPILOT_HOME"))
        start = time.time()
        proc = subprocess.Popen(cmd, cwd=str(workdir), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **group)
        assert proc.stdin and proc.stdout and proc.stderr
        timed_out, timed_out_at, err_chunks = [False], [0.0], []
        def _on_timeout() -> None:
            timed_out[0], timed_out_at[0] = True, time.monotonic()
            kill_tree(proc.pid)
        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()
        def _safe(fn):
            with suppress(OSError):
                fn()
        feed = threading.Thread(target=_safe, args=(lambda: (proc.stdin.write(prompt), proc.stdin.close()),), daemon=True)
        drain = threading.Thread(target=_safe, args=(lambda: err_chunks.append(proc.stderr.read()),), daemon=True)
        lines_q: queue.Queue[str | None] = queue.Queue()
        def _read_out() -> None:
            try:
                for raw in proc.stdout:
                    lines_q.put(raw)
            except OSError:
                pass
            finally:
                lines_q.put(None)
        reader = threading.Thread(target=_read_out, daemon=True)
        feed.start(); drain.start(); reader.start()

        echo, anti_cheat = bool(cfg["copilot"]["echo"]), bool(cfg["copilot"]["anti_cheat"])
        tool_calls, cheat_hits, last_message, raw_lines = [], [], "", []
        ev_state: dict = {"model": model or cfg["copilot"].get("model"),
                          "effort": reasoning_effort or cfg["copilot"].get("reasoning_effort")}
        if resume_session:
            ev_state["session_id"] = resume_session
        if events_path:
            events_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            spin_ctx = (ui.Spinner("Starting agent...", prefix=stage_label or agent or "agent",
                                   heartbeat_sec=heartbeat_sec, remaining_fn=remaining_fn)
                        if echo else nullcontext())
            with spin_ctx as spin, (events_path.open("w", encoding="utf-8") if events_path else nullcontext()) as ev_fp:
                while True:
                    try:
                        raw = lines_q.get(timeout=0.2)
                    except queue.Empty:
                        if timed_out[0] and (time.monotonic() - timed_out_at[0]) >= _TIMEOUT_GRACE_SEC:
                            break
                        if proc.poll() is not None and not reader.is_alive():
                            break
                        continue
                    if raw is None:
                        break
                    clean = redact(raw.rstrip("\r\n"))
                    raw_lines.append(clean)
                    if ev_fp:
                        ev_fp.write(clean + "\n"); ev_fp.flush()
                    if msg := _parse_event(clean, tool_calls, echo, cheat_hits if anti_cheat else None,
                                           state=ev_state, workdir=workdir, spinner=spin):
                        last_message = msg
        finally:
            timer.cancel()
            if proc.poll() is None:
                kill_tree(proc.pid)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)
            feed.join(timeout=1.0); drain.join(timeout=1.0); reader.join(timeout=1.0)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                with suppress(OSError):
                    s.close()

        dur = time.time() - start
        enrich_session_usage(ev_state, env.get("COPILOT_HOME"), baseline=baseline, min_ts=start - 1.0)
        if echo:
            ui.stage_footer(dur, len(tool_calls), ev_state.get("code_changes"),
                            model=ev_state.get("model"), effort=ev_state.get("effort"),
                            skills=ev_state.get("skills"), mcps=ev_state.get("mcps"), usage=ev_state)
        stderr_text = redact("".join(err_chunks))
        if cheat_hits:
            stderr_text = f"Anti-cheat violation (PR/remote lookup blocked): {'; '.join(cheat_hits)}\n{stderr_text}".strip()
        return AgentResult(124 if timed_out[0] else proc.returncode, last_message or "\n".join(raw_lines).strip(),
                           dur, timed_out=timed_out[0], events_path=events_path, stderr=stderr_text,
                           tool_calls=tool_calls, cheat_hits=cheat_hits,
                           skills=ev_state.get("skills", []), mcps=ev_state.get("mcps", []), telemetry=ev_state)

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
