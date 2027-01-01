#!/usr/bin/env python3
"""
s05_todo_write.py - TodoWrite

The model tracks its progress through a TodoManager. After three rounds
without an update, the harness adds a reminder alongside the tool results.

    +----------+      +-------+      +--------------+
    |   User   | ---> |  LLM  | ---> | Tools        |
    |  prompt  |      |       |      | + todo_write |
    +----------+      +---^---+      +------+-------+
                          |                 | update
                          |          +------v----------+
                          |          | TodoManager     |
                          |          | [ ] pending     |
                          |          | [>] in progress |
                          |          | [x] completed   |
                          |          +------+----------+
                          | tool_result     |
                          +-----------------+

              rounds_since_todo >= 3 -> add <reminder>

中文说明(与 s04 的差异总览):
    1. 新增 TodoManager + todo_write 工具:清单状态存在 Harness 这边(TODO 全局单例),
       模型只负责调用,校验与渲染由代码做 —— s04 完全没有"跨轮次的结构化状态"
    2. TodoManager.update 校验很硬:必须是 list、最多 20 条、content 不能为空、
       status 只能是三种之一、同时最多一条 in_progress;失败只返回 "Error: ..." 文本
       让模型自己纠正,不把异常抛出去崩掉程序
    3. update 同时接受 list 和 JSON 字符串:模型经常把数组序列化成字符串塞进来,
       先试 json.loads,失败再退回 ast.literal_eval(单引号的"假 JSON"也能救回来)
    4. SYSTEM 提示词多了规划要求:"Before starting any multi-step task, use todo_write..."
       —— 光有工具不够,还得在系统提示里教模型什么时候用它
    5. 新增提醒计数器 rounds_since_todo:连续 3 轮没更新清单,就往 tool_result 里
       追加一段 <reminder>Update your todos.</reminder>,把跑偏的模型拽回来
    6. 循环里加了 try/except 兜住 handler:run_todo_write 会主动抛 ValueError,
       s04 那种"handler 不会抛异常"的假设在 s05 不再成立
    7. 工具执行分支多了 used_todo 标记:决定本轮结束后计数器清零还是 +1
    8. 钩子系统 / 权限钩子 / 五个基础工具与 s04 完全一致,本章只做增量叠加
"""

import ast  # 【s05 新增】解析模型误传的 Python 字面量(单引号列表)
import json  # 【s05 新增】解析模型传来的 JSON 数组字符串
import os
import re
import subprocess
from pathlib import Path

try:
    import readline
    readline.parse_and_bind('set bind-tty-special-chars off')
    # 【与 s04 差异】s04 里的 set input-meta / output-meta / convert-meta 三行绑定在 s05 被删掉了,
    # 只保留修复 UTF-8 退格的这一行;作用变小但无逻辑影响
except ImportError:
    pass

from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(override=True)
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# s05 change: SYSTEM prompt adds planning guidance
# 【s05 改动】系统提示词是 s04 原文 + 一句规划要求(见下面 SYSTEM 的最后两行)
ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    # 【s05 新增】下面两句是 s04 所没有的:先让模型"先规划再动手",并要求边做边更新状态
    # 坑:这句只是软约束,模型仍可能不调用 todo_write,所以循环里还需要 rounds_since_todo 硬提醒
    "Before starting any multi-step task, use todo_write to plan your steps. "
    "Update status as you go."
)


# -- Tool implementations from s02-s04 --
# 【与 s04 相同】run_bash / run_read / run_write / run_edit / run_glob 五个基础工具逐字未改

def run_bash(command: str) -> str:
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, errors="replace", timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"

def run_read(path: str, limit: int | None = None) -> str:
    try:
        lines = (WORKDIR / path).resolve().read_text(encoding="utf-8").splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"

def run_write(path: str, content: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"

def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        text = file_path.read_text(encoding="utf-8")
        if old_text not in text:
            return f"Error: text not found in {path}"
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"

def run_glob(pattern: str) -> str:
    import glob as g
    try:
        matches = sorted({
            match for match in g.glob(
                pattern, root_dir=WORKDIR, recursive=True)
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)
        })
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as e:
        return f"Error: {e}"


# -- New in s05: structured state the model updates --
# 【s05 新增】本章唯一的新机制:让"计划"变成 Harness 里的结构化数据,而不是模型嘴里的一段话。
# s04 及之前,模型说要做什么全靠上下文里的自然语言;一旦对话变长,它就会忘记/跳步。
# TodoManager 把清单存成 Python 对象,每轮都能原样再渲染给模型看,相当于给模型一块"外部黑板"。

class TodoManager:
    """【s05 新增】待办清单的内存存储 + 校验器 + 渲染器;一个进程一份(见下面的 TODO 单例)。

    职责:把模型传来的 todos 校验成规范化的 [{content, status}] 并渲染成文本回给模型。
    坑:它只做校验和展示,不会"驱动"执行——清单写错/漏写完全靠模型自觉,所以循环里还要提醒。
    """
    def __init__(self):
        # 【s05 新增】整个会话共用的清单状态;进程退出即丢失(本章不做持久化)
        self.items: list[dict] = []

    def update(self, todos: list | str) -> str:
        """【s05 新增】全量覆盖式更新:每次调用都用新清单替换旧清单(不是 patch,删掉条目也要一起传)。

        返回渲染后的清单文本;校验不通过抛 ValueError,由 run_todo_write 转成 Error 文本。
        """
        # 【s05 新增】兼容"模型把数组写成字符串"的情况:todos 可能是 list,也可能是 JSON 字符串
        if isinstance(todos, str):
            try:
                todos = json.loads(todos)  # 标准 JSON 数组
            except json.JSONDecodeError:
                try:
                    todos = ast.literal_eval(todos)  # 兜底:Python 风格的单引号列表
                except (SyntaxError, ValueError) as e:
                    raise ValueError("todos must be a list or JSON array string") from e

        # 【s05 新增】类型与规模闸门:防止模型塞进巨大/畸形结构把上下文撑爆
        if not isinstance(todos, list):
            raise ValueError("todos must be a list")
        if len(todos) > 20:
            raise ValueError("Max 20 todos allowed")  # 上限 20 条,和工具 schema 里的 maxItems 对齐

        # 【s05 新增】逐条校验并"洗"成统一格式(丢掉模型多传的字段,只留 content + status)
        validated = []
        in_progress_count = 0
        for index, todo in enumerate(todos):
            if not isinstance(todo, dict):
                raise ValueError(f"todos[{index}] must be an object")  # 报错带下标,便于模型定位

            content = str(todo.get("content", "")).strip()  # .get + str 兜底,防止 None/数字
            status = str(todo.get("status", "pending")).lower()  # 缺省 pending;大小写宽容
            if not content:
                raise ValueError(f"todos[{index}] requires content")  # 空内容没有意义,直接拒
            if status not in ("pending", "in_progress", "completed"):  # 三态枚举,与 schema 一致
                raise ValueError(f"todos[{index}] has invalid status '{status}'")
            if status == "in_progress":
                in_progress_count += 1
            validated.append({"content": content, "status": status})

        # 【s05 新增】"同时只能有一件事在进行中":逼模型做单线程聚焦,也保证进度渲染有唯一焦点
        if in_progress_count > 1:
            raise ValueError("Only one todo can be in_progress at a time")

        # 【s05 新增】校验全过才一次性生效;中途报错时旧清单原封不动(原子性)
        self.items = validated
        return self.render()

    def render(self) -> str:
        """【s05 新增】把清单渲染成纯文本,作为 tool_result 回给模型看。"""
        if not self.items:
            return "No todos."  # 空清单也要给个明确文案,而不是空字符串

        lines = []
        for todo in self.items:
            marker = {  # 三种状态对应的符号,模型看符号就知道进度
                "pending": "[ ]",
                "in_progress": "[>]",
                "completed": "[x]",
            }[todo["status"]]
            lines.append(f"{marker} {todo['content']}")

        # 【s05 新增】末尾附一行完成度统计,让模型对"还剩多少"有量化感知
        done = sum(todo["status"] == "completed" for todo in self.items)
        lines.append(f"\n({done}/{len(self.items)} completed)")
        return "\n".join(lines)


TODO = TodoManager()  # 【s05 新增】全局单例:所有轮次共享同一份清单


def run_todo_write(todos: list | str) -> str:
    """【s05 新增】todo_write 的工具处理函数(TOOL_HANDLERS 里的一个普通 handler)。

    设计要点:校验异常在这里被吞成 "Error: ..." 字符串返回给模型,让模型自己改;
    如果让它抛到 agent_loop,tool_use 就凑不齐 tool_result,上下文直接坏掉。
    """
    try:
        output = TODO.update(todos)
    except ValueError as e:
        return f"Error: {e}"  # 错误文本喂回模型 = 一次自纠正机会
    print(f"\n\033[33m## Current Tasks\033[0m\n{output}")  # 黄色块:让人类也能看到当前进度
    return output

TOOLS = [  # 【s05 改动】在 s04 的 5 个工具后面追加 todo_write,前 5 个声明逐字未变
    {"name": "bash", "description": "Run a shell command.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read file contents.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to a file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exact text in a file once.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files matching a glob pattern; ** matches recursively.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}},
    # s05: new tool
    # 【s05 新增】todo_write 的 schema 就是给模型的"使用说明书":
    #   maxItems 20 / minLength 1 / enum 三态,全部与 TodoManager.update 的校验一一对应。
    # 坑:schema 只是建议,模型仍可能传字符串或超大数组,所以服务端校验不能省(见 TodoManager.update)
    {"name": "todo_write", "description": "Create and manage a task list for your current coding session.",
     "input_schema": {"type": "object", "properties": {"todos": {"type": "array", "maxItems": 20, "items": {"type": "object", "properties": {"content": {"type": "string", "minLength": 1}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}}, "required": ["content", "status"]}}}, "required": ["todos"]}},
]

TOOL_HANDLERS = {  # 【s05 改动】多注册一个 "todo_write" -> run_todo_write,其余映射与 s04 相同
    "bash": run_bash, "read_file": run_read, "write_file": run_write,
    "edit_file": run_edit, "glob": run_glob, "todo_write": run_todo_write,
}


# -- Hook system from s04 --
# 【与 s04 相同】HOOKS 事件表、register_hook、trigger_hooks 以及下面 5 个钩子一行未改

HOOKS = {"UserPromptSubmit": [], "PreToolUse": [], "PostToolUse": [], "Stop": []}

def register_hook(event: str, callback):
    HOOKS[event].append(callback)

def trigger_hooks(event: str, *args):
    for callback in HOOKS[event]:
        result = callback(*args)
        if result is not None:
            return result
    return None

DENY_LIST = ["rm -rf /", "sudo", "shutdown", "reboot", "mkfs", "dd if="]
DESTRUCTIVE_COMMAND_WORD = re.compile(
    r"(?i)(?:^|[;&|()\n])\s*(?:rm|del)(?=\s|$|[;&|()])"
)
DESTRUCTIVE = ["rm ", "> /etc/", "chmod 777"]


def contains_destructive_command(command: str) -> bool:
    return bool(DESTRUCTIVE_COMMAND_WORD.search(command))


def permission_hook(block):
    """PreToolUse: s03 permission logic, registered as an s04 hook."""
    if block.name == "bash":
        command = block.input.get("command", "")
        for pattern in DENY_LIST:
            if pattern in command:
                print(f"\n\033[31m[blocked] '{pattern}'\033[0m")
                return "Permission denied by deny list"
        if contains_destructive_command(command) or any(
            keyword in command for keyword in DESTRUCTIVE
        ):
            print(f"\n\033[33m[permission] Potentially destructive command\033[0m")
            print(f"   Tool: {block.name}({block.input})")
            choice = input("   Allow? [y/N] ").strip().lower()
            if choice not in ("y", "yes"):
                return "Permission denied by user"
    if block.name in ("read_file", "write_file", "edit_file"):
        path = block.input.get("path", "")
        if not (WORKDIR / path).resolve().is_relative_to(WORKDIR):
            print(f"\n\033[33m[permission] Access outside workspace\033[0m")
            print(f"   Tool: {block.name}({block.input})")
            choice = input("   Allow? [y/N] ").strip().lower()
            if choice not in ("y", "yes"):
                return "Permission denied by user"
    return None

def log_hook(block):
    """PreToolUse: log every tool call."""
    args_preview = str(list(block.input.values())[:2])[:60]
    print(f"\033[90m[HOOK] {block.name}({args_preview})\033[0m")
    return None

def large_output_hook(block, output):
    """PostToolUse: warn on large output."""
    if len(str(output)) > 100000:
        print(f"\033[33m[HOOK] Large output from {block.name}: {len(str(output))} chars\033[0m")
    return None

def context_inject_hook(query: str):
    """UserPromptSubmit: log working directory."""
    print(f"\033[90m[HOOK] UserPromptSubmit: working in {WORKDIR}\033[0m")
    return None

def summary_hook(messages: list):
    """Stop: print tool call count."""
    tool_count = sum(1 for m in messages
                     for b in (m.get("content") if isinstance(m.get("content"), list) else [])
                     if isinstance(b, dict) and b.get("type") == "tool_result")
    print(f"\033[90m[HOOK] Stop: session used {tool_count} tool calls\033[0m")
    return None

register_hook("UserPromptSubmit", context_inject_hook)
register_hook("PreToolUse", permission_hook)
register_hook("PreToolUse", log_hook)
register_hook("PostToolUse", large_output_hook)
register_hook("Stop", summary_hook)


# -- Agent loop with the reminder counter --
# 【s05 改动】循环骨架与 s04 完全一样(三件套:调模型 / 跑工具 / 结果回喂),
# 只在两处动刀:① handler 调用加 try/except;② 尾部加"多久没更新清单"的计数器与提醒注入。

def agent_loop(messages: list):
    rounds_since_todo = 0  # 【s05 新增】"已经连续多少轮没调用 todo_write";每轮跑完更新
    while True:
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:  # 与 s04 相同:先问 Stop 钩子能不能"续命",再决定是否退出
            force = trigger_hooks("Stop", messages)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            return

        results = []
        used_todo = False  # 【s05 新增】本轮是否调过 todo_write,决定计数器清零还是 +1
        for block in tool_calls:
            blocked = trigger_hooks("PreToolUse", block)  # 与 s04 相同:权限钩子在这里拦截
            if blocked:
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": str(blocked)})
                continue

            handler = TOOL_HANDLERS.get(block.name)
            # 【s05 改动】s04 这里是裸调用 `output = handler(**block.input) if handler else ...`;
            # s05 的 run_todo_write 会抛 ValueError,一条坏参数就能把整个会话炸掉,所以必须兜住。
            # 坑:except 把所有异常都变成 "Error: ..." 喂回模型,调试时会掩盖真正的 bug。
            try:
                output = handler(**block.input) if handler else f"Unknown: {block.name}"
            except Exception as e:
                output = f"Error: {e}"

            trigger_hooks("PostToolUse", block, output)  # 与 s04 相同

            # 【s05 新增】标记本轮"动过清单"
            if block.name == "todo_write":
                used_todo = True

            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": str(output)})

        # 【s05 新增】计数器:动过清单就清零,没动就 +1
        rounds_since_todo = 0 if used_todo else rounds_since_todo + 1
        # 【s05 新增】硬提醒:连续 3 轮没更新清单,就在 tool_result 里追加一条 text 块。
        # 这不是 user 消息,而是本轮工具结果的补充说明,模型会当成"系统旁白"来看。
        # 坑:这里是"假装模型说过"的注入——模型可能直接无视;更狠的做法是让 Stop 钩子拦住退出。
        if rounds_since_todo >= 3:
            results.append({"type": "text",
                            "text": "<reminder>Update your todos.</reminder>"})
            rounds_since_todo = 0  # 提醒发过就清零,避免每轮都刷同一条(否则会变成噪音)

        messages.append({"role": "user", "content": results})


if __name__ == "__main__":
    print("s05: TodoWrite - plan before execution")  # 【s05 改动】标题换成本章主题:先规划再执行
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []  # 交互外壳与 s04 一致,只改了提示符前缀
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s05 >> \001\033[0m\002")
        except (EOFError, KeyboardInterrupt):
            break
        if not query.strip():
            continue
        if query.strip().lower() in ("q", "exit"):
            break
        trigger_hooks("UserPromptSubmit", query)
        history.append({"role": "user", "content": query})
        agent_loop(history)
        for block in history[-1]["content"]:
            if getattr(block, "type", None) == "text":
                print(block.text)
        print()
