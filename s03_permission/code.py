#!/usr/bin/env python3
"""
s03_permission.py - Permission System

Three gates inserted before tool execution:

    Gate 1: Hard deny list (rm -rf /, sudo, ...)
    Gate 2: Rule matching (write outside workspace? destructive cmd?)
    Gate 3: User approval (pause and wait for confirmation)

    +----------+      +-------+      +--------------+      +---------------+
    |   User   | ---> |  LLM  | ---> | Permission   | ---> | Tool Dispatch |
    |  prompt  |      |       |      | 1. deny list |      | execute       |
    +----------+      +---+---+      | 2. rules     |      +-------+-------+
                          ^          | 3. approval  |              |
                          |          +------+-------+              |
                          |                 | deny                 |
                          |                 v                      v
                          |          +-------------------------------+
                          +----------+ tool_result: denied or output |
                                     +-------------------------------+

Only one line added to the agent loop:

    if not check_permission(block):
        continue

Builds on s02 (multi-tool). Usage:

    python s03_permission/code.py
    Needs: pip install anthropic python-dotenv + ANTHROPIC_API_KEY in .env

中文说明(与 s02 的差异总览):
    1. 新增 import re,用于把"危险命令"从简单的子串匹配升级成正则匹配
    2. 三道闸门(新增,核心内容):
       Gate 1 check_deny_list      —— 绝对禁止清单,命中直接拦死,没有商量余地
       Gate 2 check_rules          —— 上下文规则(写出工作区?删文件命令?),命中就要问人
       Gate 3 ask_user             —— 交互式审批,用户输入 y 才放行
       check_permission 把三道闸门串成流水线
    3. run_bash 里的 dangerous 黑名单被"搬走"到 Gate 1(s02 是函数内硬编码,s03 是独立闸门)
    4. safe_path 被删除:越界检查从"硬报错"改成 Gate 2 的"可审批"规则
       => 这是行为上的重要变化:s02 越界必失败,s03 越界时用户可以手动放行
    5. SYSTEM 提示词新增"不要自己请求批准,该调就调,由 harness 决定放行或拒绝"
       => 权限判断权从模型手里收回到程序手里
    6. agent_loop 骨架不变,只在执行前插入 check_permission;
       被拒绝时仍然要回一条 tool_result,否则下一轮请求会因 tool_use_id 无对应结果而报错
"""

import os           # 读取环境变量、判断操作系统
import re           # 【s03 新增】用正则表达式识别"破坏性命令",比子串匹配更精确
import subprocess   # 执行 shell 命令
from pathlib import Path  # 路径处理与越界判断

try:
    import readline  # 交互式输入的行编辑能力
    readline.parse_and_bind('set bind-tty-special-chars off')  # 修复 UTF-8 退格问题
    readline.parse_and_bind('set input-meta on')               # 允许输入非 ASCII 字符
    readline.parse_and_bind('set output-meta on')              # 允许输出非 ASCII 字符
    readline.parse_and_bind('set convert-meta off')            # 关闭 meta 转换,避免中文乱码
except ImportError:
    pass  # Windows 无 readline 时跳过

from anthropic import Anthropic  # Anthropic SDK 客户端
from dotenv import load_dotenv   # 读取 .env

load_dotenv(override=True)  # 加载 .env 并覆盖已有同名变量
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)  # 用自定义网关时清掉 AUTH_TOKEN,避免与 API_KEY 冲突

WORKDIR = Path.cwd()  # 启动时固定的工作目录,所有工具与权限规则共用
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))  # 创建客户端
MODEL = os.environ["MODEL_ID"]  # 模型 ID 来自环境变量

ENVIRONMENT_PROMPT = (  # 声明 shell 环境,避免模型用错语法
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)

SYSTEM = (  # 系统提示词
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use tools to solve tasks. Do not ask for approval yourself. "  # 【s03 新增】别在对话里问"要不要执行",直接发起工具调用
    "For destructive operations, still request the tool call; "   # 【s03 新增】危险操作也照常发起调用
    "the harness will approve or deny before execution."          # 【s03 新增】由外围程序(harness)负责放行/拒绝 => 权限从模型交回程序
)


# -- From s02: tool implementations --
# 注意:s03 把 s02 的 safe_path() 删掉了,越界检查下沉到 Gate 2 的 PERMISSION_RULES
# 所以这里的 (WORKDIR / path).resolve() 只是"规范化路径",不再在这里硬性抛错

def run_bash(command: str) -> str:
    """执行 shell 命令。相比 s02:函数内的 dangerous 黑名单已被移到 Gate 1(DENY_LIST)。"""
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, errors="replace", timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"  # 截断防上下文爆炸;无输出给占位
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"  # 【与 s02 差异】少了 FileNotFoundError/OSError 分支,只保留超时处理
        # 说明:危险命令的拦截已在进入本函数之前由 check_permission 完成,这里不再重复做安全检查


def run_read(path: str, limit: int | None = None) -> str:
    """读文件,可选只读前 limit 行。"""
    try:
        lines = (WORKDIR / path).resolve().read_text(encoding="utf-8").splitlines()  # 【与 s02 差异】s02 调 safe_path(path),s03 直接拼路径并 resolve()
        if limit and limit < len(lines):  # 需要截断时才截断
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]  # 附剩余行数提示
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"  # 异常转文本返回,不中断循环


def run_write(path: str, content: str) -> str:
    """整文件覆盖写入,父目录自动创建。"""
    try:
        file_path = (WORKDIR / path).resolve()  # 【与 s02 差异】不再走 safe_path 校验
        file_path.parent.mkdir(parents=True, exist_ok=True)  # 递归建父目录,已存在不报错
        file_path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    """把文件里第一处 old_text 替换成 new_text。"""
    try:
        file_path = (WORKDIR / path).resolve()  # 同上:校验交给 Gate 2
        text = file_path.read_text(encoding="utf-8")
        if old_text not in text:
            return f"Error: text not found in {path}"  # 找不到就明确报错,避免静默无效改动
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")  # 只替换第一次出现
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


def run_glob(pattern: str) -> str:
    """按 glob 模式查找文件,** 递归匹配。"""
    import glob as g  # 局部导入,避免与工具名 "glob" 混淆
    try:
        matches = sorted({
            match for match in g.glob(
                pattern, root_dir=WORKDIR, recursive=True)  # 基准目录锁在工作区,recursive 让 ** 生效
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)  # 过滤越界匹配(如指向外部的符号链接)
        })
        shown = matches[:200]  # 最多展示 200 条
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")  # 引导模型缩小范围
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as e:
        return f"Error: {e}"


# -- From s02 (unchanged): tool definitions and dispatch --
# 工具声明与分发表和 s02 完全一致,s03 没有新增任何工具

TOOLS = [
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

TOOL_HANDLERS = {  # 工具名 -> 处理函数
    "bash": run_bash, "read_file": run_read, "write_file": run_write,
    "edit_file": run_edit, "glob": run_glob,
}


# -- New in s03: three-gate permission pipeline --
# 以下全部是 s03 的新增内容:闸门 1 / 闸门 2 / 闸门 3 + 串联的 check_permission

# Gate 1: Hard deny list - always forbidden
DENY_LIST = ["rm -rf /", "sudo", "shutdown", "reboot", "mkfs", "dd if=", "> /dev/sda"]  # 【s03 新增】绝对禁止清单;相比 s02 的 dangerous 列表,多了 mkfs/dd if=,并把 "> /dev/" 收窄为 "> /dev/sda"

def check_deny_list(command: str) -> str | None:
    """闸门 1:命中禁止清单就返回拒绝原因,否则返回 None 表示放行。"""
    for pattern in DENY_LIST:
        if pattern in command:  # 简单的子串包含判断:命中即死,不给用户审批机会
            return f"Blocked: '{pattern}' is on the deny list"
    return None  # None = 这一关通过


# Gate 2: Rule matching - context-dependent checks
DESTRUCTIVE_COMMAND_WORD = re.compile(  # 【s03 新增】危险命令词的正则
    r"(?i)(?:^|[;&|()\n])\s*(?:rm|del)(?=\s|$|[;&|()])"
    # (?i)            忽略大小写
    # (?:^|[;&|()\n]) rm/del 必须出现在行首,或 ; & | ( ) 换行 之后 => 避免 "confirm"、"alarm" 这类单词误判
    # \s*             允许前面有空格
    # (?:rm|del)      危险动词:Unix 的 rm 与 Windows 的 del
    # (?=\s|$|[;&|()])后面必须是空白/结尾/分隔符 => 保证是完整命令词
)


def contains_destructive_command(command: str) -> bool:
    return bool(DESTRUCTIVE_COMMAND_WORD.search(command))  # search 找任意位置的一处匹配,转成布尔值


PERMISSION_RULES = [  # 【s03 新增】闸门 2 的规则表:满足条件就弹审批,而不是直接拒绝
    {"tools": ["read_file", "write_file", "edit_file"],
     "check": lambda args: not (WORKDIR / args.get("path", "")).resolve().is_relative_to(WORKDIR),
     # 路径 resolve 后不在工作区内 => 视为越界;注意 read_file 也在内,读外部文件同样要审批
     "message": "Writing outside workspace"},  # 提示语沿用 "Writing",即使触发者是 read_file
    {"tools": ["bash"],
     "check": lambda args: contains_destructive_command(args.get("command", "")) or
     any(kw in args.get("command", "") for kw in ["rm ", "> /etc/", "chmod 777"]),
     # 两种命中方式:正则识别 rm/del 命令,或包含 "rm "、"> /etc/"、"chmod 777" 等关键字
     # 注意 "rm " 这条子串判断会误伤 "perform " 之类的词,属于教学用的粗糙实现
     "message": "Potentially destructive command"},
]

def check_rules(tool_name: str, args: dict) -> str | None:
    """闸门 2:遍历规则表,命中第一条就返回原因,否则返回 None。"""
    for rule in PERMISSION_RULES:
        if tool_name in rule["tools"] and rule["check"](args):  # 先按工具名过滤,再执行该规则的判定函数
            return rule["message"]
    return None


# Gate 3: User approval - wait for confirmation after rule match
def ask_user(tool_name: str, args: dict, reason: str) -> str:
    """闸门 3:把决定权交给真人,默认拒绝(直接回车 = N)。"""
    print(f"\n\033[33m[permission] {reason}\033[0m")  # 黄色显示触发原因
    print(f"   Tool: {tool_name}({args})")  # 展示完整调用参数,方便判断
    choice = input("   Allow? [y/N] ").strip().lower()  # 阻塞等待用户输入
    return "allow" if choice in ("y", "yes") else "deny"  # 只有明确输入 y/yes 才放行,空回车即拒绝(fail-closed)


# Pipeline: all three gates chained
def check_permission(block) -> bool:
    """把三道闸门串起来:False 表示拒绝执行,True 表示允许执行。"""
    if block.name == "bash":  # 闸门 1 只对 bash 生效(文件工具走规则表)
        reason = check_deny_list(block.input.get("command", ""))  # .get 兜底,防止模型漏传参数
        if reason:
            print(f"\n\033[31m[blocked] {reason}\033[0m")  # 红色打印拦截原因
            return False  # 直接拒绝,连审批都不给
    reason = check_rules(block.name, block.input)  # 闸门 2:所有工具都过一遍规则表
    if reason:
        decision = ask_user(block.name, block.input, reason)  # 闸门 3:命中规则才问人
        if decision == "deny":
            return False  # 用户拒绝
    return True  # 三关全过


# -- Agent loop: same as s02, with check_permission() inserted --

def agent_loop(messages: list):
    """与 s02 完全相同的循环,唯一区别是执行工具前多了一道 check_permission。"""
    while True:
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})  # 先写回模型回复

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:  # 没有工具调用 => 模型已给出最终回答
            return

        results = []
        for block in tool_calls:
            print(f"\033[36m> {block.name}\033[0m")  # 【小改动】颜色从 s02 的黄色 33 改成青色 36,与审批提示区分开

            # s03 change: run through permission pipeline before executing
            if not check_permission(block):  # 【s03 核心改动】执行前先过三道闸门
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": "Permission denied."})  # 被拒绝也必须回一条 tool_result
                # 原因:每个 tool_use 都必须有对应的 tool_result,否则下一轮请求会因 id 不匹配而报错;
                # 同时把"被拒绝"这个事实告诉模型,它才能换一条更安全的路径重试
                continue  # 跳过实际执行

            handler = TOOL_HANDLERS.get(block.name)
            output = handler(**block.input) if handler else f"Unknown: {block.name}"  # 分发表派发,与 s02 相同
            print(str(output)[:200])
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})

        messages.append({"role": "user", "content": results})  # 结果回喂,进入下一轮


if __name__ == "__main__":
    print("s03: Permission")  # 【s03 改动】标题
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []  # 会话级对话历史
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s03 >> \001\033[0m\002")  # 提示符改为 s03
        except (EOFError, KeyboardInterrupt):
            break  # Ctrl+D / Ctrl+C 退出
        if not query.strip():
            continue
        if query.strip().lower() in ("q", "exit"):
            break
        history.append({"role": "user", "content": query})
        agent_loop(history)  # 进入带权限闸门的 Agent 循环
        for block in history[-1]["content"]:  # 打印模型最终回复的文本块
            if getattr(block, "type", None) == "text":
                print(block.text)
        print()  # 空行分隔
