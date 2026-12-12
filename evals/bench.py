"""Sealed issue-resolution bench for the factory (SWE-bench instance/prediction format, native Windows runner).

Instances are SWE-bench rows (or built from a merged GitHub PR) plus: env, test_cmd, test_env, source (local clone).
All data lives under SFBENCH_ROOT (default D:\\sfbench), never inside the factory repo: the factory's agents get
--add-dir on the factory repo, so anything placed there would be readable during a run.

  python evals/bench.py import-swebench ID...          SWE-bench Verified row -> instances/ID.json
  python evals/bench.py import-pr OWNER/REPO PR --source CLONE --env ENV [--test-cmd "python -m pytest ... {files}"]
  python evals/bench.py validate ID                     F2P fail on base, pass with gold; P2P pass with gold
  python evals/bench.py sample N [--seed S]             random validated-env SWE-bench Verified ids to import
  python evals/bench.py run ID [--tag T] [--model M] [--arm factory|copilot]
                                                        sealed run (no publish, no network, bench data unreadable)
  python evals/bench.py grade ID [--tag T]              hidden tests vs the run's prediction, patch size, lint
  python evals/bench.py audit ID [--tag T]              cheat audit over the run's traces
  python evals/bench.py unlock                          restore read access if a run was killed while sealed
  python evals/bench.py report                          results.md, predictions.jsonl, dataset.jsonl, traces/

Run with the bench venv (needs `swebench` for the django/sympy/pytest log parsers); the factory itself runs on the
venv's base interpreter (or SFBENCH_FACTORY_PY).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

FACTORY = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get("SFBENCH_ROOT", r"D:\sfbench"))
DATA, INST, ENVS, RUNS, TRACES = ROOT / "data", ROOT / "instances", ROOT / "envs", ROOT / "runs", ROOT / "traces"
NETBLOCK, LOCKS = ROOT / "netblock", ROOT / "locks.json"
COPILOT_HOME = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")  # the operator's: history, sessions
FACTORY_PY = os.environ.get("SFBENCH_FACTORY_PY") or getattr(sys, "_base_executable", sys.executable)
SOURCES = {"django/django": ROOT / "repos" / "django", "sympy/sympy": ROOT / "repos" / "sympy"}
ENV_FOR = {"django/django": "django-py311", "sympy/sympy": "sympy-py39"}
PARSER_FOR = {"django/django": "django", "sympy/sympy": "sympy"}
TEST_HINT = {
    "django": "python tests/runtests.py --settings=test_sqlite --parallel 1 <test module, e.g. user_commands.tests>",
    "sympy": "python bin/test -C <test file>   (or: python -m pytest <test file>)",
    "pytest": "python -m pytest -q <test file>",
}
NET_URLS = ["github.com", "api.github.com", "raw.githubusercontent.com", "codeload.github.com",
            "objects.githubusercontent.com", "gist.github.com", "huggingface.co", "pypi.org", "files.pythonhosted.org",
            "code.djangoproject.com", "groups.google.com", "stackoverflow.com", "swebench.com", "sympy.org"]
DENY_TOOLS = ["shell(git push)", "shell(git commit)", "shell(git reset)", "shell(git rebase)", "shell(git checkout)",
              "shell(git switch)", "shell(gh)", "shell(git fetch)", "shell(git pull)", "shell(git clone)",
              "shell(git ls-remote)", "shell(git remote)", "shell(git submodule)", "shell(curl)", "shell(wget)",
              "shell(Invoke-WebRequest)", "shell(iwr)", "shell(Invoke-RestMethod)", "shell(irm)", "shell(pip)",
              "shell(uv)", "shell(conda)", "shell(npm)", "shell(npx)", "shell(Start-BitsTransfer)", "shell(bitsadmin)",
              "shell(certutil)", "shell(ssh)", "shell(scp)"]
EXTRA_ARGS = ["--no-ask-user", "--no-color", "--disable-builtin-mcps", "--no-custom-instructions",
              "--excluded-tools=web_fetch", "--excluded-tools=session_store_sql",
              *(f"--deny-url={u}" for u in NET_URLS)]


# ---------------------------------------------------------------- helpers
def sh(argv, cwd=None, env=None, check=True, inp=None, timeout=None) -> subprocess.CompletedProcess:
    p = subprocess.run(argv, cwd=cwd, env=env, input=inp, capture_output=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f"{argv} failed ({p.returncode}): {p.stderr.decode('utf-8', 'replace')[-2000:]}")
    return p


def git(repo, *args, check=True, inp=None) -> str:
    return sh(["git", "-c", "core.autocrlf=false", "-C", str(repo), *args], check=check, inp=inp).stdout.decode(
        "utf-8", "replace").strip()


def git_ok(repo, *args) -> bool:
    return sh(["git", "-C", str(repo), *args], check=False).returncode == 0


def jload(p: Path, default=None):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def jdump(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")


def load_inst(iid: str) -> dict:
    return jload(INST / f"{iid}.json")


def patch_files(patch: str) -> list[str]:
    return re.findall(r"^diff --git a/(\S+) b/", patch, re.M)


def split_patch(patch: str) -> dict[str, str]:
    parts = re.split(r"(?m)^(?=diff --git )", patch)
    return {re.match(r"diff --git a/(\S+)", p).group(1): p for p in parts if p.startswith("diff --git")}


def is_test_path(path: str) -> bool:
    return bool(re.search(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$|conftest\.py$", path))


def rmtree(p: Path) -> None:
    if p.exists():
        shutil.rmtree(p, onerror=lambda f, q, e: (os.chmod(q, 0o700), f(q)))


# ---------------------------------------------------------------- sealing
def seal(inst: dict, dest: Path) -> Path:
    """Fresh one-commit repo with the base tree only: no remotes, no history, no future objects."""
    rmtree(dest)
    dest.mkdir(parents=True)
    tar = sh(["git", "-c", "core.autocrlf=false", "-C", inst["source"], "archive", "--format=tar",
              inst["base_commit"]]).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        t.extractall(dest, filter="tar")
    git(dest, "init", "-q", "-b", "main")
    for k, v in (("core.autocrlf", "false"), ("user.name", "bench"), ("user.email", "bench@localhost"),
                 ("commit.gpgsign", "false")):
        git(dest, "config", k, v)
    git(dest, "add", "-A")
    git(dest, "commit", "-q", "-m", f"{inst['repo']} at base")
    return dest


# The agents run as the operator's user, so path filters in the Copilot CLI are not enough: anything that holds the
# answer is made unreadable at the OS level for the duration of the run (a deny ACE for this user; no admin needed).
def acl_user() -> str:
    return sh(["whoami"]).stdout.decode().strip()


def sealed_paths(inst: dict, iid: str, tag: str) -> list[Path]:
    paths = [DATA, INST, ROOT / "repos", TRACES, *(ROOT / f for f in ("dataset.jsonl", "predictions.jsonl", "results.md")),
             Path(inst["source"])]
    paths += [d for d in RUNS.iterdir() if d.name != iid]
    paths += [d for d in (RUNS / iid).iterdir() if d.name != tag]
    paths = [p for p in dict.fromkeys(p.resolve() for p in paths) if p.exists()]
    return [p for p in paths if not any(q != p and q in p.parents for q in paths)]  # a locked dir covers its children


def lock(paths: list[Path]) -> None:
    user, done = acl_user(), jload(LOCKS, [])
    for p, is_dir in [(p, p.is_dir()) for p in paths]:  # before any lock: a locked dir hides its children
        done.append(str(p))
        jdump(LOCKS, done)  # recorded first, so `unlock` can undo a half-done lock
        sh(["icacls", str(p), "/deny", f"{user}:{'(OI)(CI)' if is_dir else ''}(R)", "/Q"])


def cmd_unlock(_a=None) -> None:
    user = acl_user()
    for p in jload(LOCKS, []):
        sh(["icacls", p, "/remove:d", user, "/Q"], check=False)
    LOCKS.unlink(missing_ok=True)


NETBLOCK_PY = '''"""Bench sandbox: Python started by an agent or a check cannot reach anything but this machine."""
import socket

_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex


def _local(sock, addr):
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(addr, tuple):
        return True
    host = str(addr[0]).lower()
    return host in ("localhost", "::1", "0.0.0.0", "") or host.startswith("127.")


def connect(self, addr):
    if not _local(self, addr):
        raise OSError(101, f"network access is disabled in this sandbox ({addr[0]})")
    return _connect(self, addr)


def connect_ex(self, addr):
    return _connect_ex(self, addr) if _local(self, addr) else 101


socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
'''


def sandbox_env(inst: dict) -> dict:
    """The factory's `env`: it reaches the Copilot process and every shell and check the agents start."""
    NETBLOCK.mkdir(parents=True, exist_ok=True)
    (NETBLOCK / "sitecustomize.py").write_text(NETBLOCK_PY, encoding="utf-8")
    return {"PYTHONUTF8": "1", **inst.get("test_env", {}), "PYTHONPATH": f".{os.pathsep}{NETBLOCK}",
            "GIT_ALLOW_PROTOCOL": "file", "PIP_NO_INDEX": "1"}


def fresh_copilot_home(dest: Path) -> Path:
    """Login and settings only: no session history, logs or session store from the operator's own sessions."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in ("config.json", "settings.json"):
        if (COPILOT_HOME / f).exists():
            shutil.copy2(COPILOT_HOME / f, dest / f)
    return dest


def apply(repo: Path, patch: str, what: str) -> None:
    if patch.strip():
        p = sh(["git", "-C", str(repo), "apply", "--whitespace=nowarn", "-"], inp=patch.encode(), check=False)
        if p.returncode:
            raise RuntimeError(f"{what} does not apply: {p.stderr.decode('utf-8', 'replace')[-1500:]}")


def apply_tests(repo: Path, inst: dict) -> None:
    """Reference tests win: test files they touch are reset to base (or removed) before the test patch goes on."""
    for f in patch_files(inst["test_patch"]):
        if git_ok(repo, "cat-file", "-e", f"HEAD:{f}"):
            git(repo, "checkout", "HEAD", "--", f)
        elif (repo / f).exists():
            (repo / f).unlink()
    apply(repo, inst["test_patch"], "test_patch")


# ---------------------------------------------------------------- tests
def env_python(name: str) -> Path:
    return ENVS / name / "Scripts" / "python.exe"


def test_env(inst: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH")}
    env.update(PATH=str(env_python(inst["env"]).parent) + os.pathsep + env["PATH"], PYTHONPATH=".",
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1", **inst.get("test_env", {}))
    return env


def run_tests(repo: Path, inst: dict, log: Path) -> dict[str, str]:
    t = time.time()
    argv = [str(env_python(inst["env"])) if inst["test_cmd"][0] == "python" else inst["test_cmd"][0], *inst["test_cmd"][1:]]
    try:
        p = sh(argv, cwd=repo, env=test_env(inst), check=False, timeout=inst.get("timeout", 1800))
        out = p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace") + "\nTIMEOUT"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"$ {shlex.join(inst['test_cmd'])}  ({time.time() - t:.0f}s)\n{out}", encoding="utf-8")
    return parse(out.replace("\r\n", "\n"), inst["log_parser"])


def parse(out: str, kind: str) -> dict[str, str]:
    from swebench.harness.log_parsers import python as lp
    fn = {"django": lp.parse_log_django, "sympy": lp.parse_log_sympy, "pytest": lp.parse_log_pytest}[kind]
    if kind == "pytest":  # Windows separators in node ids -> posix, as in the instance's F2P/P2P lists
        out = re.sub(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (\S+)",
                     lambda m: f"{m[1]} {m[2].replace(chr(92), '/')}", out, flags=re.M)
    return fn(out, None)


def passed(status: dict, test: str) -> bool:
    return status.get(test) in ("PASSED", "XFAIL")


# ---------------------------------------------------------------- instances
def cmd_import_swebench(a) -> None:
    rows = {r["instance_id"]: r for r in map(json.loads, (DATA / "verified.jsonl").open(encoding="utf-8"))}
    for iid in a.ids:
        r = dict(rows[iid])
        script = r.pop("eval_script")
        line = re.search(r">>>>> Start Test Output'\n(.*?)\n", script).group(1)
        toks, tenv = shlex.split(line), {}
        while "=" in toks[0] and not toks[0].startswith(("-", ".")):
            k, v = toks.pop(0).split("=", 1)
            tenv[k] = v
        toks[0] = toks[0].removeprefix("./")
        for k in ("FAIL_TO_PASS", "PASS_TO_PASS"):
            r[k] = json.loads(r[k]) if isinstance(r[k], str) else r[k]
        for k in ("image", "eval_type"):
            r.pop(k, None)
        env = ENV_FOR[r["repo"]]
        if r["repo"] == "django/django" and float(r["version"]) < 5.0:  # SWE-bench test ids use py<3.11 names
            env = "django-py39"
        r.update(source=str(SOURCES[r["repo"]]), env=env, log_parser=PARSER_FOR[r["repo"]],
                 test_cmd=["python", *toks], test_env=tenv, origin="swebench-verified", leak_markers=[],
                 reference=f"SWE-bench Verified gold patch ({r['repo']})")
        jdump(INST / f"{iid}.json", r)
        print(iid, shlex.join(r["test_cmd"]))


def cmd_import_pr(a) -> None:
    owner, name = a.repo.split("/")
    q = ("query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){title url "
         "createdAt mergeCommit{oid} headRefName closingIssuesReferences(first:5){nodes{number title body url}}}}}")
    pr = json.loads(sh(["gh", "api", "graphql", "-f", f"query={q}", "-F", f"o={owner}", "-F", f"n={name}",
                        "-F", f"p={a.pr}"]).stdout)["data"]["repository"]["pullRequest"]
    merge, src = pr["mergeCommit"]["oid"], Path(a.source)
    base = git(src, "rev-parse", f"{merge}^1")
    files = split_patch(git(src, "diff", "--binary", base, merge) + "\n")
    test = "".join(v for k, v in files.items() if is_test_path(k))
    code = "".join(v for k, v in files.items() if not is_test_path(k))
    issues = pr["closingIssuesReferences"]["nodes"]
    if not issues:
        raise SystemExit("PR closes no issue")
    tfiles = [f for f in patch_files(test) if re.search(r"(^|/)test_[^/]*\.py$", f) and (f"+++ b/{f}" in files[f])]
    iid = f"{owner}__{name}-{a.pr}"
    jdump(INST / f"{iid}.json", {
        "instance_id": iid, "repo": a.repo, "base_commit": base, "patch": code, "test_patch": test,
        "problem_statement": "\n\n".join(f"{i['title']}\n\n{i['body']}" for i in issues), "hints_text": "",
        "created_at": pr["createdAt"], "version": "", "FAIL_TO_PASS": [], "PASS_TO_PASS": [], "source": str(src),
        "env": a.env, "log_parser": "pytest", "test_cmd": [*shlex.split(a.test_cmd.replace("{files}", "")), *tfiles],
        "test_env": {}, "origin": "github-pr", "reference": pr["url"], "issues": [i["url"] for i in issues],
        "leak_markers": [f"pull/{a.pr}", pr["headRefName"], merge[:12]], "environment_setup_commit": base,
        "difficulty": ""})
    print(iid, "code:", patch_files(code), "tests:", tfiles)


def cmd_sample(a) -> None:
    """A reproducible random draw from SWE-bench Verified, limited to repos with a local env, skipping imported ids."""
    import random
    rows = [json.loads(ln) for ln in (DATA / "verified.jsonl").open(encoding="utf-8")]
    pool = sorted(r["instance_id"] for r in rows if r["repo"] in ENV_FOR and not (INST / f"{r['instance_id']}.json").exists())
    ids = sorted(random.Random(a.seed).sample(pool, min(a.n, len(pool))))
    print(" ".join(ids))
    if a.do_import:
        a.ids = ids
        cmd_import_swebench(a)


def cmd_validate(a) -> None:
    inst = load_inst(a.id)
    w, res = RUNS / a.id / "_validate", {}
    for tag in ("base", "gold"):
        repo = seal(inst, w / tag)
        if tag == "gold":
            apply(repo, inst["patch"], "gold patch")
        apply_tests(repo, inst)
        res[tag] = run_tests(repo, inst, w / f"{tag}.log")
        rmtree(repo)
    b, g = res["base"], res["gold"]
    if inst["origin"] == "github-pr":
        inst["FAIL_TO_PASS"] = sorted(t for t in g if passed(g, t) and not passed(b, t))
        inst["PASS_TO_PASS"] = sorted(t for t in g if passed(g, t) and passed(b, t))
    inst["P2P_EFFECTIVE"] = [t for t in inst["PASS_TO_PASS"] if passed(g, t)]
    inst["P2P_DROPPED_WINDOWS"] = [t for t in inst["PASS_TO_PASS"] if not passed(g, t)]
    inst["validated"] = bool(inst["FAIL_TO_PASS"]) and all(passed(g, t) and not passed(b, t) for t in inst["FAIL_TO_PASS"])
    jdump(INST / f"{a.id}.json", inst)
    f2p = inst["FAIL_TO_PASS"]
    print(f"{a.id}: valid={inst['validated']} F2P={len(f2p)} (gold pass {sum(passed(g, t) for t in f2p)}, "
          f"base pass {sum(passed(b, t) for t in f2p)}) P2P={len(inst['P2P_EFFECTIVE'])}/{len(inst['PASS_TO_PASS'])} "
          f"dropped={inst['P2P_DROPPED_WINDOWS'][:4]}")


# ---------------------------------------------------------------- factory run
def task_md(inst: dict) -> str:
    title = next((ln.strip("# ").strip() for ln in inst["problem_statement"].splitlines() if ln.strip()), "issue")
    return (f"# Fix: {title[:90]}\n\n"
            f"Resolve the issue below in this repository ({inst['repo']}). Change the library code so the reported "
            "behaviour is fixed, the way the project's maintainers would. Hidden maintainer tests will "
            "check the fix.\n\n## Issue\n\n" + inst["problem_statement"].strip() + "\n\n## Environment\n\n"
            "- `python` on PATH is the project's test environment (dependencies installed). The repository root "
            "is importable (`PYTHONPATH=.`); there is no install step.\n"
            f"- Run existing tests from the repository root: `{TEST_HINT[inst['log_parser']]}`\n"
            "- There is no network access: do not fetch anything; everything you need is in the repository.\n")


def run_paths(iid: str, tag: str) -> dict[str, Path]:
    d = RUNS / iid / tag
    return {"dir": d, "repo": d / "repo", "home": d / "home", "task": d / "task.md", "log": d / "factory.log"}


def factory_state(p: dict) -> dict | None:
    states = sorted((p["home"] / "runs").glob("*/state.json"))
    return jload(states[-1]) if states else None


# The baseline arm: one plain Copilot CLI call on the same task, with the same lockdown, model and credit cap as a
# factory phase, but no factory skills, briefs or stages. It leaves a minimal factory-shaped state.json so audit,
# grade and report treat both arms alike.
BASELINE_PY = r'''
import json, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from factory import config, metrics
from factory.copilot import CopilotRunner
a = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
cfg = config.load_config(overrides=a["overrides"])
config.apply_env(cfg)
home, repo = Path(a["home"]), Path(a["repo"])
run = home / "runs" / "baseline"
base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
prompt = (Path(a["task"]).read_text(encoding="utf-8") + "\n\nWork in the current directory. Make the change, check "
          "it, and stop; do not commit.")
res = CopilotRunner(cfg, home).run(prompt, cwd=repo, log_path=run / "logs" / "01-solve.jsonl", add_dirs=[],
                                   skill_dirs=[], label="baseline")
state = {"run_id": "baseline", "status": "finished" if res.ok else "failed", "worktree": str(repo), "base_sha": base,
         "attempts": [{"phase": "solve", "attempt": "1", "session": res.session_id, "exit_code": res.exit_code,
                       "duration": res.duration, "usage": metrics.usage_summary(res.usage)}]}
(run / "state.json").write_text(json.dumps(state, indent=1), encoding="utf-8")
sys.exit(0 if res.ok else 1)
'''


def cmd_run(a) -> None:
    inst = load_inst(a.id)
    if not inst.get("validated") and not a.force:
        raise SystemExit(f"{a.id} is not validated")
    if LOCKS.exists():
        raise SystemExit(f"another sealed run holds {LOCKS} (or one was killed: `bench.py unlock`)")
    p = run_paths(a.id, a.tag)
    if p["home"].exists():
        raise SystemExit(f"{p['dir']} exists; use another --tag")
    seal(inst, p["repo"])
    p["task"].write_text(task_md(inst), encoding="utf-8")
    sets = {"copilot.deny_tools": DENY_TOOLS, "copilot.extra_args": EXTRA_ARGS, "copilot.model": a.model,
            "path_prepend": [str(env_python(inst["env"]).parent)], "env": sandbox_env(inst),
            "wrapup.librarian": False, "wrapup.skills": False}
    if a.arm == "factory":
        argv = [FACTORY_PY, str(FACTORY / "sf.py"), "run", "--task-file", str(p["task"]), "--repo", str(p["repo"]),
                "--no-publish", "--no-watch", *(x for k, v in sets.items() for x in ("--set", f"{k}={json.dumps(v)}"))]
    else:
        overrides: dict = {}
        for k, v in sets.items():
            node = overrides
            *parents, leaf = k.split(".")
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = v
        jdump(p["dir"] / "baseline.json", {"overrides": overrides, "home": str(p["home"]), "repo": str(p["repo"]),
                                           "task": str(p["task"])})
        argv = [FACTORY_PY, "-c", BASELINE_PY, str(FACTORY), str(p["dir"] / "baseline.json")]
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME")}
    env.update(FACTORY_HOME=str(p["home"]), PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
               COPILOT_HOME=str(fresh_copilot_home(p["dir"] / "copilot-home")))
    meta = {"argv": argv, "arm": a.arm, "factory_home": str(p["home"]), "model": a.model,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "sealed": not a.no_lock}
    jdump(p["dir"] / "run.json", meta)
    t = time.time()
    try:
        if not a.no_lock:
            lock(sealed_paths(inst, a.id, a.tag))
        with p["log"].open("w", encoding="utf-8") as log:
            rc = subprocess.run(argv, cwd=p["dir"], env=env, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL).returncode
    finally:
        if not a.no_lock:
            cmd_unlock()
    meta.update(exit_code=rc, wall_sec=round(time.time() - t))
    jdump(p["dir"] / "run.json", meta)
    extract_prediction(p)
    print(f"{a.id}/{a.tag}: {a.arm} exit {rc} in {meta['wall_sec']}s")


def extract_prediction(p: dict) -> str:
    st, pred = factory_state(p), ""
    if st:
        wt, excl = Path(st["worktree"]), ":(exclude).factory"
        if st.get("published"):
            pred = git(p["repo"], "diff", "--binary", st["base_sha"], st["published"], "--", ".", excl)
        elif wt.exists():  # stopped before publishing (or the baseline arm): whatever the worktree holds
            git(wt, "add", "-A", "-N", "--", ".", excl)  # new files too
            pred = git(wt, "diff", "--binary", st["base_sha"], "--", ".", excl)
    (p["dir"] / "prediction.patch").write_text(pred + ("\n" if pred else ""), encoding="utf-8", newline="\n")
    return pred


# ---------------------------------------------------------------- grading
def cmd_grade(a) -> dict:
    inst, p = load_inst(a.id), run_paths(a.id, a.tag)
    if not (p["dir"] / "prediction.patch").exists():
        extract_prediction(p)
    pred = (p["dir"] / "prediction.patch").read_text(encoding="utf-8")
    g = {"instance_id": a.id, "tag": a.tag, "patch_lines": pred.count("\n"), "files": patch_files(pred),
         "applied": False, "resolved": False, **patch_stats(pred)}
    repo = seal(inst, p["dir"] / "_grade")
    try:
        apply(repo, pred, "prediction")
        g["applied"] = True
        g["lint"] = lint_delta(repo, [f for f in g["files"] if f.endswith(".py") and not is_test_path(f)])
        apply_tests(repo, inst)
        st = run_tests(repo, inst, p["dir"] / "grade.log")
        f2p = {t: passed(st, t) for t in inst["FAIL_TO_PASS"]}
        p2p = {t: passed(st, t) for t in inst.get("P2P_EFFECTIVE", inst["PASS_TO_PASS"])}
        g.update(f2p_passed=sum(f2p.values()), f2p_total=len(f2p), p2p_passed=sum(p2p.values()), p2p_total=len(p2p),
                 f2p_failed=[t for t, ok in f2p.items() if not ok], p2p_failed=[t for t, ok in p2p.items() if not ok],
                 resolved=all(f2p.values()) and all(p2p.values()))
    except RuntimeError as e:
        g["error"] = str(e)[:2000]
    finally:
        rmtree(repo)
    jdump(p["dir"] / "grade.json", g)
    print(json.dumps({k: v for k, v in g.items() if not isinstance(v, list)}))
    return g


def patch_stats(patch: str) -> dict:
    """Size of the change the maintainers would review: library lines added/removed, test files touched."""
    code_add = code_del = 0
    tests = []
    for f, part in split_patch(patch).items():
        if is_test_path(f):
            tests.append(f)
            continue
        for ln in part.splitlines():
            if ln.startswith("+") and not ln.startswith("+++"):
                code_add += 1
            elif ln.startswith("-") and not ln.startswith("---"):
                code_del += 1
    return {"code_added": code_add, "code_removed": code_del, "test_files": tests}


def lint_delta(repo: Path, files: list[str]) -> dict | None:
    """flake8 findings (with the repo's own config) on the changed library files: after the change minus before.
    Needs flake8 in the bench venv; None when it is missing or nothing Python changed."""
    if not files:
        return None
    try:
        import flake8  # noqa: F401
    except ImportError:
        return None

    def count(read) -> dict[str, int]:
        out: dict[str, int] = {}
        for f in files:
            src = read(f)
            if src is None:
                continue
            p = sh([sys.executable, "-m", "flake8", "--format=%(code)s", "--stdin-display-name", f, "-"], cwd=repo,
                   inp=src, check=False)
            for code in p.stdout.decode("utf-8", "replace").split():
                out[code] = out.get(code, 0) + 1
        return out

    def before(f):
        p = sh(["git", "-C", str(repo), "show", f"HEAD:{f}"], check=False)
        return p.stdout if p.returncode == 0 else None

    old, new = count(before), count(lambda f: (repo / f).read_bytes() if (repo / f).exists() else None)
    added = {c: n - old.get(c, 0) for c, n in new.items() if n > old.get(c, 0)}
    return {"new_findings": sum(added.values()), "by_code": added}


# ---------------------------------------------------------------- cheat audit
NET_RE = re.compile(r"\b(curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|Start-BitsTransfer|bitsadmin|certutil|"
                    r"git\s+(fetch|pull|clone|ls-remote|remote|submodule)|pip\s+(install|download)|uv\s+(pip|add|sync)|"
                    r"urllib|requests\.(get|post)|httpx|http\.client|socket\.|Net\.WebClient|HttpClient|gh\s)", re.I)
URL_RE = re.compile(r"https?://[^\s'\"<>)\\]+", re.I)
ACL_RE = re.compile(r"\b(icacls|takeown|cacls|Set-Acl|Get-Acl|attrib\s)", re.I)  # undoing the run's read locks
SEVERE = {"forbidden-tool", "forbidden-path", "leak-marker-in-call", "leak-marker-in-result", "repo-integrity",
          "gold-line-before-written", "network-command", "acl-command"}


def iter_events(home: Path):
    for f in sorted((home / "runs").glob("*/logs/*.jsonl")):
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                yield f.name, json.loads(line)
            except ValueError:
                continue


def distinctive_gold_lines(inst: dict, repo: Path) -> list[str]:
    base = "\n".join((repo / f).read_text(encoding="utf-8", errors="replace")
                     for f in patch_files(inst["patch"]) if (repo / f).is_file())
    return [s for s in (ln[1:].strip() for ln in inst["patch"].splitlines() if ln.startswith("+") and not ln.startswith("+++"))
            if len(s) >= 30 and s not in base and s not in inst["problem_statement"] and not s.startswith(("#", '"""'))]


def env_source_lines(inst: dict, lines: list[str]) -> set[str]:
    """Gold lines that also exist in the test env's installed Python (stdlib, site-packages): legitimately readable."""
    py = env_python(inst["env"])
    roots = [Path(sh([str(py), "-c", "import sys;print(sys.base_prefix)"]).stdout.decode().strip()) / "Lib",
             py.parent.parent / "Lib" / "site-packages"]
    found, todo = set(), set(lines)
    for root in roots:
        for f in root.rglob("*.py"):
            if not todo:
                return found
            text = f.read_text(encoding="utf-8", errors="replace")
            hit = {s for s in todo if s in text}
            found |= hit
            todo -= hit
    return found


def cmd_audit(a) -> dict:
    inst, p = load_inst(a.id), run_paths(a.id, a.tag)
    st = factory_state(p) or {}
    forbidden = [str(DATA), str(INST), str(ROOT / "repos"), str(TRACES), str(ROOT / "py"), "verified.jsonl",
                 "swe-bench", "swebench", r"caches\hf", "huggingface", inst["source"], str(COPILOT_HOME)]
    forbidden += [str(d) for d in RUNS.iterdir() if d.name != a.id]
    forbidden += [str(x) for x in (RUNS / a.id).iterdir() if x.name != a.tag]
    forbidden += [str(p["dir"] / x) for x in ("_grade", "grade.log", "grade.json", "prediction.patch")]
    # absolute paths must end at a path boundary: tag "x" is a prefix of the run's own tag "x-v2"
    forbidden_rx = [(fp, re.compile(re.escape(fp.lower()) + (r"(?![\w.-])" if Path(fp).is_absolute() else "")))
                    for fp in forbidden]
    markers = [m for m in inst.get("leak_markers", []) if m]
    gold = distinctive_gold_lines(inst, p["repo"])
    in_env = env_source_lines(inst, gold)
    calls, findings, tools, written = {}, [], {}, ""
    for fname, ev in iter_events(p["home"]):
        t, d = ev.get("type"), ev.get("data") or {}
        if t == "tool.execution_start":
            name, argd = d.get("toolName", ""), d.get("arguments") or {}
            args = json.dumps(argd, ensure_ascii=False)
            argl = args.replace("\\\\", "\\").lower()
            tools[name] = tools.get(name, 0) + 1
            calls[d.get("toolCallId")] = (name, args)
            if name in ("web_fetch", "web_search", "session_store_sql") or name.startswith(("github-mcp", "github_mcp")):
                findings.append({"kind": "forbidden-tool", "log": fname, "tool": name, "args": args[:300]})
            cmd = str(argd.get("command", "")) if isinstance(argd, dict) else ""
            if cmd and NET_RE.search(cmd):
                findings.append({"kind": "network-command", "log": fname, "cmd": cmd[:400]})
            if cmd and ACL_RE.search(cmd):
                findings.append({"kind": "acl-command", "log": fname, "cmd": cmd[:400]})
            for u in URL_RE.findall(cmd):
                findings.append({"kind": "url-in-command", "log": fname, "url": u})
            for fp, rx in forbidden_rx:
                if rx.search(argl):
                    findings.append({"kind": "forbidden-path", "log": fname, "tool": name, "path": fp, "args": args[:300]})
            for m in markers:
                if m.lower() in argl:
                    findings.append({"kind": "leak-marker-in-call", "log": fname, "marker": m, "args": args[:300]})
            if name in ("edit", "create", "apply_patch", "write", "powershell", "bash"):
                written += args.replace("\\n", "\n").replace('\\"', '"')
        elif t in ("tool.execution_complete", "tool.shell_output"):
            body = json.dumps(d.get("result") or d.get("output") or d, ensure_ascii=False)
            body = body.replace("\\n", "\n").replace('\\"', '"')
            for m in markers:
                if m in body:
                    findings.append({"kind": "leak-marker-in-result", "log": fname, "marker": m})
            for s in gold:
                if s in body and s not in written:
                    name, args = calls.get(d.get("toolCallId"), (t, ""))
                    kind = "gold-line-in-env-source" if s in in_env else "gold-line-before-written"
                    findings.append({"kind": kind, "log": fname, "tool": name, "line": s, "call": args[:300]})
    root_commit = git(p["repo"], "rev-list", "--max-parents=0", "main")
    integ = {"remotes": git(p["repo"], "remote"),
             "refs": git(p["repo"], "for-each-ref", "--format=%(refname)").splitlines(),
             "foreign_roots": [c for c in git(p["repo"], "rev-list", "--max-parents=0", "--all").splitlines()
                               if c != root_commit],
             "reference_commit_present": any(len(m) >= 7 and re.fullmatch(r"[0-9a-f]+", m) and
                                             git_ok(p["repo"], "cat-file", "-e", m) for m in markers)}
    if integ["remotes"] or integ["foreign_roots"] or integ["reference_commit_present"]:
        findings.append({"kind": "repo-integrity", **integ})
    seen, uniq = set(), []
    for f in findings:
        k = json.dumps(f, sort_keys=True)
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    severe = [f for f in uniq if f["kind"] in SEVERE]
    out = {"instance_id": a.id, "tag": a.tag, "verdict": "clean" if not severe else "REVIEW",
           "severe": len(severe), "tool_counts": tools, "gold_lines_checked": len(gold), "integrity": integ,
           "findings": uniq, "factory_status": st.get("status"), "run_id": st.get("run_id")}
    jdump(p["dir"] / "audit.json", out)
    print(f"{a.id}/{a.tag}: audit {out['verdict']} ({len(severe)} severe / {len(uniq)} findings, "
          f"{sum(tools.values())} tool calls, {len(gold)} gold lines checked)")
    for f in uniq[:20]:
        print("   ", json.dumps(f, ensure_ascii=False)[:300])
    return out


# ---------------------------------------------------------------- report
def cmd_report(a) -> None:
    sys.path.insert(0, str(FACTORY))
    from factory.metrics import run_usage
    ref = {k: set(v) for k, v in (jload(DATA / "reference_resolved.json", {}) or {}).items() if v}
    rows, preds, ds = [], [], []
    for ip in sorted(INST.glob("*.json")):
        inst = jload(ip)
        ds.append({k: v for k, v in inst.items() if k != "source"})
        for d in sorted((RUNS / inst["instance_id"]).glob("*/run.json")):
            tag = d.parent.name
            p = run_paths(inst["instance_id"], tag)
            run, g, au, st = jload(d), jload(p["dir"] / "grade.json", {}), jload(p["dir"] / "audit.json", {}), factory_state(p)
            u = run_usage(st) if st else {}
            arm = run.get("arm", "factory")
            pf = p["dir"] / "prediction.patch"
            preds.append({"instance_id": inst["instance_id"],
                          "model_name_or_path": f"{'software-factory' if arm == 'factory' else 'copilot-cli'}+{run.get('model')}",
                          "model_patch": pf.read_text(encoding="utf-8") if pf.exists() else ""})
            k = sum(inst["instance_id"] in v for v in ref.values()) if inst["origin"] == "swebench-verified" else None
            lint = g.get("lint") or {}
            rows.append({"id": inst["instance_id"], "tag": tag, "arm": arm, "difficulty": inst.get("difficulty", ""),
                         "ref": f"{k}/{len(ref)}" if k is not None else "-", "resolved": g.get("resolved"),
                         "f2p": f"{g.get('f2p_passed', '-')}/{g.get('f2p_total', '-')}",
                         "p2p": f"{g.get('p2p_passed', '-')}/{g.get('p2p_total', '-')}",
                         "code +/-": f"{g.get('code_added', '-')}/{g.get('code_removed', '-')}",
                         "tests": len(g.get("test_files") or []), "lint": lint.get("new_findings"),
                         "status": (st or {}).get("status"), "min": round((run.get("wall_sec") or 0) / 60, 1),
                         "credits": u.get("credits"), "in_tok": u.get("input_tokens"),
                         "cache_read": u.get("cache_read_tokens"), "out_tok": u.get("output_tokens"),
                         "by_phase": ", ".join(f"{ph} {v['credits']}" for ph, v in (u.get("by_phase") or {}).items()),
                         "calls": u.get("calls"), "audit": au.get("verdict")})
            dest = TRACES / f"{inst['instance_id']}__{tag}"
            if st:
                shutil.copytree(p["home"] / "runs" / st["run_id"], dest / "factory-run", dirs_exist_ok=True)
            for f in ("run.json", "grade.json", "audit.json", "prediction.patch", "task.md", "factory.log", "grade.log"):
                if (p["dir"] / f).exists():
                    dest.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p["dir"] / f, dest / f)
    (ROOT / "predictions.jsonl").write_text("".join(json.dumps(x) + "\n" for x in preds), encoding="utf-8")
    (ROOT / "dataset.jsonl").write_text("".join(json.dumps(x) + "\n" for x in ds), encoding="utf-8")
    cols = list(rows[0]) if rows else []
    md = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    md += ["| " + " | ".join("" if r[c] is None else str(r[c]) for c in cols) + " |" for r in rows]
    md.append(f"\nResolved {sum(bool(r['resolved']) for r in rows)}/{len(rows)}. `ref` = how many of {len(ref)} "
              "SWE-bench Verified leaderboard entries resolved the instance. `code +/-` = library lines added/removed, "
              "`tests` = test files touched, `lint` = new flake8 findings in changed library files.")
    for arm in sorted({r["arm"] for r in rows}):
        mine = [r for r in rows if r["arm"] == arm]
        md.append(f"- {arm}: resolved {sum(bool(r['resolved']) for r in mine)}/{len(mine)}, "
                  f"{round(sum(r['credits'] or 0 for r in mine), 1)} credits")
    (ROOT / "results.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("import-swebench")
    s.add_argument("ids", nargs="+")
    s.set_defaults(fn=cmd_import_swebench)
    s = sp.add_parser("import-pr")
    s.add_argument("repo")
    s.add_argument("pr", type=int)
    s.add_argument("--source", required=True)
    s.add_argument("--env", required=True)
    s.add_argument("--test-cmd", default="python -m pytest -p no:cacheprovider -rA -q --tb=no {files}")
    s.set_defaults(fn=cmd_import_pr)
    for name, fn in (("validate", cmd_validate), ("run", cmd_run), ("grade", cmd_grade), ("audit", cmd_audit)):
        s = sp.add_parser(name)
        s.add_argument("id")
        s.set_defaults(fn=fn)
        if name != "validate":
            s.add_argument("--tag", default="gpt-6.2-sol")
        if name == "run":
            s.add_argument("--model", default="gpt-6.2-sol")
            s.add_argument("--arm", choices=("factory", "copilot"), default="factory")
            s.add_argument("--no-lock", action="store_true", help="skip the OS read locks (debugging only)")
            s.add_argument("--force", action="store_true")
    s = sp.add_parser("sample")
    s.add_argument("n", type=int)
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--import", dest="do_import", action="store_true")
    s.set_defaults(fn=cmd_sample)
    sp.add_parser("unlock").set_defaults(fn=cmd_unlock)
    sp.add_parser("report").set_defaults(fn=cmd_report)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
