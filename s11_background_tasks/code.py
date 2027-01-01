#!/usr/bin/env python3
"""
s11_background_tasks.py - Background Tasks

    Main thread                              Background thread
    +------------------------------+         +----------------------+
    | bash(run_in_background=True) | ------> | run command          |
    | return bg_id                 |         | queue result         |
    | continue agent loop          | <------ +----------------------+
    | next turn: collect           |
    +------------------------------+

中文说明(与 s10 的差异总览):
    1. 新增后台执行能力:bash 工具多一个 run_in_background 参数,主线程
       立刻拿到 bg_xxxx 句柄返回,命令丢给 daemon 线程慢慢跑,循环继续
    2. 新增 BackgroundManager:用 dict 存任务状态、dict 存结果、list 存
       "已跑完待回收"的 id,三者由同一把 threading.Lock 保护
       (后台线程写、主线程读,不加锁会读到半成品)
    3. 后台结果不是"推"回来的,而是下一轮 agent_loop 开头由
       inject_background_results 主动"拉"取,拼成 <task_notification>
       文本块补进最后一条 user 消息(本章还没有 cron 那种主动唤醒)
    4. bash 从 subprocess.run(timeout=120) 换成 Popen + communicate(timeout=120),
       因为要留住 Popen 对象,才能在 finally 里整组杀掉它派生出来的子进程
    5. 新增进程登记表 _shell_processes + RLock,配合 atexit 与 SIGTERM
       处理器做统一清理;POSIX 走 os.killpg,Windows 退回 terminate()/kill()
    6. bash 返回值改为携带退出码:_run_bash_process 返回 (output, exit_code),
       由 _format_bash_result 决定是否加 "Error: command exited with status N",
       否则"命令失败"和"stderr 里有日志但成功"分不开
    7. s10 的任务系统(create_task/update_task/claim_task/complete_task 等
       6 个工具、TaskStore、.tasks 目录、依赖环检测)本章整体移除,
       这一章专心讲并发,不再讲依赖图
    8. execute_tool 拆成"钩子 -> 是否后台 -> call_tool"三段,权限钩子仍
       最先跑,所以后台命令照样要过 DENY_LIST 和破坏性命令确认
"""

# 【s11 改动】去掉了 s10 的 json / secrets / dataclasses(任务系统被移除),
# 新增 atexit / signal / threading / time —— 全是后台执行需要的:
#   threading 起工作线程并加锁、time 在杀进程时做短暂等待、
#   atexit + signal 保证进程退出时不留孤儿 shell
import atexit
import glob
import os
import re
import signal
import subprocess
import threading
import time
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
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
# 【s11 改动】系统提示词不再提 task 工具,改成提示模型"只对独立命令用后台":
# 后台命令的 stdout 要等到后续轮次才回收,如果命令依赖前一条命令的副作用
# (例如先 cd 再 ls),丢到后台就会读到旧状态,所以必须限制在"独立命令"上。
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use tools to solve tasks. "
    "Set run_in_background to true only for independent Bash commands."
)


# -- From s04: tool implementations --

# 【s11 新增】活动进程登记表:记录所有还没结束的 bash 子进程。
# 为什么需要它:后台线程里的命令随时可能在程序退出时还活着,没有登记就没人
# 负责杀,Windows 上会留下一堆 cmd.exe 僵在那里。
# 为什么用 RLock 而不是普通 Lock:清理可能从任意上下文触发(atexit、
# 信号处理器、_run_bash_process 的 finally),RLock 允许同线程重入,
# 不会因为"调用链某一层已经持锁"而自锁死等;锁只保护集合本身的增删,
# 不覆盖"杀进程"那段几十毫秒的耗时操作,否则别的线程全被卡住。
_shell_processes: set[subprocess.Popen] = set()
_shell_process_lock = threading.RLock()


# 【s11 新增】跨平台的"杀一整个进程组"。
# 为什么不能只 process.kill():bash 命令里常带管道或子命令(cmd /c a && b),
# 杀掉的只是外层 shell,里面真正干活的进程会被孤儿化。
# 两个平台的差异:
#   POSIX —— 有 os.killpg,配合 start_new_session=True 建的独立会话,
#            一次就能把整组端掉;SIGKILL 在老平台可能不存在,用 getattr 兜底。
#   Windows —— 既没有 killpg 也没有 SIGKILL,只能 terminate() 再 kill(),
#            而且要连续两次:先礼后兵、给 0.05 秒体面退出的机会。
# 注意这里每次操作后都检查 poll() 并吞掉 OSError:进程可能已经自己退出了,
# 对已退出进程发信号在 Windows 上会直接抛异常,不吞会让清理流程中断。
def _stop_process_group(process: subprocess.Popen):
    """Stop a shell process and its children (cross-platform).

    POSIX uses process-group signals (SIGTERM then SIGKILL). Windows has
    neither ``os.killpg`` nor ``signal.SIGKILL``, so it falls back to
    ``Popen.terminate()`` / ``Popen.kill()``.
    """
    if os.name == "nt":
        for stop in (process.terminate, process.kill):
            if process.poll() is not None:
                return
            try:
                stop()
            except OSError:
                return
            try:
                process.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
        return

    # SIGKILL is POSIX-only; fall back to SIGTERM on platforms without it.
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, OSError):
            return
        time.sleep(0.05)


def _stop_all_shell_processes():
    """遍历登记表,逐个杀掉登记过的 shell 进程。

    【s11 新增】先加锁复制一份快照,再在锁外杀 —— 因为杀进程要
    走平台 API、还可能等 50ms,持锁做这些会把其它线程一起拖住;
    复制成 list 之后也避免"边遍历边被别的线程 discard"导致的
    "Set changed size during iteration"。
    这里只保证"发过杀信号",不保证进程立刻消失,所以调用方
    (_run_bash_process)还会再 wait(timeout=0.2) 确认一次。
    """
    with _shell_process_lock:
        processes = list(_shell_processes)
    for process in processes:
        _stop_process_group(process)


def _handle_termination_signal(signum, _frame):
    """SIGTERM 处理器:先清理子进程,再按"被信号杀死"的惯例退出。

    【s11 新增】被 kill 时不会走正常的解释器收尾流程,atexit 里的
    清理未必可靠,所以必须自己抓信号。SystemExit(128 + signum) 是
    Unix 约定俗成的退出码(kill -TERM => 143),方便外层脚本判断。
    注意 Python 的 signal 处理器只在主线程执行,后台线程里挂这个
    处理器是收不到信号的 —— 这也保证了清理逻辑只有一处入口。
    """
    _stop_all_shell_processes()
    raise SystemExit(128 + signum)


# 【s11 新增】两条"兜底清理"通道,缺一不可:
#   atexit —— 正常 return、未捕获异常、main 块跑完都会走到;
#   SIGTERM —— 被 kill 掉时不等 atexit 的常规路径,得自己抓信号。
# 平台细节:Windows 上 signal.signal 只接受 SIGABRT/SIGFPE/SIGILL/
# SIGINT/SIGSEGV/SIGTERM,SIGKILL 连符号都没有 —— 这正是
# _stop_process_group 里需要 getattr(signal, "SIGKILL", ...) 的原因。
atexit.register(_stop_all_shell_processes)
signal.signal(signal.SIGTERM, _handle_termination_signal)


def _run_bash_process(command: str) -> tuple[str, int | None]:
    """执行命令,返回 (输出文本, 退出码);退出码 None 表示超时或启动失败。

    【s11 改动】s10 用的是 subprocess.run(timeout=120),它超时只抛异常,
    拿不到子进程对象,也就没机会收拾它派生出来的子子孙孙。
    这里改成 Popen + communicate(timeout=120),把 Popen 登记进
    _shell_processes,finally 里再整组杀掉 —— 这是后台执行不泄漏进程的前提。

    几个必须知道的坑:
      1. POSIX 上要 start_new_session=True 让子进程成为新会话首进程,
         这样 os.killpg(process.pid, ...) 才能连带杀掉它 fork 出来的子进程;
         Windows 没有会话概念,传这个参数会直接 TypeError,所以按平台分支。
      2. 用 PIPE 收 stdout/stderr 时绝不能用 process.wait() 等:输出量大于
         管道缓冲区,子进程会卡在 write 上永远不退出,双方死锁。communicate()
         内部会一边读一边等,所以这里只能用它。
      3. 超时后 communicate 抛 TimeoutExpired,子进程可能还活着并占着管道,
         所以 finally 必须无条件 _stop_process_group + wait(0.2),
         并且用 try/except 吞掉第二次 TimeoutExpired。
      4. returncode 在超时/启动失败分支是 None,上层 _format_bash_result
         要按"None 不算失败"处理,否则超时提示会被再包一层退出码错误。
      5. finally 里先杀再 discard:反过来的话,别的清理路径可能在
         "已经摘掉登记但还没杀"的空窗期看不到这个进程。
    """
    process = None
    try:
        # start_new_session (setsid) exists only on POSIX; skip it on Windows.
        popen_kwargs = {} if os.name == "nt" else {"start_new_session": True}
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=WORKDIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, errors="replace",
            **popen_kwargs,
        )
        with _shell_process_lock:
            _shell_processes.add(process)
        stdout, stderr = process.communicate(timeout=120)
        output = (stdout + stderr).strip()
        return (output[:50000] if output else "(no output)"), process.returncode
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)", None
    except OSError as error:
        return f"Error: {type(error).__name__}: {error}", None
    finally:
        if process is not None:
            _stop_process_group(process)
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            with _shell_process_lock:
                _shell_processes.discard(process)


def _format_bash_result(output: str, exit_code: int | None) -> str:
    """把退出码拼进结果文本。

    【s11 新增】s10 只看 stdout+stderr 的拼接内容,于是"命令失败"和
    "命令成功但往 stderr 打了日志"在模型眼里一模一样,它会误判
    "没看到报错就是成功了"。这里显式标出非零退出码。
    None 只出现在超时/启动失败两种情况,那时 output 已经自带
    "Error:" 前缀,不再重复包装,免得出现两层 Error 噪音。
    """
    if exit_code in (0, None):
        return output
    return f"Error: command exited with status {exit_code}\n{output}"


def run_bash(command: str, run_in_background: bool = False) -> str:
    """执行 bash 命令并返回文本结果。

    【s11 改动】签名多了 run_in_background,但函数体故意不看它:
    真正的分流在 execute_tool 里由 should_run_background() 判断。
    保留这个参数只是为了让 handler(**block.input) 吃得下模型传来的
    run_in_background=True —— 否则会抛 "unexpected keyword argument"
    这种对模型毫无信息量的 TypeError。
    另一个容易被误解的点:即便走后台,这里同步返回的也只是结果文本
    (后台那次调用其实不等它),真正的后台输出要等后续轮次 collect() 取回。
    """
    return _format_bash_result(*_run_bash_process(command))


# 【与上一章相同】run_read 与 s10 等价,只是把 .resolve() 拆成了单独一行;
# 先解析成规范路径再读,口径与 permission_hook 里的越界判定保持一致。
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
    # 【s11 改动】bash 的 input_schema 多了 run_in_background。
    # 注意它既没进 required 也不给默认值:模型不传就是 None,
    # should_run_background 用 `is True` 严格判断,保证"没传/传 false"
    # 都老老实实走前台同步执行,不会被真值判断误伤。
    {"name": "bash", "description": "Run a shell command.",
     "input_schema": {"type": "object",
                      "properties": {
                          "command": {"type": "string"},
                          "run_in_background": {"type": "boolean"}},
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


def large_output_hook(block, output):
    if len(str(output)) > 100000:
        print(
            f"\033[33m[HOOK] Large output from {block.name}: "
            f"{len(str(output))} chars\033[0m"
        )
    return None


# 【s11 改动】s10 把这个钩子重命名成了 context_hook,本章又改回
# context_inject_hook(与 s04/s07 的命名一致);逻辑一字未动。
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


def call_tool(block) -> str:
    """执行一次工具调用,只负责"查处理器 + 兜异常",不管钩子。

    【s11 新增】从 s10 的 execute_tool 里抽出来的纯执行部分。
    抽出来的原因:execute_tool 现在多了"要不要丢后台"的分叉,
    执行细节留在里面会让"钩子、后台、执行"三件事缠成一团。
    这里把异常吞成 "Error: ..." 文本返回,而不是往上抛 ——
    后台线程里抛异常没人接,会静默丢掉这次工具调用,模型永远等不到结果。
    """
    handler = TOOL_HANDLERS.get(block.name)
    try:
        output = handler(**block.input) if handler else f"Unknown: {block.name}"
    except Exception as error:
        output = f"Error: {error}"
    return str(output)


# -- New in s11: background execution --

class BackgroundManager:
    """管理后台 bash 任务:启动、跑、回收。

    【s11 新增】三个共享结构全由 self._lock 保护:
      tasks   —— task_id -> {tool_use_id, command, status},查状态用
      results —— task_id -> 输出文本;单独放是因为结果可能很大,
                 而且 collect 时要把"状态"和"结果"分开消费
      _ready  —— 已跑完、等着被取走的 task_id 列表

    并发要点:
      * 工作线程只写(tasks/results/_ready),主线程读+pop,可见性靠
        同一把 Lock 建立 happens-before。别图省事用无锁 list.append ——
        append 本身原子,但"状态写完没"没有顺序保证,读到半成品很常见。
      * 锁内绝不做耗时操作(起线程、杀进程、写文件):_lock 只包
        "改字典/列表"那几行,线程 start 放在锁外。
      * status 只有 running/completed/failed 三种,本章还没有"取消"状态。
    """

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.results: dict[str, str] = {}
        self._ready: list[str] = []
        self._counter = 0
        self._lock = threading.Lock()

    def start(self, block) -> str:
        """登记任务并起一个 daemon 线程,立刻返回 bg_id。

        【s11 新增】daemon=True 是刻意的:进程退出时不等后台命令跑完,
        所以本章要靠 atexit/SIGTERM 去杀进程收尾,而不是 join 等它们。
        顺序也很关键 —— 必须"先登记、再起线程":反过来的话,线程可能
        跑得比登记还快,_run 结束时 tasks 里还没有这个 key,结果就没人认领。
        """
        if block.name != "bash":
            raise ValueError("Only Bash commands can run in the background")
        command = block.input.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Bash command cannot be empty")

        with self._lock:
            self._counter += 1
            task_id = f"bg_{self._counter:04d}"
            self.tasks[task_id] = {
                "tool_use_id": block.id,
                "command": command,
                "status": "running",
            }

        # 【s11 新增】start 放在 with self._lock 之外:锁里只做"登记",
        # 一旦线程 start 成功它可能立刻回来抢同一把锁,主线程要是还没出
        # 临界区,就白等一轮调度。
        thread = threading.Thread(
            target=self._run,
            args=(task_id, command),
            daemon=True,
        )
        # 【s11 新增】start 失败(例如触到系统线程上限)必须把登记撤回,
        # 否则 tasks 里留一条永远 running 的僵尸记录,collect 永远等不到它。
        try:
            thread.start()
        except Exception:
            with self._lock:
                self.tasks.pop(task_id, None)
            raise
        print(f"  [background] started {task_id}: {command[:60]}")
        return task_id

    def _run(self, task_id: str, command: str):
        """后台线程主体:跑命令,把状态和结果回写到共享结构。

        【s11 新增】这段代码跑在子线程里,崩溃不能把整个进程带走,
        所以最外层 try/except Exception 把任何异常(包括 Popen 的 OSError)
        都转成 status="failed" 的结果文本交回给模型,而不是丢到 stderr
        让用户去猜。
        退出码为 0 才是 completed;None(超时)算 failed —— 别把
        "超时但退出码是 None"误判成成功。
        """
        try:
            output, exit_code = _run_bash_process(command)
            result = _format_bash_result(output, exit_code)
            status = "completed" if exit_code == 0 else "failed"
        except Exception as error:
            result = f"Error: {type(error).__name__}: {error}"
            status = "failed"

        # 【s11 新增】"改状态 + 存结果 + 入就绪队列" 三件事必须在同一个
        # 临界区里完成:collect 是拿 _ready 当索引去 tasks/results 取值的,
        # 若先入队再写结果,collect 就会读到空字符串。
        # tasks 里查不到这个 id 说明它已被 collect 消费,直接 return,
        # 千万别再插回去,那会复活一条已结束的任务。
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                return
            task["status"] = status
            self.results[task_id] = result
            self._ready.append(task_id)

    def collect(self) -> list[str]:
        """取出所有已完成任务,拼成 <task_notification> 文本块返回。

        【s11 新增】"pop + 清空 _ready" 一次性在锁内做完,所以同一个任务
        不会被两轮 agent_loop 各回收一遍(重复注入会让模型把同一件事重做)。
        summary 只截前 500 字符:后台命令(比如跑测试)动辄上万行输出,
        整段塞回上下文会一次吃掉整个窗口 —— 本章还没做上下文压缩。
        result 的默认值 "" 和 task is None 判断是双保险:即使 _ready 里
        残留了已不在 tasks 中的 id,也不会抛 KeyError。
        """
        with self._lock:
            ready = []
            for task_id in self._ready:
                task = self.tasks.pop(task_id, None)
                result = self.results.pop(task_id, "")
                if task is not None:
                    ready.append((task_id, task, result))
            self._ready.clear()

        notifications = []
        for task_id, task, result in ready:
            notifications.append(
                f"<task_notification>\n"
                f"  <task_id>{task_id}</task_id>\n"
                f"  <status>{task['status']}</status>\n"
                f"  <command>{task['command']}</command>\n"
                f"  <summary>{result[:500]}</summary>\n"
                f"</task_notification>"
            )
            print(f"  [background] collected {task_id}: {task['status']}")
        return notifications


# 【s11 新增】进程内单例。background_tasks / background_results 只是
# 指向 manager 内部那两个 dict 的别名(同一个对象,不是拷贝),
# 方便调试和后续章节直接读;外部千万别绕过 manager 的锁去改它们。
BACKGROUND = BackgroundManager()
background_tasks = BACKGROUND.tasks
background_results = BACKGROUND.results


def should_run_background(tool_name: str, tool_input: dict) -> bool:
    """判断这次工具调用要不要丢到后台。

    【s11 新增】用 `is True` 而不是真值判断:模型偶尔会把布尔传成字符串
    "true",或者干脆不传(None)。真值判断会把非空字符串当真,命令莫名其妙
    就上了后台,还查不出原因;`is True` 只认真正的布尔 True。
    另外只放行 bash —— 读写文件这类工具必须同步拿到结果才有意义
    (读到内容才能继续推理),后台化等于把结果扔了。
    """
    return (
        tool_name == "bash"
        and tool_input.get("run_in_background") is True
    )


def start_background_task(block) -> str:
    """薄封装,转给 BACKGROUND.start();留一层方便将来替换实现。"""
    return BACKGROUND.start(block)


def collect_background_results() -> list[str]:
    """薄封装,转给 BACKGROUND.collect();agent_loop 只认这个名字。"""
    return BACKGROUND.collect()


def inject_background_results(messages: list) -> int:
    """把已就绪的后台结果补进消息历史,返回注入条数。

    【s11 新增】为什么"扩展进最后一条 user 消息"而不是新加一条:
    Anthropic 消息接口要求 user/assistant 交替,连着两条 user 会被拒;
    而 agent_loop 里 messages[-1] 恰好总是装着工具结果的那条 user 消息,
    把通知扩展进它的 content 列表最省事。
    content 既可能是 str(普通文本)也可能是 list(工具结果块),
    两种都要处理 —— 往 str 上直接 .extend 会崩。
    最后那个 append 分支在 agent_loop 里其实走不到(注释也写明了),
    留着是为了这个函数能被独立复用/将来做后台主动唤醒。
    """
    notifications = collect_background_results()
    if not notifications:
        return 0

    blocks = [{"type": "text", "text": item} for item in notifications]
    if messages and messages[-1].get("role") == "user":
        content = messages[-1].get("content", "")
        if isinstance(content, list):
            content.extend(blocks)
        else:
            messages[-1]["content"] = [
                {"type": "text", "text": str(content)},
                *blocks,
            ]
    else:
        # Currently unreachable: agent_loop always leaves messages[-1] as a
        # user message, so this branch is never hit in the teaching code.
        # Kept for independent reuse or future wake-up from background tasks.
        messages.append({"role": "user", "content": blocks})
    return len(notifications)


def execute_tool(block) -> str:
    """执行一次工具调用:先过 PreToolUse 钩子,再决定前台还是后台。

    【s11 改动】与 s10 的三点差别:
      1. 判断从 `if blocked:` 改成 `if blocked is not None:` ——
         钩子返回空字符串也算"被拦下",真值判断会把这种拦截漏过去。
      2. 新增后台分叉:should_run_background 为真就只起线程,立刻返回
         "已启动"的占位文本;模型看到这句话就算本轮工具调用完成,
         真正的输出要等后面某一轮 inject_background_results 拉回来。
      3. 前台执行搬到 call_tool,这里只留编排逻辑。
    注意权限钩子仍然是第一行,所以加了 run_in_background 也绕不过
    DENY_LIST 和破坏性命令确认;反过来也要知道:如果哪天在后台线程里
    调 execute_tool,钩子里的 input() 是没有 stdin 的,会直接卡死 ——
    本章所有 execute_tool 都在主线程(agent_loop)里调用,暂时安全。
    """
    blocked = trigger_hooks("PreToolUse", block)
    if blocked is not None:
        return str(blocked)

    # 【s11 新增】后台分支把"启动失败"也吞成文本返回给模型:
    # 线程起不来属于运行环境问题,让模型看到比抛到上层更有用。
    if should_run_background(block.name, block.input):
        try:
            task_id = start_background_task(block)
            output = (
                f"[Background task {task_id} started] "
                "The result will be collected on a later turn."
            )
        except Exception as error:
            output = f"Error: {error}"
    else:
        output = call_tool(block)

    trigger_hooks("PostToolUse", block, output)
    return output


# -- Agent loop --

def agent_loop(messages: list):
    while True:
        # 【s11 新增】每轮请求模型前先"拉"一次后台结果。
        # 放在循环开头而不是 Start 钩子里,是为了保证注入发生时
        # messages 已稳定(上一轮的工具结果已 append 完),而且
        # collect 是破坏性取出,每条通知只会注入一次。
        # 代价:如果模型这一轮不再调工具直接结束,后台结果就要等到
        # 用户下一句话才会被注入 —— 本章还没有"后台完成即唤醒"的能力。
        inject_background_results(messages)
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
    # 【s11 改动】入口与 s10 基本一致(同样的 readline 零宽转义技巧),
    # 只换了 banner 和提示符前缀。注意 agent_loop 返回后打印的是
    # history[-1] 里的 text 块:后台任务的"已启动"开场白会在这里显示,
    # 真正的后台输出则要等用户下一句话、下一轮 agent_loop 才被注入。
    print("s11: Background Tasks - explicit background Bash execution")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []
    while True:
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s11 >> \001\033[0m\002")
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
