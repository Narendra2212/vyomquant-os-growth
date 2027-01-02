"""GitHub: reads, issues, and work on `agent/` branches. No merge, no deploy, no settings.

Only repositories in GITHUB_AGENT_REPOSITORIES can be named. Use a fine-grained token limited to
those repositories with contents, issues and pull requests; branch protection on the default branch
is what makes "never merges" true outside this code as well.
"""
from __future__ import annotations

import base64
import os
import re
import urllib.parse
from typing import Any

from ..schemas import arr, i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from . import http

API = "https://api.github.com"
REQUIRES = ("GITHUB_AGENT_TOKEN", "GITHUB_AGENT_REPOSITORIES")
_REPO = s("owner/name", max=140, pattern=r"[\w.-]{1,60}/[\w.-]{1,80}")
_BRANCH = s("Must start with agent/", max=100, pattern=r"agent/[a-z0-9][a-z0-9._/-]{2,90}")
#: Never read into a prompt, and never written by an agent.
_SECRET_FILE = re.compile(r"(?i)(^|/)(\.env(\..*)?|.*\.(pem|key|p12|pfx|jks)|id_(rsa|ed25519).*"
                          r"|credentials.*|secrets?\.(ya?ml|json|toml))$")
_NO_WRITE = re.compile(r"(?i)(^|/)\.github/|(^|/)\.git(/|$)|^(deploy|infra|terraform)/"
                       r"|(^|/)(docker-compose.*|Dockerfile.*)$|\.\.")


def repositories() -> set[str]:
    return {r.strip().lower() for r in os.getenv("GITHUB_AGENT_REPOSITORIES", "").split(",")
            if r.strip()}


def _api(path: str, *, method: str = "GET", payload: Any = None) -> Any:
    return http.call_json(f"{API}{path}", service="GitHub", method=method, payload=payload, headers={
        "Authorization": f"Bearer {os.environ['GITHUB_AGENT_TOKEN'].strip()}",
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})


def _repo(args: dict) -> str:
    name = args["repository"]
    if name.lower() not in repositories():
        raise ToolFailure("not_allowed", "That repository is not on the allowed list.")
    return name


def _path(path: str) -> str:
    if path.startswith("/") or ".." in path.split("/") or _SECRET_FILE.search(path):
        raise ToolFailure("not_allowed", "That path cannot be read.")
    return urllib.parse.quote(path)


def _issues(ctx: Context, args: dict) -> dict:
    rows = _api(f"/repos/{_repo(args)}/issues?state={args.get('state', 'open')}"
                f"&per_page={args.get('limit', 30)}")
    return {"items": [{"number": r["number"], "title": r["title"], "state": r["state"],
                       "is_pull_request": "pull_request" in r, "updated_at": r["updated_at"],
                       "labels": [x["name"] for x in r["labels"]], "url": r["html_url"]}
                      for r in rows]}


def _issue(ctx: Context, args: dict) -> dict:
    row = _api(f"/repos/{_repo(args)}/issues/{args['number']}")
    return {"item": {"number": row["number"], "title": row["title"], "state": row["state"],
                     "body": (row.get("body") or "")[:8000], "url": row["html_url"]}}


def _pull(ctx: Context, args: dict) -> dict:
    repo = _repo(args)
    row = _api(f"/repos/{repo}/pulls/{args['number']}")
    files = _api(f"/repos/{repo}/pulls/{args['number']}/files?per_page=50")
    return {"pull": {"number": row["number"], "title": row["title"], "state": row["state"],
                     "merged": row["merged"], "draft": row["draft"], "url": row["html_url"],
                     "head": row["head"]["ref"], "head_sha": row["head"]["sha"],
                     "base": row["base"]["ref"], "body": (row.get("body") or "")[:4000]},
            "files": [{"path": f["filename"], "status": f["status"], "additions": f["additions"],
                       "deletions": f["deletions"],
                       "patch": "" if _SECRET_FILE.search(f["filename"])
                       else (f.get("patch") or "")[:4000]} for f in files]}


def _checks(ctx: Context, args: dict) -> dict:
    ref = urllib.parse.quote(args["ref"], safe="")
    rows = _api(f"/repos/{_repo(args)}/commits/{ref}/check-runs?per_page=100")["check_runs"]
    return {"checks": [{"name": r["name"], "status": r["status"], "conclusion": r["conclusion"],
                        "url": r["html_url"]} for r in rows]}


def _file(ctx: Context, args: dict) -> dict:
    ref = f"?ref={urllib.parse.quote(args['ref'], safe='')}" if args.get("ref") else ""
    row = _api(f"/repos/{_repo(args)}/contents/{_path(args['path'])}{ref}")
    if isinstance(row, list):
        return {"path": args["path"], "sha": None,
                "text": "\n".join(f"{r['type']} {r['path']}" for r in row[:300])}
    if row.get("encoding") != "base64":
        raise ToolFailure("too_large", "That file is too large to read.")
    return {"path": row["path"], "sha": row["sha"],
            "text": base64.b64decode(row["content"]).decode("utf-8", "replace")}


def _search(ctx: Context, args: dict) -> dict:
    words = re.sub(r"\b(repo|org|user):\S*", "", args["text"], flags=re.I).strip()
    if not words:
        raise ToolFailure("invalid_arguments", "Give some words to search for.")
    query = urllib.parse.quote(f"{words} repo:{_repo(args)}")
    found = _api(f"/search/code?q={query}&per_page=20")
    return {"matches": [{"path": r["path"], "url": r["html_url"]} for r in found["items"]
                        if not _SECRET_FILE.search(r["path"])]}


def _create_issue(ctx: Context, args: dict) -> dict:
    marker = f"<!-- growth-os:{ctx.idempotency_key[:32]} -->"
    row = _api(f"/repos/{_repo(args)}/issues", method="POST",
               payload={"title": args["title"], "labels": args.get("labels", []),
                        "body": f"{args['body']}\n\nOpened by the {ctx.definition['name']} agent "
                                f"(task {ctx.task['task_id']}).\n{marker}"})
    return {"number": row["number"], "url": row["html_url"]}


def _issue_exists(ctx: Context, args: dict, result: dict) -> bool:
    return _api(f"/repos/{_repo(args)}/issues/{result['number']}")["title"] == args["title"]


def _create_branch(ctx: Context, args: dict) -> dict:
    repo = _repo(args)
    base = _api(f"/repos/{repo}")["default_branch"]
    sha = _api(f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(base)}")["object"]["sha"]
    _api(f"/repos/{repo}/git/refs", method="POST",
         payload={"ref": f"refs/heads/{args['branch']}", "sha": sha})
    return {"branch": args["branch"], "base": base, "sha": sha}


def _branch_exists(ctx: Context, args: dict, result: dict) -> bool:
    found = _api(f"/repos/{_repo(args)}/git/ref/heads/{urllib.parse.quote(args['branch'])}")
    return found["object"]["sha"] == result["sha"]


def _write_file(ctx: Context, args: dict) -> dict:
    """One file, one commit, on an agent branch. The approver sees the whole new text."""
    path = args["path"]
    quoted = _path(path)
    if _NO_WRITE.search(path):
        raise ToolFailure("not_allowed", "Agents do not change deployment or workflow files.")
    repo = _repo(args)
    payload = {"message": args["message"], "branch": args["branch"],
               "content": base64.b64encode(args["text"].encode()).decode()}
    try:
        payload["sha"] = _api(f"/repos/{repo}/contents/{quoted}"
                              f"?ref={urllib.parse.quote(args['branch'], safe='')}")["sha"]
    except ToolFailure as exc:
        if exc.code != "not_found":
            raise
    row = _api(f"/repos/{repo}/contents/{quoted}", method="PUT", payload=payload)
    return {"path": path, "commit": row["commit"]["sha"]}


def _open_pull(ctx: Context, args: dict) -> dict:
    repo = _repo(args)
    row = _api(f"/repos/{repo}/pulls", method="POST",
               payload={"title": args["title"], "head": args["branch"], "draft": True,
                        "base": _api(f"/repos/{repo}")["default_branch"],
                        "body": f"{args['body']}\n\nDrafted by the {ctx.definition['name']} agent "
                                f"(task {ctx.task['task_id']}). A person reviews and merges."})
    return {"number": row["number"], "url": row["html_url"]}


def _pull_exists(ctx: Context, args: dict, result: dict) -> bool:
    return _api(f"/repos/{_repo(args)}/pulls/{result['number']}")["head"]["ref"] == args["branch"]


def _allowed(ctx: Context, args: dict) -> str | None:
    return None if args["repository"].lower() in repositories() else "Repository not allowed."


_number = i(low=1)
_read = {"owner": "engineering", "scopes": ("github:read",), "external": True, "requires": REQUIRES,
         "data_class": "confidential", "untrusted": True}
_write = {"owner": "engineering", "scopes": ("github:write",), "external": True, "mutates": True,
          "category": "external", "min_autonomy": 2, "risk": "medium", "requires": REQUIRES,
          "per_hour": 20, "min_role": "admin", "revalidate": _allowed}
for tool in (
    Tool("github.list_issues", "List issues and pull requests.",
         obj(("repository",), repository=_REPO, state=s(enum=("open", "closed", "all")),
             limit=i(low=1, high=50)), {"items": "array"}, _issues, **_read),
    Tool("github.read_issue", "Read one issue.", obj(("repository", "number"), repository=_REPO,
                                                     number=_number), {"item": "object"}, _issue,
         **_read),
    Tool("github.read_pull", "Read a pull request and its changed files.",
         obj(("repository", "number"), repository=_REPO, number=_number),
         {"pull": "object", "files": "array"}, _pull, max_result_chars=40_000, **_read),
    Tool("github.list_checks", "CI results for a commit, branch or tag.",
         obj(("repository", "ref"), repository=_REPO, ref=s(max=100, min=1)), {"checks": "array"},
         _checks, **_read),
    Tool("github.read_file", "Read a file, or list a folder.",
         obj(("repository", "path"), repository=_REPO, path=s(max=300), ref=s(max=100)),
         {"path": "string", "sha": "string", "text": "string"}, _file, max_result_chars=40_000,
         **_read),
    Tool("github.search_code", "Find files that contain some words.",
         obj(("repository", "text"), repository=_REPO, text=s(max=200, min=2)),
         {"matches": "array"}, _search, **_read),
    Tool("github.create_issue", "Open an issue.",
         obj(("repository", "title", "body"), repository=_REPO, title=s(max=200, min=8),
             body=s(max=20_000, min=20), labels=arr(s(max=50, min=1), max=5)),
         {"number": "integer", "url": "string"}, _create_issue, verify=_issue_exists,
         summarise=lambda a: f"Open an issue in {a['repository']}: {a['title']}", **_write),
    Tool("github.create_branch", "Create an agent/ branch from the default branch.",
         obj(("repository", "branch"), repository=_REPO, branch=_BRANCH),
         {"branch": "string", "base": "string", "sha": "string"}, _create_branch,
         verify=_branch_exists,
         summarise=lambda a: f"Create branch {a['branch']} in {a['repository']}", **_write),
    Tool("github.write_file", "Commit one whole file to an agent/ branch.",
         obj(("repository", "branch", "path", "text", "message"), repository=_REPO, branch=_BRANCH,
             path=s(max=300, min=1), text=s("The complete new file", max=60_000),
             message=s(max=200, min=5)), {"path": "string", "commit": "string"}, _write_file,
         summarise=lambda a: f"Commit {a['path']} to {a['branch']} in {a['repository']}", **_write),
    Tool("github.open_pull_request", "Open a draft pull request from an agent/ branch.",
         obj(("repository", "branch", "title", "body"), repository=_REPO, branch=_BRANCH,
             title=s(max=200, min=8), body=s(max=20_000, min=20)),
         {"number": "integer", "url": "string"}, _open_pull, verify=_pull_exists,
         summarise=lambda a: f"Open a draft pull request in {a['repository']}: {a['title']}",
         **_write),
):
    register(tool)
