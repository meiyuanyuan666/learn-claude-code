# -*- coding: utf-8 -*-
"""workspace.py -- 通用工作区工具(bash / read_file / write_file / edit_file / list_dir)。

与 git_ops 共用 WORKDIR;所有路径都限制在工作区内。
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

from . import git_ops as G

MAX_OUT = 20000
TIMEOUT = 180

DANGEROUS_SHELL = (
    "rm -rf /", "rm -rf /*", "rm -fr /", "mkfs", "dd if=", "shutdown", "reboot",
    "> /dev/sd", ":(){:|:&};:", "sudo ", "chown -R /", "git push --force origin main",
    "del /f /s /q c:", "del /s /q c:", "rd /s /q c:", "rmdir /s /q c:",
    "format c:", "format d:", "format e:", "diskpart", "bcdedit", "cipher /w",
)

# 允许被拦截的文本出现在 `echo` 之后(避免模型只是想打印说明)时也不放行:安全优先。
_BLOCK_RE = re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE)


def run_bash(command: str, timeout: int = TIMEOUT) -> str:
    if not command or not command.strip():
        return "Error: command is required"
    low = command.lower()
    for bad in DANGEROUS_SHELL:
        if bad in low:
            return f"Error: blocked dangerous command pattern: {bad!r}"
    if _BLOCK_RE.search(command):
        return "Error: blocked dangerous command pattern: format <drive>:"
    try:
        r = subprocess.run(command, shell=True, cwd=str(G.WORKDIR),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat"})
    except subprocess.TimeoutExpired:
        return f"Error: Timeout ({timeout}s)"
    out = "\n".join(p for p in (r.stdout or "", r.stderr or "") if p.strip()).strip()
    out = G._mask(out)
    if not out:
        return f"(no output, exit {r.returncode})"
    out = out if len(out) <= MAX_OUT else out[:MAX_OUT] + f"\n... (truncated, {len(out)-MAX_OUT} more chars)"
    return out if r.returncode == 0 else f"(exit {r.returncode})\n{out}"


def run_read(path: str, limit: int | None = None, offset: int = 1) -> str:
    try:
        fp = G.safe_path(path)
        if not fp.is_file():
            return f"Error: file not found: {path}"
        text = fp.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    lines = text.splitlines()
    start = max(0, int(offset or 1) - 1)
    end = len(lines) if not limit else min(len(lines), start + int(limit))
    chunk = lines[start:end]
    body = "\n".join(chunk)
    tail = "" if end >= len(lines) else f"\n... ({len(lines) - end} more lines)"
    return f"# {path} (lines {start+1}-{end} of {len(lines)})\n{body}{tail}"[:MAX_OUT]


def run_write(path: str, content: str) -> str:
    try:
        fp = G.safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        # newline="\n" : 别让 Windows 把 LF 悄悄换成 CRLF,否则 diff / 上传内容会失真
        fp.write_text(content if content is not None else "", encoding="utf-8", newline="\n")
        return f"Wrote {len(content or '')} chars to {fp}"
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        fp = G.safe_path(path)
        if not fp.is_file():
            return f"Error: file not found: {path}"
        raw = fp.read_text(encoding="utf-8", errors="replace")
        if old_text in raw:
            new_content = raw.replace(old_text, new_text, 1)
        else:
            # 文件可能是 CRLF:把两边都归一化成 LF 再匹配一次
            norm = raw.replace("\r\n", "\n")
            if old_text.replace("\r\n", "\n") not in norm:
                return (f"Error: old_text not found in {path}. "
                        "Read the file first and copy the text verbatim.")
            new_content = norm.replace(old_text.replace("\r\n", "\n"), new_text, 1)
        fp.write_text(new_content, encoding="utf-8", newline="\n")
        return f"Edited {path} ({len(old_text)} -> {len(new_text)} chars)"
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"


def run_list_dir(path: str = ".", depth: int = 1) -> str:
    try:
        root = G.safe_path(path)
        if not root.exists():
            return f"Error: directory not found: {path}"
        if root.is_file():
            return f"{root}  ({root.stat().st_size} bytes)"
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"

    lines: list[str] = []
    max_depth = max(1, min(int(depth or 1), 4))
    skip = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache"}
    base = len(root.parts)

    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        level = len(cur.parts) - base
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        if level >= max_depth:
            dirnames[:] = []
        rel = "." if cur == root else str(cur.relative_to(root))
        lines.append(f"{'  ' * level}{rel}/")
        for name in sorted(filenames):
            try:
                size = (cur / name).stat().st_size
            except OSError:
                size = 0
            lines.append(f"{'  ' * (level + 1)}{name}  ({size} B)")
        if len(lines) > 400:
            lines.append("... (listing truncated)")
            break
    return "\n".join(lines)[:MAX_OUT]


def shlex_split(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()
