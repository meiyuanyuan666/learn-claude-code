#!/usr/bin/env python3
"""
s02_tool_use.py - Tools

The agent loop from s01 does not change. This lesson adds four tools
and a dispatch map:

    +----------+      +-------+      +--------------------------+
    |   User   | ---> |  LLM  | ---> | Tool Dispatch            |
    |  prompt  |      |       |      | bash       -> run_bash   |
    +----------+      +---+---+      | read_file  -> run_read   |
                          ^          | write_file -> run_write  |
                          |          | edit_file  -> run_edit   |
                          +----------+ glob       -> run_glob   |
                          tool_result+--------------------------+

  + run_read / run_write / run_edit / run_glob
  + TOOL_HANDLERS instead of a hard-coded run_bash call
  + safe_path to keep file tools inside the workspace

Key insight: the loop stays the same; only tool registration and dispatch grow.

中文说明(与 s01 的差异总览):
    1. 新增 pathlib.Path,把"工作目录"固化成 WORKDIR 常量,供 bash 与所有文件工具共用
    2. 新增 4 个文件类工具:safe_path / run_read / run_write / run_edit / run_glob
    3. TOOLS 从 1 个工具扩展为 5 个工具(bash + 4 个文件工具)
    4. 新增 TOOL_HANDLERS 分发表,取代 s01 里写死的 run_bash 调用
    5. agent_loop 循环结构完全不变,只有"派发"那一行变了
    6. safe_path 用 resolve()+is_relative_to 把文件操作限制在工作区内(安全边界)
"""

import os           # 读取环境变量、判断操作系统
import subprocess   # 用子进程执行 shell 命令
from pathlib import Path  # 【s02 新增】用 Path 统一处理路径,并提供 resolve/is_relative_to 做安全校验

try:
    import readline  # 交互式输入的行编辑能力(方向键、历史、中文输入)
    readline.parse_and_bind('set bind-tty-special-chars off')  # 关闭特殊字符绑定,修复 UTF-8 退格问题
    readline.parse_and_bind('set input-meta on')               # 允许输入非 ASCII 字符
    readline.parse_and_bind('set output-meta on')              # 允许输出非 ASCII 字符
    readline.parse_and_bind('set convert-meta off')            # 关闭 meta 转换,避免中文乱码
except ImportError:
    pass  # Windows 无 readline 模块时跳过,不影响主流程

from anthropic import Anthropic  # Anthropic SDK 客户端
from dotenv import load_dotenv   # 读取 .env 环境变量

load_dotenv(override=True)  # 加载 .env 并覆盖已有同名变量
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)  # 用自定义网关时清掉 AUTH_TOKEN,避免与 API_KEY 冲突

WORKDIR = Path.cwd()  # 【s02 新增】启动时固定工作目录;s01 是每次调用 os.getcwd(),现在统一成一个常量供所有工具复用
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))  # 创建客户端,未配置 base_url 时走官方地址
MODEL = os.environ["MODEL_ID"]  # 模型 ID 由环境变量提供,缺失会立刻报 KeyError

ENVIRONMENT_PROMPT = (  # 告诉模型当前 shell 环境,避免用错命令语法
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    # 【s02 改动】相比 s01 多了一句 "prefer dedicated file tools for file operations",
    # 因为现在有了 read_file/write_file/edit_file,不再需要用 cmd 的 type/echo 之类的命令读文件
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)

SYSTEM = (  # 系统提示词:身份 + 工作目录 + 环境 + 行为要求
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "  # WORKDIR 是 Path 对象,f-string 会自动转成字符串(效果等同 s01 的 os.getcwd())
    "Use tools to solve tasks. Act, don't explain."  # 【s02 改动】s01 写的是 "Use bash",现在工具不止 bash,所以改成泛指的 "Use tools"
)


# -- From s01 (unchanged) --
# 这一段与 s01 完全一致,唯一区别是 cwd 由 os.getcwd() 换成常量 WORKDIR
def run_bash(command: str) -> str:
    """执行 shell 命令,把 stdout/stderr 合并后返回给模型。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]  # 高危命令片段黑名单
    if any(d in command for d in dangerous):  # 命中任一危险片段就拦截
        return "Error: Dangerous command blocked"  # 以文本返回错误,模型看到后会自己换策略
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,  # shell=True 交给系统 shell 解析;cwd 用固定的 WORKDIR
                           capture_output=True, text=True, errors="replace",
                           timeout=120)  # 捕获输出、文本模式、编码错误替换、最长 120 秒
        out = (r.stdout + r.stderr).strip()  # 合并标准输出和标准错误
        return out[:50000] if out else "(no output)"  # 超过 5 万字符截断;无输出给占位提示
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"  # 超时转换为文本错误
    except (FileNotFoundError, OSError) as e:
        return f"Error: {e}"  # 其他异常同样转文本,保证循环不被打断


# -- New in s02: four tools --
# 以下 5 个函数是 s02 的核心新增:1 个路径安全守卫 + 4 个文件工具

def safe_path(p: str) -> Path:
    """把模型给的相对路径解析成绝对路径,并确保它没有跳出工作区。"""
    path = (WORKDIR / p).resolve()  # WORKDIR / p 拼出目标路径;resolve() 展开 .. 和符号链接,得到真实绝对路径
    if not path.is_relative_to(WORKDIR):  # 真实路径不在工作区下 => 说明用了 ../ 之类的方式越界
        raise ValueError(f"Path escapes workspace: {p}")  # 直接抛异常,由上层工具函数捕获成文本错误
    return path  # 校验通过才返回,所有文件工具都必须先过这一关


def run_read(path: str, limit: int | None = None) -> str:
    """读取文件内容,可选只读前 limit 行(避免大文件撑爆上下文)。"""
    try:
        lines = safe_path(path).read_text(encoding="utf-8").splitlines()  # 先过安全校验,再按 UTF-8 读全文并按行切分
        if limit and limit < len(lines):  # 传了 limit 且确实比总行数小时才截断
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]  # 结尾附上剩余行数提示,让模型知道没读完
        return "\n".join(lines)  # 重新拼成一段文本返回
    except Exception as e:
        return f"Error: {e}"  # 文件不存在/越界/编码错误统一转成文本,不抛出中断循环


def run_write(path: str, content: str) -> str:
    """整文件写入(覆盖),父目录不存在时自动创建。"""
    try:
        file_path = safe_path(path)  # 先做安全校验
        file_path.parent.mkdir(parents=True, exist_ok=True)  # 自动建父目录,parents=True 递归创建、exist_ok 已存在不报错
        file_path.write_text(content, encoding="utf-8")  # 以 UTF-8 覆盖写入
        return f"Wrote {len(content)} bytes to {path}"  # 回给模型写入结果,len 按字符数(非字节数)计
    except Exception as e:
        return f"Error: {e}"  # 失败转文本返回


def run_edit(path: str, old_text: str, new_text: str) -> str:
    """精确替换:把文件里第一处 old_text 换成 new_text。"""
    try:
        file_path = safe_path(path)  # 安全校验
        text = file_path.read_text(encoding="utf-8")  # 先读出全文
        if old_text not in text:  # 找不到目标文本
            return f"Error: text not found in {path}"  # 返回明确错误,避免静默无效改动
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")  # 第三个参数 1 = 只替换第一次出现,防止误改多处
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


def run_glob(pattern: str) -> str:
    """按 glob 模式查找文件,** 表示递归匹配。"""
    import glob as g  # 局部导入:避免与下方 TOOLS 里的 "glob" 工具名字符串混淆,也减少全局命名污染
    try:
        matches = sorted({
            match for match in g.glob(
                pattern, root_dir=WORKDIR, recursive=True)  # root_dir 把匹配基准锁在工作区;recursive=True 让 ** 生效
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)  # 二次校验:过滤掉 resolve 后越界的匹配项(例如指向外部的符号链接)
        })  # 用 set 去重,sorted 让输出稳定可复现(否则模型每次看到顺序都不同)
        shown = matches[:200]  # 最多展示 200 条,防止结果过长
        if len(matches) > 200:  # 超过上限时追加提示
            shown.append("... (more matches omitted; narrow the pattern)")  # 引导模型缩小匹配范围而不是继续拉全量
        return "\n".join(shown) if shown else "(no matches)"  # 无匹配时给占位提示
    except Exception as e:
        return f"Error: {e}"


# -- New in s02: tool definitions (one tool in s01, five in s02) --

TOOLS = [  # 【s02 改动】s01 只有 bash 一个工具,这里扩到 5 个;格式与 s01 相同,只是条目变多
    {"name": "bash", "description": "Run a shell command.",  # 保留 s01 的万能兜底工具
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read file contents.",  # 读文件:limit 可选,用于只看前 N 行
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to a file.",  # 覆盖写文件:path 与 content 都必填
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exact text in a file once.",  # 精确替换一次;描述里写明 once,模型才知道只改第一处
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files matching a glob pattern; ** matches recursively.",  # 查文件:描述里点明 ** 递归语义
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}},
]

# -- New in s02: dispatch map (replaces s01's hard-coded run_bash call) --

TOOL_HANDLERS = {  # 【s02 新增】工具名 -> 处理函数 的分发表
    "bash": run_bash, "read_file": run_read, "write_file": run_write,
    "edit_file": run_edit, "glob": run_glob,  # key 必须与 TOOLS 里的 name 完全一致,否则模型调用时会查不到
}
# 好处:以后再加工具只要"写函数 + 加一条 TOOLS + 加一条这里",循环代码一行都不用动


# -- The agent loop keeps the same shape as s01; only dispatch changes --
# s01: output = run_bash(block.input["command"])
# s02: output = TOOL_HANDLERS[block.name](**block.input)

def agent_loop(messages: list):
    """与 s01 相同的循环:调模型 -> 执行工具 -> 回喂结果,直到模型不再请求工具。"""
    while True:  # 循环骨架与 s01 完全一致
        response = client.messages.create(  # 把完整历史发给模型
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,  # 挂上 5 个工具
        )
        messages.append({"role": "assistant", "content": response.content})  # 先把模型这一轮回复写回历史

        tool_calls = [
            block for block in response.content if block.type == "tool_use"  # 挑出所有工具调用块
        ]
        if not tool_calls:  # 没有工具调用 => 模型已给出最终回答
            return

        results = []  # 收集本轮所有工具的执行结果
        for block in tool_calls:  # 逐个处理工具调用
            print(f"\033[33m> {block.name}\033[0m")  # 【s02 改动】s01 打印的是 command 内容,现在打印工具名(不同工具的入参结构不一样)
            handler = TOOL_HANDLERS.get(block.name)  # 【s02 核心改动】按工具名在分发表里查处理函数,取代 s01 写死的 run_bash
            output = handler(**block.input) if handler else f"Unknown: {block.name}"  # **block.input 把模型给的 JSON 入参展开成关键字参数;查不到时返回 Unknown 而不是崩溃
            print(str(output)[:200])  # 终端只回显前 200 字符防刷屏;str() 兜底,防止 handler 返回非字符串
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})  # tool_use_id 必须对应发起调用的块 id

        messages.append({"role": "user", "content": results})  # 工具结果以 user 角色回喂,进入下一轮循环


if __name__ == "__main__":
    print("s02: Tool Use - four tools added to s01")  # 【s02 改动】标题变了
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []  # 整个会话共用的对话历史
    while True:  # 交互式输入循环,每行输入是一次独立任务
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s02 >> \001\033[0m\002")  # 提示符从 s01 改成 s02
        except (EOFError, KeyboardInterrupt):
            break  # Ctrl+D / Ctrl+C 干净退出
        if not query.strip():  # 空输入跳过
            continue
        if query.strip().lower() in ("q", "exit"):  # q / exit 退出
            break
        history.append({"role": "user", "content": query})  # 追加用户输入
        agent_loop(history)  # 进入 Agent 循环
        for block in history[-1]["content"]:  # 打印模型最终回复中的文本块
            # 注意:s01 这里先做了 isinstance(..., list) 判断,s02 省掉了——因为历史里的 content 一定是块列表,
            # 属于简化写法;若要更稳妥,可保留 s01 的类型判断
            if getattr(block, "type", None) == "text":  # 只打印 text 块,跳过 tool_use 等
                print(block.text)
        print()  # 空行分隔下一轮
