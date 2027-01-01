#!/usr/bin/env python3
"""
s07_skill_loading.py - Skill Loading

The system prompt contains a catalog of skill names and descriptions.
The model loads the full SKILL.md only when it calls load_skill.

    skills/                    Startup
    +------------------+       +------------------+
    | code-review/     | ----> | SkillLoader      |
    |   SKILL.md       |       | name + summary   |
    | pdf/             |       +--------+---------+
    |   SKILL.md       |                |
    +------------------+                v
                                 system prompt catalog

    LLM -- load_skill(name) --> full SKILL.md
     ^                              |
     +--------- tool_result --------+

中文说明(与 s06 的差异总览):
    1. 新增 SkillLoader:启动时扫描 skills/*/SKILL.md,只把"名字 + 一句话描述"塞进系统提示词;
       完整内容等模型调 load_skill 时再读 —— 这就是渐进式披露(progressive disclosure),
       用"先看目录、再看正文"换取上下文预算
    2. 新增 parse_frontmatter:自己手写解析 YAML frontmatter(--- 分隔);yaml.safe_load 失败
       就退回空 dict,再用目录名 / 正文首行兜底,保证一个格式有瑕疵的 skill 不会让 Agent 起不来
    3. build_system_prompt() 取代写死的 SYSTEM:s06 的 SYSTEM 是常量字符串,
       s07 变成"启动时按 skills 目录内容拼出来的"——技能清单随目录变化而自动变化
    4. 新增 load_skill 工具和 handler:handler 直接挂 SKILL_LOADER.load(绑定方法),不用再包一层
    5. s06 的 task / run_subagent / SUB_SYSTEM / SUB_TOOLS / extract_text 全部删除:
       本章不再"开新上下文",而是"把长文档按需读进当前上下文",解决同一类问题的另一条路线
    6. execute_tool 的签名从 (block, handlers) 退回 (block):没有子智能体,就不需要传 handler 表了
    7. 新增 import yaml:frontmatter 是 YAML,这是本章首次引入第三方解析依赖
    8. 钩子 / 权限 / 五个基础工具与 s06 一致;SKILLS_DIR 指向"当前工作目录下的 skills/",
       所以必须在仓库根目录启动,否则会看到 "(no skills found)"
"""

import os
import re
import subprocess
from pathlib import Path

import yaml  # 【s07 新增】解析 SKILL.md 头部的 YAML frontmatter;本章首次引入第三方依赖

try:
    import readline
    readline.parse_and_bind('set bind-tty-special-chars off')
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
SKILLS_DIR = WORKDIR / "skills"  # 【s07 新增】技能根目录:约定为"启动时的工作目录/skills"
# 坑:它是 Path.cwd() 的派生,不含脚本所在目录;在错误目录启动就读不到任何技能
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]
# 【s07 改动】ENVIRONMENT_PROMPT 的位置从 SYSTEM 之前挪到了 MODEL 之后(纯排版调整,内容与 s06 相同)
ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)


# -- Skill catalog --
# 【s07 核心新增】技能目录:把"长篇指令"从系统提示词里搬出去,变成可被模型按需加载的"插件"。
# s06 的子智能体是"另开一个干净上下文",s07 的 skill 是"往当前上下文里按需搬文档":
# 前者省父上下文,后者省系统提示词的常驻开销。两者都指向同一件事——上下文预算管理。

class SkillLoader:
    """【s07 新增】技能加载器:启动时扫描目录、解析 frontmatter、生成目录、按名取全文。

    一个实例在进程内只有一份(见下面的 SKILL_LOADER),扫描发生在构造时,
    所以运行期新增/修改 SKILL.md 不会自动生效,需要重启。
    """
    def __init__(self, skills_dir: Path):
        self.skills_dir = skills_dir
        self.skills: dict[str, dict[str, str]] = {}  # 【s07 新增】name -> {name, description, content}
        self.scan()  # 构造即扫描:启动时就把目录建好,后面 catalog() 直接读缓存

    @staticmethod
    def parse_frontmatter(text: str) -> tuple[dict, str]:
        """【s07 新增】拆出 YAML frontmatter(metadata)与正文(body)。

        只认 "文件第一行必须是 ---、后面某行再出现 ---" 这种最朴素的写法;
        不满足(没有 frontmatter / 没闭合 / YAML 解析失败)就返回 {}, text,
        由调用方用目录名和正文首行兜底 —— 宁可信息少,也不能因为一个坏文件崩掉整个 Agent。
        """
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].rstrip("\r\n") != "---":
            return {}, text  # 没有 frontmatter:整个文件都算正文

        closing_index = next(  # 找到第二个 --- 作为 frontmatter 的结束行
            (index for index, line in enumerate(lines[1:], start=1)
             if line.rstrip("\r\n") == "---"),
            None,
        )
        if closing_index is None:
            return {}, text  # 坑:手写 --- 忘了闭合,就当作没有 frontmatter,不报错

        frontmatter = "".join(lines[1:closing_index])
        body = "".join(lines[closing_index + 1:]).strip()
        try:
            metadata = yaml.safe_load(frontmatter) or {}  # safe_load 而非 load:不执行任意对象构造
        except yaml.YAMLError:
            metadata = {}  # YAML 语法错误也降级为空,保证健壮性
        if not isinstance(metadata, dict):
            metadata = {}  # 坑:frontmatter 写成纯字符串/列表时也要挡住
        return metadata, body

    def scan(self):
        """【s07 新增】扫描 skills_dir 下所有 */SKILL.md 并建索引;每次调用先清空,可重复执行。"""
        self.skills.clear()
        if not self.skills_dir.exists():
            return  # 目录不存在就是"没有技能",不是错误

        skills_root = self.skills_dir.resolve()
        for manifest in sorted(self.skills_dir.glob("*/SKILL.md")):  # 只认"一层目录 + SKILL.md",不递归
            # 【s07 新增】路径越界检查:跳过指向目录外的符号链接/异常项,避免读到工作区之外的文件
            if (not manifest.is_file()
                    or not manifest.resolve().is_relative_to(skills_root)):
                continue
            content = manifest.read_text(encoding="utf-8")
            metadata, body = self.parse_frontmatter(content)
            raw_name = metadata.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            name = name or manifest.parent.name  # 【s07 新增】兜底:没有 name 就用目录名
            raw_description = metadata.get("description")
            description = (raw_description.strip()
                           if isinstance(raw_description, str) else "")
            description = description or body.split("\n", 1)[0]  # 【s07 新增】兜底:没有描述就用正文第一行
            # 【s07 新增】" ".join(...split()) 把多行/连续空白压成一行:目录必须一行一条,否则提示词会散架
            description = " ".join(str(description).lstrip("# ").split())
            self.skills[name] = {
                "name": name,
                "description": description,
                "content": content,  # 全文也缓存进内存:load_skill 时不再读盘,且不怕文件中途被改
            }

    def catalog(self) -> str:
        """【s07 新增】生成塞进系统提示词的技能目录(只有名字和描述,没有正文)。"""
        if not self.skills:
            return "(no skills found)"
        return "\n".join(
            f"- {skill['name']}: {skill['description']}"
            for skill in self.skills.values()
        )

    def load(self, name: str) -> str:
        """【s07 新增】按名字返回 SKILL.md 全文(含 frontmatter),失败时返回可自我纠正的错误文本。

        这个函数被直接挂成工具 handler(见 TOOL_HANDLERS),所以它的返回值就是 tool_result 内容。
        """
        skill = self.skills.get(name)
        if skill:
            return skill["content"]
        # 【s07 新增】错误信息里列出可用技能名:模型看得到就有机会自己改名重试,而不是死循环重试同一个名字
        available = ", ".join(self.skills) or "none"
        return f"Error: Unknown skill '{name}'. Available: {available}"


SKILL_LOADER = SkillLoader(SKILLS_DIR)  # 【s07 新增】进程级单例:模块导入时就完成扫描


def build_system_prompt() -> str:
    """【s07 新增】用技能目录拼出系统提示词。

    与 s06 的区别:SYSTEM 不再是写死的字符串常量,而是"启动时按 skills/ 的实际内容生成",
    加一个技能目录就自动多一条目录项,改描述就自动同步 —— 提示词变成了数据驱动的产物。
    """
    return (
        f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
        "Use tools to solve tasks. "  # 【s07 改动】s06 的"用 task 做局部探索"随 task 工具一起去掉了
        "Act, don't explain.\n\n"
        f"Skills available:\n{SKILL_LOADER.catalog()}\n\n"  # 【s07 新增】目录(名字+描述)常驻提示词
        "Use load_skill to read the full instructions when a skill applies."  # 【s07 新增】教模型怎么用
        # 坑:目录是全量常驻的,技能越多这段越长;真·大规模场景通常还要再做一层"按需筛选"
    )


SYSTEM = build_system_prompt()  # 【s07 新增】模块导入时求值一次(技能文件改了要重启才生效)


# -- Tools --
# 【与 s06 相同】五个基础工具的逻辑一行未改;【s07 改动】它们在这里被写回全局 TOOLS,
# 不再叫 BASE_TOOLS —— 因为本章没有子智能体,不需要"父子两套工具表"了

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


# 【s07 改动】s06 的 BASE_TOOLS 在这里回到原来的名字 TOOLS,并在末尾新增 load_skill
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
    # 【s07 新增】load_skill:参数只有技能名。注意它叫"加载"而不是"执行"——
    # 返回的是一段说明书文本,模型读完再自己决定用哪些工具去做
    {"name": "load_skill", "description": "Load the full SKILL.md content by skill name.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
]

# 【s07 改动】s06 的 BASE_HANDLERS 改回 TOOL_HANDLERS,并新增一条映射。
# 注意最后一行:直接把绑定方法 SKILL_LOADER.load 挂上,不写 lambda/包装函数 ——
# 因为它的签名 (name: str) 正好就是工具参数,而且 SKILL_LOADER 是单例,天然共享缓存
TOOL_HANDLERS = {
    "bash": run_bash,
    "read_file": run_read,
    "write_file": run_write,
    "edit_file": run_edit,
    "glob": run_glob,
    "load_skill": SKILL_LOADER.load,
}


# -- Hooks --
# 【与 s06 相同】事件表 / register_hook / trigger_hooks / 五个钩子逻辑一行未改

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


def execute_tool(block) -> str:
    """【s07 改动】与 s06 的 execute_tool 是同一条管线(钩子 → handler → 钩子),但**少了一个参数**。

    s06 因为父子两套工具表,必须传 handlers 进来;s07 没有子智能体,回到直接查全局 TOOL_HANDLERS,
    签名从 (block, handlers) 收敛回 (block) —— 参数是被需求精简掉的,不是随手删的。
    """
    blocked = trigger_hooks("PreToolUse", block)
    if blocked:
        return str(blocked)

    handler = TOOL_HANDLERS.get(block.name)  # 【s07 改动】不再由调用方传表
    try:
        # 【s07 新增】load_skill 也走这里:handler 是绑定方法 SKILL_LOADER.load,
        # **block.input 展开成 name=...,取消失败也只会变成一条 Error 文本,不会中断循环
        output = handler(**block.input) if handler else f"Unknown: {block.name}"
    except Exception as e:
        output = f"Error: {e}"

    trigger_hooks("PostToolUse", block, output)
    return str(output)


# 【s07 改动】主循环与 s06 的父循环结构相同(没有 s05 的 todo 计数器):
# 唯一区别是 execute_tool(block) 少传一个 handler 表,以及工具里多了 load_skill
def agent_loop(messages: list):
    while True:
        response = client.messages.create(
            model=MODEL,
            system=SYSTEM,  # 【s07 改动】这个 SYSTEM 是 build_system_prompt() 生成的,含技能目录
            messages=messages,
            tools=TOOLS,  # 含 load_skill,不再含 task
            max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:  # 与 s06 相同:退出前先给 Stop 钩子一次"续命"机会
            force = trigger_hooks("Stop", messages)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            return

        results = []
        for block in tool_calls:
            output = execute_tool(block)  # 【s07 改动】s06 是 execute_tool(block, TOOL_HANDLERS)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,  # load_skill 的全文就通过这里进入上下文(这是它的"代价"所在)
            })
        messages.append({"role": "user", "content": results})


if __name__ == "__main__":
    print("s07: Skill Loading - catalog first, full content on demand")  # 【s07 改动】标题换成本章主题
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []  # 交互外壳与 s06 一致,只改了提示符前缀
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s07 >> \001\033[0m\002")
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
