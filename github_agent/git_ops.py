# -*- coding: utf-8 -*-
"""git_ops.py -- 本地 git 操作层。

设计要点:
  * 只用 subprocess 参数列表调用 git(不拼 shell),中文/空格路径安全。
  * 统一环境: GIT_TERMINAL_PROMPT=0(绝不卡在交互认证)、GIT_PAGER=cat、GIT_EDITOR=true。
  * 所有输出都经过 _mask(),不会把 GITHUB_TOKEN 写回对话上下文。
  * 需要认证的 clone/fetch/pull/push 在失败时自动用 token URL 重试一次。

模块级全局 WORKDIR 由 code.py 在启动时注入(见 set_workdir)。
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

# --------------------------------------------------------------------------
# 由 code.py 注入的运行时状态
# --------------------------------------------------------------------------
WORKDIR: Path = Path.cwd()
GITHUB_TOKEN: str | None = os.getenv("GITHUB_TOKEN") or None
SECRETS: list[str] = []

MAX_OUT = 20000
TIMEOUT = 180


def set_workdir(path: Path) -> None:
    global WORKDIR
    WORKDIR = Path(path).resolve()


def set_token(token: str | None) -> None:
    global GITHUB_TOKEN
    GITHUB_TOKEN = token or None
    if GITHUB_TOKEN:
        SECRETS.append(GITHUB_TOKEN)


def _mask(text: str) -> str:
    out = text
    for s in SECRETS:
        if s and len(s) > 6:
            out = out.replace(s, "***")
    return out


def _shorten(text: str, limit: int = MAX_OUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (truncated, {len(text) - limit} more chars)"


# --------------------------------------------------------------------------
# 路径与 git 调用
# --------------------------------------------------------------------------
def safe_path(p: str | None) -> Path:
    """把相对路径解析到 WORKDIR 内,越界直接报错。"""
    raw = (p or ".").strip() or "."
    path = (WORKDIR / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path


def _git_cwd(path: str | None) -> Path:
    cwd = safe_path(path)
    if not cwd.exists():
        raise ValueError(f"Directory not found: {path}")
    return cwd


def _git(args: list[str], cwd: Path, timeout: int = TIMEOUT) -> tuple[int, str]:
    """运行 git,返回 (returncode, 输出文本)。"""
    env = os.environ.copy()
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "GIT_EDITOR": "true",
        "GIT_MERGE_AUTOEDIT": "no",
        "LC_ALL": "C",
        "LANG": "C",
    })
    # 避免系统配置里的 CRLF 干扰 diff
    env.setdefault("GIT_CONFIG_PARAMETERS", "'core.quotepath=false'")
    try:
        r = subprocess.run(
            ["git", *args], cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
    except FileNotFoundError:
        return 127, "Error: git executable not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, f"Error: git {' '.join(args[:2])} timed out after {timeout}s"
    parts = [r.stdout or ""]
    if (r.stderr or "").strip():
        parts.append(r.stderr)
    out = "\n".join(p for p in parts if p).strip()
    return r.returncode, _mask(out) if out else "(no output)"


def _authed_url(url: str) -> str | None:
    """把 github URL 改写为带 token 的形式(输出前会被 _mask 脱敏)。"""
    if not GITHUB_TOKEN:
        return None
    m = re.match(r"^git@github\.com:(.+)$", url)
    if m:
        return f"https://x-access-token:{GITHUB_TOKEN}@github.com/{m.group(1)}"
    m = re.match(r"^https?://(?:[^@/]+@)?github\.com/(.+)$", url)
    if m:
        return f"https://x-access-token:{GITHUB_TOKEN}@github.com/{m.group(1)}"
    return None


def _needs_auth(out: str) -> bool:
    low = out.lower()
    return any(k in low for k in (
        "authentication failed", "could not read username", "invalid username",
        "terminal prompts disabled", "permission denied", "403", "401",
        "repository not found", "support for password authentication",
    ))


def _remote_url(cwd: Path, remote: str) -> str | None:
    code, out = _git(["remote", "get-url", remote], cwd)
    return out.strip() if code == 0 and out.strip() != "(no output)" else None


def _current_branch(cwd: Path) -> str | None:
    code, out = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    if code != 0:
        return None
    name = out.strip().splitlines()[-1].strip()
    return None if name in ("HEAD", "(no output)") else name


def _expand_github_url(url: str) -> str:
    """owner/repo 简写 -> https://github.com/owner/repo.git"""
    url = (url or "").strip()
    if re.match(r"^[\w.-]+/[\w.-]+$", url):
        return f"https://github.com/{url}.git"
    return url


def _not_a_repo(code: int, out: str, cwd: Path) -> str | None:
    if code != 0 and ("not a git repository" in out.lower()):
        return f"Error: {cwd} is not a git repository. Run git_init or git_clone first.\n{out}"
    return None


# --------------------------------------------------------------------------
# 读操作
# --------------------------------------------------------------------------
def git_init(path: str = ".", branch: str = "main") -> str:
    cwd = safe_path(path)
    cwd.mkdir(parents=True, exist_ok=True)
    code, out = _git(["init", "-b", branch], cwd)
    if code != 0:  # 老版本 git 不支持 -b
        code, out = _git(["init"], cwd)
        if code == 0:
            _git(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd)
    if code != 0:
        return f"Error: {out}"
    return f"Initialized empty repository at {cwd} (branch: {branch})"


def git_status(path: str = ".") -> str:
    cwd = _git_cwd(path)
    code, out = _git(["status", "--short", "--branch"], cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0:
        return f"Error: {out}"
    return f"repo: {cwd}\n{out}"


def git_diff(path: str = ".", staged: bool = False, ref: str | None = None,
             file: str | None = None, stat: bool = False) -> str:
    cwd = _git_cwd(path)
    args = ["diff"]
    if staged:
        args.append("--staged")
    if stat:
        args.append("--stat")
    if ref:
        args.append(ref)
    if file:
        args += ["--", file]
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if not out.strip() and code == 0:
        return "(no changes)"
    return _shorten(out)


def git_log(path: str = ".", limit: int = 10, ref: str | None = None,
            oneline: bool = True, file: str | None = None) -> str:
    cwd = _git_cwd(path)
    n = max(1, min(int(limit or 10), 200))
    if oneline:
        args = ["log", "--oneline", "--decorate", "-n", str(n)]
    else:
        args = ["log", f"-n{n}", "--date=short",
                "--pretty=format:%h %ad %an%n    %s%n    %d"]
    if ref:
        args.append(ref)
    if file:
        args += ["--", file]
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0:
        return f"Error: {out}"
    return _shorten(out)


def git_show(ref: str = "HEAD", path: str = ".", patch: bool = False) -> str:
    cwd = _git_cwd(path)
    args = ["show", "--stat", ref]
    if patch:
        args += ["--patch", "-U2"]
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0:
        return f"Error: {out}"
    return _shorten(out)


def git_branch(action: str = "list", name: str | None = None, new_name: str | None = None,
               path: str = ".", force: bool = False) -> str:
    cwd = _git_cwd(path)
    action = (action or "list").lower()
    if action == "list":
        code, out = _git(["branch", "-a", "-v"], cwd)
    elif action == "current":
        b = _current_branch(cwd)
        return f"current branch: {b}" if b else "Error: detached HEAD or not a repository"
    elif action == "create":
        if not name:
            return "Error: name is required for action=create"
        code, out = _git(["branch", name], cwd)
    elif action == "delete":
        if not name:
            return "Error: name is required for action=delete"
        code, out = _git(["branch", "-D" if force else "-d", name], cwd)
    elif action == "rename":
        if not name or not new_name:
            return "Error: name and new_name are required for action=rename"
        code, out = _git(["branch", "-m", name, new_name], cwd)
    else:
        return "Error: action must be list|current|create|delete|rename"
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    return _shorten(out)


def git_checkout(target: str, create: bool = False, path: str = ".",
                 start_point: str | None = None) -> str:
    cwd = _git_cwd(path)
    if not target:
        return "Error: target is required"
    args = ["checkout"]
    if create:
        args.append("-b")
    args.append(target)
    if start_point:
        args.append(start_point)
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    return f"({'ok' if code == 0 else 'error'}): {out}"


def git_merge(branch: str, path: str = ".", no_ff: bool = False,
              message: str | None = None, abort: bool = False, squash: bool = False) -> str:
    cwd = _git_cwd(path)
    if abort:
        code, out = _git(["merge", "--abort"], cwd)
        return _shorten(out)
    if not branch:
        return "Error: branch is required"
    args = ["merge"]
    if quick_bool(no_ff):
        args.append("--no-ff")
    if quick_bool(squash):
        args.append("--squash")
    if message:
        args += ["-m", message]
    args.append(branch)
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0 and "conflict" in out.lower():
        _, st = _git(["status", "--short"], cwd)
        return f"MERGE CONFLICT (branch={branch})\n{_shorten(out)}\n--- status ---\n{st}"
    return f"({'ok' if code == 0 else 'error'}): {_shorten(out)}"


def quick_bool(v) -> bool:
    return bool(v) and str(v).lower() not in ("false", "0", "no")


def git_rebase(branch: str | None = None, path: str = ".", onto: str | None = None,
               cont: bool = False, abort: bool = False, skip: bool = False) -> str:
    cwd = _git_cwd(path)
    if abort:
        code, out = _git(["rebase", "--abort"], cwd)
        return _shorten(out)
    if skip:
        code, out = _git(["rebase", "--skip"], cwd)
        return _shorten(out)
    if cont:
        env_override = {"GIT_EDITOR": "true"}
        code, out = _git(["rebase", "--continue"], cwd)
        return _shorten(out)
    if not branch:
        return "Error: branch is required (or set cont/abort/skip)"
    args = ["rebase"]
    if onto:
        args += ["--onto", onto]
    args.append(branch)
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0 and "conflict" in out.lower():
        return (f"REBASE CONFLICT\n{_shorten(out)}\n"
                f"Resolve files, git_add, then git_rebase(cont=true); or git_rebase(abort=true).")
    return f"({'ok' if code == 0 else 'error'}): {_shorten(out)}"


def git_stash(action: str = "list", message: str | None = None, path: str = ".",
              index: int = 0, include_untracked: bool = False) -> str:
    cwd = _git_cwd(path)
    action = (action or "list").lower()
    if action == "list":
        args = ["stash", "list"]
    elif action == "push":
        args = ["stash", "push"]
        if quick_bool(include_untracked):
            args.append("-u")
        if message:
            args += ["-m", message]
    elif action in ("pop", "apply", "drop"):
        args = ["stash", action, f"stash@{{{int(index or 0)}}}"]
    elif action == "clear":
        args = ["stash", "clear"]
    else:
        return "Error: action must be list|push|pop|apply|drop|clear"
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if not out.strip() or out.strip() == "(no output)":
        return "(no stashes)" if code == 0 else f"Error: git stash failed (code {code})"
    return _shorten(out)


def git_tag(action: str = "list", name: str | None = None, message: str | None = None,
            ref: str | None = None, path: str = ".") -> str:
    cwd = _git_cwd(path)
    action = (action or "list").lower()
    if action == "list":
        code, out = _git(["tag", "--sort=-creatordate", "-l"], cwd)
    elif action == "create":
        if not name:
            return "Error: name is required for action=create"
        args = ["tag"] + (["-a", name, "-m", message or name] if message else [name])
        if ref:
            args.append(ref)
        code, out = _git(args, cwd)
    elif action == "delete":
        if not name:
            return "Error: name is required for action=delete"
        code, out = _git(["tag", "-d", name], cwd)
    else:
        return "Error: action must be list|create|delete"
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    return _shorten(out or "(no tags)")


def git_remote(action: str = "list", name: str | None = None, url: str | None = None,
               path: str = ".") -> str:
    cwd = _git_cwd(path)
    action = (action or "list").lower()
    if action == "list":
        code, out = _git(["remote", "-v"], cwd)
    elif action == "add":
        if not name or not url:
            return "Error: name and url are required for action=add"
        code, out = _git(["remote", "add", name, _expand_github_url(url)], cwd)
    elif action == "remove":
        if not name:
            return "Error: name is required for action=remove"
        code, out = _git(["remote", "remove", name], cwd)
    elif action == "set-url":
        if not name or not url:
            return "Error: name and url are required for action=set-url"
        code, out = _git(["remote", "set-url", name, _expand_github_url(url)], cwd)
    else:
        return "Error: action must be list|add|remove|set-url"
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if not out.strip() or out.strip() == "(no output)":
        return "(no remotes configured)" if code == 0 else f"Error: {out}"
    return _shorten(out)


def git_config(key: str | None = None, value: str | None = None, path: str = ".",
               global_: bool = False, list_all: bool = False) -> str:
    cwd = _git_cwd(path)
    scope = ["--global"] if quick_bool(global_) else []
    if quick_bool(list_all):
        code, out = _git(["config", *scope, "--list"], cwd)
        return _shorten(out)
    if not key:
        return "Error: key is required (or pass list_all=true)"
    if value is None:
        code, out = _git(["config", *scope, "--get", key], cwd)
        if code != 0:
            # 全局配置在非仓库目录也能读
            code, out = _git(["config", "--global", "--get", key], cwd)
            if code != 0:
                return f"(unset) {key}"
        return f"{key} = {out.strip()}"
    code, out = _git(["config", *scope, key, value], cwd)
    if code != 0:
        return f"Error: {out}"
    return f"set {key} = {value}"


# --------------------------------------------------------------------------
# 网络写操作: clone / fetch / pull / push
# --------------------------------------------------------------------------
def _clone_target(args: list[str], cwd: Path, url: str) -> tuple[int, str]:
    code, out = _git(args, cwd)
    if code == 0:
        return code, out
    authed = _authed_url(url)
    if authed and _needs_auth(out):
        retry_args = [a if a != url else authed for a in args]
        code, out = _git(retry_args, cwd)
    return code, out


def git_clone(url: str, path: str | None = None, branch: str | None = None,
              depth: int | None = None) -> str:
    if not url:
        return "Error: url is required"
    url = _expand_github_url(url)
    target = safe_path(path) if path else safe_path(re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1]) or "repo")
    args = ["clone"]
    if depth:
        args += ["--depth", str(int(depth)), "--single-branch"]
    if branch:
        args += ["-b", branch]
    args += [url, str(target)]
    code, out = _clone_target(args, WORKDIR, url)
    if code != 0:
        return f"Error: clone failed\n{_shorten(out)}"
    return f"Cloned {url} -> {target}\n{_shorten(out)}"


def git_fetch(remote: str = "origin", path: str = ".", prune: bool = False,
              all_remotes: bool = False) -> str:
    cwd = _git_cwd(path)
    args = ["fetch"]
    if quick_bool(all_remotes):
        args.append("--all")
    else:
        args.append(remote or "origin")
    if quick_bool(prune):
        args.append("--prune")
    code, out = _git(args, cwd)
    if code != 0 and _needs_auth(out):
        url = _remote_url(cwd, remote or "origin")
        authed = _authed_url(url) if url else None
        if authed:
            code, out = _git(["fetch", authed, "--prune"] if quick_bool(prune) else ["fetch", authed], cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    return f"({'ok' if code == 0 else 'error'}): {_shorten(out)}"


def git_pull(remote: str | None = None, branch: str | None = None, path: str = ".",
             rebase: bool = False) -> str:
    cwd = _git_cwd(path)
    args = ["pull"]
    if quick_bool(rebase):
        args.append("--rebase")
    if remote:
        args.append(remote)
    if branch:
        args.append(branch)
    code, out = _git(args, cwd)
    if code != 0 and _needs_auth(out):
        url = _remote_url(cwd, remote or "origin")
        authed = _authed_url(url) if url else None
        if authed:
            args2 = ["pull"] + (["--rebase"] if quick_bool(rebase) else []) + [authed]
            if branch:
                args2.append(branch)
            code, out = _git(args2, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0 and "conflict" in out.lower():
        _, st = _git(["status", "--short"], cwd)
        return f"PULL CONFLICT\n{_shorten(out)}\n--- status ---\n{st}"
    return f"({'ok' if code == 0 else 'error'}): {_shorten(out)}"


def git_push(remote: str = "origin", branch: str | None = None, path: str = ".",
             set_upstream: bool = True, tags: bool = False, dry_run: bool = False,
             force: bool = False) -> str:
    cwd = _git_cwd(path)
    remote = remote or "origin"
    branch = branch or _current_branch(cwd)
    if not branch:
        return "Error: cannot determine current branch (detached HEAD?). Pass branch explicitly."

    def build(target_remote: str) -> list[str]:
        args = ["push"]
        if quick_bool(force):
            args.append("--force-with-lease")     # 比 --force 安全: 远端被别人更新过就会拒绝
        if quick_bool(tags):
            args.append("--tags")
        if quick_bool(dry_run):
            args.append("--dry-run")
        if quick_bool(set_upstream):
            args.append("-u")
        args.append(target_remote)
        args.append(f"HEAD:refs/heads/{branch}")
        return args

    code, out = _git(build(remote), cwd)
    if code != 0 and _needs_auth(out):
        url = _remote_url(cwd, remote)
        authed = _authed_url(url) if url else None
        if authed:
            code, out = _git(build(authed), cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code == 0:
        return f"Pushed HEAD -> {remote}/{branch}\n{_shorten(out)}"
    hint = ""
    if _needs_auth(out) and not GITHUB_TOKEN:
        hint = "\nHint: set GITHUB_TOKEN (repo scope) in .env for private/https push."
    return f"Error: push failed\n{_shorten(out)}{hint}"


# --------------------------------------------------------------------------
# 历史改写 / 撤销
# --------------------------------------------------------------------------
def git_add(path: str = ".", files: str | None = None, all_: bool = True) -> str:
    cwd = _git_cwd(path)
    if files:
        pattern = shlex.split(files) if isinstance(files, str) else list(files)
        args = ["add", "--", *pattern]
    else:
        if not quick_bool(all_):
            return "Error: pass files or all=true"
        args = ["add", "-A"]
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0:
        return f"Error: {out}"
    _, st = _git(["status", "--short"], cwd)
    return f"staged\n{st}"


def git_commit(message: str, path: str = ".", files: str | None = None,
               all_: bool = False, allow_empty: bool = False) -> str:
    cwd = _git_cwd(path)
    if not message:
        return "Error: commit message is required"
    if files:
        add_out = git_add(path, files=files)
        if add_out.startswith("Error"):
            return add_out
    args = ["commit", "-m", message]
    if quick_bool(all_):
        args.insert(1, "-a")
    if quick_bool(allow_empty):
        args.insert(1, "--allow-empty")
    code, out = _git(args, cwd)
    err_auth = None
    if code != 0 and ("tell me who you are" in out.lower() or "please tell me who you are" in out.lower()
                      or "empty ident name" in out.lower()):
        return ("Error: git identity not configured. Run git_config('user.name', '...'), "
                f"git_config('user.email', '...')\n{out}")
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0 and "nothing to commit" in out.lower():
        return "Nothing to commit (working tree clean)."
    if code != 0:
        return f"Error: {out}"
    _, head = _git(["log", "-1", "--oneline"], cwd)
    return f"Committed: {head}"


def git_reset(mode: str = "--mixed", ref: str = "HEAD", path: str = ".") -> str:
    cwd = _git_cwd(path)
    mode = mode or "--mixed"
    if mode not in ("--soft", "--mixed", "--hard"):
        return "Error: mode must be --soft | --mixed | --hard"
    code, out = _git(["reset", mode, ref or "HEAD"], cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0:
        return f"Error: {out}"
    _, head = _git(["log", "-1", "--oneline"], cwd)
    return f"reset {mode} {ref} -> {head}"


def git_restore(file: str = ".", ref: str | None = "HEAD", staged: bool = False,
                path: str = ".") -> str:
    cwd = _git_cwd(path)
    args = ["restore"]
    if quick_bool(staged):
        args.append("--staged")
    if ref:
        args.append(f"--source={ref}")
    args += ["--", file or "."]
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0:
        return f"Error: {out}"
    return f"restored {file or '.'}"


def git_revert(ref: str, path: str = ".", no_edit: bool = True) -> str:
    cwd = _git_cwd(path)
    args = ["revert", "--no-edit", ref] if quick_bool(no_edit) else ["revert", ref]
    code, out = _git(args, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0 and "conflict" in out.lower():
        return f"REVERT CONFLICT\n{_shorten(out)}"
    return f"({'ok' if code == 0 else 'error'}): {_shorten(out)}"


def git_cherry_pick(ref: str, path: str = ".", abort: bool = False, cont: bool = False) -> str:
    cwd = _git_cwd(path)
    if abort:
        return _shorten(_git(["cherry-pick", "--abort"], cwd)[1])
    if cont:
        return _shorten(_git(["cherry-pick", "--continue"], cwd)[1])
    code, out = _git(["cherry-pick", ref], cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    if code != 0 and "conflict" in out.lower():
        return f"CHERRY-PICK CONFLICT\n{_shorten(out)}"
    return f"({'ok' if code == 0 else 'error'}): {_shorten(out)}"


# --------------------------------------------------------------------------
# 通用逃生通道: 任意 git 子命令
# --------------------------------------------------------------------------
READ_ONLY_SUBCOMMANDS = {
    "status", "log", "diff", "show", "rev-parse", "describe", "blame", "ls-files",
    "shortlog", "reflog", "cat-file", "ls-remote", "show-ref", "for-each-ref",
    "count-objects", "version", "help", "whatchanged", "name-rev", "merge-base",
}

DANGEROUS_PATTERNS = (
    "filter-branch", "filter-repo", "push --force", "push -f", "push --mirror",
    "reset --hard", "clean -fd", "clean -fdx", "update-ref -d", "prune --expire",
    "reflog expire",
)


def git_run(args: str | list[str], path: str = ".") -> str:
    """任意 git 命令。args 可以是字符串('status --short')或列表。"""
    cwd = _git_cwd(path)
    if isinstance(args, str):
        try:
            argv = shlex.split(args)
        except ValueError as e:
            return f"Error: cannot parse args: {e}"
    else:
        argv = [str(a) for a in (args or [])]
    if not argv:
        return "Error: args is required"
    if argv[0] == "git":
        argv = argv[1:]
    if not argv:
        return "Error: no git subcommand given"
    code, out = _git(argv, cwd)
    err = _not_a_repo(code, out, cwd)
    if err:
        return err
    return f"(exit {code})\n{_shorten(out)}"


def is_read_only_git(args: str | list[str]) -> bool:
    if isinstance(args, str):
        try:
            argv = shlex.split(args)
        except ValueError:
            return False
    else:
        argv = [str(a) for a in (args or [])]
    if argv and argv[0] == "git":
        argv = argv[1:]
    return bool(argv) and argv[0] in READ_ONLY_SUBCOMMANDS


def is_dangerous_git(args: str | list[str]) -> bool:
    text = " ".join(args) if isinstance(args, list) else str(args)
    low = re.sub(r"\s+", " ", text.lower())
    return any(p in low for p in DANGEROUS_PATTERNS)
