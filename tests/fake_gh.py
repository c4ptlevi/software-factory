"""Stateful stand-in for the `gh` CLI subset the factory uses (`gh api`, `gh repo view`, `gh auth status`).

State is a JSON file (env FAKE_GH_STATE) that tests can read and modify between polls:
  {"user": "factory-bot", "slug": "acme/widgets", "next_id": 1000,
   "pulls": {"1": {...}}, "issue_comments": {"1": [...]}, "review_comments": {"1": [...]}, "reviews": {"1": [...]},
   "labels": {"1": [...]}, "calls": [[method, path], ...]}
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STATE = Path(os.environ.get("FAKE_GH_STATE") or "fake-gh-state.json")


def load() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("user", "factory-bot")
    data.setdefault("slug", "acme/widgets")
    data.setdefault("next_id", 1000)
    for key in ("pulls", "issue_comments", "review_comments", "reviews", "labels"):
        data.setdefault(key, {})
    data.setdefault("calls", [])
    return data


def save(data: dict) -> None:
    STATE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def new_id(data: dict) -> int:
    data["next_id"] += 1
    return data["next_id"]


def me(data: dict) -> dict:
    return {"login": data["user"], "type": "User"}


def parse_fields(args: list[str]) -> tuple[str, dict]:
    method, fields = "GET", {}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-X":
            method = args[i + 1]
            i += 2
        elif a in ("-f", "-F"):
            key, _, value = args[i + 1].partition("=")
            if a == "-F":
                if value.startswith("@"):
                    value = Path(value[1:]).read_text(encoding="utf-8")
                elif value in ("true", "false"):
                    value = value == "true"
                elif re.fullmatch(r"-?\d+", value):
                    value = int(value)
            fields[key] = value
            i += 2
        else:
            i += 1
    return method, fields


def api(data: dict, path: str, method: str, fields: dict):
    parts = urlsplit(path)
    page = int((parse_qs(parts.query).get("page") or ["1"])[0])
    p = parts.path.strip("/")
    data["calls"].append([method, p])
    if p == "user":
        return me(data)
    m = re.fullmatch(r"repos/([^/]+/[^/]+)/(pulls|issues)(?:/(\d+))?(?:/(comments|reviews|labels))?(?:/(\d+)/replies)?", p)
    if not m:
        raise LookupError(p)
    _slug, kind, num, sub, reply_to = m.groups()
    if kind == "pulls" and not num and method == "POST":
        n = str(len(data["pulls"]) + 1)
        pr = {"number": int(n), "html_url": f"https://github.com/{data['slug']}/pull/{n}", "state": "open",
              "merged": False, "title": fields.get("title"), "body": fields.get("body"), "draft": fields.get("draft"),
              "head": {"ref": fields.get("head"), "repo": {"full_name": data["slug"]}},
              "base": {"ref": fields.get("base")}, "user": me(data)}
        data["pulls"][n] = pr
        return pr
    if not num:
        raise LookupError(p)
    if num not in data["pulls"] and kind == "pulls":
        raise LookupError(p)
    if sub is None:
        if method == "PATCH":
            data["pulls"][num].update(fields)
        return data["pulls"].get(num) or {"number": int(num), "title": "issue", "body": "", "user": me(data)}
    if sub == "labels":
        data["labels"].setdefault(num, []).append(fields.get("labels[]"))
        return []
    store = {("issues", "comments"): "issue_comments", ("pulls", "comments"): "review_comments",
             ("pulls", "reviews"): "reviews"}[(kind, sub)]
    items = data[store].setdefault(num, [])
    if method == "GET":
        return items if page == 1 else []
    item = {"id": new_id(data), "body": fields.get("body", ""), "user": me(data), "author_association": "OWNER",
            "created_at": f"2026-01-01T00:{len(items):02d}:00Z",
            "html_url": f"https://github.com/{data['slug']}/pull/{num}#c{data['next_id']}"}
    if reply_to:
        item["in_reply_to_id"] = int(reply_to)
    items.append(item)
    return item


def main(argv: list[str]) -> int:
    data = load()
    try:
        if argv[:2] == ["auth", "status"]:
            print(f"Logged in to github.com as {data['user']}")
            return 0
        if argv[:2] == ["repo", "view"]:
            print(json.dumps({"nameWithOwner": data["slug"]}))
            return 0
        if argv and argv[0] == "api":
            method, fields = parse_fields(argv[2:])
            result = api(data, argv[1], method, fields)
            print(json.dumps(result))
            return 0
        print(f"fake gh: unsupported command {argv}", file=sys.stderr)
        return 2
    except LookupError as exc:
        print(f"gh: Not Found (HTTP 404) {exc}", file=sys.stderr)
        return 1
    finally:
        save(data)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
