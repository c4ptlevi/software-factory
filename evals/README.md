# Factory eval bench

`bench.py` runs the factory on real issues that have a merged reference fix (SWE-bench Verified rows, or merged GitHub
PRs that close an issue) and grades the result with the maintainers' hidden tests. The usage is in the module
docstring. Data lives in `SFBENCH_ROOT` (default `D:\sfbench`), never in this repo: agents get `--add-dir` on the
factory repo, so anything placed here would be readable during a run.

No cheating, by construction:
- **Sealed repo:** `git archive` of the base commit becomes a fresh one-commit repo, with no remotes and no future
  history. Hidden tests are applied only at grading time.
- **Fresh factory home and Copilot home per run:** no lessons, memory, skills or session history from earlier runs
  (only the operator's `config.json`/`settings.json` are copied, for login). The librarian and skill wrapup are off.
- **OS read locks:** while a run is going, `icacls` denies the current user read access to the dataset, the
  instances, the source repos, the traces, the reports and every other run. Deny ACEs need `(OI)(CI)` because Windows
  bypass-traverse lets a known child path be opened through a locked parent. Locks are recorded in `locks.json` before
  they are applied, and `bench.py unlock` removes them if a run dies. Locking the whole of a large repo, such as
  LMCache, takes a while.
- **Network block:** the agents' Python gets a `sitecustomize` that refuses non-loopback sockets, `PIP_NO_INDEX=1` and
  `GIT_ALLOW_PROTOCOL=file` are set, and loopback still works for the test servers.
- **Copilot lockdown:** built-in MCP servers (GitHub) off, `web_fetch` and `session_store_sql` excluded, GitHub, PyPI
  and Hugging Face URLs denied, and the network shells denied: `gh`, `curl`, `git fetch`/`clone`/`remote` and `pip`.
- **Trace audit:** checks for forbidden tools, network commands, ACL commands (`icacls`, `takeown`, `Set-Acl`), bench
  and operator Copilot paths, reference PR, branch or commit markers,
  and lines of the gold patch seen before the agent wrote them. Gold lines that also exist in the env's installed
  Python sources are reported but are not severe.

Windows notes, not visible in the code:
- **Line endings:** `git archive` must run with `core.autocrlf=false`, or the reference test patches don't apply.
- **Python versions:** SWE-bench django < 5.0 test ids use the Python < 3.11 unittest names, so use a py3.9 env.
  Django 5.0 runs on 3.11 and sympy 1.12 on 3.9. Install the Pythons with `uv python install` into
  `UV_PYTHON_INSTALL_DIR`.
- **LMCache:** instances that import `lmcache.tools.cache_simulator` or the bench server cases need the compute backend
  (`lmcache.device_ops`), so they don't validate on Windows.

Arms: `run --arm factory` (default) runs the full factory. `run --arm copilot` is the baseline: one plain Copilot CLI
session with the same model, lockdown and sandbox, given the task text, without the factory's stages or skills.

`grade` also records the patch size (library lines added and removed, test files touched) and the new flake8 findings
in changed library files (HEAD vs after, with the repo's own config). `sample N --seed S [--import]` draws a
reproducible random set of not-yet-imported SWE-bench Verified ids for the repos that have a local env.

`report` writes `results.md`, `predictions.jsonl` and `dataset.jsonl` in SWE-bench format, ready to re-grade with the
official Docker harness. It also copies each run's full traces to `traces/`.
