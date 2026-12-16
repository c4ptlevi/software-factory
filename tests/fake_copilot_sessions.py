"""Session-emulating wrapper around tests/fake_copilot.py.

Models the local Copilot CLI session store under `$COPILOT_HOME/session-state/<id>/`:
- a fresh invocation creates `<uuid4>/workspace.yaml` + `events.jsonl` (`session.start`);
- `--resume <id>` fails like the real CLI when `<id>/events.jsonl` is missing, otherwise continues that session;
- every invocation appends a `session.shutdown` with CUMULATIVE session totals (and reports cumulative totals on
  stdout), the worst case for per-invocation usage accounting of resumed/forked sessions.

Env knobs: FAKE_SESSION_LOG (jsonl call log), FAKE_SESSION_MODE:
- `resume_fail`: every `--resume` exits 1 with no tool calls (session in use / corrupted);
- `design_no_persist`: design invocations do not persist a session directory (fork source missing).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_copilot  # noqa: E402

_ZERO = {"nano": 0, "pr": 0, "in": 0, "out": 0, "cache": 0}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def manifest(sdir: Path) -> dict:
    out = {}
    for p in sorted(sdir.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[p.relative_to(sdir).as_posix()] = [hashlib.sha256(p.read_bytes()).hexdigest(), st.st_size, st.st_mtime_ns]
    return out


def _last_totals(sdir: Path) -> dict:
    ev = sdir / "events.jsonl"
    if not ev.is_file():
        return dict(_ZERO)
    for ln in reversed(ev.read_text(encoding="utf-8").splitlines()):
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if e.get("type") == "session.shutdown":
            d = e["data"]
            u = d["modelMetrics"]["fake-model"]["usage"]
            return {"nano": d["totalNanoAiu"], "pr": d["totalPremiumRequests"],
                    "in": u["inputTokens"], "out": u["outputTokens"], "cache": u["cacheReadTokens"]}
    return dict(_ZERO)


def main() -> int:
    argv = sys.argv[1:]
    prompt = sys.stdin.read()
    head = prompt.splitlines()[0] if prompt else ""
    resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    home = os.environ.get("COPILOT_HOME")
    mode = os.environ.get("FAKE_SESSION_MODE", "")
    root = Path(home) / "session-state" if home else None
    entry: dict = {"head": head, "resume": resume, "argv": argv}

    def _log(**kw) -> None:
        if path := os.environ.get("FAKE_SESSION_LOG"):
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({**entry, **kw}) + "\n")

    if resume:
        sdir = root / resume if root else None
        if sdir is None or not (sdir / "events.jsonl").is_file():
            print(f"Error: No session found with ID {resume}", file=sys.stderr)
            _log(sid=None, rc=1, error="missing")
            return 1
        if mode == "resume_fail":
            print(f"Error: session {resume} is already in use by another process", file=sys.stderr)
            _log(sid=None, rc=1, error="in_use")
            return 1
        sid = resume
        base = _last_totals(sdir)
    else:
        sid = str(uuid.uuid4())
        sdir = root / sid if root else None
        if sdir is not None and not (mode == "design_no_persist" and head.startswith("# Stage: design")):
            sdir.mkdir(parents=True)
            (sdir / "workspace.yaml").write_text(
                f"id: {sid}\ncwd: {Path.cwd()}\nsummary_count: 0\ncreated_at: {_now()}\n", encoding="utf-8")
            (sdir / "events.jsonl").write_text(json.dumps({
                "type": "session.start", "id": str(uuid.uuid4()), "timestamp": _now(), "parentId": None,
                "data": {"sessionId": sid, "version": 1, "producer": "copilot-agent", "startTime": _now()},
            }) + "\n", encoding="utf-8")
        else:
            sdir = None
        base = dict(_ZERO)

    sys.stdin = io.StringIO(prompt)
    buf, real = io.StringIO(), sys.stdout
    sys.stdout = buf
    try:
        rc = fake_copilot.main()
    finally:
        sys.stdout = real

    cum = dict(base)
    lines = []
    if not resume:
        lines.append(json.dumps({"type": "session.start", "data": {"sessionId": sid}}))
    for ln in buf.getvalue().splitlines():
        try:
            ev = json.loads(ln)
        except ValueError:
            lines.append(ln)
            continue
        if ev.get("type") == "session.usage_checkpoint":
            ev["data"]["totalNanoAiu"] = base["nano"] + int(ev["data"]["totalNanoAiu"])
            ev["data"]["totalPremiumRequests"] = base["pr"] + int(ev["data"]["totalPremiumRequests"])
        elif ev.get("type") == "result":
            u = ev["usage"]
            cum = {"nano": base["nano"] + u["totalNanoAiu"], "pr": base["pr"] + u["premiumRequests"],
                   "in": base["in"] + u["inputTokens"], "out": base["out"] + u["outputTokens"],
                   "cache": base["cache"] + u.get("cacheReadTokens", 0)}
            ev["sessionId"] = sid
            ev["usage"] = {**u, "totalNanoAiu": cum["nano"], "premiumRequests": cum["pr"], "inputTokens": cum["in"],
                           "outputTokens": cum["out"], "cacheReadTokens": cum["cache"]}
        lines.append(json.dumps(ev))
    for ln in lines:
        print(ln, flush=True)

    if sdir is not None and sdir.is_dir() and cum != base:
        with open(sdir / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "session.shutdown", "id": str(uuid.uuid4()), "timestamp": _now(), "parentId": None,
                "data": {"totalNanoAiu": cum["nano"], "totalPremiumRequests": cum["pr"],
                         "modelMetrics": {"fake-model": {"usage": {
                             "inputTokens": cum["in"], "outputTokens": cum["out"], "cacheReadTokens": cum["cache"]}}}},
            }) + "\n")
    _log(sid=sid, rc=rc, manifest=manifest(sdir) if sdir is not None and head.startswith("# Stage: design") else None)
    return rc


if __name__ == "__main__":
    sys.exit(main())
