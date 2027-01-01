#!/usr/bin/env python3
"""
s12_cron_scheduler.py - Cron Scheduler

    +--------------------------+   09:00   +-----------------------+
    | 0 9 * * *               | --------> | [Scheduled] run tests |
    | prompt: "run tests"      |           +-----------+-----------+
    +--------------------------+                       |
          scheduled_jobs                    cron_queue | agent idle
                                                        v
                                                +-------------+
                                                | Agent Loop  |
                                                +-------------+

中文说明(与 s11 的差异总览):
    1. 新增 cron 定时任务:cron 表达式解析(cron_matches)、校验
       (validate_cron)、登记/取消/查询(schedule_job / cancel_job / list)、
       以及三个新工具 schedule_cron、list_crons、cancel_cron
    2. 新增"落盘"能力:durable 任务写到 .scheduled_tasks.json,
       用"写临时文件 + os.replace"做原子替换,重启后由 load_durable_jobs 恢复
    3. 新增两个后台线程:cron_scheduler_loop(每 1 秒扫描到点任务)、
       queue_processor_loop(每 0.2 秒看队列并跑一轮对话)
    4. 关键并发模型:agent_lock 保证"同一时刻只有一轮对话在跑",
       主线程与调度线程共享同一份 session_history;input() 刻意放在锁外
    5. 新增事务语义:任务先注入、模型成功回应后才 acknowledge_cron_jobs 签收;
       LLM 调用失败则 del 掉注入的消息并 restore_cron_jobs 退回队列
    6. 新增线程安全防护:permission_hook 的询问统一走 request_permission,
       非主线程一律拒绝审批 —— 否则调度线程会卡在没有 stdin 的 input() 上
    7. s11 的后台执行层(BackgroundManager、run_in_background 参数、
       Popen 进程登记表、atexit/SIGTERM 清理)在本章整体移除,
       bash 又回到 subprocess.run(timeout=120),但保留了"非零退出码要标出来"
    8. 幂等设计:last_fired 分钟标记 + pending_delivery 双保险,
       避免调度线程每秒轮询把同一分钟的任务重复入队
"""

# 【s12 改动】相对 s11 的导入变化:
#   去掉 atexit / signal / time —— 那套"退出时杀后台子进程"的清理机制
#   随后台执行层一起去掉了;
#   加回 json / secrets / dataclass(s11 移除的任务系统那批依赖,本章
#   为了"任务落盘"又需要它们),并新增 datetime(cron 要按时间判断)。
import glob
import json
import os
import re
import secrets
import subprocess
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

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
# 【s12 新增】durable 任务的落盘位置。放在工作目录下是为了让它像普通
# 项目文件一样可查看/可手改/可 git ignore;写成常量而不是每次拼字符串,
# 是为了让 save 和 load 用的是同一个路径对象(改了也不会一边改一边忘)。
DURABLE_PATH = WORKDIR / ".scheduled_tasks.json"
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
# 【s12 改动】系统提示词把 s11 的"run_in_background"换成了"schedule_cron"。
# 这两个概念别混:后台执行是"立刻开始、结果晚点取";定时任务是
# "到点才开始"。模型最容易犯的错就是把"等会儿再跑"理解成后台执行,
# 于是命令立刻就跑完了,只是结果晚点看 —— 所以这里要显式点明"未来时间"。
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use tools to solve tasks. "
    "Use schedule_cron for work that should start at a future local time."
)


# -- From s04: tool implementations --

# 【s12 改动】s11 在这一段有一整套后台执行设施(_shell_processes 登记表、
# _stop_process_group 跨平台杀组、atexit/SIGTERM 清理、Popen 版 _run_bash_process),
# 本章全部移除 —— 因为定时任务的并发风险不在"子进程会不会泄漏",
# 而在"两个线程会不会同时跑对话",那是另一套问题(见文件末尾的 agent_lock)。
def run_bash(command: str) -> str:
    """执行命令并返回文本结果,非零退出码会被显式标出来。

    【s12 改动】相对 s11 的三点:
      1. 又回到 subprocess.run(timeout=120),签名里不再有 run_in_background;
      2. 但保留了 s11 的改进 —— 非零退出码时在结果前加
         "Error: command exited with status N",否则"命令失败"和
         "成功但 stderr 有日志"在模型眼里没区别;
      3. 判断顺序有讲究:returncode 分支在截断之前 return,
         所以失败时拿到的是完整输出(不会被 50000 字符上限截断);
         代价是命令大量报错时可能一次塞进超大文本,吃满上下文窗口 ——
         本章先接受这个取舍,压缩留给后面的章节。
    本章的并发代价:它依然同步阻塞最长 120 秒,而定时任务是在
    queue_processor_loop 里调它的 —— 这段时间 agent_lock 一直被占着,
    用户在终端敲的问题只能排队等(不会崩,但会觉得"卡住了")。
    """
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
        if result.returncode != 0:
            return f"Error: command exited with status {result.returncode}\n{output}"
        return output[:50000] if output else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"


def run_read(path: str, limit: int | None = None) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        lines = file_path.read_text(encoding="utf-8").splitlines()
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


TOOLS = [
    # 【s12 改动】bash 的 input_schema 又只剩 command:
    # s11 的 run_in_background 参数随后台执行层一起去掉了。
    # 这也是本章的一个"倒退" —— 定时任务 + 后台执行其实是最自然的组合,
    # 教学代码为了让 cron 这条主线更清楚,先把两者拆开了。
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
    {"name": "edit_file", "description": "Replace exact text in a file once.",
     "input_schema": {"type": "object",
                      "properties": {"path": {"type": "string"},
                                     "old_text": {"type": "string"},
                                     "new_text": {"type": "string"}},
                      "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files matching a glob pattern; ** matches recursively.",
     "input_schema": {"type": "object",
                      "properties": {"pattern": {"type": "string"}},
                      "required": ["pattern"]}},
]

TOOL_HANDLERS = {
    "bash": run_bash,
    "read_file": run_read,
    "write_file": run_write,
    "edit_file": run_edit,
    "glob": run_glob,
}


# -- From s04: hooks and permission checks --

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


def request_permission(block, reason: str) -> str | None:
    """需要用户确认时的统一入口:先判线程,再问 y/N。

    【s12 新增】从 s11 的 permission_hook 里抽出来的,顺带加上了本章
    最关键的一道防线:非主线程一律拒绝。

    为什么必须这样:定时任务是在 queue_processor_loop 的子线程里调到
    execute_tool 的,而 input() 只在主线程连着真正的 stdin。子线程调
    input() 的下场是要么抛 RuntimeError: lost sys.stdin,要么把调度
    线程整个卡住 —— 用户还在终端前等一个永远不会出现的提示,
    同时主线程可能正在跑自己的对话,两边抢 stdin,输入内容会串到
    对方的提示符上,后果比"拒绝"严重得多。
    所以"定时任务不能触发交互式审批"是硬约束,不是保守设计。

    判断方式用 threading.current_thread() 而不是别的间接指标:
    main_thread 全局唯一、判断成本极低,也不会被线程重命名之类的
    操作误判。
    """
    if threading.current_thread() is not threading.main_thread():
        return "Permission denied: scheduled turns cannot request interactive approval"

    print(f"\n\033[33m[permission] {reason}\033[0m")
    print(f"   Tool: {block.name}({block.input})")
    choice = input("   Allow? [y/N] ").strip().lower()
    if choice not in ("y", "yes"):
        return "Permission denied by user"
    return None


# 【s12 改动】权限判定规则与 s11 等价,但两处询问都改成了
# `return request_permission(block, "...")`,把"打印 + input + 判定"
# 收进一个函数。好处是"非主线程直接拒绝"这条规则只写一次,
# 不会出现某条分支忘了加保护、把调度线程卡死的漏网情况。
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
            return request_permission(block, "Potentially destructive command")

    if block.name in ("read_file", "write_file", "edit_file"):
        path = block.input.get("path", "")
        if not (WORKDIR / path).resolve().is_relative_to(WORKDIR):
            return request_permission(block, "Access outside workspace")
    return None


def log_hook(block):
    preview = str(list(block.input.values())[:2])[:60]
    print(f"\033[90m[HOOK] {block.name}({preview})\033[0m")
    return None


def large_output_hook(block, output):
    if len(str(output)) > 100000:
        print(
            f"\033[33m[HOOK] Large output from {block.name}: "
            f"{len(str(output))} chars\033[0m"
        )
    return None


def context_inject_hook(query: str):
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


register_hook("UserPromptSubmit", context_inject_hook)
register_hook("PreToolUse", permission_hook)
register_hook("PreToolUse", log_hook)
register_hook("PostToolUse", large_output_hook)
register_hook("Stop", summary_hook)


# -- New in s12: cron jobs --

# 【s12 新增】一条定时任务的全部状态。
#   cron / prompt    —— 触发条件,以及到点后要作为用户消息发给模型的话
#   recurring        —— 周期任务 or 跑一次就删(一次性任务消费后被移除)
#   durable          —— 是否落盘到 .scheduled_tasks.json;False 只活在内存
#   pending_delivery —— "已入队但还没送达"。它是幂等与崩溃恢复的抓手:
#                       重启时 load_durable_jobs 靠它把在途任务重新排队
#   last_fired       —— 上次触发的分钟标记("%Y-%m-%d %H:%M")。
#                       调度线程每秒 poll 一次,靠它避免同一分钟内
#                       09:00:01 和 09:00:02 两次轮询各入队一次
@dataclass
class CronJob:
    id: str
    cron: str
    prompt: str
    recurring: bool
    durable: bool
    pending_delivery: bool = False
    last_fired: str | None = None


# 【s12 新增】两个全局容器 + 一把锁:
#   scheduled_jobs —— id -> CronJob,是"真身"(唯一权威状态)
#   cron_queue     —— 到点待投递给 agent 的任务(装的是同一个对象引用)
# 用 RLock 而不是普通 Lock:schedule_job 持锁时会调 save_durable_jobs,
# 后者自己也 with cron_lock —— 普通 Lock 在这里会自锁,RLock 允许同线程重入。
# 注意队列里的是"对象引用"而非副本:所以改 job.pending_delivery 两边同时生效,
# cancel_job 也才能按 id 把队列里那份一起摘掉。
scheduled_jobs: dict[str, CronJob] = {}
cron_queue: list[CronJob] = []
cron_lock = threading.RLock()


def _cron_field_matches(field: str, value: int) -> bool:
    """判断单个 cron 字段是否命中当前值。

    【s12 新增】递归支持四种写法:* (任意) / */N (步长) /
    A,B,C (枚举) / start-end (区间),以及单个整数。
    判断顺序不能乱,这是最容易踩的坑:
      * 必须先判 "*/" 再判 "*",否则 "*/5" 会被当成任意值无条件放行;
      * 必须先判 "," 再判 "-",否则 "1,2-3" 会走区间分支,split("-")
        得到 "1,2" 这种没法 int() 的东西,直接抛 ValueError。
    这里不做任何范围校验 —— 校验由 validate_cron 在入库/加载时前置完成;
    也就是说本函数假定的输入是"已经合法但未必能匹配"的字段。
    """
    if field == "*":
        return True
    if field.startswith("*/"):
        return value % int(field[2:]) == 0
    if "," in field:
        return any(_cron_field_matches(part.strip(), value)
                   for part in field.split(","))
    if "-" in field:
        start, end = field.split("-", 1)
        return int(start) <= value <= int(end)
    return value == int(field)


def cron_matches(cron_expr: str, moment: datetime) -> bool:
    """5 字段 cron 表达式是否匹配给定时刻(精确到分钟)。

    【s12 新增】判断分三段:分、时、月必须同时命中;然后日(day)和
    星期(weekday)之间是 OR 关系 —— 这是标准 cron 的语义,也是最容易
    写错的地方:"0 0 1 * 1" 表示"每月 1 号 或 每周一",不是"且"。
    所以两个字段都不是 * 时返回 day_matches or weekday_matches。
    星期换算:datetime.weekday() 是周一=0..周日=6,而 cron 是周日=0..周六=6,
    因此 (moment.weekday() + 1) % 7。忘了这步的话所有星期都会整体错一天。
    另外这里只比到分钟,秒被忽略 —— 同一分钟内多次调用都会命中,
    去重靠 poll_due_jobs 里的 last_fired 分钟标记,而不是靠本函数。
    """
    fields = cron_expr.strip().split()
    if len(fields) != 5:
        return False

    minute, hour, day, month, weekday = fields
    cron_weekday = (moment.weekday() + 1) % 7
    if not (
        _cron_field_matches(minute, moment.minute)
        and _cron_field_matches(hour, moment.hour)
        and _cron_field_matches(month, moment.month)
    ):
        return False

    day_matches = _cron_field_matches(day, moment.day)
    weekday_matches = _cron_field_matches(weekday, cron_weekday)
    if day == "*" and weekday == "*":
        return True
    if day == "*":
        return weekday_matches
    if weekday == "*":
        return day_matches
    return day_matches or weekday_matches


def _validate_cron_field(field: str, minimum: int, maximum: int) -> str | None:
    """校验单个 cron 字段,返回错误文本(合法时返回 None)。

    【s12 新增】为什么非校验不可:cron_matches 里到处是 int() 转换,
    一个 "abc" 进去就抛 ValueError,而它是在调度线程里被调用的 ——
    异常会直接把整个调度线程带走,所有定时任务从此静默失效。
    所以在"入库"和"从磁盘加载"两个入口就把畸形写法挡掉。
    几个刻意的严格点:
      * step 必须 > 0:"*/0" 否则会在 cron_matches 里除零;
      * 区间要求 start <= end(标准 cron 允许绕圈,教学代码不支持);
      * 单值/区间都必须在 [minimum, maximum] 内,越界直接报错,
        而不是悄悄变成"永不触发"的任务让人白等。
    """
    if field == "*":
        return None
    if field.startswith("*/"):
        step = field[2:]
        if not step.isdigit() or int(step) <= 0:
            return f"Invalid step: {field}"
        return None
    if "," in field:
        for part in field.split(","):
            error = _validate_cron_field(part.strip(), minimum, maximum)
            if error:
                return error
        return None
    if "-" in field:
        start, end = field.split("-", 1)
        if not start.isdigit() or not end.isdigit():
            return f"Invalid range: {field}"
        start_value, end_value = int(start), int(end)
        if start_value > end_value:
            return f"Range start is greater than end: {field}"
        if start_value < minimum or end_value > maximum:
            return f"Range {field} is outside [{minimum}-{maximum}]"
        return None
    if not field.isdigit():
        return f"Invalid field: {field}"
    value = int(field)
    if value < minimum or value > maximum:
        return f"Value {value} is outside [{minimum}-{maximum}]"
    return None


def validate_cron(cron_expr: str) -> str | None:
    """校验整条 5 字段表达式;返回错误文本,合法返回 None。

    【s12 新增】用 zip(fields, field_rules) 把五个字段和各自的取值范围
    一一对应,报错时带上字段名(如 "day-of-month: Value 32 is outside [1-31]"),
    模型看到就能自己改对,不用人肉对照表。
    字段数必须严格等于 5:少一个("0 9 * *")直接拒,不能当成"星期随便" ——
    否则一条想每天 9 点跑的任务会变成每分钟都跑。
    """
    fields = cron_expr.strip().split()
    if len(fields) != 5:
        return f"Expected 5 fields, got {len(fields)}"

    field_rules = [
        ("minute", 0, 59),
        ("hour", 0, 23),
        ("day-of-month", 1, 31),
        ("month", 1, 12),
        ("day-of-week", 0, 6),
    ]
    for field, (name, minimum, maximum) in zip(fields, field_rules):
        error = _validate_cron_field(field, minimum, maximum)
        if error:
            return f"{name}: {error}"
    return None


def save_durable_jobs():
    """把 durable 的任务原子地写进 .scheduled_tasks.json。

    【s12 新增】三个要点:
      1. 原子写:先写临时文件再 os.replace。os.replace 在同一文件系统内
         是原子的,所以进程在任何瞬间被 kill,磁盘上要么是旧的完整文件、
         要么是新的完整文件,不会留下被截断的半截 JSON(直接 write_text
         覆盖原文件就会,而下次启动 load 时整批任务都会报废)。
      2. 临时文件名带 pid 和线程 id:同一进程里多个线程可能同时落盘
         (调度线程和主线程都会调),固定文件名会让它们互相覆盖对方的
         临时文件,replace 时可能删掉别人正在写的那个。
      3. finally 里 unlink(missing_ok=True):replace 成功后临时文件已经
         不存在,missing_ok 避免误抛;失败路径也靠它清残骸,不然工作目录
         会被垃圾文件堆满。
    注意它自己再加一次 cron_lock(调用方通常已持有,RLock 可重入),
    并且把文件 IO 放在锁内 —— 会拖慢调度线程,但教学代码优先保证
    "内存状态和磁盘状态永远一致"。
    """
    with cron_lock:
        payload = [
            asdict(job)
            for job in scheduled_jobs.values()
            if job.durable
        ]
        temporary = DURABLE_PATH.with_name(
            f"{DURABLE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temporary, DURABLE_PATH)
        finally:
            temporary.unlink(missing_ok=True)


def load_durable_jobs():
    """启动时从磁盘恢复 durable 任务,坏数据跳过而不是整批报废。

    【s12 新增】防御式加载的三层:
      1. 文件读不出来 / 不是合法 JSON / 顶层不是 list —— 整体放弃并打印,
         绝不阻断启动。定时任务挂了也不能让主对话起不来。
      2. 单条记录有问题(CronJob(**item) 抛 TypeError、cron 非法、
         id 前缀不对、prompt 为空)—— 只跳过这一条,继续加载其它。
         这正是"文件是用户可手改的"带来的必然代价。
      3. pending_delivery 为 True 的任务说明上次"已入队但没送达"
         (进程在中间被杀了),这里直接重新排回 cron_queue,
         宁可多跑一次也不静默丢掉。
    文件不存在时直接 return 且不打印 —— 第一次运行没有这个文件不是错误。
    """
    if not DURABLE_PATH.exists():
        return
    try:
        payload = json.loads(DURABLE_PATH.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise ValueError("expected a JSON list")
    except (OSError, json.JSONDecodeError, ValueError) as error:
        print(f"  [cron] could not load {DURABLE_PATH.name}: {error}")
        return

    loaded = 0
    with cron_lock:
        for item in payload:
            try:
                job = CronJob(**item)
                error = validate_cron(job.cron)
                if error:
                    raise ValueError(error)
                if not job.id.startswith("cron_"):
                    raise ValueError("invalid job ID")
                if not job.prompt.strip():
                    raise ValueError("prompt cannot be empty")
            except (TypeError, ValueError) as error:
                print(f"  [cron] skipped invalid saved job: {error}")
                continue
            scheduled_jobs[job.id] = job
            if job.pending_delivery:
                cron_queue.append(job)
            loaded += 1
    if loaded:
        print(f"  [cron] loaded {loaded} durable job(s)")


def new_cron_id() -> str:
    """生成 cron_xxxxxxxx 形式的新 ID,撞了就重试。

    【s12 新增】和 s10 的 create_task 同一思路:先随机再查冲突。
    重试上限 100 次,理论上用不尽;真的用尽说明随机源出了问题,
    抛 RuntimeError 比死循环更好排查。
    注意这里自己不加锁 —— 它总是被 schedule_job 在 cron_lock 内调用,
    锁由调用方保证;若哪天在锁外单独调它,就有并发重复分配的风险。
    """
    for _ in range(100):
        job_id = f"cron_{secrets.token_hex(4)}"
        if job_id not in scheduled_jobs:
            return job_id
    raise RuntimeError("Could not allocate a cron job ID")


def schedule_job(cron: str, prompt: str, recurring: bool = True,
                 durable: bool = True) -> CronJob | str:
    """校验并登记一条定时任务;成功返回 CronJob,校验失败返回错误文本。

    【s12 新增】返回值故意是"联合类型"而不是抛异常:表达式写错属于
    正常的用户输入错误,应该变成给模型看的反馈(run_schedule_cron 里
    用 isinstance(result, str) 分流),而不是一条会让 agent_loop 中断的异常。
    这里的写入是"半个事务":先把 job 塞进 scheduled_jobs 再落盘,
    落盘失败就把内存里的记录 pop 掉再抛出 —— 否则会出现"内存里有、
    磁盘上没有"的幽灵任务,下次重启它就不见了,而用户以为它还在。
    print 放在 with 之外,避免在临界区里做终端 IO。
    """
    error = validate_cron(cron)
    if error:
        return error
    if not prompt.strip():
        return "Prompt cannot be empty"

    with cron_lock:
        job = CronJob(
            id=new_cron_id(),
            cron=cron,
            prompt=prompt,
            recurring=recurring,
            durable=durable,
        )
        scheduled_jobs[job.id] = job
        try:
            if durable:
                save_durable_jobs()
        except Exception:
            scheduled_jobs.pop(job.id, None)
            raise
    print(f"  [cron] scheduled {job.id}: {cron} -> {prompt[:60]}")
    return job


def cancel_job(job_id: str) -> str:
    """取消一个任务:从 dict 和待投递队列里一起摘掉。

    【s12 新增】为什么要动 cron_queue:任务已入队但还没被 agent 消费时,
    只删 scheduled_jobs 是没用的 —— agent_loop 拿的是队列里的对象引用,
    照样会把它跑一遍,用户眼里的"取消"成了"取消了个寂寞"。
    写入同样是"半个事务":先快照 previous_queue,落盘失败时连队列一起
    回滚,保证取消要么彻底生效、要么彻底不生效,不留半取消状态。
    一个 Python 细节:cron_queue[:] = [...] 是原地修改;写成
    cron_queue = [...] 只是把局部名字重新绑定,模块级那个列表对象根本不变,
    回滚也就失效了。
    """
    with cron_lock:
        job = scheduled_jobs.get(job_id)
        if job is None:
            return f"Job {job_id} not found"

        previous_queue = list(cron_queue)
        scheduled_jobs.pop(job_id)
        cron_queue[:] = [queued for queued in cron_queue if queued.id != job_id]
        try:
            if job.durable:
                save_durable_jobs()
        except Exception:
            scheduled_jobs[job_id] = job
            cron_queue[:] = previous_queue
            raise
    print(f"  [cron] cancelled {job_id}")
    return f"Cancelled {job_id}"


def _enqueue_due_job(job: CronJob, minute_marker: str | None = None):
    """把到期任务标记成"待投递"并入队;落盘失败则回滚标记。

    【s12 新增】顺序是"先落盘、后入队",不能反过来:
    若先入队后落盘,落盘失败时 agent 可能已经把任务跑了一半,
    磁盘上却还是 pending_delivery=False —— 重启后会重复触发同一件事。
    反过来最坏情况是"标了待投递但没入队",而 load_durable_jobs 启动时
    会把 pending_delivery=True 的任务重新排回队列,正好自愈。
    回滚时连 last_fired 一起还原:否则这一分钟被"占掉"了,
    任务会整整跳过一次触发。
    """
    old_pending = job.pending_delivery
    old_last_fired = job.last_fired
    job.pending_delivery = True
    if minute_marker is not None:
        job.last_fired = minute_marker
    try:
        if job.durable:
            save_durable_jobs()
    except Exception:
        job.pending_delivery = old_pending
        job.last_fired = old_last_fired
        raise
    cron_queue.append(job)


def poll_due_jobs(moment: datetime):
    """扫描全部任务,把这一分钟该跑的入队。由调度线程每秒调用一次。

    【s12 新增】两个去重条件缺一不可:
      1. pending_delivery —— 已入队但 agent 还没消费,别重复入队;
      2. last_fired == minute_marker —— 线程每 1 秒醒一次,同一分钟会
         扫 60 遍,靠分钟标记只认第一遍。
    用 list(scheduled_jobs.values()) 复制再遍历:虽然持锁期间别人改不了,
    但 _enqueue_due_job 内部还可能间接动到 dict,复制是廉价的保险,
    也能避免 "dictionary changed size during iteration"。
    每个 job 单独 try/except:一条任务落盘失败不能中断整轮扫描,
    否则后面所有任务都会被饿死(而且是静默的,最难排查那种)。
    """
    minute_marker = moment.strftime("%Y-%m-%d %H:%M")
    with cron_lock:
        for job in list(scheduled_jobs.values()):
            try:
                if job.pending_delivery or job.last_fired == minute_marker:
                    continue
                if cron_matches(job.cron, moment):
                    _enqueue_due_job(job, minute_marker)
                    print(f"  [cron] due {job.id}: {job.prompt[:60]}")
            except Exception as error:
                print(f"  [cron] could not enqueue {job.id}: {error}")


def consume_cron_queue() -> list[CronJob]:
    """一次性取走队列内容并清空(破坏性取出)。

    【s12 新增】copy + clear 在同一个临界区里完成,保证同一个任务不会被
    两轮 agent_loop 同时领走(重复执行两次,副作用翻倍)。
    取走之后任务仍是 pending_delivery=True,要等 acknowledge_cron_jobs
    才算真正送达 —— 中间这段"在途"状态就是失败回滚的抓手。
    """
    with cron_lock:
        jobs = list(cron_queue)
        cron_queue.clear()
    return jobs


def acknowledge_cron_jobs(jobs: list[CronJob]):
    """模型已成功读到这批任务后调用,用来"签收"。

    【s12 新增】按 recurring 分流:
      * 周期任务 —— 只把 pending_delivery 复位成 False,等下一个触发点;
      * 一次性任务 —— 直接从 scheduled_jobs 移除(同时记进 removed 备回滚)。
    为什么要"签收"而不是消费时直接定稿:LLM 调用可能失败(网络、限流、
    上下文超长),那时任务其实还没被执行,必须能原样退回去重试。
    回滚段看着绕,其实只做一件事:把 pending_delivery 复位、把删掉的
    任务塞回去、把不在队列里的任务重新排进队列 —— 恢复到"尚未被消费"
    的一致状态。queued_ids 用集合去重,避免同一个任务在 cron_queue 里
    出现两份(那会被执行两次)。
    """
    changed: list[tuple[CronJob, bool]] = []
    removed: list[CronJob] = []
    with cron_lock:
        for delivered in jobs:
            current = scheduled_jobs.get(delivered.id)
            if current is None:
                continue
            changed.append((current, current.pending_delivery))
            if current.recurring:
                current.pending_delivery = False
            else:
                removed.append(current)
                scheduled_jobs.pop(current.id)

        try:
            if any(job.durable for job, _ in changed):
                save_durable_jobs()
        except Exception:
            for job in removed:
                scheduled_jobs[job.id] = job
            for job, pending in changed:
                job.pending_delivery = pending
            queued_ids = {job.id for job in cron_queue}
            for job, _ in changed:
                if job.id not in queued_ids:
                    cron_queue.append(job)
            raise


def restore_cron_jobs(jobs: list[CronJob]):
    """把未送达的任务退回队列(LLM 调用直接失败时用)。

    【s12 新增】与 acknowledge 的区别:这里连"送达"都没发生,所以不碰
    recurring、也不删任务,只把 pending_delivery 置回 True,并保证它还在
    队列里等着下一轮。
    两个易错点:
      1. current 取自 scheduled_jobs,而 delivered 是队列里的旧引用 ——
         任务可能在途中被 cancel 掉了,此时 current 为 None,必须跳过,
         否则会把用户刚取消的任务复活;
      2. 用 queued_ids 集合做存在性检查,而不是 `job not in cron_queue`。
         CronJob 是 dataclass,== 是逐字段比较而非按身份比较,两个字段
         恰好相同的不同任务会被判等,语义就错了。
    """
    with cron_lock:
        queued_ids = {job.id for job in cron_queue}
        for delivered in jobs:
            current = scheduled_jobs.get(delivered.id)
            if current is None:
                continue
            current.pending_delivery = True
            if current.id not in queued_ids:
                cron_queue.append(current)
                queued_ids.add(current.id)


def has_cron_queue() -> bool:
    """队列是否非空(加锁读);queue_processor_loop 用它做快速探测。"""
    with cron_lock:
        return bool(cron_queue)


def run_schedule_cron(cron: str, prompt: str, recurring: bool = True,
                      durable: bool = True) -> str:
    """工具包装:把"联合类型返回值"翻译成对模型友好的文本。

    【s12 新增】字符串一律视为校验失败,补上 "Error:" 前缀 ——
    模型对 "Error:" 开头的工具结果特别敏感,会主动去修正参数。
    """
    result = schedule_job(cron, prompt, recurring, durable)
    if isinstance(result, str):
        return f"Error: {result}"
    return f"Scheduled {result.id}: {cron} -> {prompt}"


def run_list_crons() -> str:
    """工具包装:列出全部任务(含周期/存储方式标注)。

    【s12 新增】锁内只做"复制一份列表",格式化字符串和返回都在锁外 ——
    避免持锁时做 IO 拼接,把调度线程拖住。
    """
    with cron_lock:
        jobs = list(scheduled_jobs.values())
    if not jobs:
        return "No cron jobs."

    lines = []
    for job in jobs:
        frequency = "recurring" if job.recurring else "one-shot"
        storage = "durable" if job.durable else "session"
        lines.append(
            f"{job.id}: {job.cron} -> {job.prompt[:60]} "
            f"[{frequency}, {storage}]"
        )
    return "\n".join(lines)


def run_cancel_cron(job_id: str) -> str:
    """工具包装:直接转发 cancel_job(它已经返回可读文本)。

    【s12 新增】
    """
    return cancel_job(job_id)


# 【s12 新增】用 TOOLS.extend / TOOL_HANDLERS.update 追加,而不是像 s10
# 那样重写整张表 —— 前面 5 个基础工具一个字都不用动,章节之间的 diff
# 也更清楚(这正是这一系列"增量演进"的意义)。
TOOLS.extend([
    {"name": "schedule_cron",
     "description": "Schedule a prompt with a 5-field cron expression.",
     "input_schema": {"type": "object",
                      "properties": {
                          "cron": {"type": "string"},
                          "prompt": {"type": "string"},
                          "recurring": {"type": "boolean"},
                          "durable": {"type": "boolean"}},
                      "required": ["cron", "prompt"]}},
    {"name": "list_crons", "description": "List scheduled cron jobs.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "cancel_cron", "description": "Cancel a cron job by ID.",
     "input_schema": {"type": "object",
                      "properties": {"job_id": {"type": "string"}},
                      "required": ["job_id"]}},
])

TOOL_HANDLERS.update({
    "schedule_cron": run_schedule_cron,
    "list_crons": run_list_crons,
    "cancel_cron": run_cancel_cron,
})


def execute_tool(block) -> str:
    """执行一次工具调用,只做"前置钩子 -> 分发 -> 后置钩子"。

    【s12 改动】相对 s11 的两点:
      1. s11 抽出来的 call_tool 又被内联回来了 —— 这里只剩一次 get
         和一次 try,再单独抽函数不划算;
      2. "是否走后台"的分叉消失了:BackgroundManager、run_in_background
         参数连同那套进程清理机制在本章被整体移除。
    保留了两个关键细节:
      * `blocked is not None` —— 钩子返回空字符串也算拦截,真值判断会漏;
      * 异常被吞成 "Error: ..." 文本 —— 定时任务跑在子线程里,
        异常抛出去没人接,模型会永远等这条 tool_result。
    """
    blocked = trigger_hooks("PreToolUse", block)
    if blocked is not None:
        return str(blocked)

    handler = TOOL_HANDLERS.get(block.name)
    try:
        output = handler(**block.input) if handler else f"Unknown: {block.name}"
    except Exception as error:
        output = f"Error: {error}"
    trigger_hooks("PostToolUse", block, output)
    return str(output)


# -- Scheduler and agent loop --

# 【s12 新增】运行时全局状态。两把锁职责完全不同,别混用:
#   runtime_lock —— 只保护"线程列表 / 启动标志"这些生命周期字段,
#                   仅在 start/stop 时短暂持有;
#   agent_lock   —— "对话独占锁":保证同一时刻只有一个线程在跑 agent_loop。
#                   终端主线程和定时任务线程会争它。没有这把锁,两个 agent
#                   会往同一个 session_history 里交错追加消息,user/assistant
#                   交替规则被破坏,下一次请求直接 400,而且报错信息极难懂。
# RUNTIME_STOP 用 Event 而不是布尔量:wait(1.0) 能带超时地阻塞,
# 收到 set() 立即醒,省掉"sleep 再查标志"的平均 0.5 秒延迟。
RUNTIME_STOP = threading.Event()
runtime_threads: list[threading.Thread] = []
runtime_started = False
runtime_lock = threading.Lock()
agent_lock = threading.Lock()
session_history: list = []


def cron_scheduler_loop(stop_event: threading.Event = RUNTIME_STOP):
    """调度线程:每 1 秒醒一次,把到点的任务入队。

    【s12 新增】用 stop_event.wait(1.0) 当"可中断的 sleep":
    返回 True 说明被要求停止,顺势退出循环;比 time.sleep(1) + 查标志
    的写法灵敏,停止时不用等满 1 秒。
    注意这个线程只碰 cron_lock,不碰 agent_lock —— 所以它永远不会
    被一个正在跑的 LLM 请求卡住,停止时总能及时退出。
    """
    while not stop_event.wait(1.0):
        poll_due_jobs(datetime.now())


def agent_loop(messages: list, context: dict | None = None):
    """跑一轮完整对话;进门先把到点的定时任务注入消息历史。

    【s12 改动】相对 s11 的三处关键变化:
      1. 签名多了 context —— 本章只是原样透传返回,给后续章节留的口子;
      2. 不再每轮 inject_background_results,改成进门一次性
         consume_cron_queue:定时任务是"到点触发",不需要每轮去拉;
      3. 新增"送达确认 + 失败回滚"的事务语义(见下面三处注释),
         这是 s11 完全没有的东西。
    为什么 fired 的注入放在 while 外面:一个 cron 任务对应一次完整的
    ReAct 循环,每轮重复注入会让模型以为又来了一件新活。
    scheduled_start 记录注入前的位置,是为了 LLM 调用失败时用一个 del
    把所有 [Scheduled] 消息干净地撤回。
    """
    fired = consume_cron_queue()
    scheduled_start = len(messages)
    # 【s12 新增】把到点任务作为普通 user 消息注入,而不是塞进 system
    # 或伪造一条 tool_result:这样模型看到的就是"用户让我做的下一件事",
    # 语义最自然,也不需要额外提示词去解释这些消息的来源。
    for job in fired:
        messages.append({"role": "user", "content": f"[Scheduled] {job.prompt}"})
        print(f"  [cron] delivered {job.id}: {job.prompt[:60]}")

    # 【s12 新增】waiting_for_ack 只在"模型成功回应一次"之前非空:
    # 拿到 response 就说明这些定时消息确实被读到了,可以签收;
    # 若 create 抛异常,说明这一轮白跑,消息和队列都要一起还原。
    waiting_for_ack = list(fired)
    while True:
        try:
            response = client.messages.create(
                model=MODEL,
                system=SYSTEM,
                messages=messages,
                tools=TOOLS,
                max_tokens=8000,
            )
        except Exception as error:
            # 【s12 新增】撤回刚注入的 [Scheduled] 消息:不撤的话历史里会
            # 残留一条没人回答的 user 消息,下次成功调用时模型会把它当成
            # "两件事"一起理解;同时把任务退回队列,下一轮再触发,
            # 而不是直接丢掉(丢了就再也不会跑了,用户完全无感知)。
            if waiting_for_ack:
                del messages[scheduled_start:]
                restore_cron_jobs(waiting_for_ack)
            print(f"  [error] {type(error).__name__}: {error}")
            return context

        messages.append({"role": "assistant", "content": response.content})
        # 【s12 新增】签收放在"拿到 response 之后、执行工具之前":
        # 任务只要被模型读过就算送达 —— 之后工具执行失败属于任务内容
        # 本身的问题,不该让它在下一个触发点整条重跑一遍。
        # 签收失败(落盘出错)只打印不抛:此刻消息已经在历史里了,
        # 抛出去会让这轮对话白费;最坏结果是下次 poll 再触发一次。
        if waiting_for_ack:
            try:
                acknowledge_cron_jobs(waiting_for_ack)
            except Exception as error:
                print(f"  [cron] acknowledgement failed: {error}")
            waiting_for_ack = []

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            force = trigger_hooks("Stop", messages)
            if force:
                messages.append({"role": "user", "content": force})
                continue
            return context

        results = []
        for block in tool_calls:
            output = execute_tool(block)
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })
        messages.append({"role": "user", "content": results})


def print_latest_assistant_text(messages: list):
    """倒序找到最近一条 assistant 消息,把它里面的 text 块打出来。

    【s12 新增】为什么不直接打印 messages[-1]:一轮对话的最后一条往往是
    工具结果或 [Scheduled] 的 user 消息,assistant 的最终答复被夹在中间。
    另外 content 可能是 str,也可能是 block 列表;列表里又可能是 SDK 对象
    或还原出来的 dict,两种形态都要兼容(所以有 getattr 和 isinstance 两支)。
    找到第一条就 return —— 只回显最近这次答复,不把历史全倒出来。
    """
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            print(content)
        else:
            for block in content:
                if getattr(block, "type", None) == "text":
                    print(block.text)
                elif isinstance(block, dict) and block.get("type") == "text":
                    print(block.get("text", ""))
        return


def run_agent_turn_locked(user_query: str | None = None):
    """跑一轮对话并回显结果。调用方必须已持有 agent_lock。

    【s12 新增】函数名里的 locked 是给读代码的人看的约定,不是锁本身:
    主线程在 __main__ 里 with agent_lock 之后调用,queue_processor_loop
    在 acquire 成功后调用,两条路径共用同一份 session_history。
    user_query 为 None 表示"这次是定时任务触发的",不需要用户输入,
    因此也不该再触发 UserPromptSubmit 钩子 —— 那个钩子的语义是"用户
    刚刚说了句新话",定时触发不是用户说的。
    """
    if user_query is not None:
        trigger_hooks("UserPromptSubmit", user_query)
        session_history.append({"role": "user", "content": user_query})
    agent_loop(session_history)
    print_latest_assistant_text(session_history)
    print()


def queue_processor_loop(stop_event: threading.Event = RUNTIME_STOP):
    """把"队列里有任务"翻译成"真的跑一轮对话"的线程。

    【s12 新增】两个最容易写错的地方:
      1. agent_lock.acquire(blocking=False) 必须是非阻塞的。阻塞版会让
         这个线程在主线程对话期间死等,等它拿到锁时,队列里的任务可能早
         被别的路径消费完了,白跑一轮还可能重复执行。
      2. 拿到锁之后必须再 has_cron_queue() 复查:从"看到有任务"到
         "真正持锁"之间存在窗口期,主线程可能已经抢先把队列消费掉了。
    最后 finally 里 release 不能省:任何异常路径漏掉解锁,之后整个程序
    就再也跑不动任何一轮对话了 —— 而且是彻底静默的死锁,没有任何报错。
    """
    while not stop_event.wait(0.2):
        if not has_cron_queue() or not agent_lock.acquire(blocking=False):
            continue
        try:
            if has_cron_queue():
                run_agent_turn_locked()
        finally:
            agent_lock.release()


def start_runtime_threads():
    """启动调度线程与队列处理线程(幂等:重复调用无副作用)。

    【s12 新增】三个细节:
      1. runtime_started 双检保证只启动一次 —— 重复启动会让同一分钟的
         任务被触发两遍(两把线程各自 poll 出同一个 job);
      2. load_durable_jobs 放在这里而不是模块顶层:顶层导入时 WORKDIR 下
         可能还没有那个 json,而且"恢复失败"应该发生在用户主动启动之后,
         便于把提示打在正确的位置;
      3. RUNTIME_STOP.clear() 不能省:stop 之后再 start,Event 还停在
         set 状态,新线程会立刻退出,表现就像"启动失败"。
    两个线程都是 daemon:主线程退出时不该被它们拖住 —— 定时任务本身
    不是一个必须优雅收尾的后台服务。
    """
    global runtime_started
    with runtime_lock:
        if runtime_started:
            return
        load_durable_jobs()
        RUNTIME_STOP.clear()
        runtime_threads.extend([
            threading.Thread(
                target=cron_scheduler_loop,
                name="cron-scheduler",
                daemon=True,
            ),
            threading.Thread(
                target=queue_processor_loop,
                name="cron-queue-processor",
                daemon=True,
            ),
        ])
        for thread in runtime_threads:
            thread.start()
        runtime_started = True


def stop_runtime_threads():
    """通知两个线程退出并 join,每个最多等 1 秒就放弃。

    【s12 新增】join(timeout=1) 而不是无限等:调度线程最多 1 秒就会看到
    RUNTIME_STOP;而队列处理线程可能正卡在一个 120 秒的 bash 调用里,
    无限等会让用户按 q 之后还挂在终端上出不去。放弃等待是可接受的 ——
    它们是 daemon 线程,进程退出即被回收。
    runtime_threads.clear() 必须在 join 之后:先清列表就再也没法 join 了。
    """
    global runtime_started
    with runtime_lock:
        if not runtime_started:
            return
        RUNTIME_STOP.set()
        for thread in runtime_threads:
            thread.join(timeout=1)
        runtime_threads.clear()
        runtime_started = False


if __name__ == "__main__":
    print("s12: Cron Scheduler - run prompts on a local schedule")
    print("Enter a question, press Enter to send. Type q to quit.\n")
    # 【s12 新增】先起后台线程再进入交互循环:定时任务从程序启动那一刻
    # 就开始按表触发,而不是等用户先问第一句话。
    start_runtime_threads()
    try:
        while True:
            try:
                # \001/\002 tell Readline the ANSI escapes have zero display width.
                query = input("\001\033[36m\002s12 >> \001\033[0m\002")
            except (EOFError, KeyboardInterrupt):
                break
            if not query.strip():
                continue
            if query.strip().lower() in ("q", "exit"):
                break
            # 【s12 新增】主线程也必须拿 agent_lock:它和 queue_processor_loop
            # 抢同一份 session_history。注意 input() 是刻意放在锁外面的 ——
            # 如果持锁去等用户输入,调度线程就永远拿不到锁,定时任务会被
            # 一个闲着发呆的用户无限阻塞(本章最隐蔽的死锁点)。
            with agent_lock:
                run_agent_turn_locked(query)
    finally:
        # 【s12 新增】finally 保证 Ctrl+C / 异常 / 正常 q 退出都走统一的
        # 收尾:通知两个后台线程停止并 join。没有它,Ctrl+C 之后进程可能
        # 挂着不退(daemon 线程不阻止退出,但能看到线程还在跑最后一段)。
        stop_runtime_threads()
