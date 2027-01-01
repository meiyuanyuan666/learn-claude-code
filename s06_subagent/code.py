#!/usr/bin/env python3
"""
s06_subagent.py - Subagents

The task tool runs a second agent loop with a fresh message list. Both
loops share the working directory, but only the final text returns to
the parent conversation.

    Parent agent                    Subagent
    +------------------+            +------------------+
    | messages=[...]   |            | messages=[prompt]|
    |                  |   task     |                  |
    | tool: task       | ---------> | own agent loop   |
    |                  |            | base tools only  |
    | tool_result      | <--------- | final text       |
    +------------------+            +------------------+

The subagent has no task tool, so it cannot delegate again.

中文说明(与 s05 的差异总览):
    1. 新增 task 工具 + run_subagent:一次普通工具调用里跑起"第二个完整的 agent loop",
       它有自己的 messages、自己的系统提示 SUB_SYSTEM,只有最终文本回传给父对话
    2. 工具表拆成 BASE_TOOLS / BASE_HANDLERS + TASK_TOOL:子智能体只拿 BASE_*(没有 task),
       所以不能再往下委派 —— 这是"防无限递归"的结构性保证,不是靠提示词约束
    3. 新增 execute_tool(block, handlers):把"PreToolUse 钩子 → 派发 handler → PostToolUse 钩子"
       从 agent_loop 里抽出来,父子两个循环共用同一套执行管线(钩子对子智能体同样生效)
    4. 新增 extract_text:子循环结束时把 content 列表里的 text 块拼成一个字符串回传父级
    5. run_subagent 有 30 轮硬上限(父循环是 while True 无上限),防止子智能体跑飞烧钱
    6. s05 的 TodoManager / todo_write / rounds_since_todo 提醒计数全被删除:
       本章不关心"进程内记进度",关心"别让探索把父上下文撑爆"
    7. SYSTEM 提示词改写:从"先规划再动手"改成"用 task 做局部探索或独立子任务"
    8. 父循环大幅瘦身:钩子、权限、handler 派发都收进 execute_tool,循环里只剩三步
"""

import os
# 【s05→s06 移除】s05 的 import ast / import json 随 TodoManager 一起消失了:
# 本章没有再需要解析的模型副产物(清单),工具参数一律由 SDK 按 schema 解析好
import re
import subprocess
from pathlib import Path

try:
    import readline
    readline.parse_and_bind('set bind-tty-special-chars off')
    # 【s06 改动】s05 只剩一行 binds,这里又补回三行 meta 绑定(与 s04 一致),改善中文输入体验
    readline.parse_and_bind('set input-meta on')
    readline.parse_and_bind('set output-meta on')
    readline.parse_and_bind('set convert-meta off')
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

ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    # 【s06 改动】s05 这里是"先规划再动手 + 边做边更新状态";s06 换成教模型"什么时候该开子智能体"
    # 坑:提示词只是软引导,模型照样可能什么都往 task 里塞(那样反而更慢),靠 task 的 description 再兜一层
    "Use task for focused exploration or a self-contained subtask."
)
# 【s06 新增】子智能体的系统提示:更短、更封闭——"做完就交一份最终答复",不提委派能力
# 关键点:它和 SYSTEM 是两个不同的提示词,子智能体并不知道父对话里聊过什么
SUB_SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Complete the given task, then return a concise final answer."
)


# -- Base tools --
# 【与 s05 相同】五个基础工具的逻辑一致,本章还给它们换了"身份":改叫 BASE_*,好被父子循环分别复用
# 【s06 改动】局部变量名从 s05 的 r/out 改成 result/output(纯可读性,行为不变)

def run_bash(command: str) -> str:
    try:
        result = subprocess.run(
            command, shell=True, cwd=WORKDIR,
            capture_output=True, text=True, errors="replace", timeout=120,
        )
        output = (result.stdout + result.stderr).strip()
        return output[:50000] if output else "(no output)"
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
    import glob
    try:
        matches = sorted({
            match for match in glob.glob(
                pattern, root_dir=WORKDIR, recursive=True)
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)
        })
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as e:
        return f"Error: {e}"


# 【s06 改动】s05 的 TOOLS 改名为 BASE_TOOLS:名字一变,含义就清楚了——
# 这是"任何 agent 都能拿到的最小工具集",不带 todo_write,也不带 task
BASE_TOOLS = [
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
]

# 【s06 改动】同理:TOOL_HANDLERS 改名 BASE_HANDLERS,并顺手改成一列一项的写法(更易读)
BASE_HANDLERS = {
    "bash": run_bash,
    "read_file": run_read,
    "write_file": run_write,
    "edit_file": run_edit,
    "glob": run_glob,
}


# -- Hooks --
# 【与 s05 相同】事件表 / register_hook / trigger_hooks / 五个钩子逻辑一行未改;
# 差别只在排版(空行、多行 sum 生成式),行为等价 —— 钩子对子智能体也同样生效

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
    """PreToolUse: block denied operations and ask about risky ones."""
    if block.name == "bash":
        command = block.input.get("command", "")
        for pattern in DENY_LIST:
            if pattern in command:
                print(f"\n\033[31m[blocked] '{pattern}'\033[0m")
                return "Permission denied by deny list"
        if contains_destructive_command(command) or any(
            keyword in command for keyword in DESTRUCTIVE
        ):
            print("\n\033[33m[permission] Potentially destructive command\033[0m")
            print(f"   Tool: {block.name}({block.input})")
            choice = input("   Allow? [y/N] ").strip().lower()
            if choice not in ("y", "yes"):
                return "Permission denied by user"

    if block.name in ("read_file", "write_file", "edit_file"):
        path = block.input.get("path", "")
        if not (WORKDIR / path).resolve().is_relative_to(WORKDIR):
            print("\n\033[33m[permission] Access outside workspace\033[0m")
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
    """UserPromptSubmit: log the working directory."""
    print(f"\033[90m[HOOK] UserPromptSubmit: working in {WORKDIR}\033[0m")
    return None


def summary_hook(messages: list):
    """Stop: print the number of tool results in this message list."""
    tool_count = sum(
        1
        for message in messages
        for block in (
            message.get("content")
            if isinstance(message.get("content"), list)
            else []
        )
        if isinstance(block, dict) and block.get("type") == "tool_result"
    )
    print(f"\033[90m[HOOK] Stop: session used {tool_count} tool calls\033[0m")
    return None


register_hook("UserPromptSubmit", context_inject_hook)
register_hook("PreToolUse", permission_hook)
register_hook("PreToolUse", log_hook)
register_hook("PostToolUse", large_output_hook)
register_hook("Stop", summary_hook)


def execute_tool(block, handlers: dict) -> str:
    """【s06 新增】单个工具调用的完整执行管线:PreToolUse 钩子 → 派发 handler → PostToolUse 钩子。

    s05 把这段写死在 agent_loop 里;s06 因为有父/子两个循环,抽成函数并**多收一个 handlers 参数**,
    调用方决定"用哪张工具表",于是同一个管线既能跑父工具也能跑子工具(钩子依然全局生效)。
    坑:handlers 必须由调用方传入,别在这函数里直接引用全局 TOOL_HANDLERS,否则子智能体会拿到 task 工具。
    """
    blocked = trigger_hooks("PreToolUse", block)  # 权限/日志钩子在这里跑,子智能体的工具调用同样受管
    if blocked:
        return str(blocked)  # 被拦截:把拒绝原因当 tool_result 交回去,不让调用方凑不齐结果

    handler = handlers.get(block.name)  # 【s06 改动】从传入的表里查,而非全局表
    try:
        output = handler(**block.input) if handler else f"Unknown: {block.name}"
    except Exception as e:
        output = f"Error: {e}"  # 与 s05 相同:异常降级成文本,保住上下文结构

    trigger_hooks("PostToolUse", block, output)  # 观察类钩子(如大输出告警)
    return str(output)  # 统一转字符串:tool_result.content 必须是 str


# -- New in s06: a nested agent loop with fresh messages --
# 【s06 核心新增】下面这段就是"子智能体":一个函数里跑一整套 agent loop,用完即弃。
# s05 只有"一个循环 + 一份 messages";s06 让循环可嵌套——外层探索到一半,可以开个"干净上下文"的副本去干脏活,
# 只把最后一句话带回来。父上下文因此不被几十轮工具输出污染,这是上下文工程的第一招。

# 【s06 新增】子智能体的工具表:用 list()/dict() 各拷一份快照(浅拷贝,元素共享)。
# 目的不是防篡改,而是"这里放什么"的显式声明:只有 BASE_*,没有 task => 结构性禁止二次委派。
SUB_TOOLS = list(BASE_TOOLS)
SUB_HANDLERS = dict(BASE_HANDLERS)


def extract_text(content) -> str:
    """【s06 新增】把 assistant 消息的 content 块列表里的 text 块拼成一段纯字符串。

    子智能体的返回值必须是字符串(它会成为父级的 tool_result.content),
    而模型回复是 SDK 块对象列表,不能直接传,所以需要这一步"降维"。
    坑:thinking / tool_use 等非 text 块会被丢弃,子智能体的"心路历程"不会回传,只留结论。
    """
    if not isinstance(content, list):
        return str(content)  # 兜底:已经是字符串/其他类型就直接转
    return "\n".join(
        getattr(block, "text", "")  # getattr 兜底:非 text 块没有 .text 属性
        for block in content
        if getattr(block, "type", None) == "text"  # 只取 text 块
    )


def run_subagent(prompt: str) -> str:
    """【s06 新增】task 工具的 handler:开一个全新上下文跑子 loop,只返回最终文本。

    与父循环的关键差异:
      - messages 从零开始(只有一条 user),父对话的历史完全不可见 => 省 token,也注定"记不住"父级上下文
      - 系统提示换成 SUB_SYSTEM,工具换成 SUB_TOOLS(无 task)
      - 用 for _ in range(30) 而不是 while True:硬上限 30 轮,防止子智能体陷入死循环烧钱
    """
    print("\n\033[35m[Subagent started]\033[0m")  # 紫色标记,便于在长日志里认出子智能体的边界
    messages = [{"role": "user", "content": prompt}]  # 【s06 核心】全新上下文:父历史一个字都不带

    for _ in range(30):  # 【s06 新增】轮数硬上限;父循环是无上限的 while True
        response = client.messages.create(
            model=MODEL,
            system=SUB_SYSTEM,  # 子智能体自己的系统提示
            messages=messages,
            tools=SUB_TOOLS,  # 只有基础工具 => 无法再开子智能体
            max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:  # 子智能体准备收尾
            force = trigger_hooks("Stop", messages)  # 钩子对子 loop 也生效(共享同一份 HOOKS 注册表)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            print("\033[35m[Subagent done]\033[0m")
            # 【s06 核心】只把最终文本回传;中间几十条工具输出留在子 messages 里,随函数返回一起被丢掉
            # 坑:空回复时返回 "(no summary)",否则父级会收到空 tool_result
            return extract_text(response.content) or "(no summary)"

        results = []
        for block in tool_calls:
            output = execute_tool(block, SUB_HANDLERS)  # 与父级同一个执行管线,只是换了 handler 表
            print(f"  \033[90m[sub] {block.name}: {output[:100]}\033[0m")  # 子智能体工具输出只截 100 字符(父级不打印)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })
        messages.append({"role": "user", "content": results})

    # 【s06 新增】跑满 30 轮还没给出结论:退化成一句说明,不让父循环永久卡住
    print("\033[35m[Subagent stopped]\033[0m")
    return "Subagent stopped after 30 turns without a final answer."


# 【s06 新增】task 工具的声明:参数只有一个 prompt —— 子智能体拿到的是"任务描述",不是聊天记录
TASK_TOOL = {
    "name": "task",
    "description": "Run a subagent with fresh conversation context and return its final text.",
    "input_schema": {
        "type": "object",
        "properties": {"prompt": {"type": "string", "minLength": 1}},
        "required": ["prompt"],
    },
}

# 【s06 新增】父级工具表 = 基础工具 + task;handler 表 = 基础 handler + task -> run_subagent
# 注意这里的"三层结构":BASE_*(最小集) → 父级 TOOLS(加 task) → 子级 SUB_TOOLS(仍是 BASE_*)
TOOLS = [*BASE_TOOLS, TASK_TOOL]
TOOL_HANDLERS = {**BASE_HANDLERS, "task": run_subagent}


# -- Parent agent loop --
# 【s06 改动】相比 s05:删掉 rounds_since_todo 计数器、used_todo 标记和 <reminder> 注入,
# 循环体只剩三步(调模型 / execute_tool / 结果回喂),权限、钩子、异常处理都收进 execute_tool 了

def agent_loop(messages: list):
    while True:
        response = client.messages.create(
            model=MODEL,
            system=SYSTEM,
            messages=messages,
            tools=TOOLS,  # 父级:含 task
            max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:  # 与 s05 相同:先给 Stop 钩子一次"续命"机会
            force = trigger_hooks("Stop", messages)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            return

        results = []
        for block in tool_calls:
            # 【s06 改动】s05 这里展开写了十几行(权限钩子 / try-except / PostToolUse),现在收敛成一行
            # 坑:如果模型一次调了多个 task,它们是**串行**执行的(没有并发),长任务会明显变慢
            output = execute_tool(block, TOOL_HANDLERS)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,  # 子智能体几十轮的工具输出,最终被压缩成这一条文本
            })
        messages.append({"role": "user", "content": results})


if __name__ == "__main__":
    print("s06: Subagent - fresh messages, final text returns")  # 【s06 改动】标题换成本章主题
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []  # 交互外壳与 s05 一致,只改了提示符前缀
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s06 >> \001\033[0m\002")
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
