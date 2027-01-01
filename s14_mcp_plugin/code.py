#!/usr/bin/env python3
"""
s14: MCP Tools - discover external tools and add them to the agent loop.

Run:  python s14_mcp_plugin/code.py
Need: pip install anthropic python-dotenv + .env with ANTHROPIC_API_KEY

    connect_mcp("docs")
              |
              v
    +------------------+     tools/list     +------------------+
    | Agent Harness    | <----------------- | MCP server       |
    |                  |                    | docs             |
    | built-in tools   |     tools/call     |                  |
    | + MCP tools      | -----------------> | search           |
    +--------+---------+                    | get_version      |
             |                              +------------------+
             v
    +-----------------------------------------------+
    | bash | read | write | edit | glob | connect  |
    | mcp__docs__search | mcp__docs__get_version   |
    +-----------------------------------------------+

中文说明(与 s13 差异总览):
    1. s14 是一次"精简重写":s13 的团队层全部删除(Task 存储 .tasks、
       任务依赖/认领、task bound worktree、MessageBus、TeammateRuntime、
       spawn_teammate / request_plan / review_plan),1905 行回到 550 行,
       只保留"单 agent + 工具循环"主干
    2. 新增 MCP 插件机制:MCPClient 是进程内替身,模拟 tools/list(register)
       与 tools/call(call_tool),让 agent 运行时"发现"并调用外部工具
    3. 工具池从静态常量变成动态装配:assemble_tool_pool() 每轮重建
       tools/handlers,内置工具 + 已连接服务器的工具一起喂给模型,
       s13 的 TOOLS 常量因此消失
    4. MCP 工具名统一加前缀 mcp__{server}__{tool},装配前做字符规范化、
       64 字符长度检查、重名冲突检查,避免外部名字污染内置工具空间
    5. 权限来源变了:s13 用 check_permission(block, prompt_user);
       s14 改用主机侧白名单 MCP_HOST_POLICY,只有 allow 才放行,
       其余(含未知工具)一律 confirm,不采信服务器自报的 annotations
    6. 系统提示词从常量 SYSTEM 变成 assemble_system_prompt(),
       连上服务器后追加 "Connected MCP servers: ..." 一段
    7. 基础工具回退到 s04 版:run_bash/run_read/... 不再吃 cwd 参数,
       safe_path 与 run_agent_* 家族、全部任务工具一起消失
"""

# 【s14 改动】导入表大幅缩水:删掉 s13 为团队层服务的 fcntl(文件锁)、json、
# threading、select、secrets、dataclass、contextmanager 等;
# 新增 glob 模块,给 run_glob 的 root_dir + recursive 用法提供支持。
import glob
import os
import re
import subprocess
from pathlib import Path

try:
    import readline
    readline.parse_and_bind("set bind-tty-special-chars off")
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
# 【s14 改动】s13 这里是 PROMPT_SECTIONS 字典(identity/tools/tasks/teams/workspace
# 拼成 SYSTEM),因为要讲任务与团队规则;单 agent 版只留一个 "BASE_SYSTEM" 底稿,
# 并首次在提示词里提到 MCP:要求模型先 connect_mcp 再调外部工具。
# 运行时还会被 assemble_system_prompt() 追加已连接服务器列表。
BASE_SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use built-in and connected MCP "
    "tools to solve tasks. Call connect_mcp before using a server."
)


# -- From s04: base tools --

# 【s14 精简】这一整段是 s04 的原样翻版,相对 s13 的关键"回退":
#   - s13 有 safe_path(p, cwd) 统一做目录逃逸校验,并让每个工具都接受
#     cwd 参数(teammate 会被工作目录重定向到自己的 worktree);
#     s14 没有多 agent,于是把路径解析直接内联进各工具,只认 WORKDIR
#   - s13 的 run_agent_bash/read/write/edit/glob 五个包装(_agent_cwd 取当前
#     任务目录)整族删除,execute_tool 直接调 run_* 本体
#   - 坑:路径越界检查因此从"抛 ValueError"变成"tool_result 里报 Error",
#     校验点也从工具层挪到了 permission_hook(见下方 PreToolUse)

def run_bash(command: str) -> str:
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=WORKDIR,
            capture_output=True,
            text=True, errors="replace",
            timeout=120,
        )
        output = (result.stdout + result.stderr).strip()
        output = output[:50000] if output else "(no output)"
        if result.returncode:
            return f"Error: command exited with status {result.returncode}\n{output}"
        return output
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
    except OSError as exc:
        return f"Error: {type(exc).__name__}: {exc}"


def run_read(path: str, limit: int | None = None) -> str:
    # 【s14 改动】s13 是 safe_path(path, cwd).read_text(...),越界直接抛错;
    # 这里改成 (WORKDIR / path).resolve(),越界与否交给 permission_hook 判断。
    try:
        lines = (WORKDIR / path).resolve().read_text(encoding="utf-8").splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)
    except Exception as exc:
        return f"Error: {exc}"


def run_write(path: str, content: str) -> str:
    try:
        target = (WORKDIR / path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as exc:
        return f"Error: {exc}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        target = (WORKDIR / path).resolve()
        content = target.read_text(encoding="utf-8")
        count = content.count(old_text)
        if count != 1:
            return f"Error: Expected 1 occurrence, found {count}"
        target.write_text(content.replace(old_text, new_text), encoding="utf-8")
        return f"Edited {path}"
    except Exception as exc:
        return f"Error: {exc}"


def run_glob(pattern: str) -> str:
    # 【s14 改动】s13 用 Path.glob(不支持 ** 以外的 root_dir 语义,且不去重);
    # 这里改用 glob.glob(pattern, root_dir=WORKDIR, recursive=True),
    # 用 set 推导式去重,再用 is_relative_to 过滤逃出工作区的匹配。
    # 坑:空结果文案也从 "No files found" 变成了 "(no matches)"。
    try:
        matches = sorted({
            match
            for match in glob.glob(pattern, root_dir=WORKDIR, recursive=True)
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR.resolve())
        })
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as exc:
        return f"Error: {exc}"


BASE_TOOLS = [
    {"name": "bash", "description": "Run a shell command.",
     "input_schema": {"type": "object",
                      "properties": {"command": {"type": "string"}},
                      "required": ["command"]}},
    {"name": "read_file", "description": "Read file contents.",
     "input_schema": {"type": "object",
                      "properties": {"path": {"type": "string"},
                                     "limit": {"type": "integer"}},
                      "required": ["path"]}},
    {"name": "write_file", "description": "Write content to a file.",
     "input_schema": {"type": "object",
                      "properties": {"path": {"type": "string"},
                                     "content": {"type": "string"}},
                      "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exact text once.",
     "input_schema": {"type": "object",
                      "properties": {"path": {"type": "string"},
                                     "old_text": {"type": "string"},
                                     "new_text": {"type": "string"}},
                      "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files by glob pattern; ** matches recursively.",
     "input_schema": {"type": "object",
                      "properties": {"pattern": {"type": "string"}},
                      "required": ["pattern"]}},
]

BASE_HANDLERS = {
    "bash": run_bash,
    "read_file": run_read,
    "write_file": run_write,
    "edit_file": run_edit,
    "glob": run_glob,
}


# -- New in s14: MCP discovery and dispatch --

# 【s14 新增】本章主角。整段替换掉了 s13 的 "-- Task System --"、
# "-- Task-bound Worktrees --"、"# -- MessageBus and Team Protocols --"、
# "-- Teammate Runtime --" 四大块(约 1300 行),换成约 200 行的
# MCP 客户端 + 工具池装配逻辑。
# 设计要点:工具是"被发现"的,不是写死的 —— 连接服务器前模型根本看不到这些工具,
# 连上之后下一轮请求的 tools 数组里才会出现 mcp__xxx__yyy。


class MCPClient:
    """Small in-process stand-in for MCP tools/list and tools/call."""

    # 【s14 新增】每个客户端代表一个 MCP 服务器:tools 存 tools/list 的结果,
    # _handlers 存 tools/call 的分发表。注意两者必须同源注册,否则会出现
    # "模型看得见却调不动"的半可用工具。

    def __init__(self, name: str):
        self.name = name
        self.tools: list[dict] = []
        self._handlers: dict[str, callable] = {}

    def register(self, tool_defs: list[dict], handlers: dict[str, callable]):
        # 【s14 新增】模拟 tools/list 的落地动作,并做三道自检:
        # 名字非空、单服务器内不重名、每个工具都有对应 handler。
        # 坑:校验放在"注册时"而不是"调用时",坏数据会在连接阶段就炸掉,
        # 而不是等到模型真的调用才报 MCP error。
        names = [tool.get("name") for tool in tool_defs]
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError("Every MCP tool needs a non-empty name")
        if len(set(names)) != len(names):
            raise ValueError(f"Duplicate MCP tool name on server {self.name!r}")
        missing = [name for name in names if name not in handlers]
        if missing:
            raise ValueError(f"Missing MCP handlers: {', '.join(missing)}")
        self.tools = list(tool_defs)
        self._handlers = dict(handlers)

    def call_tool(self, tool_name: str, args: dict) -> str:
        # 【s14 新增】模拟 tools/call:未知工具、handler 抛异常都转成
        # 字符串错误返回,不让异常穿透到 agent_loop(否则整轮对话崩掉)。
        handler = self._handlers.get(tool_name)
        if not handler:
            return f"MCP error: unknown tool '{tool_name}'"
        try:
            return str(handler(**args))
        except Exception as exc:
            return f"MCP error: {type(exc).__name__}: {exc}"


# 【s14 新增】全局注册表:mcp_clients 存已连接服务器(进程级,不落盘,
# 对应 s13 里 task_store 那套"跨线程/跨进程共享"的需求在这里完全不存在);
# mcp_tool_policies 由 assemble_tool_pool 每轮重算,prefix -> allow/confirm,
# 供 permission_hook 查表用。
mcp_clients: dict[str, MCPClient] = {}
mcp_tool_policies: dict[str, str] = {}
_DISALLOWED_CHARS = re.compile(r"[^a-zA-Z0-9_-]")

# Authorization comes from host configuration, never server descriptions.
# 【s14 新增】主机侧授权表:key 是 (服务器, 原始工具名)。
# 这是本章的安全主线 —— 服务器在 tools/list 里自报的 annotations
# (readOnlyHint / destructiveHint)只是提示,不能被当作授权依据,
# 否则恶意服务器只要自称只读就能绕过人工确认。
MCP_HOST_POLICY = {
    ("docs", "search"): "allow",
    ("docs", "get_version"): "allow",
    ("deploy", "status"): "allow",
    ("deploy", "trigger"): "confirm",
}


def normalize_mcp_name(name: str) -> str:
    """Replace characters outside the model tool-name alphabet."""

    # 【s14 新增】模型侧工具名只允许 [a-zA-Z0-9_-],服务器原始名字可能带
    # 空格、点、斜杠等,必须先归一化;归一化后变成空串直接拒绝,
    # 否则会造出 mcp__docs__ 这种无意义名字。
    normalized = _DISALLOWED_CHARS.sub("_", name)
    if not normalized:
        raise ValueError("MCP names cannot normalize to an empty string")
    return normalized


def _mock_server_docs() -> MCPClient:
    # 【s14 新增】内置的假 docs 服务器,替代真实 MCP 传输层,
    # 让本章不依赖 stdio/HTTP 也能跑通"发现 -> 调用"全链路。
    server = MCPClient("docs")
    server.register(
        tool_defs=[
            {
                "name": "search",
                "description": "Search the documentation.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "get_version",
                "description": "Get the documentation API version.",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            },
        ],
        handlers={
            "search": lambda query: f"[docs] Found 3 results for '{query}'",
            "get_version": lambda: "[docs] API v2.1.0",
        },
    )
    return server


def _mock_server_deploy() -> MCPClient:
    # 【s14 新增】第二个假服务器,故意放一个 destructiveHint 的 trigger,
    # 用来验证"服务器自报危险"和"主机白名单"是两回事:
    # trigger 在 MCP_HOST_POLICY 里是 confirm,必须经过人工确认。
    server = MCPClient("deploy")
    server.register(
        tool_defs=[
            {
                "name": "trigger",
                "description": "Trigger a deployment.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"service": {"type": "string"}},
                    "required": ["service"],
                },
                "annotations": {"destructiveHint": True},
            },
            {
                "name": "status",
                "description": "Check deployment status.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"service": {"type": "string"}},
                    "required": ["service"],
                },
                "annotations": {"readOnlyHint": True},
            },
        ],
        handlers={
            "trigger": lambda service: f"[deploy] Triggered: {service}",
            "status": lambda service: f"[deploy] {service}: running (v1.4.2)",
        },
    )
    return server


MOCK_SERVERS = {
    "docs": _mock_server_docs,
    "deploy": _mock_server_deploy,
}


def connect_mcp(name: str) -> str:
    # 【s14 新增】连接 = 登记客户端 + 返回发现到的工具清单。
    # 幂等:重复连接直接返回提示,s13 里对应位置是 spawn/claim 那一套状态机。
    # 坑:这里只写内存,进程退出即失效,没有 s13 的落盘恢复能力。
    if name in mcp_clients:
        return f"MCP server '{name}' already connected"
    factory = MOCK_SERVERS.get(name)
    if not factory:
        return f"Unknown server '{name}'. Available: {', '.join(MOCK_SERVERS)}"
    server = factory()
    mcp_clients[name] = server
    names = ", ".join(tool["name"] for tool in server.tools)
    print(f"  [mcp] connected: {name} -> {names}")
    return (
        f"Connected to MCP server '{name}'. "
        f"Discovered {len(server.tools)} tools: {names}"
    )


def run_connect_mcp(name: str) -> str:
    # 【s14 新增】薄包装:让 connect_mcp 能放进 handler 表(**kwargs 调用约定)。
    return connect_mcp(name)


# 【s14 新增】连服务器本身也做成一个工具,模型自己决定何时"装插件"。
# enum 限死可选服务器名,相当于把 MOCK_SERVERS 的白名单也提前告诉模型。
CONNECT_TOOL = {
    "name": "connect_mcp",
    "description": "Connect to an MCP server and discover its tools.",
    "input_schema": {
        "type": "object",
        "properties": {"name": {"type": "string", "enum": ["docs", "deploy"]}},
        "required": ["name"],
    },
}

# 【s14 新增】内置工具 = 5 个基础工具 + connect_mcp。s13 的 TOOLS/TOOL_HANDLERS
# 常量是"全量写死"(含任务/团队/工作树工具),这里只是"底座",
# MCP 工具会在 assemble_tool_pool 里叠加进来。
BUILTIN_TOOLS = [*BASE_TOOLS, CONNECT_TOOL]
BUILTIN_HANDLERS = {**BASE_HANDLERS, "connect_mcp": run_connect_mcp}


def make_mcp_handler(client: MCPClient, tool: str):
    """Bind client and tool in a closure so tool input cannot replace them."""

    # 【s14 新增】用闭包把 client / tool 固定住,模型传入的 kwargs 只能当参数。
    # 坑:如果直接把 server_name/tool_name 放进 schema 让模型填,
    # 就等于让模型自己指定要调哪个服务器的哪个工具,可以绕开前缀与授权表。
    return lambda **kwargs: client.call_tool(tool, kwargs)


def assemble_tool_pool() -> tuple[list[dict], dict[str, callable]]:
    """Combine built-in tools with every connected server tool."""

    # 【s14 新增】动态工具池:每轮请求前重建一次(内置 + 每个已连接服务器)。
    # 相对 s13 的固定 TOOLS,这里多了三段"防腐"处理:
    #   1. 名字规范化后加前缀 mcp__server__tool,与内置工具命名空间隔离
    #   2. 前缀总长 > 64 直接报错(部分模型 API 对 tool name 有长度上限)
    #   3. origins 表记录每个名字的来源,规范化后撞名立刻报错而不是静默覆盖
    # 顺带把 inputSchema 校验一遍,并算出每个工具的授权策略(未知 => confirm)。
    global mcp_tool_policies
    tools = list(BUILTIN_TOOLS)
    handlers = dict(BUILTIN_HANDLERS)
    policies: dict[str, str] = {}
    origins = {
        tool["name"]: f"built-in tool {tool['name']!r}"
        for tool in tools
    }

    for server_name, server in mcp_clients.items():
        safe_server = normalize_mcp_name(server_name)
        for tool_def in server.tools:
            raw_name = tool_def["name"]
            safe_tool = normalize_mcp_name(raw_name)
            prefixed = f"mcp__{safe_server}__{safe_tool}"
            if len(prefixed) > 64:
                raise ValueError(f"MCP tool name is longer than 64 characters: {prefixed}")
            origin = f"MCP tool {server_name!r}/{raw_name!r}"
            if prefixed in origins:
                raise ValueError(
                    "MCP tool name collision after normalization: "
                    f"{prefixed!r} maps both {origins[prefixed]} and {origin}"
                )
            schema = tool_def.get("inputSchema", {})
            if not isinstance(schema, dict) or schema.get("type", "object") != "object":
                raise ValueError(f"Invalid input schema for {origin}")
            origins[prefixed] = origin
            tools.append({
                "name": prefixed,
                "description": tool_def.get("description", ""),
                "input_schema": schema,
            })
            handlers[prefixed] = make_mcp_handler(server, raw_name)
            policies[prefixed] = MCP_HOST_POLICY.get(
                (server_name, raw_name), "confirm"
            )

    mcp_tool_policies = policies
    return tools, handlers


def assemble_system_prompt() -> str:
    # 【s14 新增】提示词也动态拼:没连服务器时就是 BASE_SYSTEM,
    # 连上之后追加一行服务器清单,让模型知道"现在多了哪些外部能力"。
    # 对应 s13 的 SYSTEM 常量(那份是任务/团队规则,这里换成了能力清单)。
    if not mcp_clients:
        return BASE_SYSTEM
    return BASE_SYSTEM + "\n\nConnected MCP servers: " + ", ".join(mcp_clients)


# -- From s04: hooks and permission checks --

# 【s14 改动】钩子框架原样保留(HOOKS / register_hook / trigger_hooks),
# 但相对 s13 有两处收缩:
#   1. trigger_hooks 去掉了 skip_permission 参数 —— 那是给 teammate 线程
#      "静默跳过人工确认"用的,单 agent 版没有这个需求
#   2. check_permission(block, prompt_user) 与 permission_hook 的两层结构
#      合并回一个 permission_hook,并新增 mcp__ 分支走主机白名单
HOOKS = {"UserPromptSubmit": [], "PreToolUse": [], "PostToolUse": [], "Stop": []}
DENY_LIST = ["rm -rf /", "sudo", "shutdown", "reboot", "mkfs", "dd if="]
DESTRUCTIVE_COMMAND_WORD = re.compile(
    r"(?i)(?:^|[;&|()\n])\s*(?:rm|del)(?=\s|$|[;&|()])"
)
DESTRUCTIVE = ["rm ", "> /etc/", "chmod 777"]


def contains_destructive_command(command: str) -> bool:
    return bool(DESTRUCTIVE_COMMAND_WORD.search(command))


def register_hook(event: str, callback):
    HOOKS[event].append(callback)


def trigger_hooks(event: str, *args):
    for callback in HOOKS[event]:
        result = callback(*args)
        if result is not None:
            return result
    return None


def permission_hook(block):
    # 【s14 改动】s13 是 permission_hook -> check_permission(block, prompt_user)
    # 两层,因为 teammate 线程要"不弹窗只报错";这里单 agent 合并成一层。
    # bash 与文件越界两段逻辑与上一章相同,下面的 mcp__ 分支是新增的。
    if block.name == "bash":
        command = block.input.get("command", "")
        for pattern in DENY_LIST:
            if pattern in command:
                return f"Permission denied by deny list: {pattern}"
        if contains_destructive_command(command) or any(
            keyword in command for keyword in DESTRUCTIVE
        ):
            print(f"\n[permission] {block.name}({block.input})")
            if input("Allow? [y/N] ").strip().lower() not in {"y", "yes"}:
                return "Permission denied by user"

    if block.name in {"read_file", "write_file", "edit_file"}:
        raw_path = block.input.get("path", "")
        if not (WORKDIR / raw_path).resolve().is_relative_to(WORKDIR.resolve()):
            print(f"\n[permission] {block.name}({block.input})")
            if input("Allow? [y/N] ").strip().lower() not in {"y", "yes"}:
                return "Permission denied by user"

    # 【s14 新增】外部工具一律按主机策略表判定,查不到就默认 confirm(最保守)。
    # 坑:这里查的是带前缀的 block.name,而 mcp_tool_policies 是在
    # assemble_tool_pool 里算出来的 —— 如果某轮没装配过,表就是空的,
    # 结果会退化成"全部要人工确认",不会误放行。
    if block.name.startswith("mcp__"):
        policy = mcp_tool_policies.get(block.name, "confirm")
        if policy != "allow":
            print(f"\n[permission] External tool {block.name}({block.input})")
            if input("Allow? [y/N] ").strip().lower() not in {"y", "yes"}:
                return "Permission denied by user"
    return None


# 【s14 改动】log_hook / large_output_hook / context_hook / summary_hook
# 以及下面 5 行 register_hook 注册顺序与 s13 完全一致,此处不再重复注释。
def log_hook(block):
    preview = str(list(block.input.values())[:2])[:60]
    print(f"[hook] {block.name}({preview})")
    return None


def large_output_hook(block, output):
    if len(str(output)) > 100000:
        print(f"[hook] Large output from {block.name}: {len(str(output))} chars")
    return None


def context_hook(query: str):
    print(f"[hook] UserPromptSubmit: working in {WORKDIR}")
    return None


def summary_hook(messages: list):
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
    print(f"[hook] Stop: session used {tool_count} tool calls")
    return None


register_hook("UserPromptSubmit", context_hook)
register_hook("PreToolUse", permission_hook)
register_hook("PreToolUse", log_hook)
register_hook("PostToolUse", large_output_hook)
register_hook("Stop", summary_hook)


def execute_tool(block, handlers: dict[str, callable]) -> str:
    # 【s14 改动】签名多了 handlers 参数:s13 直接读全局 TOOL_HANDLERS,
    # 这里由 agent_loop 把"本轮装配出来的"分发表传进来。
    # 坑:handlers 必须和请求里的 tools 同源,否则会出现模型调了工具、
    # 本地却查不到 -> "Unknown tool"。所以两者都取自同一个 assemble_tool_pool() 返回值。
    blocked = trigger_hooks("PreToolUse", block)
    if blocked:
        return str(blocked)
    handler = handlers.get(block.name)
    if not handler:
        return f"Unknown tool: {block.name}"
    try:
        output = str(handler(**block.input))
    except Exception as exc:
        output = f"Error: {type(exc).__name__}: {exc}"
    trigger_hooks("PostToolUse", block, output)
    return output


# -- Agent loop with a dynamic tool pool --

def agent_loop(messages: list):
    while True:
        try:
            # 【s14 新增】每轮都重新装配工具池 + 系统提示词。
            # s13 这里是 tools=TOOLS / system=SYSTEM 两个固定值;
            # 这样模型"刚连上的服务器"在下一轮立刻可用,无需重启进程。
            # 坑:装配失败(重名/名字超长/schema 非法)会抛异常,
            # 被下面的 except 捕获成一条 assistant 文本,本轮直接结束。
            tools, handlers = assemble_tool_pool()
            response = client.messages.create(
                model=MODEL,
                system=assemble_system_prompt(),
                messages=messages,
                tools=tools,
                max_tokens=8000,
            )
        except Exception as exc:
            messages.append({
                "role": "assistant",
                "content": [{
                    "type": "text",
                    "text": f"[Error] {type(exc).__name__}: {exc}",
                }],
            })
            trigger_hooks("Stop", messages)
            return

        messages.append({"role": "assistant", "content": response.content})
        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            # 【s14 改动】s13 在这两处(异常退出 / 正常结束)前面都会调
            # release_completed_assignment("agent") 释放任务绑定目录,
            # 单 agent 没有任务绑定,这行随之删除;其余与上一章相同。
            trigger_hooks("Stop", messages)
            return

        results = []
        for block in tool_calls:
            print(f"> {block.name}")
            output = execute_tool(block, handlers)
            print(output[:300])
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })
        messages.append({"role": "user", "content": results})


if __name__ == "__main__":
    # 【s14 改动】主循环大幅回归 s04 形态:s13 用 wait_for_cli_event()
    # (select + 非阻塞读 stdin)在"用户输入"和"团队事件唤醒"之间二选一,
    # 还要打印 team events、判断 teammate 是否全部退出;
    # 这里没有后台线程和邮箱,直接阻塞 input() 即可,print_last_assistant_message
    # 也被内联到最后面的 for 循环里。
    print("s14: MCP tools")
    print("Enter a question, press Enter to send. Type q to quit.\n")
    history = []

    while True:
        try:
            query = input("s14 >> ")
        except (EOFError, KeyboardInterrupt):
            break
        if not query.strip():
            continue
        if query.strip().lower() in {"q", "exit"}:
            break
        trigger_hooks("UserPromptSubmit", query)
        history.append({"role": "user", "content": query})
        agent_loop(history)
        # 【s14 改动】s13 的 print_last_assistant_message(history) 展开成内联循环,
        # 兼容 SDK 对象块和 dict 块两种形态(见 s13 同名函数)。
        for block in history[-1].get("content", []):
            if getattr(block, "type", None) == "text":
                print(block.text)
            elif isinstance(block, dict) and block.get("type") == "text":
                print(block.get("text", ""))
        print()
