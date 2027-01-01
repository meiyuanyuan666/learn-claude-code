from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from github_agent import agent as A
from github_agent import code as C
from github_agent import git_ops as G


@pytest.fixture()
def workspace(tmp_path: Path):
    saved_dir, saved_token = G.WORKDIR, G.GITHUB_TOKEN
    G.set_workdir(tmp_path)
    G.GITHUB_TOKEN = None
    try:
        yield tmp_path
    finally:
        G.WORKDIR, G.GITHUB_TOKEN = saved_dir, saved_token


def test_tool_schema_and_handlers_match() -> None:
    schema_names = {t["name"] for t in A.TOOLS}
    assert schema_names == set(A.TOOL_HANDLERS)
    for tool in A.TOOLS:
        assert tool["description"], tool["name"]
        assert tool["input_schema"]["type"] == "object"


def test_git_local_workflow(workspace: Path) -> None:
    assert "Initialized" in A.execute_tool("git_init", {"path": "repo"})
    A.execute_tool("git_config", {"path": "repo", "key": "user.name", "value": "t"})
    A.execute_tool("git_config", {"path": "repo", "key": "user.email", "value": "t@example.com"})
    A.execute_tool("write_file", {"path": "repo/a.txt", "content": "one\n"})
    assert "a.txt" in A.execute_tool("git_status", {"path": "repo"})
    A.execute_tool("git_add", {"path": "repo"})
    assert "Committed" in A.execute_tool("git_commit", {"path": "repo", "message": "init"})
    assert "init" in A.execute_tool("git_log", {"path": "repo"})

    A.execute_tool("git_checkout", {"path": "repo", "target": "feature", "create": True})
    A.execute_tool("write_file", {"path": "repo/b.txt", "content": "two\n"})
    assert "Committed" in A.execute_tool("git_commit", {"path": "repo", "message": "feature", "files": "b.txt"})
    A.execute_tool("git_checkout", {"path": "repo", "target": "main"})
    assert "ok" in A.execute_tool("git_merge", {"path": "repo", "branch": "feature"})
    assert (workspace / "repo" / "b.txt").exists()

    assert "main" in A.execute_tool("git_run", {"path": "repo", "args": "rev-parse --abbrev-ref HEAD"})


def test_commit_requires_identity(workspace: Path) -> None:
    A.execute_tool("git_init", {"path": "repo"})
    A.execute_tool("write_file", {"path": "repo/a.txt", "content": "one\n"})
    A.execute_tool("git_add", {"path": "repo"})
    out = A.execute_tool("git_commit", {"path": "repo", "message": "init"})
    # 机器上可能已经有全局 git identity,两种情况都必须给出可读结果
    assert out.startswith("Committed") or "identity" in out.lower()


def test_write_preserves_lf_and_edit_handles_crlf(workspace: Path) -> None:
    A.execute_tool("write_file", {"path": "a.txt", "content": "a\nb\n"})
    assert (workspace / "a.txt").read_bytes() == b"a\nb\n"
    (workspace / "crlf.txt").write_bytes(b"x\r\ny\r\n")
    out = A.execute_tool("edit_file", {"path": "crlf.txt", "old_text": "x\ny", "new_text": "z\ny"})
    assert not out.startswith("Error"), out
    assert (workspace / "crlf.txt").read_bytes() == b"z\ny\n"


def test_path_escape_is_blocked(workspace: Path) -> None:
    assert A.execute_tool("read_file", {"path": "../../etc/passwd"}).startswith("Error:")
    assert A.execute_tool("write_file", {"path": "../escape.txt", "content": "x"}).startswith("Error:")


def test_dangerous_shell_blocked(workspace: Path) -> None:
    assert A.execute_tool("bash", {"command": "rm -rf /"}).startswith("Error:")
    assert A.execute_tool("bash", {"command": "format c:"}).startswith("Error:")


def test_github_tools_require_token(workspace: Path) -> None:
    out = A.execute_tool("gh_whoami", {})
    assert out.startswith("Error:") and "GITHUB_TOKEN" in out
    assert A.execute_tool("gh_repo_info", {"repo": "o/r"}).startswith("Error:")


def test_fetch_url_rejects_foreign_host(workspace: Path) -> None:
    out = A.execute_tool("gh_fetch_url", {"url": "https://example.com/secret"})
    assert out.startswith("Error:") and "only github.com" in out


def test_permission_levels() -> None:
    assert A.classify("git_status", {}) == "read"
    assert A.classify("git_commit", {"message": "x"}) == "write"
    assert A.classify("git_push", {"force": True}) == "danger"
    assert A.classify("git_reset", {"mode": "--hard"}) == "danger"
    assert A.classify("gh_delete_repo", {"repo": "a/b"}) == "danger"
    assert A.classify("git_run", {"args": "log -n 3"}) == "read"
    assert A.classify("git_run", {"args": "push --force origin main"}) == "danger"
    assert A.classify("gh_api", {"method": "GET", "path": "/x"}) == "read"
    assert A.classify("gh_api", {"method": "DELETE", "path": "/x"}) == "danger"

    perm = A.Permission(auto_approve=False, interactive=False)
    assert perm.check("git_status", {})[0] is True
    ok, level = perm.check("git_commit", {"message": "x"})
    assert ok is False and level == "write"
    assert A.Permission(auto_approve=True, interactive=False).check("gh_delete_repo", {"repo": "a/b"})[0] is True


def test_token_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "ghp_abcdefghijklmnopqrstuvwxyz0123"
    monkeypatch.setattr(G, "SECRETS", [secret])
    assert secret not in G._mask(f"https://x-access-token:{secret}@github.com/o/r.git")


def test_unknown_tool_and_bad_arguments(workspace: Path) -> None:
    assert A.execute_tool("nope", {}).startswith("Error: unknown tool")
    assert A.execute_tool("git_commit", {}).startswith("Error:")


def test_self_test_passes() -> None:
    assert C.self_test() == 0


def test_expand_github_shorthand() -> None:
    assert G._expand_github_url("octocat/Hello-World") == "https://github.com/octocat/Hello-World.git"
    assert G._expand_github_url("https://github.com/a/b.git") == "https://github.com/a/b.git"
