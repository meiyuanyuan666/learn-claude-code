# -*- coding: utf-8 -*-
"""gh_api.py -- GitHub REST API 工具层(只用标准库 urllib,无额外依赖)。

覆盖: 账号/仓库/文件读写/分支/Issue/PR/提交/搜索/Release,外加一个通用 gh_api 逃生通道。
所有需要认证的调用都从环境变量 GITHUB_TOKEN 读取 token(需要 repo 权限)。
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import git_ops as G  # 复用 safe_path / _mask

API = os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")
MAX_OUT = 20000
TIMEOUT = 60

_ALLOWED_FETCH_HOSTS = ("github.com", "raw.githubusercontent.com", "api.github.com", "gist.githubusercontent.com")


def _token() -> str | None:
    return G.GITHUB_TOKEN or os.getenv("GITHUB_TOKEN") or None


def _shorten(text: str, limit: int = MAX_OUT) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n... (truncated, {len(text)-limit} more chars)"


def _dump(obj: Any, limit: int = MAX_OUT) -> str:
    return _shorten(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False), limit)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def request(method: str, path: str, body: Any = None, accept: str | None = None,
            token: bool = True) -> tuple[int, str]:
    """返回 (status, text)。出错也不会抛异常,统一转成字符串给模型看。"""
    url = path if path.startswith("http") else f"{API}/{path.lstrip('/')}"
    headers = {
        "Accept": accept or "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "github-agent/1.0",
    }
    tok = _token()
    if token and tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif isinstance(body, str):
            try:
                json.loads(body)
                data = body.encode("utf-8")
            except json.JSONDecodeError:
                data = body.encode("utf-8")
        else:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            return resp.status, G._mask(text)
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
        return e.code, G._mask(text or str(e))
    except urllib.error.URLError as e:
        return 0, f"Network error: {e.reason}"
    except Exception as e:  # noqa: BLE001
        return 0, f"Error: {e}"


def _require_token() -> str | None:
    if not _token():
        return ("Error: GITHUB_TOKEN is not set. Add `GITHUB_TOKEN=ghp_...` to .env "
                "(fine-grained PAT with repo/Contents/Issues/Pull requests read+write).")
    return None


def _api_check(method: str, path: str, body: Any = None) -> tuple[int, Any, str]:
    """API 调用 + JSON 解析。返回 (status, parsed_json_or_None, raw_text)。"""
    status, text = request(method, path, body)
    try:
        return status, json.loads(text), text
    except (json.JSONDecodeError, TypeError):
        return status, None, text


def _http_error(status: int, text: str) -> str:
    msg = text
    try:
        msg = json.loads(text).get("message", text)
    except Exception:
        pass
    return f"Error: GitHub API HTTP {status}: {_shorten(str(msg), 2000)}"


# --------------------------------------------------------------------------
# 账号 / 仓库
# --------------------------------------------------------------------------
def gh_whoami() -> str:
    err = _require_token()
    if err:
        return err
    status, data, text = _api_check("GET", "/user")
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    _, rl, _ = _api_check("GET", "/rate_limit")
    rate = "unknown"
    if isinstance(rl, dict):
        core = rl.get("resources", {}).get("core") or rl.get("rate") or {}
        rate = f"{core.get('remaining')}/{core.get('limit')} remaining"
    return (f"login: {data.get('login')}\n"
            f"name: {data.get('name')}\n"
            f"id: {data.get('id')}\n"
            f"html_url: {data.get('html_url')}\n"
            f"scopes_hint: token={'present'}\n"
            f"rate_limit(core): {rate}")


def gh_repo_info(repo: str) -> str:
    err = _require_token()
    if err:
        return err
    status, data, text = _api_check("GET", f"/repos/{repo}")
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    keys = ["full_name", "html_url", "description", "private", "fork", "default_branch",
            "size", "language", "stargazers_count", "forks_count", "open_issues_count",
            "pushed_at", "clone_url", "ssh_url", "permissions"]
    return _dump({k: data.get(k) for k in keys})


def gh_list_repos(user: str | None = None, limit: int = 30) -> str:
    err = _require_token()
    if err:
        return err
    n = max(1, min(int(limit or 30), 100))
    path = (f"/users/{user}/repos" if user else "/user/repos") + f"?per_page={n}&sort=updated"
    status, data, text = _api_check("GET", path)
    if status != 200 or not isinstance(data, list):
        return _http_error(status, text)
    rows = []
    for r in data:
        rows.append(f"- {r.get('full_name')} ({'private' if r.get('private') else 'public'}, "
                    f"default={r.get('default_branch')}, updated={str(r.get('updated_at'))[:10]}) "
                    f"{r.get('description') or ''}".rstrip())
    return "\n".join(rows) or "(no repositories)"


def gh_search_repos(query: str, limit: int = 10) -> str:
    err = _require_token()
    if err:
        return err
    n = max(1, min(int(limit or 10), 50))
    status, data, text = _api_check("GET", f"/search/repositories?q={urllib.parse.quote(query)}&per_page={n}")
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    rows = [f"total_count: {data.get('total_count')}"]
    for r in data.get("items", []):
        rows.append(f"- {r.get('full_name')} *{r.get('stargazers_count')} "
                    f"[{r.get('language')}] {r.get('description') or ''}")
    return _shorten("\n".join(rows))


def gh_create_repo(name: str, private: bool = False, description: str = "",
                   org: str | None = None, auto_init: bool = True,
                   gitignore_template: str | None = None, license_template: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    if not name:
        return "Error: name is required"
    body: dict[str, Any] = {"name": name, "private": bool(private),
                            "description": description or "", "auto_init": bool(auto_init)}
    if gitignore_template:
        body["gitignore_template"] = gitignore_template
    if license_template:
        body["license_template"] = license_template
    path = f"/orgs/{org}/repos" if org else "/user/repos"
    status, data, text = _api_check("POST", path, body)
    if status not in (201, 200) or not isinstance(data, dict):
        return _http_error(status, text)
    return (f"Created {data.get('full_name')}\n"
            f"clone_url: {data.get('clone_url')}\n"
            f"html_url: {data.get('html_url')}\n"
            f"default_branch: {data.get('default_branch')}")


def gh_delete_repo(repo: str) -> str:
    err = _require_token()
    if err:
        return err
    status, text = request("DELETE", f"/repos/{repo}")
    if status == 204:
        return f"Deleted repository {repo}"
    return _http_error(status, text)


# --------------------------------------------------------------------------
# 文件读写(下载/上传)
# --------------------------------------------------------------------------
def _contents_meta(repo: str, path: str, ref: str | None) -> tuple[int, Any, str]:
    suffix = f"?ref={ref}" if ref else ""
    return _api_check("GET", f"/repos/{repo}/contents/{path.lstrip('/')}{suffix}")


def gh_list_contents(repo: str, path: str = "", ref: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    status, data, text = _contents_meta(repo, path, ref)
    if status != 200:
        return _http_error(status, text)
    if isinstance(data, dict):  # 单个文件
        return (f"file: {data.get('path')} size={data.get('size')} "
                f"sha={str(data.get('sha'))[:10]} type={data.get('type')}")
    rows = []
    for item in data or []:
        rows.append(f"{item.get('type'):4} {item.get('size', 0):>8}  {item.get('path')}")
    return "\n".join(rows) or "(empty directory)"


def gh_get_file(repo: str, path: str, ref: str | None = None, max_chars: int = 20000) -> str:
    err = _require_token()
    if err:
        return err
    status, data, text = _contents_meta(repo, path, ref)
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    raw = data.get("content")
    if raw is None:
        return f"Error: {path} is not a file (or too large for the contents API)"
    try:
        decoded = base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return f"Error: cannot decode {path}: {e}"
    header = f"# {repo}:{data.get('path')} @ {ref or 'default branch'} (sha {str(data.get('sha'))[:10]}, {data.get('size')} bytes)\n"
    return header + _shorten(decoded, max_chars)


def gh_download_file(repo: str, path: str, ref: str | None = None,
                     dest: str | None = None) -> str:
    """下载单个文件到工作区。dest 省略时写到同名的相对路径。"""
    err = _require_token()
    if err:
        return err
    status, data, text = _contents_meta(repo, path, ref)
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    raw = data.get("content")
    if raw is None:
        return f"Error: {path} is not a file (or >1MB; use git_clone instead)"
    blob = base64.b64decode(raw)
    try:
        target = G.safe_path(dest or path)
    except ValueError as e:
        return f"Error: {e}"
    if target.is_dir() or (dest and dest.endswith("/")):
        target = target / Path(path).name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(blob)
    return f"Downloaded {repo}:{path} -> {target} ({len(blob)} bytes)"


def gh_upload_file(repo: str, path: str, message: str = "Update via github-agent",
                   content: str | None = None, local_path: str | None = None,
                   branch: str | None = None, sha: str | None = None,
                   create_branch: bool = False) -> str:
    """上传/更新仓库中的单个文件(Contents API)。content 走文本,local_path 走本地文件(可二进制)。"""
    err = _require_token()
    if err:
        return err
    if content is None and not local_path:
        return "Error: provide content (text) or local_path (local file)"
    if local_path:
        try:
            src = G.safe_path(local_path)
        except ValueError as e:
            return f"Error: {e}"
        if not src.is_file():
            return f"Error: local file not found: {local_path}"
        blob = src.read_bytes()
    else:
        blob = (content or "").encode("utf-8")

    # 需要更新已存在文件时先拿 sha
    existing_sha = sha
    if existing_sha is None:
        st, data, _ = _contents_meta(repo, path, branch)
        if st == 200 and isinstance(data, dict) and data.get("type") == "file":
            existing_sha = data.get("sha")

    body: dict[str, Any] = {
        "message": message,
        "content": base64.b64encode(blob).decode("ascii"),
    }
    if existing_sha:
        body["sha"] = existing_sha
    if branch:
        body["branch"] = branch
    if create_branch:
        body["new_branch"] = branch or "patch-1"
        if branch:
            body.pop("branch", None)

    status, data, text = _api_check("PUT", f"/repos/{repo}/contents/{path.lstrip('/')}", body)
    if status not in (200, 201) or not isinstance(data, dict):
        return _http_error(status, text)
    commit = data.get("commit", {})
    return (f"{'Updated' if existing_sha else 'Created'} {repo}:{path} "
            f"({len(blob)} bytes)\ncommit: {str(commit.get('sha'))[:10]} {commit.get('message')}\n"
            f"url: {(data.get('content') or {}).get('html_url')}")


def gh_delete_file(repo: str, path: str, message: str = "Delete via github-agent",
                   branch: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    st, data, text = _contents_meta(repo, path, branch)
    if st != 200 or not isinstance(data, dict):
        return _http_error(st, text)
    body: dict[str, Any] = {"message": message, "sha": data.get("sha")}
    if branch:
        body["branch"] = branch
    status, _, text = _api_check("DELETE", f"/repos/{repo}/contents/{path.lstrip('/')}", body)
    if status == 200:
        return f"Deleted {repo}:{path}"
    return _http_error(status, text)


# --------------------------------------------------------------------------
# 分支 / 提交
# --------------------------------------------------------------------------
def gh_list_branches(repo: str, limit: int = 30) -> str:
    err = _require_token()
    if err:
        return err
    status, data, text = _api_check("GET", f"/repos/{repo}/branches?per_page={max(1, min(int(limit or 30), 100))}")
    if status != 200 or not isinstance(data, list):
        return _http_error(status, text)
    rows = [f"- {b.get('name')} {str((b.get('commit') or {}).get('sha'))[:10]}" for b in data]
    return "\n".join(rows) or "(no branches)"


def gh_create_branch(repo: str, branch: str, from_branch: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    if not branch:
        return "Error: branch is required"
    if not from_branch:
        st, info, text = _api_check("GET", f"/repos/{repo}")
        if st != 200 or not isinstance(info, dict):
            return _http_error(st, text)
        from_branch = info.get("default_branch") or "main"
    st, ref, text = _api_check("GET", f"/repos/{repo}/git/ref/heads/{from_branch}")
    if st != 200 or not isinstance(ref, dict):
        return _http_error(st, text)
    sha = (ref.get("object") or {}).get("sha")
    status, data, text = _api_check("POST", f"/repos/{repo}/git/refs",
                                    {"ref": f"refs/heads/{branch}", "sha": sha})
    if status != 201 or not isinstance(data, dict):
        return _http_error(status, text)
    return f"Branch {branch} created from {from_branch} @ {str(sha)[:10]}"


def gh_list_commits(repo: str, branch: str | None = None, limit: int = 10) -> str:
    err = _require_token()
    if err:
        return err
    path = f"/repos/{repo}/commits?per_page={max(1, min(int(limit or 10), 100))}"
    if branch:
        path += f"&sha={branch}"
    status, data, text = _api_check("GET", path)
    if status != 200 or not isinstance(data, list):
        return _http_error(status, text)
    rows = []
    for c in data:
        commit = c.get("commit") or {}
        author = (commit.get("author") or {})
        rows.append(f"- {str(c.get('sha'))[:10]} {str(author.get('date'))[:10]} "
                    f"{author.get('name')}: {(commit.get('message') or '').splitlines()[0]}")
    return "\n".join(rows) or "(no commits)"


# --------------------------------------------------------------------------
# Issue / PR / 搜索
# --------------------------------------------------------------------------
def gh_list_issues(repo: str, state: str = "open", limit: int = 20, labels: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    path = f"/repos/{repo}/issues?state={state}&per_page={max(1, min(int(limit or 20), 100))}"
    if labels:
        path += f"&labels={urllib.parse.quote(labels)}"
    status, data, text = _api_check("GET", path)
    if status != 200 or not isinstance(data, list):
        return _http_error(status, text)
    rows = []
    for i in data:
        kind = "PR" if "pull_request" in i else "issue"
        rows.append(f"- [{kind}] #{i.get('number')} [{i.get('state')}] {i.get('title')} "
                    f"@{((i.get('user') or {}).get('login'))}")
    return "\n".join(rows) or "(none)"


def gh_get_issue(repo: str, number: int) -> str:
    err = _require_token()
    if err:
        return err
    status, data, text = _api_check("GET", f"/repos/{repo}/issues/{int(number)}")
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    return _dump({
        "number": data.get("number"), "title": data.get("title"), "state": data.get("state"),
        "user": (data.get("user") or {}).get("login"), "labels": [l.get("name") for l in data.get("labels") or []],
        "body": (data.get("body") or "")[:6000], "comments": data.get("comments"),
        "html_url": data.get("html_url"),
    })


def gh_create_issue(repo: str, title: str, body: str = "", labels: list[str] | None = None) -> str:
    err = _require_token()
    if err:
        return err
    if not title:
        return "Error: title is required"
    payload: dict[str, Any] = {"title": title, "body": body or ""}
    if labels:
        payload["labels"] = list(labels)
    status, data, text = _api_check("POST", f"/repos/{repo}/issues", payload)
    if status != 201 or not isinstance(data, dict):
        return _http_error(status, text)
    return f"Created issue #{data.get('number')}: {data.get('title')}\n{data.get('html_url')}"


def gh_comment(repo: str, number: int, body: str) -> str:
    err = _require_token()
    if err:
        return err
    if not body:
        return "Error: body is required"
    status, data, text = _api_check("POST", f"/repos/{repo}/issues/{int(number)}/comments", {"body": body})
    if status != 201 or not isinstance(data, dict):
        return _http_error(status, text)
    return f"Commented on #{int(number)}: {data.get('html_url')}"


def gh_close_issue(repo: str, number: int, comment: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    if comment:
        gh_comment(repo, number, comment)
    status, data, text = _api_check("PATCH", f"/repos/{repo}/issues/{int(number)}", {"state": "closed"})
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    return f"Closed #{int(number)}: {data.get('title')}"


def gh_list_prs(repo: str, state: str = "open", limit: int = 20) -> str:
    err = _require_token()
    if err:
        return err
    path = f"/repos/{repo}/pulls?state={state}&per_page={max(1, min(int(limit or 20), 100))}"
    status, data, text = _api_check("GET", path)
    if status != 200 or not isinstance(data, list):
        return _http_error(status, text)
    rows = []
    for p in data:
        head = (p.get("head") or {}).get("ref")
        base = (p.get("base") or {}).get("ref")
        rows.append(f"- #{p.get('number')} [{p.get('state')}] {p.get('title')} "
                    f"({head} -> {base}) @{((p.get('user') or {}).get('login'))}")
    return "\n".join(rows) or "(no pull requests)"


def gh_create_pr(repo: str, title: str, head: str, base: str = "main",
                 body: str = "", draft: bool = False) -> str:
    err = _require_token()
    if err:
        return err
    if not (title and head):
        return "Error: title and head are required"
    payload = {"title": title, "head": head, "base": base or "main",
               "body": body or "", "draft": bool(draft)}
    status, data, text = _api_check("POST", f"/repos/{repo}/pulls", payload)
    if status != 201 or not isinstance(data, dict):
        return _http_error(status, text)
    return f"Created PR #{data.get('number')}: {data.get('title')}\n{data.get('html_url')}"


def gh_merge_pr(repo: str, number: int, method: str = "merge",
                commit_title: str | None = None) -> str:
    err = _require_token()
    if err:
        return err
    method = (method or "merge").lower()
    if method not in ("merge", "squash", "rebase"):
        return "Error: method must be merge|squash|rebase"
    payload: dict[str, Any] = {"merge_method": method}
    if commit_title:
        payload["commit_title"] = commit_title
    status, data, text = _api_check("PUT", f"/repos/{repo}/pulls/{int(number)}/merge", payload)
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    return f"PR #{int(number)} merged={data.get('merged')} sha={str(data.get('sha'))[:10]}"


def gh_search_code(query: str, repo: str | None = None, limit: int = 10) -> str:
    err = _require_token()
    if err:
        return err
    q = query + (f" repo:{repo}" if repo else "")
    status, data, text = _api_check("GET", f"/search/code?q={urllib.parse.quote(q)}&per_page={max(1, min(int(limit or 10), 50))}")
    if status != 200 or not isinstance(data, dict):
        return _http_error(status, text)
    rows = [f"total_count: {data.get('total_count')}"]
    for item in data.get("items", []):
        rows.append(f"- {item.get('repository', {}).get('full_name')}:{item.get('path')} ({item.get('name')})")
    return _shorten("\n".join(rows))


# --------------------------------------------------------------------------
# 逃生通道 / 原始 URL 下载
# --------------------------------------------------------------------------
def gh_api(method: str = "GET", path: str = "", body: Any = None) -> str:
    err = _require_token()
    if err:
        return err
    if not path:
        return "Error: path is required (e.g. /repos/owner/name/releases)"
    status, text = request((method or "GET").upper(), path, body)
    if status == 0:
        return text
    prefix = f"HTTP {status}\n"
    return prefix + _shorten(text)


def gh_fetch_url(url: str, max_chars: int = 20000) -> str:
    """GET 一个 github 域名下的 URL(公开内容无需 token)。"""
    if not url:
        return "Error: url is required"
    host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0].lower()
    if not any(host == h or host.endswith("." + h) for h in _ALLOWED_FETCH_HOSTS):
        return ("Error: only github.com / raw.githubusercontent.com / api.github.com URLs are allowed "
                f"(got {host})")
    use_token = host in ("api.github.com", "raw.githubusercontent.com")
    status, text = request("GET", url, accept="*/*", token=use_token)
    if status == 0:
        return text
    if status >= 400:
        return f"Error: HTTP {status}\n{_shorten(text, 2000)}"
    return _shorten(text, max_chars)
