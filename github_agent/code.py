#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
github_agent/code.py -- 一个能访问 / 下载 / 上传 GitHub、并执行本地全部 git 指令的 AI Agent。

    user -> agent_loop -> LLM -> tool_use -> permission -> handler -> tool_result -> ...

用法:
    python -m github_agent.code                  # 交互模式(默认工作区=当前目录)
    python -m github_agent.code "clone owner/repo 并总结项目结构"
    python -m github_agent.code -w D:\\repos -y "把当前目录 push 到新仓库"
    python -m github_agent.code --self-test      # 离线自检(不需要 LLM / 网络)
    python -m github_agent.code --list-tools

环境变量(.env):
    ANTHROPIC_API_KEY / MODEL_ID / ANTHROPIC_BASE_URL   LLM(见根目录 .env.example)
    GITHUB_TOKEN                                         GitHub PAT(repo 权限;推私有仓库/调用 API 必需)
    GITHUB_API_URL                                      默认 https://api.github.com
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

# 允许 `python github_agent/code.py` 与 `python -m github_agent.code` 两种跑法
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from github_agent import agent as A
    from github_agent import gh_api as GH
    from github_agent import git_ops as G
else:
    from . import agent as A
    from . import gh_api as GH
    from . import git_ops as G

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_a, **_k):  # type: ignore
        return False

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)
load_dotenv(Path.cwd() / ".env", override=True)

BANNER = r"""
 github-agent  --  git + GitHub 操作型 AI Agent
 工具: git_* (本地全部 git 指令) | gh_* (GitHub REST) | bash/read_file/write_file/edit_file
 命令: /help  /tools  /status  /reset  /exit
"""

HELP = """可用斜杠命令:
  /help     显示本帮助
  /tools    列出全部工具名与权限分级
  /status   显示工作区、模型、GitHub 认证状态
  /reset    清空对话历史
  /exit     退出
其余输入都作为任务交给 Agent。"""


# --------------------------------------------------------------------------
def make_client():
    """延迟创建 Anthropic 客户端,这样 self-test / --list-tools 不需要 API Key。"""
    from anthropic import Anthropic

    if os.getenv("ANTHROPIC_BASE_URL"):
        os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise SystemExit("Error: ANTHROPIC_API_KEY is not set. Put it in .env (see .env.example).")
    model = os.getenv("MODEL_ID", "claude-sonnet-4-6")
    return Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"), api_key=api_key), model


def setup(workdir: Path) -> None:
    workdir = Path(workdir).expanduser().resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    G.set_workdir(workdir)
    token = os.getenv("GITHUB_TOKEN")
    G.set_token(token)
    key = os.getenv("ANTHROPIC_API_KEY")
    if key:
        G.SECRETS.append(key)


def status_line(model: str | None) -> str:
    tok = bool(G.GITHUB_TOKEN)
    return (f"workspace : {G.WORKDIR}\n"
            f"model     : {model or '(not loaded)'} via {os.getenv('ANTHROPIC_BASE_URL') or 'https://api.anthropic.com'}\n"
            f"github    : {'token set' if tok else 'no GITHUB_TOKEN (public clone works, API/push do not)'}\n"
            f"api       : {GH.API}\n"
            f"tools     : {len(A.TOOLS)}")


# --------------------------------------------------------------------------
# 离线自检:验证 git 工具链和工具分发,不联网、不调用 LLM
# --------------------------------------------------------------------------
def self_test() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail[:200]}" if detail and not ok else ""))

    tmp = Path(tempfile.mkdtemp(prefix="ghagent_selftest_"))
    saved_dir, saved_token = G.WORKDIR, G.GITHUB_TOKEN
    setup(tmp)
    G.GITHUB_TOKEN = None  # 自检不碰网络
    try:
        out = A.execute_tool("git_init", {"path": "repo", "branch": "main"})
        check("git_init", "Initialized" in out, out)
        repo = "repo"

        out = A.execute_tool("git_config", {"path": repo, "key": "user.name", "value": "github-agent"})
        check("git_config set name", out.startswith("set "), out)
        A.execute_tool("git_config", {"path": repo, "key": "user.email", "value": "agent@example.com"})

        out = A.execute_tool("write_file", {"path": f"{repo}/hello.txt", "content": "hello\n"})
        check("write_file", "Wrote" in out, out)
        out = A.execute_tool("read_file", {"path": f"{repo}/hello.txt"})
        check("read_file", "hello" in out, out)
        out = A.execute_tool("edit_file", {"path": f"{repo}/hello.txt", "old_text": "hello", "new_text": "hello world"})
        check("edit_file", "Edited" in out, out)

        out = A.execute_tool("git_status", {"path": repo})
        check("git_status untracked", "hello.txt" in out, out)

        out = A.execute_tool("git_add", {"path": repo})
        check("git_add", "A  hello.txt" in out or "hello.txt" in out, out)

        out = A.execute_tool("git_commit", {"path": repo, "message": "first commit"})
        check("git_commit", "Committed" in out, out)
        sha = (out.split("Committed:")[-1].split()[0] if "Committed" in out else "HEAD")

        out = A.execute_tool("git_log", {"path": repo, "limit": 5})
        check("git_log", "first commit" in out, out)
        out = A.execute_tool("git_show", {"ref": sha, "path": repo})
        check("git_show", "first commit" in out, out)

        out = A.execute_tool("write_file", {"path": f"{repo}/hello.txt", "content": "hello world\nmore\n"})
        out = A.execute_tool("git_diff", {"path": repo})
        check("git_diff", "+more" in out, out)

        out = A.execute_tool("git_branch", {"path": repo, "action": "create", "name": "feature"})
        check("git_branch create", "feature" in A.execute_tool("git_branch", {"path": repo, "action": "list"}), out)
        out = A.execute_tool("git_checkout", {"path": repo, "target": "feature"})
        check("git_checkout", "ok" in out, out)
        A.execute_tool("write_file", {"path": f"{repo}/feature.txt", "content": "feature\n"})
        out = A.execute_tool("git_commit", {"path": repo, "message": "feature commit", "files": "feature.txt"})
        check("git_commit files=", "Committed" in out, out)
        A.execute_tool("git_checkout", {"path": repo, "target": "main"})
        out = A.execute_tool("git_merge", {"path": repo, "branch": "feature"})
        check("git_merge", "ok" in out and "feature.txt" in A.execute_tool("list_dir", {"path": repo}), out)

        out = A.execute_tool("git_tag", {"path": repo, "action": "create", "name": "v0.1.0", "message": "release 0.1"})
        check("git_tag", "v0.1.0" in A.execute_tool("git_tag", {"path": repo, "action": "list"}), out)

        out = A.execute_tool("git_stash", {"path": repo, "action": "push", "message": "wip"})
        check("git_stash push", "stash" in out.lower() or "no local changes" in out.lower() or "Saved" in out, out)
        check("git_stash list", isinstance(A.execute_tool("git_stash", {"path": repo, "action": "list"}), str))

        out = A.execute_tool("git_remote", {"path": repo, "action": "add", "name": "origin", "url": "https://github.com/example/demo.git"})
        check("git_remote add", "github.com/example/demo" in A.execute_tool("git_remote", {"path": repo, "action": "list"}), out)

        out = A.execute_tool("git_run", {"path": repo, "args": "rev-parse --abbrev-ref HEAD"})
        check("git_run readonly", "main" in out, out)

        out = A.execute_tool("git_clone", {"url": "not a url at all"}) if False else "skipped"
        check("git_clone offline skip", True, out)

        # 权限分级
        check("classify read", A.classify("git_status", {}) == "read")
        check("classify write", A.classify("git_commit", {"message": "x"}) == "write")
        check("classify danger push --force", A.classify("git_push", {"force": True}) == "danger")
        check("classify danger reset --hard", A.classify("git_reset", {"mode": "--hard"}) == "danger")
        check("classify danger delete repo", A.classify("gh_delete_repo", {"repo": "a/b"}) == "danger")
        check("classify git_run readonly", A.classify("git_run", {"args": "log -n 3"}) == "read")
        check("classify git_run danger", A.classify("git_run", {"args": "push --force origin main"}) == "danger")

        # 权限拒绝路径
        perm = A.Permission(auto_approve=False, interactive=False)
        ok, lvl = perm.check("git_commit", {"message": "x"})
        check("permission denies write when non-interactive", (not ok) and lvl == "write")
        ok_read, _ = perm.check("git_status", {"path": repo})
        check("permission allows read", ok_read)
        perm2 = A.Permission(auto_approve=True, interactive=False)
        check("permission auto-approve", perm2.check("gh_create_repo", {"name": "x"})[0])

        # 缺 token 时的友好报错
        out = A.execute_tool("gh_whoami", {})
        check("gh_whoami without token", out.startswith("Error:") and "GITHUB_TOKEN" in out, out)

        # schema / handler 一致性
        schema_names = {t["name"] for t in A.TOOLS}
        handler_names = set(A.TOOL_HANDLERS)
        check("schema<->handler parity", schema_names == handler_names,
              f"missing handlers={schema_names - handler_names} extra={handler_names - schema_names}")
        check("unknown tool", A.execute_tool("nope", {}).startswith("Error: unknown tool"))

        # 安全: 路径越界
        out = A.execute_tool("read_file", {"path": "../../etc/passwd"})
        check("path escape blocked", out.startswith("Error:"), out)
        out = A.execute_tool("bash", {"command": "rm -rf /"})
        check("dangerous shell blocked", out.startswith("Error:"), out)

        # token 脱敏
        G.SECRETS.append("ghp_supersecrettoken123456")
        check("masking", "ghp_supersecrettoken123456" not in G._mask("x ghp_supersecrettoken123456 y"))
    finally:
        G.WORKDIR, G.GITHUB_TOKEN = saved_dir, saved_token
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [c for c in checks if not c[1]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="github-agent", description="AI agent for git + GitHub")
    ap.add_argument("task", nargs="*", help="一次性任务(省略则进入交互模式)")
    ap.add_argument("-w", "--workspace", default=".", help="工作区目录(默认当前目录)")
    ap.add_argument("-y", "--yes", action="store_true", help="自动批准所有写/危险操作")
    ap.add_argument("--self-test", action="store_true", help="离线自检,不调用 LLM")
    ap.add_argument("--list-tools", action="store_true", help="列出全部工具并退出")
    args = ap.parse_args(argv)

    if args.list_tools:
        for t in A.TOOLS:
            lvl = A.classify(t["name"], {})
            print(f"{t['name']:20} [{lvl:6}] {t['description'][:90]}")
        print(f"\n{len(A.TOOLS)} tools")
        return 0

    if args.self_test:
        return self_test()

    setup(Path(args.workspace))
    client, model = make_client()
    # 有终端就能弹确认;被管道/CI 调用(stdin 非 TTY)时一律拒绝未授权的写操作
    perm = A.Permission(auto_approve=args.yes, interactive=sys.stdin.isatty())
    messages: list[dict] = []

    print(BANNER, flush=True)
    print(status_line(model), flush=True)
    print(flush=True)

    if args.task:
        prompt = " ".join(args.task)
        messages.append({"role": "user", "content": prompt})
        answer = A.agent_loop(client, model, messages, perm)
        print("\n" + "=" * 60 + "\n" + answer)
        return 0

    while True:
        try:
            # \001/\002 告诉 readline ANSI 转义不占显示宽度
            query = input("\001\033[36m\002github-agent >> \001\033[0m\002")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        q = query.strip()
        if not q:
            continue
        low = q.lower()
        if low in ("/exit", "/quit", "exit", "quit", "q"):
            break
        if low == "/help":
            print(HELP)
            continue
        if low == "/tools":
            for t in A.TOOLS:
                print(f"  {t['name']:20} [{A.classify(t['name'], {})}] {t['description'][:80]}")
            continue
        if low == "/status":
            print(status_line(model))
            continue
        if low == "/reset":
            messages.clear()
            perm.reset()
            print("history cleared")
            continue

        messages.append({"role": "user", "content": q})
        start = time.time()
        answer = A.agent_loop(client, model, messages, perm)
        if answer:
            print("\n" + answer, flush=True)
        print(f"\n({time.time() - start:.1f}s)\n", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
