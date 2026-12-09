"""Run-level verification on top of proofkit (Lean 4 + executable evidence).

  verify phase -> check_plan (Lean kernel + plan rules) -> freeze (hash lock) -> baseline
  code phase   -> validate (Lean re-check, every evidence check, mechanical statuses) -> failure_report
  publish      -> proof.json + the human review (the PR description and local proof.md)
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import proofkit as pk
from .util import now_iso, read_json, read_text

DIR = ".factory"  # the factory's artifacts: committed in the worktree's own history, never in the PR
PROOF_MD, BASELINE_FILE = "proof.md", "baseline.json"
KINDS = ("requirements", "assumptions", "decisions")


@dataclass
class Docs:
    """Factory artifacts of one run inside the worktree."""
    worktree: Path
    run_id: str
    rel = DIR

    @property
    def dir(self) -> Path:
        return self.worktree / self.rel

    def path(self, name: str) -> Path:
        return self.dir / name

    def relpath(self, name: str) -> str:
        return f"{self.rel}/{name}"


def load(docs: Docs) -> tuple[dict, dict]:
    return read_json(docs.path(pk.DESIGN_FILE)) or {}, read_json(docs.path(pk.PLAN_FILE)) or {}


def spec_of(plan: dict, docs: Docs) -> tuple[Path, str, str]:
    """(spec dir, main file, repo-relative spec dir) from plan.spec."""
    spec = plan.get("spec") or {}
    rel = str(spec.get("dir") or "spec").replace("\\", "/").strip("/")
    rel = rel if pk.rel_ok(rel) else "spec"
    return docs.dir / rel, str(spec.get("main") or "Spec.lean"), f"{docs.rel}/{rel}"


def spec_text(plan: dict, docs: Docs) -> str:
    spec_dir, main, _ = spec_of(plan, docs)
    return read_text(spec_dir / main, "")


def check_plan(docs: Docs, cfg: dict) -> dict:
    design, plan = load(docs)
    spec_dir, main, _ = spec_of(plan, docs)
    lean = pk.lean_check(spec_dir, main, pk.lean_names(plan), cfg["lean"]["timeout_sec"], cfg["lean"]["lean"])
    vcfg = cfg["validation"]
    errors, warnings, analysis = pk.validate_plan(
        design, plan, lean, docs.worktree, allow_trusted=vcfg["allow_trusted_assumptions"],
        require_theorem_for=tuple(vcfg["require_theorem_for"]))
    return {"ok": not errors, "errors": errors, "warnings": warnings, "lean": lean, "analysis": analysis}


def format_check(pc: dict) -> str:
    lines = ["# Plan check", "", "PASS" if pc["ok"] else f"FAIL: {len(pc['errors'])} error(s)", "",
             f"Lean: {pc['lean'].get('version')} ({pc['lean'].get('duration')}s)"]
    for title, items in (("Errors", pc["errors"]), ("Warnings", pc["warnings"])):
        lines += ["", f"## {title}"] + [f"- {x}" for x in items] if items else []
    lines += ["", "## Theorems (assumptions each one uses, as reported by Lean)"]
    for name, t in (pc["analysis"].get("theorems") or {}).items():
        lines.append(f"- {'ok ' if t['ok'] else 'BAD'} `{name}`: {', '.join(t['assumptions']) or 'no assumption'}"
                     + (f"; {'; '.join(t['problems'])}" if t["problems"] else ""))
    return "\n".join(lines) + "\n"


# ====================================================================== freeze, baseline, validation

def freeze(plan: dict, docs: Docs, lean_version: str | None) -> dict:
    _, _, spec_rel = spec_of(plan, docs)
    files = {rel: pk.digest_file(docs.worktree / rel) for rel in pk.lock_targets(plan, docs.rel, spec_rel, docs.worktree)}
    digest = hashlib.sha256("\n".join(f"{k}:{v}" for k, v in sorted(files.items())).encode()).hexdigest()
    return {"run_id": docs.run_id, "created": now_iso(), "lean_version": lean_version, "files": files,
            "lock_digest": digest, "freeze_commit": None}


def run_evidence(plan: dict, docs: Docs, cfg: dict, sandbox: Path, only=None, echo=None) -> dict[str, dict]:
    v = cfg["validation"]
    return pk.run_evidence(plan, docs.worktree, sandbox=sandbox, only=only, echo=echo, timeout=v["default_timeout_sec"],
                           tail_chars=v["output_tail_chars"], env=v["env"])


def baseline(design: dict, plan: dict, results: dict, guards=()) -> tuple[dict, list[str], list[str]]:
    """Before implementation, checks of new behaviour (expect_baseline "fail") must fail, or they prove nothing, and
    guards ("pass") must hold; a failing guard of an environment/domain assumption falsifies that assumption.
    `guards` are evidence ids validated in an earlier PR revision: they may pass. Returns (verdicts, errors, falsified)."""
    cats = {a["id"]: a.get("category") for a in pk.ids(design, "assumptions")}
    verdicts, errors, falsified = {}, [], []
    for e in plan.get("evidence") or []:
        r = results.get(e.get("id"))
        if r is None:
            continue
        expect = e.get("expect_baseline", "fail")
        if expect == "fail":
            verdicts[e["id"]] = "guard" if r["passed"] and e["id"] in guards else "vacuous" if r["passed"] else "fails"
            if verdicts[e["id"]] == "vacuous":
                errors.append(f"{e['id']} already passes before implementation, so it cannot show the new behaviour "
                              f"(tighten it, or set expect_baseline \"pass\" if it is a guard)")
        elif expect == "pass":
            verdicts[e["id"]] = "holds" if r["passed"] else "broken"
            if not r["passed"]:
                env = [t for t in e.get("validates") or [] if cats.get(t) in ("environment", "domain")]
                falsified += env
                errors.append((f"{e['id']} falsifies assumption(s) {', '.join(env)}" if env else f"guard {e['id']} fails")
                              + f" before any code was written\n{pk.tail(r['output_tail'], 1200)}")
        else:
            verdicts[e["id"]] = "recorded"
    return verdicts, errors, sorted(set(falsified))


def validate(docs: Docs, lock: dict, cfg: dict, sandbox: Path, echo=None) -> dict:
    """Lean re-check, plan rules, every evidence check and the derived statuses for the current working tree."""
    start = time.time()
    tampered = pk.check_lock(lock, docs.worktree)
    pc = check_plan(docs, cfg)
    design, plan = load(docs)
    results = run_evidence(plan, docs, cfg, sandbox, echo=echo)
    status = pk.evaluate(design, plan, pc["analysis"], results, pc["lean"]["ok"])
    return {"passed": status["verdict"] == "pass" and pc["ok"] and not tampered, "tampered": tampered,
            "plan_errors": pc["errors"], "lean": pc["lean"], "analysis": pc["analysis"], "results": results,
            "status": status, "falsified": pk.falsified_environment(status, plan, results),
            "duration": round(time.time() - start, 2)}


def counts(vr: dict) -> tuple[int, int]:
    return sum(1 for r in vr["results"].values() if r["passed"]), len(vr["results"])


def failure_report(design: dict, plan: dict, vr: dict) -> str:
    ok, total = counts(vr)
    text = {x["id"]: x for k in ("requirements", "assumptions", "decisions") for x in pk.ids(design, k)}
    st = vr["status"]
    lines = ["# Validation failure report", "", f"{ok}/{total} evidence checks pass; Lean "
             + ("ok" if vr["lean"].get("ok") else "FAILED") + "."]
    if vr.get("restored"):
        lines += ["", "## Frozen files you modified were RESTORED (fix the implementation instead)"]
        lines += [f"- `{f}`" for f in vr["restored"]]
    if vr["plan_errors"]:
        lines += ["", "## Lean / plan errors"] + [f"- {e}" for e in vr["plan_errors"][:30]]
    for group, bad in (("assumptions", {"violated"}), ("decisions", {"failed"}), ("requirements", {"failed", "unverified"})):
        rows = [(i, v) for i, v in st[group].items() if v["status"] in bad]
        if rows:
            lines += ["", f"## {group.capitalize()} not upheld"]
        for i, v in rows:
            t = text.get(i, {})
            why = (" (an environment/domain fact is false: the DESIGN is wrong, not the code)" if i in vr["falsified"]
                   else "")
            lines.append(f"- **{i}** {v['status']}: {t.get('statement') or t.get('text') or t.get('title') or ''}{why}; "
                         f"evidence {', '.join(v.get('evidence') or []) or '-'}")
    items = {e.get("id"): e for e in plan.get("evidence") or [] if isinstance(e, dict)}
    for eid, r in vr["results"].items():
        if not r["passed"]:
            e = items.get(eid, {})
            lines += ["", f"## {eid} FAILED [{e.get('kind')}] validates {', '.join(e.get('validates') or [])}",
                      f"`{r['command']}` in {r['location']}: exit {r['exit_code']}"
                      + (", timed out" if r["timed_out"] else "")
                      + (f", output did not match `{e.get('expect_output_regex')}`" if r["regex_ok"] is False else ""),
                      "", "```text", r["output_tail"].strip()[-2500:], "```"]
    return "\n".join(lines) + "\n"


def baseline_report(plan: dict, verdicts: dict, errors: list[str], falsified: list[str]) -> str:
    lines = ["# Baseline (before implementation)", "", "Checks of new behaviour must FAIL now; guards and environment "
             "assumptions must PASS now.", "", "| Evidence | Expected | Verdict |", "|---|---|---|"]
    lines += [f"| {e.get('id')} | {e.get('expect_baseline', 'fail')} | {verdicts.get(e.get('id'))} |"
              for e in plan.get("evidence") or [] if isinstance(e, dict)]
    if falsified:
        lines += ["", f"## Falsified assumptions: {', '.join(falsified)}"]
    return "\n".join(lines + (["", "## Errors"] + [f"- {x}" for x in errors] if errors else [])) + "\n"


# ====================================================================== the review (PR description)
# Depth follows the work: its kind decides what leads (examples, before/after, "behaviour unchanged"), its size
# decides which sections are visible. The formal detail (checks, design, Lean) is always there, folded.

WORK = {  # kind of change -> (badge, first column of the examples, what a check that failed on the old code shows)
    "feature": ("✨ Feature", "Example", "failed before this change"),
    "fix": ("🐛 Fix", "Case", "reproduced the bug before this change"),
    "refactor": ("♻️ Refactor", "Case", "failed before this change"),
    "perf": ("⚡ Performance", "Benchmark", "missed the target before this change"),
    "docs": ("📝 Docs", "Example", "failed before this change"),
    "chore": ("🔧 Chore", "Example", "failed before this change"),
}
SIZES = (("small", 150, 4), ("medium", 600, 15), ("large", float("inf"), float("inf")))  # (size, max lines, max files)
LAYOUT = {  # the visible sections for each size; everything else is folded
    "small": ("lead", "examples", "verdict", "choices", "gaps"),
    "medium": ("lead", "examples", "verdict", "guarantees", "decisions", "files", "gaps"),
    "large": ("lead", "diagram", "examples", "verdict", "guarantees", "decisions", "files", "gaps"),
}
PLAIN = {"proved": "proved for every input", "proved-trusting": "proved, trusting an unchecked assumption",
         "tested": "tested", "failed": "failed", "unverified": "not verified", "planned": "planned",
         "violated": "violated", "trusted": "trusted, not checked", "unvalidated": "not checked"}
OK = {"proved", "tested", "validated", "defined"}
ICON = {"ok": "✅", "warn": "⚠️", "bad": "❌", "plan": "▫️"}


def short(text, limit: int) -> str:
    """One line of at most `limit` characters: the first sentence if it fits, else its leading clauses."""
    s = " ".join(str(text or "").split())
    first = re.split(r"(?<!e\.g)(?<!i\.e)\.\s+(?=[A-Z`])", s, maxsplit=1)[0].rstrip(".")
    if len(s) <= limit or len(first) <= limit:
        return s if len(s) <= limit else first
    cut = max(first.rfind("; ", 0, limit), first.rfind(", ", 0, limit))
    return first[:cut] if cut > limit // 2 else s[:limit - 1].rsplit(" ", 1)[0].rstrip(",;:.") + "…"


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n\n…(truncated)"


def more(items: list[str], n: int) -> str:
    return ", ".join(items[:n]) + (f" +{len(items) - n} more" if len(items) > n else "")


def table(head, rows, limit: int = 140) -> list[str]:
    return (["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
            + ["| " + " | ".join(short(c, limit).replace("|", "\\|") for c in r) + " |" for r in rows])


def tone(status: str) -> str:
    return "ok" if status in OK else "bad" if status in ("failed", "violated") else "plan" if status == "planned" else "warn"


def folded(summary: str, lines: list[str]) -> list[str]:
    return ["", f"<details><summary>{summary}</summary>", "", *lines, "", "</details>"]


def norm(path) -> str:
    return str(path).replace("\\", "/").removeprefix("./")


def local_reference(path: str) -> bool:
    """Classify explicit inaccessible references without consulting the filesystem."""
    value = path.strip().strip("`'\"<>").replace("\\", "/").lower()
    if value.startswith(("https://", "http://")):
        return False
    return (value.startswith(("/", "~/", "file:", "wt:", "run:"))
            or bool(re.match(r"^[a-z]:", value))
            or any(part in ("..", ".factory") for part in value.split("/")))


_REVIEW_REFERENCE = re.compile(
    r"""(?P<link>!?\[(?P<label>(?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]
         \((?P<destination>(?:[^()\n]|\([^()\n]*\))*)\))
    |(?P<url>https?://[^\s<>'"`\[\]()]+)
    |(?P<code>(?<!`)(?P<ticks>`{1,2})(?!`)(?P<code_text>[^`\n]*)(?P=ticks)(?!`))
    |(?P<quote>(?P<delimiter>['"])(?P<quote_text>[^\n]*?)(?P=delimiter))
    |(?P<angle><(?P<angle_text>[^<>\n]+)>)
    |(?P<bare>[^\s`'"<>\[\](){}=,;|]+)""",
    re.VERBOSE | re.IGNORECASE,
)
_REVIEW_ATTRIBUTE = re.compile(r"""(=\s*)("[^"]*"|'[^']*'|[^\s>]+)""")
_LOCAL_OMITTED = "[local file omitted]"


def reviewer_text(text: str) -> str:
    """Project explicit local references out of reviewer-facing Markdown and source."""
    def replace(match: re.Match) -> str:
        original = match.group()
        if match.group("link") is not None:
            destination = match.group("destination").strip()
            if local_reference(destination):
                return reviewer_text(match.group("label"))
            return original.replace(match.group("label"), reviewer_text(match.group("label")), 1)
        if match.group("url") is not None:
            return original
        for kind, delimiter in (("code", match.group("ticks")), ("quote", match.group("delimiter"))):
            if match.group(kind) is not None:
                content = match.group(f"{kind}_text")
                head = content.split(maxsplit=1)[0] if content.strip() else ""
                path = local_reference(content) and (local_reference(head) or "/" in head or "\\" in head)
                clean = _LOCAL_OMITTED if path else reviewer_text(content)
                return delimiter + clean + delimiter
        if match.group("angle") is not None:
            content = match.group("angle_text")
            if re.match(r"^/?[a-z][\w-]*(?::[a-z][\w-]*)?(?:\s|/?$)", content, re.IGNORECASE):
                # Keep tag syntax (especially closing slashes) out of the path lexer.
                return _REVIEW_ATTRIBUTE.sub(lambda a: a[1] + reviewer_text(a[2]), original)
            if local_reference(content):
                return "<" + _LOCAL_OMITTED + ">"
            return original
        candidate = original.rstrip(":!?")
        if not candidate.endswith(".."):
            candidate = candidate.rstrip(".")
        if candidate not in ("/", "\\", "/\\", "\\/", "/-", "/--", "/*", "/**", "//") and local_reference(candidate):
            return _LOCAL_OMITTED + original[len(candidate):]
        return original

    return _REVIEW_REFERENCE.sub(replace, text)


class Review:
    """The reviewer's page. results=None previews the plan; diff=None shows every section.
    `diff` is [(path, added, deleted)] of the published change: its volume picks the layout."""

    def __init__(self, docs: Docs, check: dict, status: dict, results: dict | None = None, before: dict | None = None,
                 diff: list | None = None, rev: int = 0):
        self.design, self.plan = load(docs)
        self.check, self.status, self.results, self.before, self.diff, self.rev = check, status, results, before or {}, diff, rev
        self.spec = spec_text(self.plan, docs)
        self.items = {x["id"]: x for k in KINDS for x in pk.ids(self.design, k)}
        self.work = WORK[self.design["kind"]]
        lines, files = sum(a + d for _, a, d in diff or []), len(diff or [])
        self.size = "large" if diff is None else next(n for n, ml, mf in SIZES if lines <= ml and files <= mf)

    def title(self, i: str) -> str:
        x = self.items[i]
        return x.get("title") or short(x.get("text") or x.get("statement") or x.get("choice"), 60)

    # ---------------------------------------------------------------- visible sections
    def lead(self) -> list[str]:
        stat = (f" · {len(self.diff)} file{'s' * (len(self.diff) > 1)}, +{sum(a for _, a, _ in self.diff)} "
                f"−{sum(d for _, _, d in self.diff)}") if self.diff else ""
        again = f" · revision {self.rev}, after review feedback" if self.rev else ""
        return [f"**{self.work[0]}**{stat}{again}", "", short(self.design["summary"], 400)]

    def examples(self) -> list[str]:
        ex = (self.design.get("examples") or [])[:5]
        old = any(e.get("before") for e in ex)
        return table([self.work[1], *(["Before", "After"] if old else ["Result"])],
                     [[e["case"], *([e.get("before", "")] if old else []), e["after"]] for e in ex], 90) if ex else []

    def verdict(self) -> list[str]:
        ev, reqs = self.plan["evidence"], self.status["requirements"].values()
        if self.results is None:
            return [f"📋 **Plan** · {len(ev)} checks written and frozen before the code · "
                    f"{sum(bool(v['theorems']) for v in reqs)} rules to prove in Lean"]
        ok = [e["id"] for e in ev if self.results[e["id"]]["passed"]]
        behaviour = {e["id"] for e in ev if e["kind"] != "static"}  # a static check reads the code, it reproduces nothing
        red = sum(self.before.get(e) == "fails" for e in ok if e in behaviour)
        kept = sum(self.before.get(e) in ("holds", "guard") for e in ok)
        proved = sum(v["status"].startswith("proved") for v in reqs)
        parts = ["✅ **Verified**" if self.status["verdict"] == "pass" else "❌ **Not verified**",
                 f"{len(ok)}/{len(ev)} checks pass"]
        parts += [text for n, text in ((red, f"{red} {self.work[2]}"), (kept, f"{kept} passed before and after"),
                                       (proved, f"{proved} rules proved for every input")) if n]
        return [" · ".join(parts)]

    def guarantees(self) -> list[str]:
        reqs = self.status["requirements"]
        bridge = {e for v in reqs.values() if v["status"].startswith("proved") for a in v["assumptions"]
                  for e in self.status["assumptions"][a]["evidence"]}
        return (["**What is guaranteed**", ""]
                + [f"- {ICON[tone(v['status'])]} {self.title(r)} — {PLAIN[v['status']]}" for r, v in reqs.items()]
                + ([f"<sub>Proved = a Lean proof about a model of the code; "
                    f"{'1 check confirms' if len(bridge) == 1 else f'{len(bridge)} checks confirm'} the code behaves "
                    "like the model.</sub>"] if bridge else []))

    def choices(self) -> list[str]:
        decs = pk.ids(self.design, "decisions")
        return (["**Decisions**", ""] + [f"- **{self.title(d['id'])}** — {short(d['rationale'], 140)}" for d in decs[:3]]
                + ([f"- …and {len(decs) - 3} more in the design"] if len(decs) > 3 else []))

    def decisions(self) -> list[str]:
        alt = lambda a: short(a[0], 60) + (f" (+{len(a) - 1})" if len(a) > 1 else "") if a else "—"  # noqa: E731
        return ["**Decisions**", ""] + table(("Decision", "Instead of", "Why"), [
            (self.title(d["id"]), alt(d.get("alternatives") or []), d["rationale"]) for d in pk.ids(self.design, "decisions")])

    def files(self) -> list[str]:
        """Where to look, in reading order: the design's components, then the tests, then anything else changed."""
        stat = {norm(p): f"`{p}` +{a} −{d}" for p, a, d in self.diff or [] if not local_reference(p)}
        groups = [(f"**{c['name']}** — {short(c.get('responsibility'), 80)}",
                   [norm(f) for f in c.get("files") or [] if not local_reference(f)])
                  for c in self.design.get("components") or []]
        groups += [("**Tests**, written before the code", sorted({norm(f) for e in self.plan["evidence"]
                                                                   for f in e.get("files") or []
                                                                   if not local_reference(f)}))]
        picked, seen = [], set()
        for label, files in groups:
            fs = [f for f in dict.fromkeys(files) if f not in seen and (f in stat or self.diff is None)]
            seen.update(fs)
            picked.append((label, fs))
        picked.append(("Other", [f for f in stat if f not in seen]))
        lines = [f"{label} · {more([stat.get(f, f'`{f}`') for f in fs], 4)}" for label, fs in picked if fs]
        return ["**Where to look**", "", *(f"{i}. {line}" for i, line in enumerate(lines, 1))]

    def gaps(self) -> list[str]:
        """What a reviewer must take on trust: Lean errors, anything not proved/tested, trusted or waived items."""
        out = [f"- ❌ Lean: {short(e, 200)}" for e in (self.check["lean"].get("errors") or [])[:3]]
        out += [f"- {ICON[tone(v['status'])]} **{self.title(i)}**: {PLAIN.get(v['status'], v['status'])}"
                + (f" — {short(v.get('trusted') or v.get('waiver'), 140)}" if v.get("trusted") or v.get("waiver") else "")
                for k in KINDS for i, v in self.status[k].items() if v["status"] not in OK | {"planned"} or v.get("waiver")]
        return ["**⚠️ Needs your judgement**", "", *out] if out else []

    def diagram(self) -> list[str]:
        source = self.design.get("diagram")
        return [f"```mermaid\n{source.strip()}\n```"] if source else []

    # ---------------------------------------------------------------- folded detail
    def design_details(self) -> list[str]:
        out = []
        if self.design.get("notes"):
            out += [self.design["notes"].strip()]
        interfaces = self.design.get("interfaces") or []
        if interfaces:
            out += ["", "**Interfaces**", ""]
            for interface in interfaces:
                out += [f"- **{interface['name']}**"
                        + (f": `{interface['signature']}`" if interface.get("signature") else "")
                        + (f" — {interface['notes']}" if interface.get("notes") else "")]
        components = self.design.get("components") or []
        if components:
            out += ["", "**Components**", ""]
            for component in components:
                out += [f"- **{component['name']}**"
                        + (f" — {component['responsibility']}" if component.get("responsibility") else "")
                        + (f" · {', '.join(f'`{f}`' for f in component['files'])}" if component.get("files") else "")]
        for key, title in (("risks", "Risks"), ("out_of_scope", "Out of scope")):
            if self.design.get(key):
                out += ["", f"**{title}**", "", *(f"- {value}" for value in self.design[key])]
        investigation = self.design.get("investigation")
        if investigation:
            out += ["", "**Investigation**", "",
                    f"{investigation['status']}: {investigation['rationale']}"]
            out += [f"- **{o['kind']}**: {o['action']} — {o['result']}"
                    for o in investigation["observations"]]
            for key, title in (("constraints", "Constraints"), ("uncertainty", "Uncertainty")):
                if investigation[key]:
                    out += ["", f"**{title}**", "", *(f"- {value}" for value in investigation[key])]
        return out

    def checks(self) -> list[str]:
        icon = lambda bad: ICON["bad" if bad else "ok"]  # noqa: E731
        rows = []
        for e in self.plan["evidence"]:
            command = e["command"]
            private = (reviewer_text(command) != command if isinstance(command, str)
                       else any(local_reference(p) or reviewer_text(p) != p for p in command))
            cmd = " ".join((e["command"] if isinstance(e["command"], str) else subprocess.list2cmdline(e["command"]))
                           .replace("`", "").replace("|", "\\|").split())
            run = "factory-only check (not in this PR)" if private else f"`{cmd[:89] + '…' * (len(cmd) > 89)}`"
            old = self.before.get(e["id"])
            new = (self.results or {}).get(e["id"])
            rows.append(f"| **{e['id']}** {short(e.get('title'), 70)} ({e['kind']})<br>{run} "
                        f"| {'·' if old in (None, 'recorded') else icon(old in ('fails', 'broken'))} → "
                        f"{'·' if new is None else icon(not new['passed'])} |")
        return ["| Check | Old → new code |", "|---|---|", *rows]

    def ledger(self) -> list[str]:
        say = lambda x: x.get("text") or x.get("statement") or f"{x.get('choice') or x['title']} — {x['rationale']}"  # noqa: E731
        return table(("", "Statement", "Status"), [(i, say(self.items[i]), f"{ICON[tone(v['status'])]} {v['status']}")
                                                   for k in KINDS for i, v in self.status[k].items()], 300)

    def render(self) -> str:
        shown = LAYOUT[self.size]
        sections = [s for s in (getattr(self, name)() for name in shown) if s]
        out = "\n\n".join("\n".join(s) for s in sections).split("\n")
        out += folded(f"🧪 How it was verified · {len(self.plan['evidence'])} checks",
                      ([] if "guarantees" in shown else self.guarantees() + [""]) + self.checks()
                      + ["", "**Requirements, assumptions and decisions**", "", *self.ledger()])
        details = ([] if "diagram" in shown else self.diagram()) + self.design_details()
        if details:
            out += folded("📐 Design", [clip("\n".join(details).strip(), 15000)])
        out += folded("∎ Lean proof", ["```lean", clip(self.spec.strip(), 8000), "```"])
        return reviewer_text("\n".join(out) + "\n")


def review(docs: Docs, check: dict, status: dict, results: dict | None = None, before: dict | None = None, *,
           diff: list | None = None, rev: int = 0) -> str:
    return Review(docs, check, status, results, before, diff, rev).render()


def build_proof(meta: dict, vr: dict, baseline_verdicts: dict, lock: dict) -> dict:
    return {**meta, "generated": now_iso(), "verdict": "pass" if vr["passed"] else "fail",
            "lean": {k: vr["lean"].get(k) for k in ("ok", "version", "duration", "errors")},
            "theorems": vr["analysis"].get("theorems") or {}, "status": vr["status"], "plan_errors": vr["plan_errors"],
            "evidence": {k: {x: y for x, y in r.items() if x != "output_tail"} for k, r in vr["results"].items()},
            "baseline": baseline_verdicts, "lock": {k: lock.get(k) for k in ("lock_digest", "freeze_commit", "lean_version")}}
