# -*- coding: utf-8 -*-
"""agent.py -- 工具注册表 + 权限层 + agent 循环。

工具三件套: TOOLS(schema 给模型) / TOOL_HANDLERS(名字 -> 实现) / PERMISSION(读/写/危险分级)。

    user -> agent_loop -> LLM -> tool_use -> permission -> handler -> tool_result -> ...
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from . import gh_api as GH
from . import git_ops as G
from . import workspace as W

# --------------------------------------------------------------------------
# 工具 schema
# --------------------------------------------------------------------------
def _t(name: str, desc: str, props: dict[str, Any] | None = None,
       required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "input_schema": {
            "type": "object",
            "properties": props or {},
            "required": required or [],
        },
    }


_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}

TOOLS: list[dict[str, Any]] = [
    # ---------------- 工作区 ----------------
    _t("bash", "Run a shell command in the workspace (Windows cmd.exe). Use git_* tools for git work instead of raw git here.",
       {"command": _S, "timeout": _I}, ["command"]),
    _t("read_file", "Read a text file inside the workspace.",
       {"path": _S, "limit": _I, "offset": _I}, ["path"]),
    _t("write_file", "Create or overwrite a file inside the workspace.",
       {"path": _S, "content": _S}, ["path", "content"]),
    _t("edit_file", "Replace the first exact occurrence of old_text with new_text in a file.",
       {"path": _S, "old_text": _S, "new_text": _S}, ["path", "old_text", "new_text"]),
    _t("list_dir", "List a workspace directory tree.",
       {"path": _S, "depth": _I}),

    # ---------------- 本地 git ----------------
    _t("git_init", "git init a repository (default branch main).",
       {"path": _S, "branch": _S}),
    _t("git_clone", "git clone a repository (download from GitHub). Accepts https URL, git@ URL or 'owner/repo' shorthand. "
                    "depth=1 for shallow, branch to pick a branch.",
       {"url": _S, "path": _S, "branch": _S, "depth": _I}, ["url"]),
    _t("git_status", "git status --short --branch of a repo directory.", {"path": _S}),
    _t("git_diff", "git diff (unstaged by default; staged=true for --staged; ref to diff against a commit).",
       {"path": _S, "staged": _B, "ref": _S, "file": _S, "stat": _B}),
    _t("git_log", "git log (oneline by default).",
       {"path": _S, "limit": _I, "ref": _S, "oneline": _B, "file": _S}),
    _t("git_show", "git show <ref> (--stat; patch=true to include the diff).",
       {"ref": _S, "path": _S, "patch": _B}, ["ref"]),
    _t("git_add", "Stage files ('git add'). files accepts a space separated pattern list; omit files to stage everything (-A).",
       {"path": _S, "files": _S, "all": _B}),
    _t("git_commit", "Create a commit with a message. files=... stages those paths first; all=true commits tracked changes (-a).",
       {"message": _S, "path": _S, "files": _S, "all": _B, "allow_empty": _B}, ["message"]),
    _t("git_branch", "Branches: action=list|current|create|delete|rename (delete needs name; rename needs name+new_name; force=true for -D).",
       {"action": _S, "name": _S, "new_name": _S, "path": _S, "force": _B}),
    _t("git_checkout", "git checkout <target>; create=true does 'checkout -b' (start_point optional).",
       {"target": _S, "create": _B, "path": _S, "start_point": _S}, ["target"]),
    _t("git_merge", "Merge a branch. no_ff / squash / message; abort=true runs 'merge --abort'.",
       {"branch": _S, "path": _S, "no_ff": _B, "message": _S, "abort": _B, "squash": _B}, ["branch"]),
    _t("git_rebase", "Rebase onto a branch/onto ref. cont=true / abort=true / skip=true resolve an in-progress rebase.",
       {"branch": _S, "path": _S, "onto": _S, "cont": _B, "abort": _B, "skip": _B}),
    _t("git_stash", "Stash: action=list|push|pop|apply|drop|clear (message / include_untracked / index).",
       {"action": _S, "message": _S, "path": _S, "index": _I, "include_untracked": _B}),
    _t("git_tag", "Tags: action=list|create|delete (name, message for annotated, ref).",
       {"action": _S, "name": _S, "message": _S, "ref": _S, "path": _S}),
    _t("git_remote", "Remotes: action=list|add|remove|set-url (name, url).",
       {"action": _S, "name": _S, "url": _S, "path": _S}),
    _t("git_config", "git config get/set. Omit value to read; list_all=true lists everything; global_=true for --global.",
       {"key": _S, "value": _S, "path": _S, "global_": _B, "list_all": _B}),
    _t("git_fetch", "git fetch from a remote (prune / all_remotes).",
       {"remote": _S, "path": _S, "prune": _B, "all_remotes": _B}),
    _t("git_pull", "git pull (optional remote/branch, rebase=true).",
       {"remote": _S, "branch": _S, "path": _S, "rebase": _B}),
    _t("git_push", "git push HEAD to remote branch (default current branch, set_upstream=true). force uses --force-with-lease.",
       {"remote": _S, "branch": _S, "path": _S, "set_upstream": _B, "tags": _B, "dry_run": _B, "force": _B}),
    _t("git_reset", "git reset (mode=--soft|--mixed|--hard, ref=HEAD).",
       {"mode": _S, "ref": _S, "path": _S}),
    _t("git_restore", "git restore working tree / staged files from ref.",
       {"file": _S, "ref": _S, "staged": _B, "path": _S}),
    _t("git_revert", "git revert a commit (--no-edit by default).", {"ref": _S, "path": _S}, ["ref"]),
    _t("git_cherry_pick", "git cherry-pick a commit (abort=true / cont=true to resolve).",
       {"ref": _S, "path": _S, "abort": _B, "cont": _B}, ["ref"]),
    _t("git_run", "Any other git subcommand, e.g. 'worktree add ../wt feature' or 'rev-parse HEAD'. args is a string or list.",
       {"args": _S, "path": _S}, ["args"]),

    # ---------------- GitHub REST ----------------
    _t("gh_whoami", "Show the authenticated GitHub user and rate limit."),
    _t("gh_repo_info", "Get repository metadata (owner/name).", {"repo": _S}, ["repo"]),
    _t("gh_list_repos", "List repositories of a user (omit user for the authenticated user).",
       {"user": _S, "limit": _I}),
    _t("gh_search_repos", "Search GitHub repositories.", {"query": _S, "limit": _I}, ["query"]),
    _t("gh_create_repo", "Create a new repository (private/description/org/auto_init).",
       {"name": _S, "private": _B, "description": _S, "org": _S, "auto_init": _B,
        "gitignore_template": _S, "license_template": _S}, ["name"]),
    _t("gh_delete_repo", "DESTRUCTIVE: delete a repository permanently.", {"repo": _S}, ["repo"]),
    _t("gh_list_contents", "List repository directory contents at a path/ref.", {"repo": _S, "path": _S, "ref": _S}, ["repo"]),
    _t("gh_get_file", "Read a repository file's text content.", {"repo": _S, "path": _S, "ref": _S, "max_chars": _I}, ["repo", "path"]),
    _t("gh_download_file", "Download a repository file into the workspace (dest optional).",
       {"repo": _S, "path": _S, "ref": _S, "dest": _S}, ["repo", "path"]),
    _t("gh_upload_file", "Upload/create/update a single repository file via the Contents API "
                         "(commit to repo directly). content=text, or local_path=workspace file (binary ok). branch optional.",
       {"repo": _S, "path": _S, "message": _S, "content": _S, "local_path": _S, "branch": _S, "sha": _S},
       ["repo", "path"]),
    _t("gh_delete_file", "Delete a repository file with a commit.", {"repo": _S, "path": _S, "message": _S, "branch": _S},
       ["repo", "path"]),
    _t("gh_list_branches", "List branches of a repository.", {"repo": _S, "limit": _I}, ["repo"]),
    _t("gh_create_branch", "Create a branch in the repository (server side) from from_branch.",
       {"repo": _S, "branch": _S, "from_branch": _S}, ["repo", "branch"]),
    _t("gh_list_commits", "List commits of a repository / branch.", {"repo": _S, "branch": _S, "limit": _I}, ["repo"]),
    _t("gh_list_issues", "List issues (state=open|closed|all).", {"repo": _S, "state": _S, "limit": _I, "labels": _S}, ["repo"]),
    _t("gh_get_issue", "Read one issue/PR with its body.", {"repo": _S, "number": _I}, ["repo", "number"]),
    _t("gh_create_issue", "Create an issue.", {"repo": _S, "title": _S, "body": _S, "labels": {"type": "array", "items": _S}},
       ["repo", "title"]),
    _t("gh_comment", "Comment on an issue or PR.", {"repo": _S, "number": _I, "body": _S}, ["repo", "number", "body"]),
    _t("gh_close_issue", "Close an issue (optional comment).", {"repo": _S, "number": _I, "comment": _S}, ["repo", "number"]),
    _t("gh_list_prs", "List pull requests.", {"repo": _S, "state": _S, "limit": _I}, ["repo"]),
    _t("gh_create_pr", "Create a pull request (head -> base).",
       {"repo": _S, "title": _S, "head": _S, "base": _S, "body": _S, "draft": _B}, ["repo", "title", "head"]),
    _t("gh_merge_pr", "Merge a pull request (method=merge|squash|rebase).",
       {"repo": _S, "number": _I, "method": _S, "commit_title": _S}, ["repo", "number"]),
    _t("gh_search_code", "Search code on GitHub (repo optional).", {"query": _S, "repo": _S, "limit": _I}, ["query"]),
    _t("gh_api", "Raw GitHub REST call escape hatch. path like /repos/owner/name/releases; body may be a dict or JSON string.",
       {"method": _S, "path": _S, "body": {}}, ["path"]),
    _t("gh_fetch_url", "GET text from a github.com / raw.githubusercontent.com / api.github.com URL (no clone needed).",
       {"url": _S, "max_chars": _I}, ["url"]),
]


# --------------------------------------------------------------------------
# 分发
# --------------------------------------------------------------------------
def _bool(v: Any) -> bool:
    return v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes")


def _call(fn: Callable[..., str], kwargs: dict[str, Any], aliases: dict[str, str] | None = None) -> str:
    """把 schema 里的参数名(如 all_)映射到函数形参,忽略多余字段。"""
    if aliases:
        kwargs = {aliases.get(k, k): v for k, v in kwargs.items()}
    try:
        return fn(**kwargs)
    except TypeError as e:
        return f"Error: bad arguments: {e}"
    except Exception as e:  # noqa: BLE001
        return f"Error: {type(e).__name__}: {e}"


TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    # workspace
    "bash": lambda kw: W.run_bash(kw.get("command", ""), int(kw.get("timeout") or 180)),
    "read_file": lambda kw: W.run_read(kw["path"], kw.get("limit"), kw.get("offset", 1)),
    "write_file": lambda kw: W.run_write(kw["path"], kw.get("content", "")),
    "edit_file": lambda kw: W.run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    "list_dir": lambda kw: W.run_list_dir(kw.get("path", "."), kw.get("depth", 1)),

    # git
    "git_init": lambda kw: G.git_init(kw.get("path", "."), kw.get("branch", "main")),
    "git_clone": lambda kw: G.git_clone(kw["url"], kw.get("path"), kw.get("branch"), kw.get("depth")),
    "git_status": lambda kw: G.git_status(kw.get("path", ".")),
    "git_diff": lambda kw: G.git_diff(kw.get("path", "."), _bool(kw.get("staged")), kw.get("ref"),
                                      kw.get("file"), _bool(kw.get("stat"))),
    "git_log": lambda kw: G.git_log(kw.get("path", "."), kw.get("limit", 10), kw.get("ref"),
                                    _bool(kw.get("oneline", True)), kw.get("file")),
    "git_show": lambda kw: G.git_show(kw["ref"], kw.get("path", "."), _bool(kw.get("patch"))),
    "git_add": lambda kw: G.git_add(kw.get("path", "."), kw.get("files"), _bool(kw.get("all", True))),
    "git_commit": lambda kw: G.git_commit(kw["message"], kw.get("path", "."), kw.get("files"),
                                          _bool(kw.get("all")), _bool(kw.get("allow_empty"))),
    "git_branch": lambda kw: G.git_branch(kw.get("action", "list"), kw.get("name"), kw.get("new_name"),
                                          kw.get("path", "."), _bool(kw.get("force"))),
    "git_checkout": lambda kw: G.git_checkout(kw["target"], _bool(kw.get("create")), kw.get("path", "."),
                                              kw.get("start_point")),
    "git_merge": lambda kw: G.git_merge(kw["branch"], kw.get("path", "."), _bool(kw.get("no_ff")),
                                        kw.get("message"), _bool(kw.get("abort")), _bool(kw.get("squash"))),
    "git_rebase": lambda kw: G.git_rebase(kw.get("branch"), kw.get("path", "."), kw.get("onto"),
                                          _bool(kw.get("cont")), _bool(kw.get("abort")), _bool(kw.get("skip"))),
    "git_stash": lambda kw: G.git_stash(kw.get("action", "list"), kw.get("message"), kw.get("path", "."),
                                        kw.get("index", 0), _bool(kw.get("include_untracked"))),
    "git_tag": lambda kw: G.git_tag(kw.get("action", "list"), kw.get("name"), kw.get("message"),
                                    kw.get("ref"), kw.get("path", ".")),
    "git_remote": lambda kw: G.git_remote(kw.get("action", "list"), kw.get("name"), kw.get("url"), kw.get("path", ".")),
    "git_config": lambda kw: G.git_config(kw.get("key"), kw.get("value"), kw.get("path", "."),
                                          _bool(kw.get("global_")), _bool(kw.get("list_all"))),
    "git_fetch": lambda kw: G.git_fetch(kw.get("remote", "origin"), kw.get("path", "."),
                                        _bool(kw.get("prune")), _bool(kw.get("all_remotes"))),
    "git_pull": lambda kw: G.git_pull(kw.get("remote"), kw.get("branch"), kw.get("path", "."),
                                      _bool(kw.get("rebase"))),
    "git_push": lambda kw: G.git_push(kw.get("remote", "origin"), kw.get("branch"), kw.get("path", "."),
                                      _bool(kw.get("set_upstream", True)), _bool(kw.get("tags")),
                                      _bool(kw.get("dry_run")), _bool(kw.get("force"))),
    "git_reset": lambda kw: G.git_reset(kw.get("mode", "--mixed"), kw.get("ref", "HEAD"), kw.get("path", ".")),
    "git_restore": lambda kw: G.git_restore(kw.get("file", "."), kw.get("ref", "HEAD"),
                                            _bool(kw.get("staged")), kw.get("path", ".")),
    "git_revert": lambda kw: G.git_revert(kw["ref"], kw.get("path", "."), _bool(kw.get("no_edit", True))),
    "git_cherry_pick": lambda kw: G.git_cherry_pick(kw["ref"], kw.get("path", "."),
                                                    _bool(kw.get("abort")), _bool(kw.get("cont"))),
    "git_run": lambda kw: G.git_run(kw["args"], kw.get("path", ".")),

    # github
    "gh_whoami": lambda kw: GH.gh_whoami(),
    "gh_repo_info": lambda kw: GH.gh_repo_info(kw["repo"]),
    "gh_list_repos": lambda kw: GH.gh_list_repos(kw.get("user"), kw.get("limit", 30)),
    "gh_search_repos": lambda kw: GH.gh_search_repos(kw["query"], kw.get("limit", 10)),
    "gh_create_repo": lambda kw: GH.gh_create_repo(
        kw["name"], _bool(kw.get("private")), kw.get("description", ""), kw.get("org"),
        _bool(kw.get("auto_init", True)), kw.get("gitignore_template"), kw.get("license_template")),
    "gh_delete_repo": lambda kw: GH.gh_delete_repo(kw["repo"]),
    "gh_list_contents": lambda kw: GH.gh_list_contents(kw["repo"], kw.get("path", ""), kw.get("ref")),
    "gh_get_file": lambda kw: GH.gh_get_file(kw["repo"], kw["path"], kw.get("ref"), int(kw.get("max_chars") or 20000)),
    "gh_download_file": lambda kw: GH.gh_download_file(kw["repo"], kw["path"], kw.get("ref"), kw.get("dest")),
    "gh_upload_file": lambda kw: GH.gh_upload_file(
        kw["repo"], kw["path"], kw.get("message", "Update via github-agent"), kw.get("content"),
        kw.get("local_path"), kw.get("branch"), kw.get("sha")),
    "gh_delete_file": lambda kw: GH.gh_delete_file(kw["repo"], kw["path"],
                                                   kw.get("message", "Delete via github-agent"), kw.get("branch")),
    "gh_list_branches": lambda kw: GH.gh_list_branches(kw["repo"], kw.get("limit", 30)),
    "gh_create_branch": lambda kw: GH.gh_create_branch(kw["repo"], kw["branch"], kw.get("from_branch")),
    "gh_list_commits": lambda kw: GH.gh_list_commits(kw["repo"], kw.get("branch"), kw.get("limit", 10)),
    "gh_list_issues": lambda kw: GH.gh_list_issues(kw["repo"], kw.get("state", "open"),
                                                   kw.get("limit", 20), kw.get("labels")),
    "gh_get_issue": lambda kw: GH.gh_get_issue(kw["repo"], kw["number"]),
    "gh_create_issue": lambda kw: GH.gh_create_issue(kw["repo"], kw["title"], kw.get("body", ""), kw.get("labels")),
    "gh_comment": lambda kw: GH.gh_comment(kw["repo"], kw["number"], kw["body"]),
    "gh_close_issue": lambda kw: GH.gh_close_issue(kw["repo"], kw["number"], kw.get("comment")),
    "gh_list_prs": lambda kw: GH.gh_list_prs(kw["repo"], kw.get("state", "open"), kw.get("limit", 20)),
    "gh_create_pr": lambda kw: GH.gh_create_pr(kw["repo"], kw["title"], kw["head"], kw.get("base", "main"),
                                               kw.get("body", ""), _bool(kw.get("draft"))),
    "gh_merge_pr": lambda kw: GH.gh_merge_pr(kw["repo"], kw["number"], kw.get("method", "merge"),
                                             kw.get("commit_title")),
    "gh_search_code": lambda kw: GH.gh_search_code(kw["query"], kw.get("repo"), kw.get("limit", 10)),
    "gh_api": lambda kw: GH.gh_api(kw.get("method", "GET"), kw["path"], kw.get("body")),
    "gh_fetch_url": lambda kw: GH.gh_fetch_url(kw["url"], int(kw.get("max_chars") or 20000)),
}


# --------------------------------------------------------------------------
# 权限分级: read 自动放行, write 询问一次, danger 每次必问
# --------------------------------------------------------------------------
READ_TOOLS = {
    "read_file", "list_dir",
    "git_status", "git_diff", "git_log", "git_show", "git_config",
    "gh_whoami", "gh_repo_info", "gh_list_repos", "gh_search_repos", "gh_list_contents",
    "gh_get_file", "gh_download_file", "gh_list_branches", "gh_list_commits",
    "gh_list_issues", "gh_get_issue", "gh_list_prs", "gh_search_code", "gh_fetch_url",
}

DANGER_TOOLS = {"gh_delete_repo", "gh_delete_file", "gh_merge_pr", "git_reset", "git_restore"}


def classify(name: str, kw: dict[str, Any]) -> str:
    """返回 'read' | 'write' | 'danger'。"""
    if name == "git_run":
        if G.is_dangerous_git(kw.get("args", "")):
            return "danger"
        return "read" if G.is_read_only_git(kw.get("args", "")) else "write"
    if name == "git_push":
        return "danger" if _bool(kw.get("force")) else "write"
    if name == "git_branch":
        act = str(kw.get("action", "list")).lower()
        if act in ("list", "current"):
            return "read"
        return "danger" if _bool(kw.get("force")) else "write"
    if name == "git_remote":
        return "read" if str(kw.get("action", "list")).lower() == "list" else "write"
    if name == "git_stash":
        return "write"
    if name == "git_tag":
        return "read" if str(kw.get("action", "list")).lower() == "list" else "write"
    if name == "git_config":
        return "read" if kw.get("value") is None and not kw.get("list_all") else "write"
    if name == "gh_api":
        method = str(kw.get("method", "GET")).upper()
        return "read" if method == "GET" else ("danger" if method == "DELETE" else "write")
    if name in DANGER_TOOLS:
        return "danger"
    if name in READ_TOOLS:
        return "read"
    if name == "bash":
        cmd = str(kw.get("command", "")).lower()
        if any(k in cmd for k in ("rm ", "del ", "rmdir", "git push", "git reset", "format ")):
            return "danger" if ("git push --force" in cmd or "rm -rf" in cmd) else "write"
        if cmd.strip().startswith(("git status", "git log", "git diff", "git show", "dir", "ls", "git branch", "git remote -v", "type ")):
            return "read"
        return "write"
    return "write"


class Permission:
    """交互式确认。--yes 时全部放行;非交互(单次执行/自检)默认拒绝未授权写操作。"""

    def __init__(self, auto_approve: bool = False, interactive: bool = True):
        self.auto_approve = auto_approve
        self.interactive = interactive
        self.session_ok: set[str] = set()   # 本次会话已批准的工具名

    def reset(self) -> None:
        self.session_ok.clear()

    def check(self, name: str, kw: dict[str, Any]) -> tuple[bool, str]:
        level = classify(name, kw)
        if level == "read" or self.auto_approve:
            return True, level
        if name in self.session_ok and level != "danger":
            return True, level
        preview = json.dumps({k: (v[:120] + "…" if isinstance(v, str) and len(v) > 120 else v)
                              for k, v in kw.items()}, ensure_ascii=False)
        if not self.interactive:
            return False, level
        tag = "DANGER" if level == "danger" else "WRITE"
        print(f"\n[permission/{tag}] {name} {preview}")
        try:
            ans = input("  allow? [y]once / [s]ession / [N]o : ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False, level
        if ans in ("y", "yes"):
            return True, level
        if ans in ("s", "session"):
            self.session_ok.add(name)
            return True, level
        return False, level


# --------------------------------------------------------------------------
# agent 循环
# --------------------------------------------------------------------------
MAX_OUT = 20000


def execute_tool(name: str, kw: dict[str, Any]) -> str:
    """不经权限层直接执行(自检用)。"""
    handler = TOOL_HANDLERS.get(name)
    if not handler:
        return f"Error: unknown tool '{name}'"
    try:
        out = handler(kw if isinstance(kw, dict) else {})
    except KeyError as e:
        return f"Error: missing required argument {e} for tool '{name}'"
    except TypeError as e:
        return f"Error: bad arguments for '{name}': {e}"
    except Exception as e:  # noqa: BLE001
        return f"Error: {type(e).__name__}: {e}"
    out = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
    return out if len(out) <= MAX_OUT else out[:MAX_OUT] + f"\n... (truncated, {len(out)-MAX_OUT} more chars)"


def build_system_prompt() -> str:
    return (
        f"You are github-agent, a coding agent operating in the workspace {G.WORKDIR}.\n"
        "You can drive local git and the GitHub REST API through tools. Act, don't explain.\n\n"
        "Tool policy:\n"
        "- Prefer the dedicated git_* tools over bash for git work. Use git_run for anything not covered.\n"
        "- Use gh_* tools for GitHub-side work (repo metadata, branches, issues, PRs, single-file uploads).\n"
        "- Typical flows:\n"
        "  * Download a repo: git_clone('owner/repo') -> read_file / list_dir -> git_status\n"
        "  * Publish local repo: git_add -> git_commit -> git_remote(add, 'origin', url) -> git_push"
        " (set GITHUB_TOKEN for https auth; or gh_create_repo first and push its clone_url)\n"
        "  * Edit a remote file without cloning: gh_get_file -> write/upload with gh_upload_file\n"
        "  * Open a PR: git_checkout(create) -> git_commit -> git_push(branch) -> gh_create_pr\n"
        "  * Conflict: inspect git_status, edit the files, git_add, then git_rebase(cont=true) / git_commit\n"
        "- Never invent commit SHAs, repo names or file contents: read them with a tool first.\n"
        "- Never paste the token into output. Never force-push to main/master unless the user explicitly asks.\n"
        "- If a tool returns 'Error: ...', read it carefully and fix the cause before retrying blindly.\n"
        "- Finish with a short factual report: what you changed, branch/commit SHAs, URLs."
    )


def agent_loop(client: Any, model: str, messages: list[dict[str, Any]],
               permission: Permission, max_iterations: int = 60) -> str:
    """跑一轮对话直到模型不再调用工具。返回最后的文本。"""
    final_text = ""
    for _ in range(max_iterations):
        try:
            response = client.messages.create(
                model=model, system=build_system_prompt(), messages=messages,
                tools=TOOLS, max_tokens=8000,
            )
        except Exception as e:  # noqa: BLE001
            err = f"Error: LLM request failed: {type(e).__name__}: {e}"
            print(err)
            return err

        messages.append({"role": "assistant", "content": response.content})
        text = "\n".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text").strip()
        if text:
            final_text = text

        if response.stop_reason != "tool_use":
            return final_text

        results = []
        for block in response.content:
            if getattr(block, "type", "") != "tool_use":
                continue
            name, kw = block.name, dict(block.input or {})
            ok, level = permission.check(name, kw)
            if ok:
                output = execute_tool(name, kw)
            else:
                output = (f"PERMISSION DENIED ({level}): the user did not approve {name}. "
                          "Ask the user, or choose a non-destructive alternative.")
                print(f"[permission] denied {name}")
            print(f"> {name} {json.dumps(kw, ensure_ascii=False)[:160]}")
            print("  " + output.replace("\n", "\n  ")[:600])
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})
        messages.append({"role": "user", "content": results})
    return final_text or "Error: stopped after max_iterations without a final answer"
