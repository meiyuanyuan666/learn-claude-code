#!/usr/bin/env python3
"""
s04_hooks.py - Hooks

Hooks run callbacks at fixed points in the agent loop:

    User prompt
         |
         v
    UserPromptSubmit
         |
         v
    +----------+      +-------+      +------------+      +-------+
    | messages | ---> |  LLM  | ---> | PreToolUse | ---> | Tool  |
    +----------+      +---+---+      | permission |      +---+---+
         ^                | stop     | log        |          |
         |                v          +------------+          v
         |            Stop hook                         PostToolUse
         |                                               |
         +---------------- tool_result ------------------+

中文说明(与 s03 的差异总览):
    1. 新增钩子(Hook)机制:HOOKS 事件表 + register_hook + trigger_hooks
       四个事件点:UserPromptSubmit(用户输入后)、PreToolUse(工具执行前)、
                  PostToolUse(工具执行后)、Stop(模型不再调工具、准备退出时)
    2. s03 的权限逻辑被"打包"成一个普通钩子 permission_hook
       check_deny_list / check_rules / ask_user / check_permission 全部消失,
       三道闸门合并进 permission_hook 一个函数
    3. agent_loop 里写死的 if not check_permission(block) 变成
       if trigger_hooks("PreToolUse", block) => 循环只认识"钩子",不认识"权限"
    4. 新增 4 个示范钩子:log_hook(日志)、large_output_hook(大输出告警)、
       context_inject_hook(上下文注入)、summary_hook(退出统计)
    5. Stop 钩子支持"续命":钩子返回非空内容时会作为 user 消息塞回历史并 continue,
       让循环继续跑,而不是直接结束
    6. 终端输出职责也搬到钩子里了:循环内不再 print 工具名和输出(见 log_hook 的说明)
"""

import os           # 环境变量与系统判断
import re           # 正则识别破坏性命令
import subprocess   # 执行 shell 命令
from pathlib import Path  # 路径处理

try:
    import readline  # 交互输入的行编辑能力
    readline.parse_and_bind('set bind-tty-special-chars off')  # 修复 UTF-8 退格
    readline.parse_and_bind('set input-meta on')               # 允许输入非 ASCII
    readline.parse_and_bind('set output-meta on')              # 允许输出非 ASCII
    readline.parse_and_bind('set convert-meta off')            # 关闭 meta 转换,避免乱码
except ImportError:
    pass  # Windows 无 readline 时跳过

from anthropic import Anthropic  # SDK 客户端
from dotenv import load_dotenv   # 读取 .env

load_dotenv(override=True)  # 加载 .env 并覆盖已有变量
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)  # 用自定义网关时清掉 AUTH_TOKEN

WORKDIR = Path.cwd()  # 固定的工作目录
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))  # 客户端
MODEL = os.environ["MODEL_ID"]  # 模型 ID

ENVIRONMENT_PROMPT = (  # 声明 shell 环境
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
SYSTEM = (  # 系统提示词
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use tools to solve tasks. Act, don't explain."  # 【与 s03 差异】s03 在这里还写了"不要自己请求批准…由 harness 决定",s04 又退回简版 Act, don't explain
    # 原因:批准流程已经彻底由钩子负责,不需要再用提示词强调,循环与提示词都保持"干净"
)


# -- From s02-s03: tool implementations --
# 工具实现与 s03 基本一致;唯一差别是 run_read 把路径先存进 file_path 变量,可读性更好

def run_bash(command: str) -> str:
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, errors="replace", timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"  # 截断防上下文爆炸
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"  # 只处理超时,安全检查已交给 PreToolUse 钩子

def run_read(path: str, limit: int | None = None) -> str:
    try:
        file_path = (WORKDIR / path).resolve()  # 【与 s03 差异】先算路径再读,拆成两行更清晰(逻辑等价)
        lines = file_path.read_text(encoding="utf-8").splitlines()
        if limit and limit < len(lines):  # 需要时才截断
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]  # 附剩余行数
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"

def run_write(path: str, content: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        file_path.parent.mkdir(parents=True, exist_ok=True)  # 自动建父目录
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
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")  # 只替换第一次出现
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"

def run_glob(pattern: str) -> str:
    import glob as g  # 局部导入避免与工具名混淆
    try:
        matches = sorted({
            match for match in g.glob(
                pattern, root_dir=WORKDIR, recursive=True)  # 基准目录锁工作区,** 递归
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)  # 过滤越界匹配
        })
        shown = matches[:200]  # 最多 200 条
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as e:
        return f"Error: {e}"

TOOLS = [  # 工具声明与 s02/s03 完全一致,没有新增工具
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

TOOL_HANDLERS = {  # 工具名 -> 处理函数,与 s03 相同
    "bash": run_bash, "read_file": run_read, "write_file": run_write,
    "edit_file": run_edit, "glob": run_glob,
}


# -- New in s04: hook system (s03 permission logic now uses hooks) --

HOOKS = {"UserPromptSubmit": [], "PreToolUse": [], "PostToolUse": [], "Stop": []}  # 【s04 新增】事件表:key 是四个生命周期事件,value 是该事件的回调列表

def register_hook(event: str, callback):
    """往某个事件上挂一个回调;同一个事件可以挂多个,按注册顺序执行。"""
    HOOKS[event].append(callback)

def trigger_hooks(event: str, *args):
    """触发某事件的所有回调;第一个返回非 None 的回调会"短路"后续回调并把这个值作为结果返回。"""
    for callback in HOOKS[event]:
        result = callback(*args)  # *args 让同一套触发逻辑适配不同事件的不同参数个数
        if result is not None:  # A hook result blocks this tool call.
            return result  # 非 None = 拦截/决定,后面的钩子不再执行(所以注册顺序很重要)
    return None  # 全部放行


# s03 permission check logic, now wrapped as a hook
# 【s04 结构变化】s03 的 check_deny_list / check_rules / ask_user / check_permission 四件套被合并成下面的 permission_hook
DENY_LIST = ["rm -rf /", "sudo", "shutdown", "reboot", "mkfs", "dd if="]  # 闸门 1 的清单;相比 s03 去掉了 "> /dev/sda"
DESTRUCTIVE_COMMAND_WORD = re.compile(  # 闸门 2 的正则,与 s03 完全一致
    r"(?i)(?:^|[;&|()\n])\s*(?:rm|del)(?=\s|$|[;&|()])"
    # 要求 rm/del 出现在行首或 ; & | ( ) 换行之后,避免 confirm/alarm 误判
)
DESTRUCTIVE = ["rm ", "> /etc/", "chmod 777"]  # 闸门 2 的关键字列表;【与 s03 差异】从 lambda 里的内联列表提成模块常量,便于复用和阅读


def contains_destructive_command(command: str) -> bool:
    return bool(DESTRUCTIVE_COMMAND_WORD.search(command))  # 正则命中即视为危险


def permission_hook(block):
    """PreToolUse: s03 check_permission() logic moved here."""
    # 这是 s03 三道闸门的"钩子版";返回值语义:非 None = 拒绝(内容作为拒绝原因),None = 放行
    if block.name == "bash":
        command = block.input.get("command", "")  # .get 兜底,防止模型漏传参数
        for pattern in DENY_LIST:
            if pattern in command:
                print(f"\n\033[31m[blocked] '{pattern}'\033[0m")  # 红色提示
                return "Permission denied by deny list"  # 闸门 1:直接拒绝,不给审批机会
        if contains_destructive_command(command) or any(
            kw in command for kw in DESTRUCTIVE
        ):  # 闸门 2:正则或关键字任一命中
            print(f"\n\033[33m[permission] Potentially destructive command\033[0m")  # 黄色提示
            print(f"   Tool: {block.name}({block.input})")
            choice = input("   Allow? [y/N] ").strip().lower()  # 闸门 3:问人
            if choice not in ("y", "yes"):  # 默认拒绝(fail-closed)
                return "Permission denied by user"  # 拒绝原因会作为 tool_result 内容回给模型
    if block.name in ("read_file", "write_file", "edit_file"):  # 文件工具:越界才问
        path = block.input.get("path", "")
        if not (WORKDIR / path).resolve().is_relative_to(WORKDIR):  # resolve 展开 .. 和符号链接后判断是否在工作区内
            print(f"\n\033[33m[permission] Access outside workspace\033[0m")  # 提示语比 s03 的 "Writing outside workspace" 更准确(读操作也会触发)
            print(f"   Tool: {block.name}({block.input})")
            choice = input("   Allow? [y/N] ").strip().lower()
            if choice not in ("y", "yes"):
                return "Permission denied by user"
    return None  # 没有命中任何规则 => 放行

def log_hook(block):
    """PreToolUse: log every tool call."""
    # 【s04 新增】工具调用日志。s03 是在 agent_loop 里 print 工具名;s04 把这段输出职责也搬进钩子
    args_preview = str(list(block.input.values())[:2])[:60]  # 只取前两个参数值并截断 60 字符,日志保持一行
    print(f"\033[90m[HOOK] {block.name}({args_preview})\033[0m")  # 灰色输出,便于和正常结果区分
    return None  # 日志钩子永远放行,不参与拦截

def large_output_hook(block, output):
    """PostToolUse: warn on large output."""
    # 【s04 新增】工具执行后的检查;PostToolUse 有 (block, output) 两个参数
    if len(str(output)) > 100000:  # 超过 10 万字符就告警
        print(f"\033[33m[HOOK] Large output from {block.name}: {len(str(output))} chars\033[0m")
    return None  # 注意:PostToolUse 的返回值在循环里被忽略,它只做"观察",不能改结果

# UserPromptSubmit hook: log user input before it reaches the LLM
def context_inject_hook(query: str):
    """【s04 新增】用户输入提交后、发给模型前触发;真实实现里常用于注入额外上下文。"""
    print(f"\033[90m[HOOK] UserPromptSubmit: working in {WORKDIR}\033[0m")  # 这里只演示:把工作目录信息打出来
    return None

# Stop hook: print summary when loop is about to exit
def summary_hook(messages: list):
    """【s04 新增】循环准备退出时触发,这里统计本次会话用了多少次工具调用。"""
    tool_count = sum(1 for m in messages
                     for b in (m.get("content") if isinstance(m.get("content"), list) else [])
                     if isinstance(b, dict) and b.get("type") == "tool_result")  # 只数 dict 形式的 tool_result;assistant 里的 SDK 块对象不是 dict 会被跳过
    print(f"\033[90m[HOOK] Stop: session used {tool_count} tool calls\033[0m")
    return None  # 返回 None = 同意结束;若返回文本,循环会拿它"续命"(见 agent_loop)

register_hook("UserPromptSubmit", context_inject_hook)  # 【s04 新增】以下 5 行是钩子注册表,决定"什么事件上挂了什么行为"
register_hook("PreToolUse", permission_hook)  # 权限钩子先注册:被拦截时后面的 log_hook 就不会执行(trigger_hooks 短路)
register_hook("PreToolUse", log_hook)  # 日志钩子后注册,只对通过权限检查的调用生效
register_hook("PostToolUse", large_output_hook)  # 工具执行完后检查输出体积
register_hook("Stop", summary_hook)  # 退出前打印统计


# -- Agent loop: same structure as s03, but no hard-coded check --
# s03: if not check_permission(block): ...
# s04: if trigger_hooks("PreToolUse", block): ...
# 【s04 核心改动】循环不再知道"权限"这回事,只知道"钩子";具体行为由注册表决定

def agent_loop(messages: list):
    while True:
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})  # 先写回模型回复

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:  # 模型不再调工具 => 准备结束
            force = trigger_hooks("Stop", messages)  # 【s04 新增】退出前触发 Stop 钩子,返回值可用于"续命"
            if force:  # 钩子返回了非空内容 => 不结束,把这段内容当作新指令继续跑
                messages.append({"role": "user", "content": force})
                continue  # 【s04 新增】回到循环顶部,再问一次模型
            return  # 钩子返回 None => 正常结束

        results = []
        for block in tool_calls:
            # s04 change: hook replaces hard-coded check_permission()
            blocked = trigger_hooks("PreToolUse", block)  # 【s04 核心改动】取代 s03 的 check_permission(block)
            if blocked:  # 非 None = 有钩子拦截
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": str(blocked)})  # 【与 s03 差异】拒绝内容从固定的 "Permission denied." 变成钩子返回的具体原因,模型能知道为什么被拒
                continue  # 跳过执行;但仍要回一条 tool_result,否则下一轮会因 tool_use_id 缺结果而报错

            handler = TOOL_HANDLERS.get(block.name)
            output = handler(**block.input) if handler else f"Unknown: {block.name}"  # 分发表派发

            trigger_hooks("PostToolUse", block, output)  # s04: post hook
            # 注意:s03 在这里有两行 print(工具名、输出前 200 字符),s04 都删掉了——
            # 终端回显已经下放给 log_hook / large_output_hook 等钩子,循环本身保持纯净

            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})

        messages.append({"role": "user", "content": results})  # 结果回喂,进入下一轮


if __name__ == "__main__":
    print("s04: Hooks - extension logic on hooks, loop stays clean")  # 【s04 改动】标题点明主旨:扩展靠钩子,循环保持干净
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []  # 会话级历史
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s04 >> \001\033[0m\002")  # 提示符改为 s04
        except (EOFError, KeyboardInterrupt):
            break  # Ctrl+D / Ctrl+C 退出
        if not query.strip():
            continue
        if query.strip().lower() in ("q", "exit"):
            break
        trigger_hooks("UserPromptSubmit", query)  # 【s04 新增】用户输入一进来就先过钩子(注入上下文/记录/审计都在这一步)
        history.append({"role": "user", "content": query})  # 再写入历史
        agent_loop(history)  # 进入带钩子的 Agent 循环
        for block in history[-1]["content"]:  # 打印模型最终回复的文本块
            if getattr(block, "type", None) == "text":
                print(block.text)
        print()  # 空行分隔
