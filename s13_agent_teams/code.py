#!/usr/bin/env python3
"""
s13: Agent Teams - persistent teammates with shared tasks and mailboxes.

Run:  python s13_agent_teams/code.py
Need: pip install anthropic python-dotenv + .env with ANTHROPIC_API_KEY

    +------+  spawn(task_id)  +----------+  result  +------+
    | Lead | ---------------> |   WORK   | -------> | IDLE |
    +--+---+                  +----+-----+          +--+---+
       ^                           |                   |
       | team events               | tools             | wait
       |                           v                   v
    +--+-----------+          +----------+        +----------+
    | MessageBus   |          | Task cwd | <----- | Mailbox  |
    +--------------+          +----------+  claim +----------+

    .tasks/       shared task records and dependencies
    .mailboxes/   messages, results, and protocol responses
    .worktrees/   optional task-bound working directories

中文说明(与 s12 的差异总览):
    1. 主题换轨:上一章的"定时调度器"(CronJob / cron_queue / cron_matches /
       poll_due_jobs / cron_scheduler_loop,以及 schedule_cron、list_crons、
       cancel_cron 三个工具)整体删除;本章换成"多智能体团队":一个 Lead + N 个
       常驻 teammate,外加共享任务板、邮箱、可选 worktree。
    2. 新增共享任务板(.tasks/task_xxxxxxxx.json):Task 只有 subject / status /
       owner / blockedBy,状态全部落在磁盘文件上 —— 因为 Lead 和 teammate 跑在
       不同线程(甚至不同进程)里,内存里的对象没法共享。
    3. 新增两层锁:threading.RLock 挡同进程线程,fcntl.flock 排他锁挡宿主进程;
       再用 thread-local 的嵌套计数实现可重入。少任何一层都会出现"两个 agent
       同时抢到同一个任务"或"自己把自己锁死"。
    4. 新增"任务 - 目录"绑定(assignment):teammate_assignments[owner] 存
       {task_id, cwd},所有文件/shell 工具都经 assignment_cwd 解析 cwd。
       注意 Worktree 只改工具默认目录,不是沙箱,写出去照样能越界(靠 safe_path 兜)。
    5. 新增 Git worktree 生命周期(create_worktree / remove_worktree):让并行
       干活的 teammate 各占一份 checkout,减少互相踩同一批文件;分支永久保留,
       未提交改动默认拒绝删除,删不掉时只报"部分成功"交给人工收拾。
    6. 新增 MessageBus(.mailboxes/<agent>.jsonl):点对点投递、读取即删除
       (destructive read)、Condition 唤醒等待者。消息统一带 type/metadata,
       Lead 侧靠 metadata.request_id 把回复配对回请求。
    7. 新增 TeammateRuntime 状态机:WORK -> IDLE -> (等消息 / 自动认领任务)。
       spawn 之后 Lead 立刻结束当前 turn,由运行时把团队事件投回主循环再唤醒,
       避免模型在循环里空转轮询 teammate 状态。
    8. 新增团队协议:plan_approval(先交计划、批准后才能动文件)与 shutdown。
       用 pending_requests + request_id + work_version/task_id 校验"这条回复是不是
       属于当前这次分配",防止旧请求的回复串到新任务上。
    9. 钩子/权限改动:trigger_hooks 增加 skip_permission(teammate 有自己的权限
       闸门);permission_hook 退化成 check_permission(prompt_user=...) 的薄包装,
       因为子线程里 input() 没人应答;agent_loop 去掉 cron 队列处理,改为结束时
       release_completed_assignment + 注入团队事件。
   10. 入口改动:手写 select 轮询 stdin 与邮箱(上一章是阻塞 input + 后台线程),
       团队事件被拼成一条 user 消息追加进同一份 history 后重跑 agent_loop,
       所以 Lead 记得自己之前说过什么;没有新一轮输入、没有事件时不会空转。
"""

# 【s13 改动】导入相对 s12 的变化:
#   fcntl      —— 跨进程文件锁(任务板 .tasks/.lock);s12 只有线程级锁
#   select/sys —— 入口用 select 同时等 stdin 与"邮箱有新消息",s12 是阻塞 input
#   random     —— 生成 req_000123 形式的协议请求号
#   time       —— 消息时间戳 + wait_for_messages 的超时基准
#   contextmanager / field —— 可重入的 task_store_lock、ProtocolState 默认时间戳
#   json / secrets / threading / subprocess 在 s12 已用到,语义不变
# 删除:datetime(s12 的 cron 时间匹配)、glob(s13 改成 Path.glob 带 base 的版本)
import fcntl
import json
import os
import random
import re
import secrets
import select
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, asdict, field
from pathlib import Path

try:
    import readline
    readline.parse_and_bind('set bind-tty-special-chars off')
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

# -- Task System --
# 【s13 新增】整块替换掉 s12 的 cron 定时任务。这里的定位是"共享任务板":
# 任务 = 磁盘上的一个 JSON 文件,Lead 和 teammate 靠文件交换状态,
# 不靠内存对象、也不靠进程间调用,因此进程挂了重启还能接着干。

TASKS_DIR = WORKDIR / ".tasks"          # 任务 JSON 目录(位于工作区根下)
TASKS_ROOT = TASKS_DIR.resolve()        # 解析后的根,用于"路径逃逸"校验
TASK_ID_PATTERN = re.compile(r"^task_[0-9a-f]{8}$")  # 任务 ID 白名单
task_lock = threading.RLock()           # 进程内线程锁(可重入)
TASK_LOCK_PATH = TASKS_DIR / ".lock"    # 进程间 flock 用的锁文件
_task_store_state = threading.local()   # 每线程记录锁嵌套深度与持有句柄

# owner -> {"task_id": str, "cwd": Path}. A teammate gets one assignment at
# a time, and every filesystem tool resolves its cwd through this registry.
# 【s13 新增】assignment 登记表:并发调度的核心。一个 owner(lead 用 "agent",
# teammate 用自己的名字)同一时刻只能挂一个任务,文件/shell 工具的 cwd 由它决定。
# 坑:它和 .tasks/*.json 是"两份状态",必须一起改、一起校验,直接改其中一份会造成
# 内存说在 in_progress、磁盘说 pending 的分裂。
teammate_assignments: dict[str, dict[str, object]] = {}
# 【s13 新增】assignment 版本号:每次换活儿 +1,用于让"上一份工作的计划/回复"失效。
# 没有它,teammate 上个任务遗留的审批回复会被当成新任务的批准(经典的协议串话)。
assignment_versions: dict[str, int] = {}


# 【s13 新增】任务板的"双闸门"锁,替代 s12 里只保护内存 dict 的 cron_lock:
#   第 1 层 task_lock(RLock) 挡同一进程里的多个 teammate 线程;
#   第 2 层 fcntl.flock     挡宿主进程/另一个 python 进程同时改任务文件。
# 用 thread-local 的 depth 计数实现可重入:save_task 被 claim_task 调用时重复
# 获取不会自锁。坑:flock 是"按打开的文件描述"算的,句柄必须存在 thread-local 里
# 复用,不能每次重新 open,否则同进程再次加锁会自己卡死自己。
@contextmanager
def task_store_lock():
    """Serialize task mutations across threads and host processes."""
    with task_lock:
        depth = getattr(_task_store_state, "depth", 0)
        if depth == 0:
            TASKS_DIR.mkdir(parents=True, exist_ok=True)
            handle = TASK_LOCK_PATH.open("a+", encoding="utf-8")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            _task_store_state.handle = handle
        _task_store_state.depth = depth + 1
        try:
            yield
        finally:
            _task_store_state.depth -= 1
            if _task_store_state.depth == 0:
                handle = _task_store_state.handle
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()
                del _task_store_state.handle


# 【s13 新增】换活儿就让所有旧审批失效。细节:
#   - 版本号 +1 后,带旧 work_version 的 plan/shutdown 回复会被判为"过期的";
#   - plan_gates 从 approved 打回 required(如果这个 owner 本来就要求计划),
#     但不会把 not_required 升级成 required,否则普通 teammate 会被无端卡住;
#   - 顺便清掉 plan_request_ids,防止旧 request_id 继续被认成"当前计划"。
# 坑:这里临时 getattr(globals()) 取 plan_gates/team_lock,因为本函数定义在它们
# 之前(模块级顺序),直接引用会 NameError。
def advance_assignment_version(owner: str):
    """Invalidate old approvals without clearing an explicit plan requirement."""
    with task_lock:
        assignment_versions[owner] = assignment_versions.get(owner, 0) + 1
        gates = globals().get("plan_gates")
        request_ids = globals().get("plan_request_ids")
        team = globals().get("team_lock")
        if team is not None:
            team.acquire()
        try:
            if (isinstance(gates, dict) and owner in gates
                    and gates[owner] != "not_required"):
                gates[owner] = "required"
            if isinstance(request_ids, dict):
                request_ids.pop(owner, None)
        finally:
            if team is not None:
                team.release()


# 【s13 新增】任务记录,对应 s12 里的 CronJob 但含义完全不同:
# s12 的 CronJob 描述"什么时候跑",s13 的 Task 描述"谁在做、卡在谁身上"。
# 坑:字段名就是落盘 schema(Task(**data) 直接反序列化),改字段等于改磁盘格式,
# 已经存在的任务文件会读不出来,所以这里一个字段都不要随手重命名。
@dataclass
class Task:
    id: str
    subject: str
    description: str
    status: str          # pending | in_progress | completed
    owner: str | None
    blockedBy: list[str]
    worktree: str | None = None


# 【s13 新增】任务 ID 既来自模型输入,又要拼成文件名,所以双重校验:
# 先用正则白名单挡掉 "task_x/../.." 这类路径穿越,再确认解析后的路径没跑出 .tasks。
def _task_path(task_id: str) -> Path:
    if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
        raise ValueError(f"Invalid task ID: {task_id!r}")
    path = (TASKS_DIR / f"{task_id}.json").resolve()
    if (not TASKS_ROOT.is_relative_to(WORKDIR.resolve())
            or not path.is_relative_to(TASKS_ROOT)):
        raise ValueError(f"Invalid task ID: {task_id!r}")
    return path


# 【s13 新增】用 "x" 模式(独占创建)抢 ID:并发创建时撞号会抛 FileExistsError,
# 重试即可;不要写成"先判断存在再写",那是 check-then-act 竞态,两个 teammate
# 会同时通过检查然后互相覆盖。
def create_task(subject: str, description: str = "") -> Task:
    subject = subject.strip()
    if not subject:
        raise ValueError("Task subject cannot be empty")
    with task_store_lock():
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
                with _task_path(task.id).open("x", encoding="utf-8") as handle:
                    json.dump(asdict(task), handle, indent=2)
                return task
            except FileExistsError:
                continue
    raise RuntimeError("Could not allocate a unique task ID")


# 【s13 新增】依赖关系(s12 完全没有这个维度)。
# _task_depends_on 做传递闭包搜索;update_task 加边前先调它,是为了拦住
# A->B->A 这种环 —— 一旦成环,任务永远等不到 can_start,任务板就死锁了。
# 另一条约束:只允许在任务还 pending 且没 owner 时改依赖,避免"干到一半被人加依赖"。
def _task_depends_on(task_id: str, target_id: str) -> bool:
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
        pending.extend(load_task(current).blockedBy)
    return False


# 【s13 新增】只能加依赖,不能减(减依赖会让已开工的人突然被"重新阻塞")。
def update_task(task_id: str, addBlockedBy: list[str]) -> Task:
    """Add dependency edges after create_task has returned real task IDs."""
    if not isinstance(addBlockedBy, list):
        raise ValueError("addBlockedBy must be a list of task IDs")

    with task_store_lock():
        task = load_task(task_id)
        if task.status != "pending" or task.owner is not None:
            raise ValueError(
                f"Task {task_id} dependencies can only be updated while "
                "pending and unowned"
            )

        dependencies = list(dict.fromkeys(addBlockedBy))
        for dependency in dependencies:
            if dependency == task_id:
                raise ValueError("Task cannot depend on itself")
            if not _task_path(dependency).is_file():
                raise ValueError(f"Dependency not found: {dependency}")
            if dependency not in task.blockedBy and _task_depends_on(
                dependency, task_id
            ):
                raise ValueError(
                    f"Dependency cycle detected: {task_id} -> {dependency}"
                )

        task.blockedBy.extend(
            dependency for dependency in dependencies
            if dependency not in task.blockedBy
        )
        save_task(task)
        return task


# 【s13 新增】原子落盘:先写同目录临时文件再 os.replace(同盘 rename 是原子的)。
# 直接往上写会出现"teammate 读到半截 JSON"的偶发崩溃。临时文件名带 pid 和线程号,
# 避免多个线程的临时文件互相覆盖。
def save_task(task: Task):
    with task_store_lock():
        path = _task_path(task.id)
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(asdict(task), indent=2), encoding="utf-8"
            )
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


# 【s13 新增】读取时顺手校验 id 与 status:把"文件被手改坏"变成明确的报错,
# 而不是让状态机在后面某处莫名其妙地卡住。
def load_task(task_id: str) -> Task:
    with task_lock:
        data = json.loads(_task_path(task_id).read_text(encoding="utf-8"))
        task = Task(**data)
        if task.id != task_id:
            raise ValueError(f"Task file ID does not match {task_id}")
        if task.status not in {"pending", "in_progress", "completed"}:
            raise ValueError(f"Invalid task status: {task.status}")
        return task


# 【s13 新增】每次调用全量扫目录、全量反序列化:任务板"文件即真相",不做内存缓存,
# 这样 Lead 和 teammate 看到的永远是同一份状态(代价是 O(任务数) 次读盘)。
def list_tasks() -> list[Task]:
    with task_lock:
        if not TASKS_DIR.exists():
            return []
        if not TASKS_ROOT.is_relative_to(WORKDIR.resolve()):
            raise ValueError("Tasks directory escapes workspace")
        return [load_task(path.stem)
                for path in sorted(TASKS_DIR.glob("task_*.json"))]


def get_task(task_id: str) -> str:
    # 【s13 新增】完整详情走 JSON,给模型看全字段(subject/description/blockedBy)。
    """Return full task details as JSON."""
    task = load_task(task_id)
    return json.dumps(asdict(task), indent=2)


# 【s13 新增】依赖判定。缺失的依赖文件一律按"未完成"处理(fail closed),
# 否则删掉依赖文件就能把任务误判成可开工。
def can_start(task_id: str) -> bool:
    """Check if all blockedBy dependencies are completed.
    Missing dependencies are treated as blocked."""
    task = load_task(task_id)
    for dep_id in task.blockedBy:
        try:
            dep_path = _task_path(dep_id)
        except ValueError:
            return False
        if not dep_path.exists():
            return False
        if load_task(dep_id).status != "completed":
            return False
    return True


# 【s13 新增】"一个 owner 同时只能有一件事"的判定基础(s12 没有 owner 概念)。
# 前者查磁盘上的任务状态,后者算还没完成的依赖,垃圾任务就靠它俩挡在 claim 之外。
def _owner_in_progress(owner: str) -> Task | None:
    return next((task for task in list_tasks()
                 if task.status == "in_progress" and task.owner == owner), None)


def _incomplete_dependencies(task: Task) -> list[str]:
    incomplete = []
    for dep_id in task.blockedBy:
        try:
            dep_path = _task_path(dep_id)
        except ValueError:
            incomplete.append(dep_id)
            continue
        if not dep_path.exists() or load_task(dep_id).status != "completed":
            incomplete.append(dep_id)
    return incomplete


# 【s13 新增】并发核心:整个"检查 -> 写任务 -> 写 assignment"必须在同一个
# task_store_lock 里做完。否则两个 teammate 会同时通过 status == pending 检查,
# 一起抢到同一个任务(本章最典型的竞态)。
# 四道前置校验依次是:任务还 pending / 没人认领 / owner 手头没活儿 / 依赖已完成。
# 注意这里同时写了三处状态:task.json(磁盘)、teammate_assignments(内存 lease)、
# assignment_versions(让旧审批失效),漏一处就会状态分裂。
def claim_task(task_id: str, owner: str = "agent") -> str:
    """Atomically claim one task and bind the owner's filesystem cwd."""
    with task_store_lock():
        task = load_task(task_id)
        if task.status != "pending":
            return f"Task {task_id} is {task.status}, cannot claim"
        if task.owner:
            return f"Task {task_id} is already owned by {task.owner}"
        assignment = teammate_assignments.get(owner)
        if assignment:
            return (f"Owner {owner} must finish the current work turn for "
                    f"{assignment['task_id']} before claiming another task")
        current = _owner_in_progress(owner)
        if current:
            return (f"Owner {owner} must complete {current.id} before "
                    "claiming another task")
        if not can_start(task_id):
            return f"Blocked by: {_incomplete_dependencies(task)}"
        cwd, error = task_worktree_cwd(task)
        if error:
            return f"Cannot claim {task_id}: {error}"
        task.owner = owner
        task.status = "in_progress"
        save_task(task)
        teammate_assignments[owner] = {"task_id": task.id, "cwd": cwd}
        advance_assignment_version(owner)
    print(f"  [claim] {task.subject} -> in_progress (owner: {owner})")
    return f"Claimed {task.id} ({task.subject})"


# 【s13 新增】只有 owner 本人能完成;若它欠着计划(required/pending/rejected)
# 则拒绝完成,避免"没批准就交付"。
# 坑:完成任务后这里故意不立即删除 assignment,而是等模型这一轮 turn 结束后由
# release_completed_assignment 释放 —— 否则同一轮里后续工具调用会突然丢掉 cwd。
def complete_task(task_id: str, owner: str = "agent") -> str:
    """Complete an assignment only when the caller owns it."""
    with task_store_lock():
        task = load_task(task_id)
        if task.status != "in_progress":
            return f"Task {task_id} is {task.status}, cannot complete"
        if task.owner != owner:
            return (f"Task {task_id} is owned by {task.owner}, "
                    f"not {owner}; cannot complete")
        gate = globals().get("plan_gates", {}).get(owner, "not_required")
        if gate in {"required", "pending", "rejected"}:
            return f"Task {task_id} cannot complete while plan status is {gate}"
        assignment = teammate_assignments.get(owner)
        if not assignment or assignment.get("task_id") != task.id:
            cwd, error = task_worktree_cwd(task)
            if error:
                return f"Task {task_id} cannot complete: {error}"
            teammate_assignments[owner] = {"task_id": task.id, "cwd": cwd}
        task.status = "completed"
        save_task(task)
        # 【s13 新增】顺手算一遍被解锁的任务,让 Lead 在同一轮就能看到下一步该派谁。
        unblocked = [t.subject for t in list_tasks()
                     if t.status == "pending" and t.blockedBy and can_start(t.id)]
    print(f"  [complete] {task.subject}")
    msg = f"Completed {task.id} ({task.subject})"
    if unblocked:
        msg += f"\nUnblocked: {', '.join(unblocked)}"
        print(f"  [unblocked] {', '.join(unblocked)}")
    return msg


# -- Task-bound Worktrees --
# 【s13 新增】整块是新的(s12 完全没有隔离工作目录的概念)。
# 解决的问题:多个 teammate 并行改同一个仓库时,会互相踩同一批文件、互相看到对方
# 写了一半的代码。做法是给一个任务绑一个 git worktree(.worktrees/<name>,
# 分支 wt/<name>),teammate 的工具默认 cwd 就落到那份 checkout 里。
# 三个必须说清的坑:
#   1) worktree 只是"换个默认目录",不是沙箱 —— 绝对路径照样能写出去;
#   2) 分支和未提交改动一律不自动丢弃,删除前要显式 discard_changes;
#   3) 创建/删除都是"多步 git 操作",中途失败只能报"部分成功"交人工收拾。

WORKTREES_DIR = WORKDIR / ".worktrees"
WORKTREES_ROOT = WORKTREES_DIR.resolve()
VALID_WORKTREE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


# 【s13 新增】名字最终会变成目录名和 git 分支名,所以白名单 + 拒绝 "..",
# 避免 ../ 把 checkout 建到工作区外面去。
def validate_worktree_name(name: str) -> str | None:
    if not isinstance(name, str) or not VALID_WORKTREE_NAME.fullmatch(name):
        return ("worktree name must be 1-64 letters, digits, dots, "
                "underscores, or dashes, and start with a letter or digit")
    if name in {".", ".."} or ".." in name:
        return "worktree name cannot contain '..'"
    return None


# 【s13 新增】解析后再次确认仍在 .worktrees 之内,且不等于根目录本身。
def _worktree_path(name: str) -> Path:
    path = (WORKTREES_DIR / name).resolve()
    if (not WORKTREES_ROOT.is_relative_to(WORKDIR.resolve())
            or not path.is_relative_to(WORKTREES_ROOT)
            or path == WORKTREES_ROOT):
        raise ValueError(f"Worktree path escapes directory: {name!r}")
    return path


# 【s13 新增】固定命名 wt/<name>:既便于 git 侧识别"这是 worktree 的分支",
# 也让 _registered_worktree 能用期望分支反向校验目录归属。
def _worktree_branch(name: str) -> str:
    return f"wt/{name}"


# 【s13 新增】统一的 git 调用入口。
# 用列表参数而不是 shell=True,避免命令注入;s12 的 bash 工具是整串 shell 执行,
# 这里必须换成参数数组。_run_git 保留原始输出供解析,run_git 才对模型截断到 5000 字符。
def _run_git(args: list[str], cwd: Path | None = None) -> tuple[bool, str]:
    """Run Git without shell interpolation and preserve machine output."""
    try:
        result = subprocess.run(
            ["git", *args], cwd=cwd or WORKDIR,
            capture_output=True, text=True, errors="replace", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    output = (result.stdout + result.stderr).strip()
    return result.returncode == 0, output or "(no output)"


# 【s13 新增】面向模型的薄包装:只负责截断输出长度,不改变 git 侧的真实结果。
def run_git(args: list[str], cwd: Path | None = None) -> tuple[bool, str]:
    """Run Git and bound only the text returned to the model."""
    ok, output = _run_git(args, cwd)
    return ok, output[:5000]


# 【s13 新增】读 git worktree 注册表。
# 为什么不信目录存在就够了:worktree 目录可能是残留/手工拷贝的,只有 git 自己的
# 注册表 + 期望分支(refs/heads/wt/<name>)都对上,才算"这个 worktree 是我的"。
def _registered_worktrees() -> tuple[dict[Path, dict[str, str]], str | None]:
    ok, output = _run_git(["worktree", "list", "--porcelain"])
    if not ok:
        return {}, f"cannot read Git worktree registry: {output}"
    entries: dict[Path, dict[str, str]] = {}
    current: dict[str, str] = {}
    for line in output.splitlines() + [""]:
        if not line:
            raw_path = current.get("worktree")
            if raw_path:
                entries[Path(raw_path).resolve()] = current
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    return entries, None


# 【s13 新增】校验某个 name 是否是一个"可信的、已注册的、分支正确的" worktree。
def _registered_worktree(name: str) -> tuple[Path | None, str | None]:
    try:
        path = _worktree_path(name)
    except ValueError as exc:
        return None, str(exc)
    entries, error = _registered_worktrees()
    if error:
        return None, error
    if path not in entries:
        return None, f"worktree '{name}' is not registered with Git"
    if not path.is_dir():
        return None, f"worktree '{name}' is missing at {path}"
    expected_branch = f"refs/heads/{_worktree_branch(name)}"
    if entries[path].get("branch") != expected_branch:
        return None, (f"worktree '{name}' is not registered on expected "
                      f"branch '{_worktree_branch(name)}'")
    return path, None


# 【s13 新增】任务 -> 工作目录。没绑 worktree 就用主工作区;绑了但 worktree 坏了
# 就"失败关闭"(返回错误而不是悄悄退回主工作区),否则会有人在错误的目录里改代码。
def task_worktree_cwd(task: Task) -> tuple[Path, str | None]:
    """Resolve a task cwd, failing closed for broken worktree bindings."""
    if not task.worktree:
        return WORKDIR, None
    path, error = _registered_worktree(task.worktree)
    return (path or WORKDIR), error


# 【s13 新增】所有文件/shell 工具的唯一 cwd 来源(Lead 用 "agent",teammate 用名字)。
# 它同时做三件事:补齐 lease、核对任务仍在 in_progress/completed 且 owner 没变、
# 校验 cwd 与登记时一致。这层校验是为了挡住"任务被别人回收后还拿旧 lease 写文件"。
# 坑:任何一项对不上都直接抛错,调用方必须把它转成工具错误文本,不能忽略。
def assignment_cwd(owner: str) -> Path:
    with task_lock:
        assignment = teammate_assignments.get(owner)
        task = _owner_in_progress(owner)
        if task and (not assignment or assignment.get("task_id") != task.id):
            cwd, error = task_worktree_cwd(task)
            if error:
                raise ValueError(error)
            assignment = {"task_id": task.id, "cwd": cwd}
            teammate_assignments[owner] = assignment
        elif not assignment:
            return WORKDIR
        task = load_task(str(assignment["task_id"]))
        if task.status not in {"in_progress", "completed"} or task.owner != owner:
            raise ValueError(f"Assignment for {owner} is no longer active")
        cwd, error = task_worktree_cwd(task)
        if error:
            raise ValueError(error)
        if cwd.resolve() != Path(assignment["cwd"]).resolve():
            raise ValueError(f"Assignment cwd changed for task {task.id}")
        return cwd


# 【s13 新增】只在"模型这一轮说完了"的边界释放 cwd lease(见 agent_loop 与
# TeammateRuntime.work 的调用点)。提前释放会让同一轮后续工具调用找不到目录。
def release_completed_assignment(owner: str) -> bool:
    """Release a completed cwd lease only at a model turn boundary."""
    with task_lock:
        assignment = teammate_assignments.get(owner)
        if not assignment:
            return False
        task = load_task(str(assignment["task_id"]))
        if task.status != "completed" or task.owner != owner:
            return False
        teammate_assignments.pop(owner, None)
        advance_assignment_version(owner)
        if owner in globals().get("plan_gates", {}):
            globals()["plan_gates"][owner] = "not_required"
        return True


# 【s13 新增】teammate 线程退出/异常时的兜底:手上的任务退回 pending 并清掉 owner,
# 避免"人已经没了,任务永远挂在 in_progress"这种僵尸状态。
# 放在 finally 里并吞掉异常,是因为清理流程本身失败也不能再抛出去。
def release_teammate_assignment(owner: str):
    """Return abandoned teammate work to the task board on thread exit."""
    with task_lock:
        try:
            task = _owner_in_progress(owner)
            if task:
                task.status = "pending"
                task.owner = None
                save_task(task)
        finally:
            teammate_assignments.pop(owner, None)
            advance_assignment_version(owner)
            if owner in globals().get("plan_gates", {}):
                globals()["plan_gates"][owner] = "not_required"


# 【s13 新增】创建并绑定 worktree。顺序很关键:先把所有检查做完(名字、任务状态、
# 名字是否被别的任务占用、路径是否已存在、仓库根、分支名合法性、分支是否已存在、
# git 注册表),再真的执行 git worktree add —— 只要动过 git,失败就会留下残留物。
# 两个"部分成功"分支是本章必须承认的现实:git 侧成功了但任务绑定失败(继续保留
# git 数据让用户自己处理)、或者 git 报错但已经产生了 checkout/分支(不主动删除)。
def create_worktree(name: str, task_id: str) -> str:
    """Create and bind a dedicated worktree after all inputs validate."""
    error = validate_worktree_name(name)
    if error:
        return f"Error: {error}"
    try:
        path = _worktree_path(name)
        task_path = _task_path(task_id)
    except ValueError as exc:
        return f"Error: {exc}"
    branch = _worktree_branch(name)

    with task_lock:
        if not task_path.exists():
            return f"Error: Task {task_id} not found"
        task = load_task(task_id)
        if task.status != "pending" or task.owner is not None:
            return f"Error: Task {task_id} must be pending and unowned"
        if task.worktree:
            return f"Error: Task {task_id} already uses worktree '{task.worktree}'"
        if any(t.worktree == name for t in list_tasks() if t.id != task_id):
            return f"Error: Worktree '{name}' is already bound to another task"
        if path.exists():
            return f"Error: Worktree path already exists: {path}"

        ok, root = run_git(["rev-parse", "--show-toplevel"])
        if not ok or Path(root).resolve() != WORKDIR.resolve():
            return "Error: Working directory must be the root of a Git repository"
        ok, branch_check = run_git(["check-ref-format", "--branch", branch])
        if not ok:
            return f"Error: Invalid worktree branch '{branch}': {branch_check}"
        exists, _ = run_git(["show-ref", "--verify", "--quiet",
                             f"refs/heads/{branch}"])
        if exists:
            return f"Error: Branch '{branch}' already exists"
        entries, registry_error = _registered_worktrees()
        if registry_error:
            return f"Error: {registry_error}"
        if path in entries:
            return f"Error: Worktree path is already registered: {path}"

        WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
        ok, result = run_git(["worktree", "add", "-b", branch,
                              str(path), "HEAD"])
        if not ok:
            entries, registry_error = _registered_worktrees()
            branch_exists, _ = run_git(
                ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
            )
            artifacts = []
            if path.exists():
                artifacts.append(f"checkout path '{path}'")
            if registry_error is None and path in entries:
                artifacts.append("registered Git worktree")
            if branch_exists:
                artifacts.append(f"branch '{branch}'")
            if artifacts:
                return (
                    "Partial operation: git worktree add reported an error "
                    f"after leaving {', '.join(artifacts)}. Task {task_id} "
                    "remains unbound and no Git data was deleted. Run "
                    f"`git worktree list`, inspect '{path}' and '{branch}', "
                    "then keep or remove those artifacts manually after "
                    f"preserving any work. Git error: {result}"
                )
            return f"Git error: {result}"

        try:
            task.worktree = name
            save_task(task)
        except Exception as exc:
            return (f"Partial success: Worktree '{name}' was created at "
                    f"{path} on branch '{branch}', but task binding failed: "
                    f"{exc}. Git data was retained for manual recovery.")

    print(f"  \033[33m[worktree] created: {name} at {path}\033[0m")
    return f"Worktree '{name}' created at {path} for task {task_id}"


# 【s13 新增】删除 worktree,但永远保留分支。
# 三道闸门:任务必须已完成、没有 teammate 还租着这个目录、没有未提交改动(除非显式
# discard_changes)。坑:git worktree remove 之后还要把任务上的 worktree 字段清空,
# 这一步失败同样只能报"部分成功",因为磁盘上的 checkout 已经没了。
def remove_worktree(name: str, discard_changes: bool = False) -> str:
    """Remove a registered checkout while always retaining its branch."""
    error = validate_worktree_name(name)
    if error:
        return f"Error: {error}"

    with task_lock:
        path, error = _registered_worktree(name)
        if error:
            return f"Error: {error}"
        bound = [task for task in list_tasks() if task.worktree == name]
        if not bound:
            return f"Error: Worktree '{name}' is not bound to a task"
        active = [task for task in bound if task.status != "completed"]
        if active:
            return (f"Error: Worktree '{name}' is bound to active task "
                    f"{active[0].id}; complete it before removal")
        leased = [owner for owner, assignment in teammate_assignments.items()
                  if Path(assignment["cwd"]).resolve() == path.resolve()]
        if leased:
            return (f"Error: Worktree '{name}' is still in use by "
                    f"{', '.join(sorted(leased))}; wait for the turn to end")
        ok, status = run_git(
            ["status", "--porcelain", "--ignored"], cwd=path
        )
        if not ok:
            return f"Error: Cannot verify worktree '{name}' status: {status}"
        if status != "(no output)" and not discard_changes:
            changed = len([line for line in status.splitlines() if line.strip()])
            return (f"Error: Worktree '{name}' has {changed} uncommitted "
                    "change(s); preserve or discard them manually")

        args = ["worktree", "remove"]
        if discard_changes:
            args.append("--force")
        args.append(str(path))
        ok, result = run_git(args)
        if not ok:
            return f"Git error: {result}"

        try:
            for task in bound:
                task.worktree = None
                save_task(task)
        except Exception as exc:
            return (f"Partial success: Worktree '{name}' was removed and "
                    f"branch '{_worktree_branch(name)}' retained, but task "
                    f"unbinding failed: {exc}. Manual recovery is required.")

    print(f"  [worktree] removed: {name}; branch retained")
    return f"Worktree '{name}' removed; branch '{_worktree_branch(name)}' retained"


# -- System Prompt --
# 【s13 改动】s12 是一条拼好的 SYSTEM 字符串;s13 拆成 PROMPT_SECTIONS 分节,
# 主要是为了那条很长的 "teams" 规则可以单独维护。要点:
#   tasks  —— 必须先 create_task 拿到真实 ID,再用 update_task 连依赖(模型爱编 ID);
#   teams  —— 先向用户提出组队方案并等确认,别自作主张 spawn;
#              spawn 后本轮就结束,靠团队事件唤醒,不要在循环里轮询状态。

ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
PROMPT_SECTIONS = {
    "identity": f"You are a coding agent. Act, don't explain. Environment: {ENVIRONMENT_PROMPT}.",
    "tools": "Available tools: bash, read_file, write_file, edit_file, glob, "
             "create_task, update_task, list_tasks, get_task, claim_task, "
             "complete_task, "
             "spawn_teammate, list_teammates, send_message, request_shutdown, "
             "request_plan, review_plan, create_worktree.",
    "tasks": (
        "Create all task nodes first. Only after create_task returns "
        "runtime-generated IDs, use update_task with those exact IDs to add "
        "dependencies. Only the Lead changes task dependencies."
    ),
    "teams": (
        "When parallel work would help, first propose a small team with clear "
        "responsibilities and wait for the user's confirmation. Do not call "
        "spawn_teammate before the user confirms. After confirmation, delegate "
        "independent work by creating a Task for each parallel change. Pass "
        "task_id to spawn_teammate when assigning ready work, then "
        "create a task-bound worktree only when a separate working directory "
        "would prevent conflicting edits. A teammate must complete its current "
        "Task before claiming another. A worktree changes tool default cwd "
        "only; it is not a sandbox. Worktree removal stays with the host or "
        "user. After spawning a teammate, end the current turn instead of "
        "polling its status; the runtime will deliver team events and wake the "
        "Lead. React to those events, and shut teammates down when "
        "coordination is complete."
    ),
    "workspace": f"Working directory: {WORKDIR}",
}

SYSTEM = "\n\n".join(PROMPT_SECTIONS.values())


# -- Base Tools --
# 【s13 改动】五个基础工具与 s12 逻辑相同,但做了两处必要改造:
#   1) 每个 run_* 都多一个 cwd 形参(teammate 要在自己的 worktree 里干活);
#   2) 抽出 safe_path,把"越界判断"的基准从全局 WORKDIR 改成当前 cwd 的父目录,
#      同时 edit_file 从"替换第一次出现"改成"必须恰好命中 1 次",歧义编辑直接报错。

def safe_path(p: str, cwd: Path | None = None) -> Path:
    base = (cwd or WORKDIR).resolve()
    path = (base / p).resolve()
    if not path.is_relative_to(base):
        raise ValueError(f"Path escapes workspace: {p}")
    return path


def run_bash(command: str, cwd: Path | None = None) -> str:
    # 【s13 改动】与上一章基本相同的 bash 执行,只多了 cwd 形参(默认仍是 WORKDIR)。
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=cwd or WORKDIR,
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


def run_read(path: str, limit: int | None = None,
             cwd: Path | None = None) -> str:
    try:
        lines = safe_path(path, cwd).read_text(encoding="utf-8").splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def run_write(path: str, content: str, cwd: Path | None = None) -> str:
    try:
        fp = safe_path(path, cwd)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str,
             cwd: Path | None = None) -> str:
    try:
        target = safe_path(path, cwd)
        content = target.read_text(encoding="utf-8")
        count = content.count(old_text)
        if count != 1:
            return f"Error: Expected 1 occurrence, found {count}"
        target.write_text(content.replace(old_text, new_text), encoding="utf-8")
        return f"Edited {path}"
    except Exception as exc:
        return f"Error: {exc}"


def run_glob(pattern: str, cwd: Path | None = None) -> str:
    try:
        base = (cwd or WORKDIR).resolve()
        matches = [
            str(path.relative_to(base))
            for path in sorted(base.glob(pattern))
            if path.resolve().is_relative_to(base)
        ]
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) or "No files found"
    except Exception as exc:
        return f"Error: {exc}"


# 【s13 新增】Lead 侧的 cwd 解析:每次工具调用都重新问一遍"我现在的任务目录是哪儿",
# 而不是在会话开始缓存一个 Path —— 因为 Lead 可能中途认领/完成任务、换了 worktree。
def _agent_cwd() -> tuple[Path | None, str | None]:
    try:
        return assignment_cwd("agent"), None
    except (FileNotFoundError, ValueError) as exc:
        return None, f"Error: Invalid task assignment: {exc}"


# 【s13 新增】五个 run_agent_* 是"带 assignment 的包装层",注册进 TOOL_HANDLERS 的
# 是它们而不是 run_bash 等原始实现:s12 里工具直接吃全局 WORKDIR,这里必须先解析 cwd。
# 解析失败就把错误文本当工具结果返回给模型,而不是抛异常打断整个 loop。
def run_agent_bash(command: str) -> str:
    cwd, error = _agent_cwd()
    return error or run_bash(command, cwd)


def run_agent_read(path: str, limit: int | None = None) -> str:
    cwd, error = _agent_cwd()
    return error or run_read(path, limit, cwd)


def run_agent_write(path: str, content: str) -> str:
    cwd, error = _agent_cwd()
    return error or run_write(path, content, cwd)


def run_agent_edit(path: str, old_text: str, new_text: str) -> str:
    cwd, error = _agent_cwd()
    return error or run_edit(path, old_text, new_text, cwd)


def run_agent_glob(pattern: str) -> str:
    cwd, error = _agent_cwd()
    return error or run_glob(pattern, cwd)


# -- Task Tools --
# 【s13 新增】文件系统工具只操作工作区,任务工具操作的是"状态机"。
# 这一层 run_* 统一把内部异常翻译成 "Error: ..." 文本回给模型 ——
# 状态机的非法操作(抢不到、不能完成)是正常的业务分支,不应该炸掉 agent loop。

def run_create_task(subject: str, description: str = "") -> str:
    task = create_task(subject, description)
    print(f"  \033[34m[create] {task.subject}\033[0m")
    return f"Created {task.id}: {task.subject}"


def run_update_task(task_id: str, addBlockedBy: list[str]) -> str:
    try:
        task = update_task(task_id, addBlockedBy)
    except ValueError as exc:
        return f"Error: {exc}"
    except FileNotFoundError:
        return f"Error: Task {task_id} not found"
    dependencies = ", ".join(task.blockedBy) or "(none)"
    print(f"  \033[34m[update] {task.subject} blockedBy: {dependencies}\033[0m")
    return f"Updated {task.id} blockedBy: {dependencies}"


def run_list_tasks() -> str:
    tasks = list_tasks()
    if not tasks:
        return "No tasks. Use create_task to add some."
    lines = []
    for t in tasks:
        icon = {"pending": "[ ]", "in_progress": "[~]",
                "completed": "[x]"}.get(t.status, "[?]")
        deps = f" (blockedBy: {', '.join(t.blockedBy)})" if t.blockedBy else ""
        owner = f" [{t.owner}]" if t.owner else ""
        worktree = f" (worktree: {t.worktree})" if t.worktree else ""
        lines.append(f"  {icon} {t.id}: {t.subject} "
                     f"[{t.status}]{owner}{deps}{worktree}")
    return "\n".join(lines)


def run_get_task(task_id: str) -> str:
    try:
        return get_task(task_id)
    except ValueError as exc:
        return f"Error: {exc}"
    except FileNotFoundError:
        return f"Error: Task {task_id} not found"


def run_claim_task(task_id: str) -> str:
    try:
        return claim_task(task_id, owner="agent")
    except ValueError as exc:
        return f"Error: {exc}"
    except FileNotFoundError:
        return f"Error: Task {task_id} not found"


def run_complete_task(task_id: str) -> str:
    try:
        return complete_task(task_id, owner="agent")
    except ValueError as exc:
        return f"Error: {exc}"
    except FileNotFoundError:
        return f"Error: Task {task_id} not found"


# -- MessageBus and Team Protocols --
# 【s13 新增】整块替换 s12 的 cron 队列:从"时间触发的队列"变成"agent 之间的邮箱"。
# 设计取舍:
#   - 每个 agent 一个 .mailboxes/<name>.jsonl,一行一条消息 JSON;
#   - 读取即删除(destructive read)+ 读的同时 unlink,所以同一条消息不会被消费两次,
#     但也意味着"读失败就丢消息" —— 这就是为什么读之前要先判断文件存在;
#   - 只保证"至少一次投递到文件",不保证对方立刻处理,协议层面再靠 request_id 配对。


MAILBOX_DIR = WORKDIR / ".mailboxes"
MAILBOX_ROOT = MAILBOX_DIR.resolve()
VALID_AGENT_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RESERVED_TEAMMATE_NAMES = {"lead", "agent"}


# 【s13 新增】名字即文件名,必须白名单;另外 lead / agent 是运行时保留名,
# 不允许被 teammate 占用,否则邮箱会互相覆盖。
def is_valid_agent_name(name: str) -> bool:
    return bool(VALID_AGENT_NAME.fullmatch(name))


# 【s13 新增】线程安全的文件邮箱。
# send: 追加一行 JSON 并 notify_all 唤醒等在这条邮箱上的线程;
# read_inbox: 读出全部消息后把文件 unlink(破坏性读取,消费即消失);
# wait_for_messages: Condition 等待 + 超时兜底,timeout=None 表示死等。
# 坑:
#   - 只在一个进程内通知;跨进程写文件不会 notify,所以必须带 timeout 轮询;
#   - _read_unlocked 的名字就是在提醒:调用它时必须已经持有 self._lock,
#     peek 内部再取锁(RLock 可重入)才不会被自己阻塞;
#   - 消息体里的 non-ASCII 用 ensure_ascii 转义写出,和读端 json.loads 对得上。
class MessageBus:
    """Thread-safe file mailboxes with destructive reads."""

    def __init__(self):
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)

    def _path(self, agent: str) -> Path:
        if not is_valid_agent_name(agent):
            raise ValueError(f"Invalid mailbox recipient: {agent!r}")
        path = (MAILBOX_DIR / f"{agent}.jsonl").resolve()
        if not path.is_relative_to(MAILBOX_ROOT):
            raise ValueError(f"Mailbox path escapes directory: {agent!r}")
        return path

    def _read_unlocked(self, agent: str) -> list[dict]:
        inbox = self._path(agent)
        if not inbox.exists():
            return []
        msgs = [json.loads(line) for line in inbox.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        inbox.unlink()
        return msgs

    def send(self, from_agent: str, to_agent: str, content: str,
             msg_type: str = "message", metadata: dict | None = None):
        msg = {"from": from_agent, "to": to_agent,
               "content": content, "type": msg_type,
               "ts": time.time(), "metadata": metadata or {}}
        with self._changed:
            MAILBOX_DIR.mkdir(parents=True, exist_ok=True)
            with self._path(to_agent).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(msg, ensure_ascii=True) + "\n")
            self._changed.notify_all()
        print(f"  [bus] {from_agent} -> {to_agent}: "
              f"({msg_type}) {content[:50]}")

    def read_inbox(self, agent: str) -> list[dict]:
        with self._lock:
            return self._read_unlocked(agent)

    def peek(self, agent: str) -> bool:
        with self._lock:
            inbox = self._path(agent)
            return inbox.exists() and inbox.stat().st_size > 0

    def wait_for_messages(self, agent: str,
                          timeout: float | None = None) -> list[dict]:
        """Block until the agent has messages or timeout expires."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._changed:
            while not self.peek(agent):
                remaining = (None if deadline is None
                             else deadline - time.monotonic())
                if remaining is not None and remaining <= 0:
                    return []
                self._changed.wait(remaining)
            return self._read_unlocked(agent)


BUS = MessageBus()

# 【s13 新增】团队级共享状态(全部受 team_lock 保护):
#   active_teammates  名字 -> working | waiting_approval | idle | stopping,
#                     也是"这个 teammate 是否存在"的唯一权威来源;
#   plan_gates        名字 -> not_required | required | pending | approved | rejected;
#   plan_request_ids  名字 -> 当前有效的计划请求号(用来拒绝过期回复)。
# 坑:这三张表和任务板(磁盘)、assignment(内存)是四份状态,跨表操作必须拿同一把锁
# 并在同一临界区里改完,不然会出现"计划已批准但 gate 还是 pending"的悬挂状态。
active_teammates: dict[str, str] = {}
plan_gates: dict[str, str] = {}
plan_request_ids: dict[str, str] = {}
team_lock = threading.RLock()


# 【s13 新增】一次协议交互的完整记录(request/response 两阶段)。
# work_version + task_id 是为了回答"这条请求属于哪一次分配":旧任务的批准绝不能
# 作用到新任务上。s12 没有跨 agent 交互,自然也没有这类配对状态。
@dataclass
class ProtocolState:
    request_id: str
    type: str
    sender: str
    target: str
    status: str
    payload: str
    work_version: int | None = None
    task_id: str | None = None
    created_at: float = field(default_factory=time.time)


# 【s13 新增】待配对请求表:request_id -> ProtocolState。
# 只增不自动清(除 shutdown/plan 处理完保留 status),方便排查"为什么回复被忽略"。
pending_requests: dict[str, ProtocolState] = {}


# 【s13 新增】生成人可读的 6 位请求号,冲突就重抽(数量小,循环风险可忽略)。
def new_request_id() -> str:
    while True:
        request_id = f"req_{random.randint(0, 999999):06d}"
        if request_id not in pending_requests:
            return request_id


# 【s13 新增】协议配对的"守门人":四个条件全中才算有效回复 ——
# 请求号存在、回复类型和请求类型匹配、收发双方正好是原请求的反向、
# 请求还处于 pending(没被重复处理)。任一不符只打印日志返回 False,
# 绝不静默改状态,否则一条伪造/过期的回复就能解锁 teammate。
def match_response(response_type: str, request_id: str, approve: bool,
                   from_agent: str, to_agent: str) -> bool:
    """Match one protocol response to one pending request."""
    with team_lock:
        state = pending_requests.get(request_id)
        if not state:
            print(f"  [protocol] unknown request_id: {request_id}")
            return False
        expected = {
            "shutdown": "shutdown_response",
            "plan_approval": "plan_approval_response",
        }[state.type]
        if response_type != expected:
            print(f"  [protocol] expected {expected}, got {response_type}")
            return False
        if from_agent != state.target or to_agent != state.sender:
            print(f"  [protocol] {request_id} responder mismatch")
            return False
        if state.status != "pending":
            print(f"  [protocol] {request_id} already {state.status}")
            return False
        state.status = "approved" if approve else "rejected"
    print(f"  [protocol] {request_id} -> {state.status}")
    return True


# 【s13 新增】Lead 侧收件箱:先把 *_response 类消息拿去配对更新协议状态,
# 再原样交给模型。顺序很重要 —— 状态必须先更新,模型这一轮看到的 gate 才是新的。
def consume_lead_inbox() -> list[dict]:
    """Consume Lead events and update protocol state before model delivery."""
    msgs = BUS.read_inbox("lead")
    for msg in msgs:
        metadata = msg.get("metadata", {})
        request_id = metadata.get("request_id", "")
        if request_id and msg.get("type", "").endswith("_response"):
            match_response(msg["type"], request_id,
                           metadata.get("approve", False),
                           msg.get("from", ""), msg.get("to", ""))
    return msgs


# 【s13 新增】把一堆邮箱消息压成一段 [Team events] 文本塞进 user 消息。
# 带 request_id 是为了让 Lead 能用 review_plan 精确回应某一条,而不是靠自然语言猜。
def format_team_events(msgs: list[dict]) -> str:
    lines = []
    for msg in msgs:
        metadata = msg.get("metadata", {})
        request_id = metadata.get("request_id")
        suffix = f" request_id={request_id}" if request_id else ""
        lines.append(
            f"[{msg['type']}{suffix}] {msg['from']}: {msg['content']}"
        )
    return "[Team events]\n" + "\n".join(lines)


# 【s13 新增】从 assistant content 里取第一段文本,既兼容 SDK 对象也兼容 dict
# (历史里手写进去的错误消息是 dict,API 返回的是对象,两种都会遇到)。
def _last_assistant_text(content) -> str:
    for block in content:
        if getattr(block, "type", None) == "text":
            return block.text.strip()
        if isinstance(block, dict) and block.get("type") == "text":
            return str(block.get("text", "")).strip()
    return ""


# 【s13 新增】(work_version, task_id) 这一对是"当前这次分配"的身份指纹,
# 用于校验迟到的计划/审批是不是还属于现在这件事。
def current_work_identity(owner: str) -> tuple[int, str | None]:
    with task_lock:
        assignment = teammate_assignments.get(owner)
        task_id = str(assignment["task_id"]) if assignment else None
        return assignment_versions.get(owner, 0), task_id


# 【s13 新增】teammate 提交计划:落一份 ProtocolState,把 gate 置 pending,
# 再把请求通过邮箱发给 lead。注意锁顺序是先 task_lock 再 team_lock(全局统一),
# 反过来会和 claim_task/complete_task 形成死锁。
def _teammate_submit_plan(from_name: str, plan: str) -> str:
    with task_lock:
        assignment = teammate_assignments.get(from_name)
        task_id = str(assignment["task_id"]) if assignment else None
        work_version = assignment_versions.get(from_name, 0)
        with team_lock:
            if plan_gates.get(from_name) == "pending":
                return "A plan is already waiting for review."
            request_id = new_request_id()
            pending_requests[request_id] = ProtocolState(
                request_id=request_id,
                type="plan_approval",
                sender=from_name,
                target="lead",
                status="pending",
                payload=plan,
                work_version=work_version,
                task_id=task_id,
            )
            plan_gates[from_name] = "pending"
            plan_request_ids[from_name] = request_id
            active_teammates[from_name] = "waiting_approval"
    BUS.send(from_name, "lead", plan, "plan_approval_request",
             {"request_id": request_id})
    return f"Plan submitted ({request_id}). Wait for Lead's decision."


# 【s13 新增】teammate 的工具分发,和 Lead 的 execute_tool 平行的第二条通路。
# 与 s12 的 execute_tool 三点不同:
#   1) 写类工具(bash/write_file/edit_file)先过 plan gate,没批准直接拦;
#   2) 权限检查用 prompt_user=False —— 子线程没有终端,弹 input() 会永久卡死,
#      所以"需要用户确认"这件事变成一句"请让 Lead 执行";
#   3) trigger_hooks 传 skip_permission=True,否则 PreToolUse 里那个交互式
#      permission_hook 会被再跑一遍。
def _run_teammate_tool(name: str, block, handlers: dict) -> str:
    gate = plan_gates.get(name, "not_required")
    if block.name in {"bash", "write_file", "edit_file"}:
        if gate != "approved":
            if gate != "not_required":
                return (f"Blocked: plan status is {gate}. Submit or revise the "
                        "plan and wait for approval before changing the workspace.")
        blocked = check_permission(block, prompt_user=False)
        if blocked:
            return blocked
    handler = handlers.get(block.name)
    if not handler:
        return f"Unknown tool: {block.name}"
    trigger_hooks("PreToolUse", block, skip_permission=True)
    try:
        output = str(handler(**block.input))
    except Exception as exc:
        output = f"Error: {type(exc).__name__}: {exc}"
    trigger_hooks("PostToolUse", block, output)
    return output


# 【s13 新增】teammate 侧应用计划结果:校验"这是 Lead 发给我、且正好是当前这份计划、
# 且任务身份没变"才认。任何一项不符就返回"Ignored"提示,而不是改动 gate。
def apply_plan_response(name: str, msg: dict) -> tuple[bool, str]:
    """Apply only the Lead response for this teammate's current plan."""
    metadata = msg.get("metadata", {})
    request_id = metadata.get("request_id", "")
    work_version, task_id = current_work_identity(name)
    with team_lock:
        state = pending_requests.get(request_id)
        expected_id = plan_request_ids.get(name)
        valid = (
            msg.get("from") == "lead"
            and msg.get("to") == name
            and request_id == expected_id
            and state is not None
            and state.type == "plan_approval"
            and state.sender == name
            and state.target == "lead"
            and state.work_version == work_version
            and state.task_id == task_id
            and state.status in {"approved", "rejected"}
            and metadata.get("approve", False)
            == (state.status == "approved")
        )
        if not valid:
            return False, "[Ignored plan response: request mismatch]"
        plan_gates[name] = state.status
        active_teammates[name] = "working"
        plan_request_ids.pop(name, None)
        outcome = state.status
    return True, f"[Plan {outcome}] {msg['content']}"


# 【s13 新增】teammate 侧接受关闭请求:必须是 Lead 发给自己的、还 pending 的那一条。
# 收到后先置 stopping(防止重复处理/重复回执),再由 work() 返回 stop 结束线程。
def apply_shutdown_request(name: str, msg: dict) -> tuple[bool, str]:
    """Accept only a pending shutdown request sent by Lead to this teammate."""
    request_id = msg.get("metadata", {}).get("request_id", "")
    with team_lock:
        state = pending_requests.get(request_id)
        valid = (
            msg.get("from") == "lead"
            and msg.get("to") == name
            and state is not None
            and state.type == "shutdown"
            and state.sender == "lead"
            and state.target == name
            and state.status == "pending"
            and active_teammates.get(name) != "stopping"
        )
        if not valid:
            return False, "[Ignored shutdown request: request mismatch]"
        active_teammates[name] = "stopping"
    return True, request_id


# 【s13 新增】teammate 之间发消息:只允许发给 lead 或"还活着"的 teammate,
# 否则消息会静静躺在一个永远不会被读的邮箱文件里。
def _teammate_send_message(from_name: str, to: str, content: str) -> str:
    with team_lock:
        if to != "lead" and to not in active_teammates:
            return f"Agent '{to}' is not active"
    BUS.send(from_name, to, content)
    return f"Sent to {to}"


# -- Idle Task Discovery --
# 【s13 新增】teammate 空闲时自己去任务板找活儿,而不是靠 Lead 一条条派。
# 这样 Lead 派完 3 个任务就可以结束本轮,剩下的分派由"先做完的人接着领"完成。
# 代价:必须保证"领错"不会发生,所以下面三个函数都绕开已绑定坏 worktree 的任务。

IDLE_SCAN_INTERVAL = 2.0   # 空闲轮询间隔(秒):等消息的超时,也是扫任务板的节奏


# 【s13 新增】扫出"可开工"的任务:必须 pending、无 owner、依赖已完成,
# 且绑定的 worktree 仍然可用(坏了就不派,免得有人白干一轮)。
def scan_unclaimed_tasks() -> list[Task]:
    """Return ready tasks whose optional worktree binding is usable."""
    with task_lock:
        ready = []
        for task in list_tasks():
            if (task.status != "pending" or task.owner is not None
                    or not can_start(task.id)):
                continue
            _, error = task_worktree_cwd(task)
            if not error:
                ready.append(task)
        return ready


# 【s13 新增】优先"接着干自己的":被打断/重启的 teammate 应该续上原来的任务,
# 而不是又去抢一个新任务,把半成品晾在那里。
def resumable_task(owner: str) -> Task | None:
    """Return the owner's unfinished Task before looking for new work."""
    with task_lock:
        return _owner_in_progress(owner)


# 【s13 新增】认领下一个任务:先确认自己手上真的没活儿,再逐个尝试 claim_task。
# 这里的竞态由 claim_task 内部的双锁负责:两个 teammate 同时选中同一任务时,
# 后到的那个会因为 status 已变而失败,于是继续尝试下一个。
def claim_next_task(name: str) -> Task | None:
    """Claim the first still-available task, never a second assignment."""
    with task_lock:
        if teammate_assignments.get(name) or _owner_in_progress(name):
            return None
    for task in scan_unclaimed_tasks():
        result = claim_task(task.id, owner=name)
        if result.startswith("Claimed "):
            return load_task(task.id)
    return None


# -- Teammate Runtime --
# 【s13 新增】整块是新的:s12 的"agent"只有一条主循环,s13 每个 teammate 都是一条
# 常驻线程 + 自己独立的 messages 历史。核心纪律:
#   - 每个 teammate 只碰自己的 messages,共享状态一律走 BUS / 任务板 / team_lock;
#   - 有活儿干 work(),没活儿 wait_for_work(),两态之间不含忙等(靠 Condition 超时);
#   - 任何退出路径(正常/异常)都要 release assignment 并清掉团队表,否则僵尸任务。


class TeammateRuntime:
    """One persistent teammate with separate messages and WORK/IDLE phases."""

    def __init__(self, name: str, role: str, prompt: str,
                 task_id: str | None, require_plan: bool):
        # 【s13 新增】每个 teammate 有独立 system prompt 和独立 messages。
        # 首次 user 消息里直接写清 [Assigned task] / Work directory,是因为模型看不到
        # 任务板以外的东西;require_plan 时再追加一段"先交计划"的硬约束(与 gate 呼应)。
        self.name = name
        self.system = (
            f"You are '{name}', a {role}. Use tools to complete the assigned "
            "Task, then call complete_task and report a concise result. "
            "If the first user message contains [Assigned task], that Task is "
            "already claimed; do not call claim_task for it again. "
            "When asked for a plan, call submit_plan and wait for approval "
            "before bash or file changes. File and shell tools use the Task's "
            "working directory; that directory is not a sandbox. The runtime "
            "delivers your final text to Lead. Use send_message only for "
            "intermediate coordination, and address the coordinator as 'lead'."
        )
        self.messages = [{"role": "user", "content": prompt}]
        if task_id:
            task = load_task(task_id)
            cwd = assignment_cwd(name)
            self.messages[0]["content"] += (
                f"\n\n[Assigned task {task.id}] {task.subject}\n"
                f"{task.description}\nWork directory: {cwd}"
            )
        if require_plan:
            self.messages[0]["content"] += (
                "\n\n[Plan required] Submit a plan and wait for Lead approval "
                "before changing files or using bash."
            )
        self.handlers = {
            # 【s13 新增】handler 表用闭包/lambda 把 self.name 绑进去:同一个函数
            # 被多个 teammate 共用,身份不能靠全局变量(否则并发时会串台)。
            "bash": self.bash,
            "read_file": self.read,
            "write_file": self.write,
            "edit_file": self.edit,
            "glob": self.glob,
            "send_message": lambda to, content: _teammate_send_message(
                name, to, content),
            "submit_plan": lambda plan: _teammate_submit_plan(name, plan),
            "list_tasks": run_list_tasks,
            "claim_task": self.claim,
            "complete_task": self.complete,
        }

    def current_cwd(self) -> tuple[Path | None, str | None]:
        if self.name not in teammate_assignments:
            return None, "Error: Claim a Task before using workspace tools."
        try:
            return assignment_cwd(self.name), None
        except (FileNotFoundError, ValueError) as exc:
            return None, f"Error: Invalid task assignment: {exc}"

    def bash(self, command: str) -> str:
        cwd, error = self.current_cwd()
        return error or run_bash(command, cwd=cwd)

    def read(self, path: str, limit: int | None = None) -> str:
        cwd, error = self.current_cwd()
        return error or run_read(path, limit=limit, cwd=cwd)

    def write(self, path: str, content: str) -> str:
        cwd, error = self.current_cwd()
        return error or run_write(path, content, cwd=cwd)

    def edit(self, path: str, old_text: str, new_text: str) -> str:
        cwd, error = self.current_cwd()
        return error or run_edit(path, old_text, new_text, cwd=cwd)

    def glob(self, pattern: str) -> str:
        cwd, error = self.current_cwd()
        return error or run_glob(pattern, cwd=cwd)

    def claim(self, task_id: str) -> str:
        try:
            return claim_task(task_id, owner=self.name)
        except ValueError as exc:
            return f"Error: {exc}"
        except FileNotFoundError:
            return f"Error: Task {task_id} not found"

    def complete(self, task_id: str) -> str:
        try:
            return complete_task(task_id, owner=self.name)
        except ValueError as exc:
            return f"Error: {exc}"
        except FileNotFoundError:
            return f"Error: Task {task_id} not found"

    def handle_inbox(self, inbox: list[dict]) -> bool:
        # 【s13 新增】邮箱 -> messages 的唯一入口,顺带处理两种协议消息。
        # 返回 True 表示"收到有效 shutdown,该收摊了"。
        # 坑:plan_approval_response 走 apply_plan_response 校验后才写回 gate,
        # 不匹配的回复会被压成一条 [Ignored ...] 文本喂给模型,让它知道被拒原因;
        # 而 shutdown_request 一旦校验通过要立刻回执,否则 Lead 那边会一直等。
        """Append work messages and return True for a valid shutdown."""
        work_messages = []
        for msg in inbox:
            msg_type = msg.get("type", "message")
            if msg_type == "shutdown_request":
                accepted, notice = apply_shutdown_request(self.name, msg)
                if not accepted:
                    work_messages.append(notice)
                    continue
                BUS.send(self.name, "lead", "Shutdown acknowledged.",
                         "shutdown_response",
                         {"request_id": notice, "approve": True})
                return True
            if msg_type == "plan_approval_response":
                _, notice = apply_plan_response(self.name, msg)
                work_messages.append(notice)
                continue
            if msg_type == "plan_request":
                work_messages.append(f"[Plan required] {msg['content']}")
                continue
            work_messages.append(
                f"[Message from {msg['from']}] {msg['content']}"
            )
        if work_messages:
            self.messages.append({"role": "user",
                                  "content": "\n".join(work_messages)})
        return False

    def work(self) -> str:
        # 【s13 新增】一次模型 turn,返回值就是下一个状态:continue / idle / stop。
        # 三个要点:
        #   1) 先处理收件箱:shutdown 优先于一切,连模型都不用调;
        #   2) 有 tool_use 就执行并 continue(同一轮里继续想);
        #   3) 没有 tool_use 说明这一轮说完了:把最后一段文本作为 result 投给 Lead,
        #      然后 release lease 并转 idle —— 注意这时候任务通常已经 complete 了。
        # 坑:gate 还是 pending 时不能当"完成"处理,否则计划还没批就被算作交付。
        """Run one model turn. Return continue, idle, or stop."""
        if self.handle_inbox(BUS.read_inbox(self.name)):
            return "stop"
        with team_lock:
            active_teammates[self.name] = "working"
        try:
            response = client.messages.create(
                model=MODEL,
                system=self.system,
                messages=self.messages,
                tools=TEAMMATE_TOOLS,
                max_tokens=8000,
            )
        except Exception as exc:
            BUS.send(self.name, "lead",
                     f"{type(exc).__name__}: {exc}", "error")
            return "stop"

        self.messages.append({"role": "assistant",
                              "content": response.content})
        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if tool_calls:
            results = []
            for block in tool_calls:
                output = _run_teammate_tool(
                    self.name, block, self.handlers
                )
                results.append({"type": "tool_result",
                                "tool_use_id": block.id,
                                "content": output})
            self.messages.append({"role": "user", "content": results})
            return "continue"

        summary = _last_assistant_text(response.content)
        gate = plan_gates.get(self.name, "not_required")
        if gate != "pending" and summary:
            BUS.send(self.name, "lead", summary, "result")
        if gate == "pending":
            with team_lock:
                active_teammates[self.name] = "waiting_approval"
        else:
            release_completed_assignment(self.name)
            with team_lock:
                active_teammates[self.name] = "idle"
            BUS.send(self.name, "lead", "Waiting for more work.",
                     "idle_notification")
        return "idle"

    def wait_for_work(self) -> bool:
        # 【s13 新增】空闲态循环,三种唤醒来源:
        #   1) 邮箱有消息(含 Lead 派活/计划结果/关闭请求);
        #   2) 手上有未完成任务(续上);
        #   3) 任务板上有可认领的任务(自动认领)。
        # 返回 True 就回到 work()。坑:计划还 pending 时必须空转等待(continue),
        # 不能去抢新任务,否则一个 teammate 手里会挂着两份"未批准"的活儿。
        """Wait for a message, resume owned work, or claim a ready Task."""
        while True:
            inbox = BUS.wait_for_messages(self.name, IDLE_SCAN_INTERVAL)
            if inbox:
                before = len(self.messages)
                if self.handle_inbox(inbox):
                    return False
                if len(self.messages) > before:
                    return True
                continue

            if plan_gates.get(self.name) == "pending":
                continue

            task = resumable_task(self.name)
            resuming = task is not None
            if not task:
                task = claim_next_task(self.name)
            if not task:
                continue
            cwd = assignment_cwd(self.name)
            self.messages.append({
                "role": "user",
                "content": (
                    f"[{'Resume' if resuming else 'Auto-claimed'} task "
                    f"{task.id}] {task.subject}\n"
                    f"{task.description}\nWork directory: {cwd}"
                ),
            })
            action = "resuming" if resuming else "claimed"
            print(f"  [idle] {self.name} {action} {task.id}: {task.subject}")
            return True

    def run(self):
        # 【s13 新增】线程主循环:work() 返回 idle 就去 wait_for_work(),
        # 醒了继续 work(),直到停或者等待失败。
        # finally 里的清理是本章最容易漏的地方,要做四件事:任务退回任务板、
        # 删 assignment、删团队三张表、报错时把异常也投给 Lead(而不是默默死掉)。
        # 注意内层再套 try/except:清理阶段本身失败时也不能让线程抛出未捕获异常。
        try:
            state = "continue"
            while state != "stop":
                if state == "idle" and not self.wait_for_work():
                    break
                state = self.work()
        except Exception as exc:
            try:
                BUS.send(self.name, "lead",
                         f"{type(exc).__name__}: {exc}", "error")
            except Exception:
                pass
        finally:
            try:
                release_teammate_assignment(self.name)
            except Exception as exc:
                try:
                    BUS.send(
                        self.name, "lead",
                        f"Assignment cleanup failed: {type(exc).__name__}: {exc}",
                        "error",
                    )
                except Exception:
                    pass
            with team_lock:
                active_teammates.pop(self.name, None)
                plan_gates.pop(self.name, None)
                plan_request_ids.pop(self.name, None)
                teammate_threads.pop(self.name, None)
            print(f"  [teammate] {self.name} finished")


teammate_threads: dict[str, threading.Thread] = {}


# 【s13 新增】线程表:shutdown 之后线程对象还能查到,用于排错与判断是否已关闭。


# 【s13 新增】spawn 的顺序是刻意的:
#   1) 先校验名字(白名单 + 保留名 + 大小写不重复),避免两个邮箱同名互踩;
#   2) 先把状态写进 active_teammates/plan_gates/assignment_versions —— 这样即使
#      后面 claim 失败,也能干净回滚;
#   3) 再用 teammate 自己的身份去 claim 初始任务,claim 失败就整体回滚并拒绝 spawn
#      (不能"起了线程却没活儿"),s12 没有这个概念;
#   4) 最后才 new TeammateRuntime + start()。构造放在 claim 之后,是因为构造函数里
#      会读 assignment_cwd,依赖第 3 步已经写好的 assignment。
# 坑:返回值特意让模型"结束本轮"—— 由运行时投递事件唤醒,而不是原地轮询。
def spawn_teammate_thread(name: str, role: str, prompt: str,
                          task_id: str | None = None,
                          require_plan: bool = False) -> str:
    """Claim an initial Task, then start one persistent teammate."""
    if not is_valid_agent_name(name):
        return ("Invalid teammate name: use 1-64 letters, digits, "
                "underscores, or dashes")
    if name.lower() in RESERVED_TEAMMATE_NAMES:
        return f"Invalid teammate name: '{name}' is reserved by the runtime"
    with team_lock:
        if any(existing.casefold() == name.casefold()
               for existing in active_teammates):
            return f"Teammate '{name}' already exists"
        active_teammates[name] = "working"
        plan_gates[name] = "required" if require_plan else "not_required"
        assignment_versions[name] = 0

    if task_id:
        try:
            claimed = claim_task(task_id, owner=name)
        except (FileNotFoundError, ValueError) as exc:
            claimed = f"Error: {exc}"
        if not claimed.startswith("Claimed "):
            with team_lock:
                active_teammates.pop(name, None)
                plan_gates.pop(name, None)
                assignment_versions.pop(name, None)
            return f"Cannot spawn teammate '{name}': {claimed}"

    runtime = TeammateRuntime(name, role, prompt, task_id, require_plan)
    thread = threading.Thread(target=runtime.run, daemon=True)
    with team_lock:
        teammate_threads[name] = thread
    thread.start()
    print(f"  [teammate] {name} spawned as {role}")
    assigned = f" for {task_id}" if task_id else " without an initial Task"
    return (
        f"Teammate '{name}' spawned as {role}{assigned}. "
        "End this turn; the runtime will deliver its events."
    )


# -- Lead Team Tools --
# 【s13 新增】Lead 专属的 7 个工具(s12 是 schedule_cron / list_crons / cancel_cron)。
# 它们本身只做"参数校验 + 写邮箱/写任务板",真正的活儿由 teammate 线程干。

def run_spawn_teammate(name: str, role: str, prompt: str,
                       task_id: str | None = None,
                       require_plan: bool = False) -> str:
    return spawn_teammate_thread(name, role, prompt, task_id, require_plan)


def run_list_teammates() -> str:
    with team_lock:
        if not active_teammates:
            return "No active teammates."
        return "\n".join(
            f"{name}: {status}"
            for name, status in sorted(active_teammates.items())
        )


def run_send_message(to: str, content: str) -> str:
    if to not in active_teammates:
        return f"Teammate '{to}' is not active"
    BUS.send("lead", to, content)
    return f"Sent to {to}"


# 【s13 新增】关闭是"请求"而不是"杀掉":先建一条 pending 的 shutdown 记录,
# 再投递请求。teammate 在校验通过后自己退出并回执,这样不会有人写到一半被强杀。
def run_request_shutdown(teammate: str) -> str:
    if teammate not in active_teammates:
        return f"Teammate '{teammate}' is not active"
    with team_lock:
        request_id = new_request_id()
        pending_requests[request_id] = ProtocolState(
            request_id=request_id,
            type="shutdown",
            sender="lead",
            target=teammate,
            status="pending",
            payload="",
        )
    BUS.send("lead", teammate, "Finish the current step and shut down.",
             "shutdown_request", {"request_id": request_id})
    return f"Shutdown requested from {teammate} ({request_id})"


# 【s13 新增】要求某个 teammate 先交计划:把 gate 置 required 再发 plan_request。
# 注意它是"要求",不是"批准";teammate 提交后 gate 变 pending,写类工具会一直被拦。
def run_request_plan(teammate: str, task: str) -> str:
    if teammate not in active_teammates:
        return f"Teammate '{teammate}' is not active"
    with team_lock:
        plan_gates[teammate] = "required"
    BUS.send("lead", teammate, task, "plan_request")
    return f"Plan requested from {teammate}"


# 【s13 新增】Lead 审批计划。这是最容易出并发问题的地方,所以校验写得啰嗦:
# 请求存在且类型对、状态还 pending、work_version 与 task_id 仍是当前这次分配、
# 而且它确实是 plan_request_ids 里登记的那一条。少任何一条,一份旧审批就能让
# teammate 提前解锁。校验全部通过后才写 status 并回消息。
def run_review_plan(request_id: str, approve: bool,
                    feedback: str = "") -> str:
    state = pending_requests.get(request_id)
    if not state:
        return f"Request {request_id} not found"
    work_version, task_id = current_work_identity(state.sender)
    with team_lock:
        state = pending_requests.get(request_id)
        if not state:
            return f"Request {request_id} not found"
        if state.type != "plan_approval":
            return f"Request {request_id} is not a plan"
        if state.status != "pending":
            return f"Request {request_id} already {state.status}"
        if (state.work_version != work_version or state.task_id != task_id):
            return f"Request {request_id} belongs to an earlier assignment"
        if plan_request_ids.get(state.sender) != request_id:
            return f"Request {request_id} is not the current plan"
        state.status = "approved" if approve else "rejected"
    content = feedback or ("Plan approved." if approve
                           else "Revise the plan and submit it again.")
    BUS.send("lead", state.sender, content, "plan_approval_response",
             {"request_id": request_id, "approve": approve})
    return f"Plan {state.status} ({request_id})"


def run_create_worktree(name: str, task_id: str) -> str:
    return create_worktree(name, task_id)


# -- Tool Definitions --
# 【s13 改动】s12 是一个 TOOLS 列表 + 同名 HANDLERS 字典;s13 拆成四份:
#   BASE_TOOLS      五个基础工具(和上一章一致)
#   TASK_TOOLS      任务板工具(Lead 全用,teammate 只用 list/claim/complete)
#   TEAM_TOOLS      只有 Lead 能用的团队管理工具
#   TEAMMATE_TOOLS  给 teammate 的另一套 = BASE + send_message/submit_plan + 3 个任务工具
# 为什么 teammate 不用 TOOLS:权限面更小 —— 它不能 spawn、不能审批计划、不能建 worktree,
# 否则一个 teammate 就能自己批准自己。
# schema 里的 pattern / additionalProperties 是硬约束,别当成注释删掉。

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

TASK_TOOLS = [
    {"name": "create_task",
     "description": "Create a task and return its runtime-generated ID.",
     "input_schema": {"type": "object",
                      "properties": {
                          "subject": {"type": "string"},
                          "description": {"type": "string"}},
                      "required": ["subject"],
                      "additionalProperties": False}},
    {"name": "update_task",
     "description": "Add dependencies using IDs returned by create_task.",
     "input_schema": {"type": "object",
                      "properties": {
                          "task_id": {"type": "string",
                                      "pattern": "^task_[0-9a-f]{8}$"},
                          "addBlockedBy": {
                              "type": "array",
                              "items": {"type": "string",
                                        "pattern": "^task_[0-9a-f]{8}$"},
                              "minItems": 1}},
                      "required": ["task_id", "addBlockedBy"],
                      "additionalProperties": False}},
    {"name": "list_tasks", "description": "List shared tasks.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_task", "description": "Get one task by ID.",
     "input_schema": {"type": "object",
                      "properties": {"task_id": {"type": "string"}},
                      "required": ["task_id"]}},
    {"name": "claim_task", "description": "Claim a ready task.",
     "input_schema": {"type": "object",
                      "properties": {"task_id": {"type": "string"}},
                      "required": ["task_id"]}},
    {"name": "complete_task", "description": "Complete an owned task.",
     "input_schema": {"type": "object",
                      "properties": {"task_id": {"type": "string"}},
                      "required": ["task_id"]}},
]

TEAMMATE_TOOLS = [
    *BASE_TOOLS,
    {"name": "send_message",
     "description": "Send an intermediate message to 'lead' or an active teammate.",
     "input_schema": {"type": "object",
                      "properties": {"to": {"type": "string"},
                                     "content": {"type": "string"}},
                      "required": ["to", "content"]}},
    {"name": "submit_plan",
     "description": "Submit a work plan for Lead approval.",
     "input_schema": {"type": "object",
                      "properties": {"plan": {"type": "string"}},
                      "required": ["plan"]}},
    next(tool for tool in TASK_TOOLS if tool["name"] == "list_tasks"),
    next(tool for tool in TASK_TOOLS if tool["name"] == "claim_task"),
    next(tool for tool in TASK_TOOLS if tool["name"] == "complete_task"),
]

TEAM_TOOLS = [
    {"name": "spawn_teammate",
     "description": "Spawn a persistent teammate.",
     "input_schema": {"type": "object",
                      "properties": {
                          "name": {"type": "string",
                                   "pattern": "^[A-Za-z0-9_-]{1,64}$"},
                          "role": {"type": "string"},
                          "prompt": {"type": "string"},
                          "task_id": {"type": "string",
                                      "pattern": "^task_[0-9a-f]{8}$"},
                          "require_plan": {"type": "boolean"}},
                      "required": ["name", "role", "prompt"]}},
    {"name": "list_teammates", "description": "List active teammates.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "send_message", "description": "Message a teammate.",
     "input_schema": {"type": "object",
                      "properties": {"to": {"type": "string"},
                                     "content": {"type": "string"}},
                      "required": ["to", "content"]}},
    {"name": "request_shutdown",
     "description": "Ask a teammate to shut down.",
     "input_schema": {"type": "object",
                      "properties": {"teammate": {"type": "string"}},
                      "required": ["teammate"]}},
    {"name": "request_plan",
     "description": "Require a teammate plan before workspace changes.",
     "input_schema": {"type": "object",
                      "properties": {"teammate": {"type": "string"},
                                     "task": {"type": "string"}},
                      "required": ["teammate", "task"]}},
    {"name": "review_plan", "description": "Approve or reject a plan.",
     "input_schema": {"type": "object",
                      "properties": {
                          "request_id": {"type": "string"},
                          "approve": {"type": "boolean"},
                          "feedback": {"type": "string"}},
                      "required": ["request_id", "approve"]}},
    {"name": "create_worktree",
     "description": "Create and bind a task worktree.",
     "input_schema": {
         "type": "object",
         "properties": {
             "name": {"type": "string",
                      "pattern": "^(?!.*\\.\\.)[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
                      "maxLength": 64},
             "task_id": {"type": "string"}},
         "required": ["name", "task_id"],
         "additionalProperties": False}},
]

TOOLS = [*BASE_TOOLS, *TASK_TOOLS, *TEAM_TOOLS]

TOOL_HANDLERS = {
    "bash": run_agent_bash,
    "read_file": run_agent_read,
    "write_file": run_agent_write,
    "edit_file": run_agent_edit,
    "glob": run_agent_glob,
    "create_task": run_create_task,
    "update_task": run_update_task,
    "list_tasks": run_list_tasks,
    "get_task": run_get_task,
    "claim_task": run_claim_task,
    "complete_task": run_complete_task,
    "spawn_teammate": run_spawn_teammate,
    "list_teammates": run_list_teammates,
    "send_message": run_send_message,
    "request_shutdown": run_request_shutdown,
    "request_plan": run_request_plan,
    "review_plan": run_review_plan,
    "create_worktree": run_create_worktree,
}


# -- Hooks and Permission Checks --
# 【s13 改动】钩子机制沿用 s04/s12(事件表 + register_hook + trigger_hooks),
# 但权限这部分必须改造,因为现在有"跑在子线程里的 agent":
#   - 子线程里 input() 没人应答,会永久阻塞,所以拆出 check_permission(prompt_user);
#   - Lead 主线程仍走交互式 permission_hook,teammate 侧改用 prompt_user=False;
#   - trigger_hooks 增加 skip_permission,让 teammate 跳过那个会弹终端的钩子。
# 未变动的部分:DENY_LIST / DESTRUCTIVE 判定、log/large_output/context/summary 四个钩子。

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


# 【s13 改动】签名多了 skip_permission。沿用 s12 的"第一个非 None 结果即中断"语义;
# skip_permission=True 时跳过 permission_hook,因为 teammate 的权限已经在前置的
# plan gate + check_permission(prompt_user=False) 里查过了,再走一遍会卡在 input()。
def trigger_hooks(event: str, *args, skip_permission: bool = False):
    for callback in HOOKS[event]:
        if skip_permission and callback is permission_hook:
            continue
        result = callback(*args)
        if result is not None:
            return result
    return None


# 【s13 新增】把 s12 的 permission_hook 主体抽成可复用函数,多一个 prompt_user 开关:
#   prompt_user=True   Lead 主线程,危险操作问用户(y/N);
#   prompt_user=False  teammate 线程,不问,直接返回"需要 Lead 执行"的拒绝理由。
# 坑:check_permission 判路径用的是 WORKDIR 而不是当前 assignment 的 cwd,
# 也就是说 worktree 里的相对路径在权限这一层会被当成"工作区内"放行 ——
# 真正的越界拦截在 safe_path 里做,两层不要混淆。
def check_permission(block, prompt_user: bool = True) -> str | None:
    if block.name == "bash":
        command = block.input.get("command", "")
        for pattern in DENY_LIST:
            if pattern in command:
                return f"Permission denied by deny list: {pattern}"
        if contains_destructive_command(command) or any(
            keyword in command for keyword in DESTRUCTIVE
        ):
            if not prompt_user:
                return "Permission required: ask Lead to run this command."
            print(f"\n[permission] {block.name}({block.input})")
            if input("Allow? [y/N] ").strip().lower() not in {"y", "yes"}:
                return "Permission denied by user"

    if block.name in {"read_file", "write_file", "edit_file"}:
        raw_path = block.input.get("path", "")
        if not (WORKDIR / raw_path).resolve().is_relative_to(WORKDIR.resolve()):
            if not prompt_user:
                return "Permission required: path is outside the workspace."
            print(f"\n[permission] {block.name}({block.input})")
            if input("Allow? [y/N] ").strip().lower() not in {"y", "yes"}:
                return "Permission denied by user"
    return None


# 【s13 改动】钩子入口退化成一行薄包装,只固定 prompt_user=True,便于继续挂在 PreToolUse。
def permission_hook(block):
    return check_permission(block, prompt_user=True)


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


# 【s13 改动】与 s12 的 execute_tool 结构一致,两点变化:
#   1) 拦截判断从 "is not None" 改成 "真值判断",空字符串不再被当成拒绝;
#   2) 未知工具直接返回,不进入 PostToolUse 之前的分支(少了 handler is None 的兜底调用)。
# 注意 Lead 走这条通路,teammate 走 _run_teammate_tool,两条通路不要混用。
def execute_tool(block) -> str:
    blocked = trigger_hooks("PreToolUse", block)
    if blocked:
        return str(blocked)
    handler = TOOL_HANDLERS.get(block.name)
    if not handler:
        return f"Unknown tool: {block.name}"
    try:
        output = str(handler(**block.input))
    except Exception as exc:
        output = f"Error: {type(exc).__name__}: {exc}"
    trigger_hooks("PostToolUse", block, output)
    return output


# -- Agent Loop --
# 【s13 改动】相比 s12 的 agent_loop:
#   - 整套 cron 注入逻辑(consume_cron_queue / restore_cron_jobs /
#     acknowledge_cron_jobs / waiting_for_ack 回滚)消失,因为不再有定时触发;
#   - 团队事件不再由循环自己去取,而是由调用方(主循环)拼成一条 user 消息
#     追加进 history 再调用本函数 —— 这样"事件驱动"和"人输入"共用同一条路径;
#   - 每次结束(正常或异常)都 release_completed_assignment("agent"),
#     把 Lead 的 cwd lease 还掉,下一轮再按当前任务重新解析。
# 坑:这里只跑 Lead 自己的 turn,不能在里面等 teammate —— 等待会阻塞主循环。

def agent_loop(messages: list):
    while True:
        try:
            response = client.messages.create(
                model=MODEL,
                system=SYSTEM,
                messages=messages,
                tools=TOOLS,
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
            release_completed_assignment("agent")
            trigger_hooks("Stop", messages)
            return

        messages.append({"role": "assistant", "content": response.content})
        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            release_completed_assignment("agent")
            trigger_hooks("Stop", messages)
            return

        results = []
        for block in tool_calls:
            print(f"> {block.name}")
            output = execute_tool(block)
            print(output[:300])
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })
        messages.append({"role": "user", "content": results})


# 【s13 改动】与 s12 的 print_latest_assistant_text 基本相同(改名),
# 差别只在于现在直接看 history[-1](团队事件注入后最后一条一定是本轮 assistant)。
def print_last_assistant_message(history: list):
    if not history:
        return
    for block in history[-1].get("content", []):
        if getattr(block, "type", None) == "text":
            print(block.text)
        elif isinstance(block, dict) and block.get("type") == "text":
            print(block.get("text", ""))


# 【s13 新增】主线程的"双路等待":邮箱有事件就立刻返回 wake,否则阻塞在 stdin 上。
# 为什么不用阻塞 input:s12 靠后台线程 + agent_lock 抢锁,结果人和"定时任务"会互相
# 排队;这里改成单一主循环,只有拿到输入或事件才跑 agent_loop,天然串行。
# 坑:
#   - 用 select 轮询 stdin,Windows 上对控制台的 select 支持有限,这是本章的已知风险点;
#   - prompt 只在需要时打印一次(prompt_visible),避免事件唤醒时和输入提示交错;
#   - 返回 quit 表示 EOF(管道输入结束),要能优雅退出而不是抛异常。
def wait_for_cli_event() -> tuple[str, str | None]:
    prompt_visible = False
    while True:
        if BUS.peek("lead"):
            if prompt_visible:
                print()
            return "wake", None
        if not prompt_visible:
            print("s13 >> ", end="", flush=True)
            prompt_visible = True
        readable, _, _ = select.select([sys.stdin], [], [], 0.25)
        if readable:
            line = sys.stdin.readline()
            if line == "":
                return "quit", None
            return "user", line.rstrip("\n")


if __name__ == "__main__":
    # 【s13 改动】与 s12 的入口相比:
    #   - 去掉 start_runtime_threads / stop_runtime_threads(没有 cron 线程要管);
    #   - 主循环在同一份 history 上交替处理"用户输入"和"团队事件",所以 Lead 记得
    #     自己之前派过谁、说过什么 —— 这是多轮协作能连贯的关键;
    #   - wake 分支里如果收件箱已空就 continue,避免空跑一次模型调用;
    #   - had_teammates 只是为了让"所有 teammate 都关了"这条提示只打印一次。
    print("s13: agent teams")
    print("Enter a question, press Enter to send. Type q to quit.\n")
    history = []
    had_teammates = False

    while True:
        kind, payload = wait_for_cli_event()
        if kind == "quit":
            break
        if kind == "user":
            if payload is None:
                break
            if not payload.strip():
                continue
            if payload.strip().lower() in {"q", "exit"}:
                break
            trigger_hooks("UserPromptSubmit", payload)
            history.append({"role": "user", "content": payload})
        else:
            inbox = consume_lead_inbox()
            if not inbox:
                continue
            history.append({
                "role": "user",
                "content": format_team_events(inbox),
            })
            print(f"[wake: {len(inbox)} team event(s) -> new turn]")

        agent_loop(history)
        print_last_assistant_message(history)

        if active_teammates:
            had_teammates = True
        elif had_teammates and not BUS.peek("lead"):
            print("[all teammates shut down]")
            had_teammates = False
        print()
