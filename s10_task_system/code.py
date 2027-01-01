#!/usr/bin/env python3
"""
s10_task_system.py - Task System

    .tasks/
      task_a1b2c3d4.json  {status: completed, blockedBy: []}
      task_e5f6a7b8.json  {status: pending, blockedBy: [task_a1b2c3d4]}
      task_11223344.json  {status: pending, blockedBy: [task_e5f6a7b8]}

    Dependency graph:

    +-----------+      +-----------+      +-----------+
    | schema    | ---> | API       | ---> | tests     |
    | completed |      | pending   |      | pending   |
    +-----------+      +-----------+      +-----------+

    can_start(API) is true because schema is completed.

    Task lifecycle:

    pending --claim_task--> in_progress --complete_task--> completed

中文说明(与 s09 的差异总览):
    1. 最大的差异:本章不是 s09 的线性演进。文件里的分区注释写的是
       "From s04: tool implementations / hooks and permission checks",
       即回到了 s04 的基线 —— s09 的记忆体系(.memory/、MEMORY.md、召回、
       提取、合并、build_system)和 s08 的压缩体系都不在本章,
       agent_loop 也退回成最朴素的形式
    2. 新增 dataclass Task + TaskStore:.tasks/task_xxxxxxxx.json 一条任务一个文件,
       用 json.dump(asdict(task)) 落盘,人类可读、可 diff、可排查
    3. 新增运行时 ID:TASK_ID_PATTERN 只认 task_ + 8 位十六进制,
       ID 由 secrets.token_hex(4) 生成而不是让模型自己编 ——
       模型自编 ID 会重复、会幻觉出不存在的任务,这是任务系统最实际的坑
    4. 新增三道存储安全检查:_root 把目录锁死在工作区内、_path 校验 ID 形态并防越界、
       create 用 "x" 独占创建 + 最多 100 次重试处理 ID 撞车
    5. 新增依赖图:_depends_on 用 DFS 求传递闭包,update_dependencies 靠它挡环;
       并规定只有 pending 且无 owner 的任务才允许改依赖
    6. 新增生命周期四件套:incomplete_dependencies / can_start / claim_task /
       complete_task;complete_task 用 ready_before 差集算出"这次完成解锁了谁"
    7. 工具从 5 个扩到 11 个(create/update/list/get/claim/complete),
       每个都配一个 run_* 包装负责"打印 + 返回字符串";
       SYSTEM 也换成任务提示(先建全部节点,再用返回的真实 ID 建依赖)
    8. 钩子回到 s04 原样 5 个(UserPromptSubmit 钩子叫 context_hook,
       不是 s09 的 context_inject_hook);agent_loop 不再有记忆和压缩,
       没有工具调用时直接 return
"""

# 【s10 改动】新增 secrets(生成运行时任务 ID)和 dataclasses(asdict/dataclass);
#              s09 的 yaml 随记忆体系一起删除了;glob/json/os/re/subprocess 与上一章相同
import glob
import json
import os
import re
import secrets
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

# 与 s09 相同:readline 的 try 块(修 UTF-8 退格与 meta 转换)
try:
    import readline

    readline.parse_and_bind("set bind-tty-special-chars off")
    readline.parse_and_bind("set input-meta on")
    readline.parse_and_bind("set output-meta on")
    readline.parse_and_bind("set convert-meta off")
except ImportError:
    pass

from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(override=True)
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

WORKDIR = Path.cwd()
# 【s10 改动】s09 的 MEMORY_DIR / MEMORY_INDEX 两个常量在这里没有了;
#             任务目录 TASKS_DIR 不放在这里,而是紧挨着任务系统定义(见下面的分区)
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
# 【s10 改动】s09 的 SYSTEM 由 build_system() 每轮现拼(带记忆目录与召回内容),
#              这里退回固定常量,并把内容换成任务系统的工作方式:
#              先建全部节点,等 create_task 返回真实 ID 之后再补依赖 ——
#              因为 ID 是运行时生成的,模型事先无法"预定"ID
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use task tools to track dependencies and progress. Create all task nodes "
    "first. After create_task returns runtime-generated IDs, use update_task "
    "with those exact IDs to add dependencies."
)


# -- New in s10: persistent task records --

# 【s10 新增】整个任务系统的存储层:一条任务一个 JSON 文件,文件名就是 ID。
# 为什么不用一个大 JSON:s08/s09 的 .transcripts / .memory 都是"一个对象一个文件",
# 单文件写冲突小、损坏范围小、也方便直接 cat 出来看
TASKS_DIR = WORKDIR / ".tasks"
# 只认 task_ + 8 位小写十六进制,防止模型传 "../xxx" 或随便的字符串当 ID
TASK_ID_PATTERN = re.compile(r"^task_[0-9a-f]{8}$")


@dataclass
class Task:
    """一条任务的不可变"表结构":ID、标题、描述、状态、归属人、阻塞依赖。

    blockedBy 里存的是别的任务的 ID;status 只允许 pending / in_progress / completed
    (合法性由 TaskStore.load 校验,而不是在这里做)。
    """
    id: str
    subject: str
    description: str
    status: str
    owner: str | None
    blockedBy: list[str]

class TaskStore:
    """任务仓库:负责路径安全、ID 分配、JSON 读写和依赖环检测。

    本身不持有内存缓存,每次都从磁盘读 —— 单进程教学场景下这样最省心,
    也保证"文件即真相"。
    """
    def __init__(self, directory: Path):
        self.directory = directory

    def _root(self, create: bool = False) -> Path:
        """返回解析后的任务根目录,并确认它仍在工作区内(挡软链接/相对路径越界)。"""
        if create:
            self.directory.mkdir(parents=True, exist_ok=True)
        root = self.directory.resolve()
        if not root.is_relative_to(WORKDIR.resolve()):
            raise ValueError("Task store escapes the workspace")
        return root

    def _path(self, task_id: str, create_root: bool = False) -> Path:
        """把任务 ID 换成文件路径,顺手校验形态与越界。

        两道检查:先用正则确认 ID 长什么样(挡住 ../ 之类),
        再对解析后的真实路径确认还在根目录下(挡住软链接)。
        """
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError(f"Invalid task ID: {task_id!r}")
        root = self._root(create=create_root)
        path = (root / f"{task_id}.json").resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"Invalid task ID: {task_id!r}")
        return path

    def exists(self, task_id: str) -> bool:
        """判断某个 ID 的任务文件是否存在(ID 非法时由 _path 抛 ValueError)。"""
        return self._path(task_id).is_file()

    def create(self, subject: str, description: str = "") -> Task:
        """新建一条 pending 任务并落盘,返回 Task 对象(含真实 ID)。

        坑一:ID 是随机的,理论上会撞车,所以用 open("x")(独占创建)而不是覆盖写,
              撞了就 continue 重抽,最多 100 次,超过则抛 RuntimeError。
        坑二:subject 必须非空 —— 空标题的任务列表读起来毫无意义,
              而且会让模型以为"已经规划过了"。
        """
        subject = subject.strip()
        if not subject:
            raise ValueError("Task subject cannot be empty")

        self._root(create=True)
        for _ in range(100):
            task = Task(
                id=f"task_{secrets.token_hex(4)}",
                subject=subject,
                description=description,
                status="pending",
                owner=None,
                blockedBy=[],
            )
            try:
                with self._path(task.id, create_root=True).open(
                    "x", encoding="utf-8"
                ) as handle:
                    json.dump(asdict(task), handle, indent=2)
                return task
            except FileExistsError:
                continue
        raise RuntimeError("Could not allocate a unique task ID")

    # 【s10 新增】环检测用 DFS 求传递闭包:从 task_id 出发,沿 blockedBy 一路往下走,
    # 只要能在闭包里遇到 target_id,就说明加这条依赖会成环。
    # visited 是必须的,否则已有环的历史数据会让这里变成死循环
    def _depends_on(self, task_id: str, target_id: str) -> bool:
        """Return whether task_id transitively depends on target_id."""
        pending = [task_id]
        visited = set()
        while pending:
            current = pending.pop()
            if current == target_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            pending.extend(self.load(current).blockedBy)
        return False

    def update_dependencies(self, task_id: str,
                            add_blocked_by: list[str]) -> Task:
        """给任务追加依赖,做自依赖/存在性/成环三类校验后写回。

        坑:只允许 pending 且无 owner 的任务改依赖 ——
            已经开工或已完成的节点再改前置条件,会让"谁被谁挡住"失去意义。
        dict.fromkeys 用来去重并保持传入顺序,后续的成环判断才稳定。
        """
        if not isinstance(add_blocked_by, list):
            raise ValueError("addBlockedBy must be a list of task IDs")

        task = self.load(task_id)
        if task.status != "pending" or task.owner is not None:
            raise ValueError(
                f"Task {task_id} dependencies can only be updated while "
                "pending and unowned"
            )

        dependencies = list(dict.fromkeys(add_blocked_by))
        for dependency in dependencies:
            if dependency == task_id:
                raise ValueError("Task cannot depend on itself")
            if not self.exists(dependency):
                raise ValueError(f"Dependency not found: {dependency}")
            if dependency not in task.blockedBy and self._depends_on(
                dependency, task_id
            ):
                raise ValueError(
                    f"Dependency cycle detected: {task_id} -> {dependency}"
                )

        task.blockedBy.extend(
            dependency for dependency in dependencies
            if dependency not in task.blockedBy
        )
        self.save(task)
        return task

    def save(self, task: Task) -> None:
        """整体覆盖写一条任务(没有"部分更新"的概念,改哪个字段都整份写)。"""
        self._path(task.id, create_root=True).write_text(
            json.dumps(asdict(task), indent=2),
            encoding="utf-8",
        )

    def load(self, task_id: str) -> Task:
        """读一条任务并做读时校验:文件里的 id 必须与文件名一致,status 必须合法。

        读时校验比写时校验更要紧:文件可能被人手改过,不能盲信磁盘内容。
        """
        data = json.loads(self._path(task_id).read_text(encoding="utf-8"))
        task = Task(**data)
        if task.id != task_id:
            raise ValueError(f"Task file ID does not match {task_id}")
        if task.status not in ("pending", "in_progress", "completed"):
            raise ValueError(f"Invalid task status: {task.status}")
        return task

    def list(self) -> list[Task]:
        """列出全部任务,按文件名(即 ID)排序,保证每次输出顺序稳定。"""
        if not self.directory.exists():
            return []
        root = self._root()
        return [self.load(path.stem)
                for path in sorted(root.glob("task_*.json"))]


TASKS = TaskStore(TASKS_DIR)


# 【s10 新增】下面五个是"模块级薄封装":把 TaskStore 的方法变成普通函数,
# 方便 TOOL_HANDLERS 直接按工具名映射,也让测试和脚本可以不走模型直接调。
# 注意 get_task 返回的是 JSON 字符串 —— 工具结果必须是字符串
def create_task(subject: str, description: str = "") -> Task:
    return TASKS.create(subject, description)


def update_task(task_id: str, addBlockedBy: list[str]) -> Task:
    return TASKS.update_dependencies(task_id, addBlockedBy)


def load_task(task_id: str) -> Task:
    return TASKS.load(task_id)


def list_tasks() -> list[Task]:
    return TASKS.list()


def get_task(task_id: str) -> str:
    return json.dumps(asdict(load_task(task_id)), indent=2)


def incomplete_dependencies(task: Task) -> list[str]:
    """列出还没完成的前置依赖 ID。

    坑:依赖的任务文件被删掉(FileNotFoundError)或 ID 非法(ValueError)时,
        一律当成"未完成"处理 —— 宁可卡住,也不要放行一个前置不明的任务。
    """
    incomplete = []
    for dependency in task.blockedBy:
        try:
            if load_task(dependency).status != "completed":
                incomplete.append(dependency)
        except (FileNotFoundError, ValueError):
            incomplete.append(dependency)
    return incomplete


def can_start(task_id: str) -> bool:
    """任务是否可以开跑:所有前置依赖都已完成即视为可开跑。

    注意它只回答"依赖是否满足",不看任务自己当前是什么状态。
    """
    return not incomplete_dependencies(load_task(task_id))


def claim_task(task_id: str, owner: str = "agent") -> str:
    """认领任务:pending -> in_progress,并把 owner 记成调用方。

    两道闸门:状态必须是 pending(不能重复认领已完成/已在跑的任务)、
    前置依赖必须全部完成。返回字符串而不是抛异常,因为它直接当工具结果回给模型。
    """
    task = load_task(task_id)
    if task.status != "pending":
        return f"Task {task_id} is {task.status}, cannot claim"
    dependencies = incomplete_dependencies(task)
    if dependencies:
        return f"Blocked by: {dependencies}"
    task.owner = owner
    task.status = "in_progress"
    TASKS.save(task)
    print(f"  [claim] {task.subject} -> in_progress (owner: {owner})")
    return f"Claimed {task.id} ({task.subject})"


def complete_task(task_id: str, owner: str = "agent") -> str:
    """完成任务:in_progress -> completed,并报告"这次完成解锁了哪些任务"。

    解锁判断靠差集:先记下完成前所有"有依赖且已可开跑"的 pending 任务(ready_before),
    完成后再算一遍,多出来的就是本次解锁的。
    坑一:ready_before 必须在改状态之前算,顺序反了差集永远为空。
    坑二:只允许 owner 本人完成,避免多个 agent 抢同一任务时互相顶替。
    """
    task = load_task(task_id)
    if task.status != "in_progress":
        return f"Task {task_id} is {task.status}, cannot complete"
    if task.owner != owner:
        return f"Task {task_id} is owned by {task.owner}, not {owner}"
    ready_before = {
        candidate.id
        for candidate in list_tasks()
        if candidate.status == "pending"
        and candidate.blockedBy
        and can_start(candidate.id)
    }
    task.status = "completed"
    TASKS.save(task)
    unblocked = [candidate.subject for candidate in list_tasks()
                 if candidate.status == "pending"
                 and candidate.blockedBy
                 and candidate.id not in ready_before
                 and can_start(candidate.id)]
    print(f"  [complete] {task.subject}")
    message = f"Completed {task.id} ({task.subject})"
    if unblocked:
        message += f"\nUnblocked: {', '.join(unblocked)}"
        print(f"  [unblocked] {', '.join(unblocked)}")
    return message


# -- From s04: tool implementations --

# 【s10 改动】前 5 个工具(bash / read_file / write_file / edit_file / glob)与 s09 完全一致,
#              s09 的记忆相关代码在这里没有对应物;真正新增的是后面 6 个任务工具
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
        return output[:50000] if output else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"


def run_read(path: str, limit: int | None = None) -> str:
    try:
        lines = (WORKDIR / path).resolve().read_text(encoding="utf-8").splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)
    except Exception as error:
        return f"Error: {error}"


def run_write(path: str, content: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as error:
        return f"Error: {error}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        text = file_path.read_text(encoding="utf-8")
        if old_text not in text:
            return f"Error: text not found in {path}"
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return f"Edited {path}"
    except Exception as error:
        return f"Error: {error}"


def run_glob(pattern: str) -> str:
    try:
        matches = sorted({
            match
            for match in glob.glob(pattern, root_dir=WORKDIR, recursive=True)
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)
        })
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as error:
        return f"Error: {error}"


# 【s10 新增】下面 6 个 run_* 都是"替身":把内部函数的返回值转成字符串交给模型,
# 顺手 print 一行人类友好的进度(claim/complete 各自的 [claim] / [complete] 标记)
def run_create_task(subject: str, description: str = "") -> str:
    task = create_task(subject, description)
    print(f"  [create] {task.subject}")
    return f"Created {task.id}: {task.subject}"


def run_update_task(task_id: str, addBlockedBy: list[str]) -> str:
    task = update_task(task_id, addBlockedBy)
    dependencies = ", ".join(task.blockedBy) or "(none)"
    print(f"  [update] {task.subject} blockedBy: {dependencies}")
    return f"Updated {task.id} blockedBy: {dependencies}"


def run_list_tasks() -> str:
    """把所有任务渲染成"[ ]/[>]/[x] id: 标题 [状态][owner](blockedBy: ...)"的清单。

    为什么要在返回里带 owner 和依赖:模型下一步决策几乎全靠这两项
    (谁在跑、谁被谁挡着),少一项就会自己猜。
    """
    tasks = list_tasks()
    if not tasks:
        return "No tasks. Use create_task to add some."
    lines = []
    for task in tasks:
        marker = {
            "pending": "[ ]",
            "in_progress": "[>]",
            "completed": "[x]",
        }.get(task.status, "[?]")
        dependencies = (
            f" (blockedBy: {', '.join(task.blockedBy)})"
            if task.blockedBy else ""
        )
        owner = f" [{task.owner}]" if task.owner else ""
        lines.append(
            f"{marker} {task.id}: {task.subject} "
            f"[{task.status}]{owner}{dependencies}"
        )
    return "\n".join(lines)


def run_get_task(task_id: str) -> str:
    """按 ID 返回任务的完整 JSON(含 description),用于看细节。"""
    return get_task(task_id)


def run_claim_task(task_id: str) -> str:
    """认领任务的工具入口:固定以 "agent" 身份认领。"""
    return claim_task(task_id, owner="agent")


def run_complete_task(task_id: str) -> str:
    """完成任务的工具入口:固定以 "agent" 身份提交,和 claim 用同一个 owner 才能对上。"""
    return complete_task(task_id, owner="agent")


# 【s10 改动】TOOLS 从 s09 的 5 个扩到 11 个:后 6 个是任务工具。
# 细节:create_task 的 schema 里没有 id 字段(ID 由运行时生成),
#       update_task 的 task_id/addBlockedBy 都用正则把格式钉死,
#       这样"模型瞎编 ID"在 schema 层就被挡一次,不必等文件读写失败才发现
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
    {"name": "create_task", "description": "Create a task and return its runtime-generated ID.",
     "input_schema": {"type": "object", "properties": {"subject": {"type": "string"}, "description": {"type": "string"}}, "required": ["subject"], "additionalProperties": False}},
    {"name": "update_task", "description": "Add dependencies using IDs returned by create_task.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string", "pattern": "^task_[0-9a-f]{8}$"}, "addBlockedBy": {"type": "array", "items": {"type": "string", "pattern": "^task_[0-9a-f]{8}$"}, "minItems": 1}}, "required": ["task_id", "addBlockedBy"], "additionalProperties": False}},
    {"name": "list_tasks", "description": "List tasks with status, owner, and dependencies.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_task", "description": "Get a task by ID.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "claim_task", "description": "Claim a pending task whose dependencies are complete.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "complete_task", "description": "Complete the task claimed by this agent.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
]

# 【s10 改动】TOOL_HANDLERS 从 5 个映射扩到 11 个;工具名与 handler 一一对应,
#              execute_tool 完全不用改 —— 新增能力只要在这里挂一行即可
TOOL_HANDLERS = {
    "bash": run_bash,
    "read_file": run_read,
    "write_file": run_write,
    "edit_file": run_edit,
    "glob": run_glob,
    "create_task": run_create_task,
    "update_task": run_update_task,
    "list_tasks": run_list_tasks,
    "get_task": run_get_task,
    "claim_task": run_claim_task,
    "complete_task": run_complete_task,
}


# -- From s04: hooks and permission checks --

# 【s10 改动】钩子框架与 s04 一字不差地搬了回来(HOOKS 表 + register/trigger),
#              相对 s09 的差别只是没有记忆相关的钩子消费者;
#              agent_loop 也不再有"压缩"和"记忆"这类额外阶段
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


# 【s10 改动】permission_hook 相对 s09 是"回到 s04 的写法":
#              命中黑名单会先 print 一行 [blocked] 再返回拒绝;
#              input 结果先赋给 choice 再判断(不是 s09 的内联写法),逻辑等价
def permission_hook(block):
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
    preview = str(list(block.input.values())[:2])[:60]
    print(f"\033[90m[HOOK] {block.name}({preview})\033[0m")
    return None


# 与上一章相同:大输出只告警不裁剪(阈值 10 万字符)
def large_output_hook(block, output):
    if len(str(output)) > 100000:
        print(
            f"\033[33m[HOOK] Large output from {block.name}: "
            f"{len(str(output))} chars\033[0m"
        )
    return None


def context_hook(query: str):
    """【s10 改动】UserPromptSubmit 钩子:s09 里叫 context_inject_hook,这里改名 context_hook。

    行为和 s04/s09 一致:只打印工作目录,不做真正的上下文注入。
    """
    print(f"\033[90m[HOOK] UserPromptSubmit: working in {WORKDIR}\033[0m")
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
    print(f"\033[90m[HOOK] Stop: session used {tool_count} tool calls\033[0m")
    return None


# 【s10 改动】注册顺序与内容回到 s04 的 5 个钩子;
#              s09 的 context_inject_hook 在这里叫 context_hook
register_hook("UserPromptSubmit", context_hook)
register_hook("PreToolUse", permission_hook)
register_hook("PreToolUse", log_hook)
register_hook("PostToolUse", large_output_hook)
register_hook("Stop", summary_hook)


# 与上一章相同:execute_tool 仍是 先 PreToolUse 钩子 -> handler -> PostToolUse 钩子
def execute_tool(block) -> str:
    blocked = trigger_hooks("PreToolUse", block)
    if blocked:
        return str(blocked)

    handler = TOOL_HANDLERS.get(block.name)
    try:
        output = handler(**block.input) if handler else f"Unknown: {block.name}"
    except Exception as error:
        output = f"Error: {error}"

    trigger_hooks("PostToolUse", block, output)
    return str(output)


# -- Agent loop --

# 【s10 改动】相对 s09 回到了最朴素的循环:没有 load_memories / build_system,
#              也没有 s08 的压缩流水线;system 用的是模块级常量 SYSTEM
def agent_loop(messages: list):
    while True:
        response = client.messages.create(
            model=MODEL,
            system=SYSTEM,
            messages=messages,
            tools=TOOLS,
            max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            force = trigger_hooks("Stop", messages)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            # 【s10 改动】s09 在这里还要 extract_memories + consolidate_memories,
            # 本章直接 return —— 任务状态早已即时写进 .tasks/,收尾不需要额外动作
            return

        results = []
        for block in tool_calls:
            output = execute_tool(block)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })
        messages.append({"role": "user", "content": results})


if __name__ == "__main__":
    print("s10: Task System - dependencies and task state")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s10 >> \001\033[0m\002")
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
