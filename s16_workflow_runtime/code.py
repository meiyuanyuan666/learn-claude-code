#!/usr/bin/env python3
"""
s16: Workflow Runtime - run a saved orchestration through one tool call.

Run:
  python s16_workflow_runtime/code.py
  python s16_workflow_runtime/code.py demo
  python s16_workflow_runtime/code.py resume

    +-------------+       +--------------------------------+
    | Agent loop  | ----> | Workflow(name, args, run_id)  |
    +-------------+       +---------------+----------------+
                                          |
                           +--------------+--------------+
                           | agent | parallel | pipeline  |
                           +--------------+--------------+
                                          |
                                   journal + result

中文说明(与 s15 差异总览):
    1. 结构变化最大:不再是"复制上一章再往上加"。s16 是一份独立的 900 行
       运行时模块,s15 那 3346 行(任务系统、worktree、skills、上下文压缩、
       错误恢复、后台任务、cron、MCP、团队线程)通过 importlib 在运行时
       加载进来复用(见 load_integrated_host / INHERITS_TOOLS_FROM)
    2. 加载进来的 s15 是被"扩展"而不是被改动:install_workflow_tool 直接
       替换 host.assemble_tool_pool,把 Workflow 工具追加进它的工具池,
       s15 的 dispatch 循环一行没改(猴子补丁式接入)
    3. 新增"工作流即代码":一个脚本用 ctx.agent / parallel / pipeline /
       workflow 四个原语描述编排,模型只需一次 Workflow 工具调用就能跑完
       整条流水线(plan 从对话轮次变成可复现的代码)
    4. 新增 journal + resume:每次 agent() 用"语义 key"(kind|label|prompt|
       schema 的稳定哈希)落 append-only 日志,resume 时命中缓存直接回放,
       不再重复烧 token
    5. 新增硬性预算与护栏:AGENT_CAP、CONCURRENCY 信号量、Budget(token 上限
       超了直接抛)、workflow_run_lock(线程锁 + fcntl 文件锁,防同 runId
       并发跑两次)、reserve_run_id 用 O_EXCL 抢名字
    6. 新增结构化输出契约:SimpleJsonSchema 轻量校验 + 失败重试一次,
       与 s15 的工具入参校验是两套东西(这里校验的是子 agent 的返回值)
    7. 权限回到 s03 形态:check_permission(meta, settings) 只做
       workflow 名字的 deny 名单拦截;s15 的 permission_hook 那套
       交互确认仍然由宿主 harness 负责,这里不重复实现
    8. 编程语言层面:全篇 asyncio(agent()/parallel()/pipeline() 都是协程),
       再通过 run_workflow_sync 用 asyncio.run 桥回 s15 的同步工具调度
"""

import asyncio
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import secrets
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# 【s16 改动】导入表与 s15 完全不同:s15 顶部是 anthropic / dotenv / subprocess /
# select / datetime 等"自己当宿主"的东西;这里没有 Anthropic client、没有
# load_dotenv、没有 MODEL —— 全部由被加载的 s15 宿主提供。
# 新增的依赖各有明确用途:
#   asyncio         编排原语是协程,并发靠 gather + Semaphore
#   hashlib         稳定哈希(做 resume key,不能用进程内加盐的 hash())
#   importlib.util  运行时加载 s15/code.py 当宿主模块
#   fcntl           跨进程给 runId 上文件锁
#   secrets         runId 随机段,避免撞名与可猜
#   dataclass       RunnerOutput(value, tokens) 这个二元组返回值

# 【s16 新增】给"工作流里的子 agent"专用的环境声明。它没有 shell / 文件工具
# (RUNNER 只发一次 messages.create),所以必须明确告诉模型"别假装读了文件"。
# s15 的 ENVIRONMENT_PROMPT 描述的是那套有完整工具的 harness。
WORKFLOW_AGENT_ENVIRONMENT = (
    "Host OS: Windows. This workflow agent only responds to its supplied step; "
    "it has no direct shell or file tools."
    if os.name == "nt"
    else "Host OS: Unix-like. This workflow agent only responds to its supplied "
         "step; it has no direct shell or file tools."
)

# -- Runtime Guards --
# 【s16 新增】s15 只有 CONTEXT_LIMIT/MAX_RETRIES 之类"对话层"限制;
# 这里补的是"编排层"限制:一次 run 最多千次 agent 调用、最多 8 路并发,
# 产物落在 s16 自己的 .runtime/ 目录(与 s15 的 .tasks/.transcripts 并列)。
AGENT_CAP = 1000                       # hard cap on agent() calls per run
CONCURRENCY = 8                        # parallelism cap (semaphore)
STORE = Path(__file__).parent / ".runtime"   # snapshots + journals live here
MISS = object()                        # journal cache miss sentinel
WORKFLOW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RUN_ID_RE = re.compile(r"^wf_[A-Za-z0-9][A-Za-z0-9._-]{0,63}_[0-9a-f]{16}$")


def _stable_hash(s: str) -> int:
    """Process-stable hash (Python's hash() is salted per process, which would
    break resume keys across `run` and `resume`)."""

    # 【s16 新增】这是 resume 能成立的前提:journal 的 key 必须跨进程一致,
    # 而内置 hash() 每个进程加盐不同。坑:换成 hash() 后单进程 demo 看不出问题,
    # 一旦"跑一次 -> 退出 -> resume"就全部缓存未命中,表现为白烧一遍 token。
    return int(hashlib.sha256(s.encode()).hexdigest(), 16)


def create_run_id(meta) -> str:
    # 【s16 新增】runId 形如 wf_<workflow名>_<16位hex>,名字部分便于人看,
    # 随机段保证唯一,再由 validate_run_id 用正则把两个字段都卡住
    # (名字会拼进文件名,不做白名单就可能有路径穿越)。
    return f"wf_{meta['name']}_{secrets.token_hex(8)}"


def reserve_run_id(meta) -> str:
    """Reserve a fresh run identity before any journal can be truncated."""

    # 【s16 新增】先用 O_CREAT|O_EXCL 原子地"占坑"创建 <runId>.json 空文件,
    # 抢不到就换名字重试(最多 32 次)。
    # 为什么重要:s15 的任务系统里 taskId 也是 runtime 生成的,但那里没有
    # "journal 覆盖"风险;这里若先开 journal(w 模式会截断)再发现撞名,
    # 就把别人的 resume 数据清空了。所以占坑必须早于任何写操作。
    STORE.mkdir(parents=True, exist_ok=True)
    for _ in range(32):
        run_id = validate_run_id(create_run_id(meta))
        snapshot_path = STORE / f"{run_id}.json"
        try:
            fd = os.open(snapshot_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return run_id
    raise WorkflowInputError("could not allocate a unique workflow runId")


def create_task_id(run_id) -> str:
    # 【s16 新增】taskId 直接由 runId 派生(local_workflow_<runId>)。
    # 对照 s15:那边的 task 是独立的 .tasks/*.json 记录,有自己的状态机和
    # 依赖图;工作流任务只是"一次 run 的执行凭证",不需要独立存储。
    return f"local_workflow_{run_id}"


def validate_run_id(run_id):
    # 【s16 新增】白名单正则校验,非法就抛 WorkflowInputError。
    # 所有来自外部的 runId(尤其 resume_from_run_id)都必须过这一关才拼路径。
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise WorkflowInputError("invalid workflow runId")
    return run_id


# -- Errors --
class WorkflowInputError(Exception):
    """Bad workflow, metadata, or schema input."""

    # 【s16 新增】整章唯一的自定义异常。约定:凡是"用户/脚本给错了输入"
    # 都抛它,WorkflowTool._call_locked 里统一捕获成 {"error": ...} 并
    # 把 task.status 置 failed;而内部 bug(KeyError 等)也会被同一个
    # except Exception 兜住 —— 这算本章的一个坑:两者在输出上无法区分。


_run_locks_guard = threading.Lock()
_run_locks: dict[str, threading.Lock] = {}


@contextmanager
def workflow_run_lock(run_id: str):
    """Hold one run across threads and host processes for its full lifecycle."""

    # 【s16 新增】双层互斥:进程内用 _run_locks 里的 threading.Lock 非阻塞抢,
    # 进程间用 fcntl.flock(LOCK_EX|LOCK_NB) 抢 <runId>.lock。
    # 为什么需要:resume 与正常 run 共用同一个 journal 文件,
    # 两个进程同时跑同一个 runId 会交错写日志、互相截断。
    # 坑:fcntl 只在类 Unix 有效,Windows 上这段实际会抛错(s16 也因此
    # 更适合在 Linux/macOS 上跑)。
    with _run_locks_guard:
        local_lock = _run_locks.setdefault(run_id, threading.Lock())
    if not local_lock.acquire(blocking=False):
        raise WorkflowInputError(f"workflow run {run_id} is already active")

    handle = None
    try:
        STORE.mkdir(parents=True, exist_ok=True)
        handle = (STORE / f"{run_id}.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkflowInputError(
                f"workflow run {run_id} is already active"
            ) from exc
        yield
    finally:
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        local_lock.release()
        with _run_locks_guard:
            if not local_lock.locked() and _run_locks.get(run_id) is local_lock:
                _run_locks.pop(run_id, None)


# -- Metadata Validation --
def validate_meta(meta):
    """Validate name, description, and optional phases before launch."""

    # 【s16 新增】meta 是工作流脚本自己声明的 {name, description, phases}。
    # 名字会进文件名与工具 enum,所以限死 1-64 位 slug(WORKFLOW_NAME_RE);
    # phases 只做"非空字符串列表"检查,用于 CLI 进度展示,不参与执行逻辑。
    # 对照 s15:那边没有"工作流元数据"概念,校验对象是工具入参。
    if not isinstance(meta, dict):
        raise WorkflowInputError("meta must be an object literal")
    if not meta.get("name") or not meta.get("description"):
        raise WorkflowInputError("meta requires `name` and `description`")
    if not isinstance(meta["name"], str) or not WORKFLOW_NAME_RE.fullmatch(meta["name"]):
        raise WorkflowInputError(
            "meta.name must be a 1-64 character slug using letters, numbers, '.', '_', or '-'"
        )
    if not isinstance(meta["description"], str):
        raise WorkflowInputError("meta.description must be a string")
    if "phases" in meta:
        if not isinstance(meta["phases"], list) or not all(
            isinstance(phase, str) and phase for phase in meta["phases"]
        ):
            raise WorkflowInputError("meta.phases must be a list of non-empty strings")
    return meta


def check_permission(meta, settings=None):
    """Apply the s03 allow/deny gate before launching a workflow."""

    # 【s16 新增】注意与名字相同但职责不同的 s04/s15 permission_hook 区分:
    # 这里拦的是"工作流名"而不是具体工具调用,只查 settings 的 deny 名单,
    # 通过就返回字符串 "allow"(目前没有人读它)。
    # 坑:settings 默认空字典 => 实际永远 allow,真实拦截依赖宿主 harness
    # 的 permission_hook 与外层沙箱。
    settings = settings or {}
    if meta["name"] in settings.get("deny", []):
        raise WorkflowInputError(f"workflow '{meta['name']}' denied by settings")
    return "allow"


# -- Minimal JSON Schema --
class SimpleJsonSchema:
    """Tiny validator backing agent({schema}):
    object/array/string/boolean/number + required keys."""

    # 【s16 新增】为什么自己写而不用 pydantic:s15 的工具入参校验是"模型给的
    # 参数结构"由 Anthropic API 侧约束,而这里要校验的是"子 agent 返回的 JSON",
    # 且 demo 模式要零依赖可跑,所以只支持本章用得到的子集
    # (enum/object/required/properties/array/items/scalar)。
    # 坑:没写 type 的 schema 一律放行(最后一行 return True, None)。

    def __init__(self, schema):
        self.schema = schema

    def validate(self, value, schema=None):
        schema = self.schema if schema is None else schema
        if "enum" in schema and value not in schema["enum"]:
            return False, f"expected one of {schema['enum']}"
        t = schema.get("type")
        if t == "object":
            if not isinstance(value, dict):
                return False, "expected object"
            for key in schema.get("required", []):
                if key not in value:
                    return False, f"missing required key '{key}'"
            for key, sub in schema.get("properties", {}).items():
                if key in value:
                    ok, err = self.validate(value[key], sub)
                    if not ok:
                        return False, f"{key}: {err}"
            return True, None
        if t == "array":
            if not isinstance(value, list):
                return False, "expected array"
            items = schema.get("items")
            if items:
                for i, el in enumerate(value):
                    ok, err = self.validate(el, items)
                    if not ok:
                        return False, f"[{i}]: {err}"
            return True, None
        if t == "string":
            return (isinstance(value, str), None if isinstance(value, str) else "expected string")
        if t == "boolean":
            return (isinstance(value, bool), None if isinstance(value, bool) else "expected boolean")
        if t in ("number", "integer"):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            return (ok, None if ok else "expected number")
        return True, None


def _fill_schema(schema, seed):
    """Deterministic generic filler used for schemas the mock doesn't special-case."""

    # 【s16 新增】只服务于 MockAgentRunner:按 schema 形状造一份"看起来合理"
    # 的确定性假数据。seed 是 prompt 派生的路径字符串,配合 _stable_hash
    # 保证同一 prompt 每次生成同样的值 —— 否则 resume 测试无法断言。
    t = schema.get("type")
    if t == "object":
        keys = schema.get("required") or list(schema.get("properties", {}))
        return {k: _fill_schema(schema["properties"][k], f"{seed}/{k}") for k in keys}
    if t == "array":
        return [_fill_schema(schema["items"], f"{seed}/0")]
    if t == "boolean":
        return _stable_hash(seed) % 4 != 0
    if t in ("number", "integer"):
        return _stable_hash(seed) % 5
    return seed.rsplit("/", 1)[-1]


# -- Agent Runners --


@dataclass(frozen=True)
class RunnerOutput:
    # 【s16 新增】runner 的返回值统一成 (value, tokens) 二元组:
    # value 进 journal / 返回值,tokens 立刻进 Budget 与 usage 统计。
    # s15 是"工具 handler 返回字符串"的约定,这里升级成结构化对象。
    value: object
    tokens: int


class MockAgentRunner:
    """Deterministic runner used by demo mode and unit tests."""

    # 【s16 新增】默认 runner(RUNNER_FACTORY = MockAgentRunner),让
    # `python code.py demo` 不需要 API key 也能跑完整条流水线。
    # 内部对 findings / isReal 两种 schema 做了特判(输出更像真实审计结果),
    # 其余 schema 走 _fill_schema。路径上"假"但控制流、journal、预算全是真的。

    def run(self, prompt, schema=None, label=None):
        if schema is None:
            value = f"[mock] {(label or prompt)[:60]}"
            return RunnerOutput(value, self._tokens(prompt, value))
        props = schema.get("properties", {})
        if "findings" in props:
            n = 1 + (_stable_hash(prompt) % 2)
            sev = ["high", "medium", "low"]
            value = {"findings": [
                {"title": f"{label or 'audit'} #{i + 1}",
                 "severity": sev[_stable_hash(prompt + str(i)) % 3]}
                for i in range(n)
            ]}
        elif "isReal" in props:
            real = _stable_hash(prompt) % 4 != 0
            value = {"isReal": real,
                     "reason": "reproduced" if real else "could not reproduce"}
        else:
            value = _fill_schema(schema, prompt)
        return RunnerOutput(value, self._tokens(prompt, value))

    @staticmethod
    def _tokens(prompt, result):
        return len(prompt) // 4 + len(json.dumps(result, default=str)) // 4


def _response_text(response) -> str:
    # 【s16 新增】把 SDK 响应里所有 text block 拼成一段(与 s15 的
    # extract_text 思路一致,但这里要的是"整段可 JSON 解析的文本")。
    return "\n".join(
        str(getattr(block, "text", ""))
        for block in getattr(response, "content", [])
        if getattr(block, "type", None) == "text"
    ).strip()


def _parse_runner_json(text: str) -> object:
    # 【s16 新增】容错 JSON 解析:先剥 ``` 代码围栏,再用 raw_decode 从第一个
    # "{" 开始试解析(应对"解释一句再给 JSON"的输出)。
    # 坑:全部候选都失败才抛 WorkflowInputError,而 AnthropicAgentRunner
    # 会把这个异常转成"返回原始文本",交给 ExecutionState 的 schema 校验去触发
    # 那唯一一次重试 —— 两层容错是刻意设计的,别在这里改成直接抛。
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        lines = lines[1:] if lines else lines
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        for position, character in enumerate(stripped):
            if character != "{":
                continue
            try:
                value, _ = decoder.raw_decode(stripped[position:])
            except json.JSONDecodeError:
                continue
            return value
        raise WorkflowInputError("workflow agent returned invalid JSON")


class AnthropicAgentRunner:
    """Run workflow agents through the same API client as the host."""

    # 【s16 新增】真实 runner:每次 run() 就是一次 messages.create,
    # system 里塞 WORKFLOW_AGENT_ENVIRONMENT,有 schema 时把 schema 附在
    # prompt 后面要求"只返回一个 JSON 对象"。
    # 关键点:client / model 不在本文件创建,而是 install_workflow_tool
    # 从 s15 宿主那里取(host.client / host.MODEL),保证与宿主同一套配置。

    def __init__(self, client, model):
        self.client = client
        self.model = model

    def run(self, prompt, schema=None, label=None):
        request = prompt
        if schema is not None:
            request += (
                "\n\nReturn only one JSON object matching this schema:\n"
                + json.dumps(schema, ensure_ascii=True, sort_keys=True)
            )
        response = self.client.messages.create(
            model=self.model,
            system=(
                "You are a focused workflow agent. Complete only the supplied step. "
                + f"{WORKFLOW_AGENT_ENVIRONMENT} "
                + "Do not claim access to files or results not included in the prompt."
            ),
            messages=[{"role": "user", "content": request}],
            max_tokens=2000,
        )
        text = _response_text(response)
        if schema is None:
            value = text
        else:
            try:
                value = _parse_runner_json(text)
            except WorkflowInputError:
                # Let ExecutionState's schema check trigger its single retry.
                value = text
        usage = getattr(response, "usage", None)
        tokens = int(getattr(usage, "input_tokens", 0) or 0) + int(
            getattr(usage, "output_tokens", 0) or 0
        )
        return RunnerOutput(value, tokens)


RUNNER_FACTORY = MockAgentRunner

# 【s16 新增】模块级"当前用哪个 runner"的开关:默认跑 mock,CLI 启动时被
# install_workflow_tool 改写成 lambda: AnthropicAgentRunner(host.client, host.MODEL)。
# 坑:它是全局可变状态,同一进程里 demo 与 CLI 混用会互相覆盖。


# -- Journal --
class WorkflowJournal:
    """Append-only <runId>.journal.jsonl. On resume, agent() calls whose
    semantic key is already present are replayed from cache instead of re-run."""

    # 【s16 新增】本章的"续跑"底座:
    #   - 正常 run:以 "w" 模式打开(截断),每次 record 立刻 flush + fsync 级别落地
    #   - resume:逐行读旧日志建 cache,再以 "a" 模式追加
    # 记录格式只有 {"key", "value"} 两个字段,读到脏行/缺字段就报
    # "invalid resume journal record at line N",宁可失败也不半信半疑地续跑。

    def __init__(self, run_id, resume, store=None):
        store = STORE if store is None else store
        store.mkdir(parents=True, exist_ok=True)
        self.path = store / f"{run_id}.journal.jsonl"
        self.resume = resume
        self.cache = {}
        if resume:
            if not self.path.exists():
                raise WorkflowInputError(f"resume journal not found for {run_id}")
            for line_number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
                try:
                    rec = json.loads(line)
                    if (
                        not isinstance(rec, dict)
                        or not isinstance(rec.get("key"), str)
                        or "value" not in rec
                    ):
                        raise ValueError("expected key/value record")
                except (json.JSONDecodeError, ValueError) as exc:
                    raise WorkflowInputError(
                        f"invalid resume journal record at line {line_number}"
                    ) from exc
                self.cache[rec["key"]] = rec["value"]
            self._f = self.path.open("a", encoding="utf-8")
        else:
            self._f = self.path.open("w", encoding="utf-8")             # fresh run truncates

    def key(self, kind, label, prompt, schema):
        # Deterministic semantic key, independent of concurrency order, so a
        # parallel/pipeline call gets the same key on resume.

        # 【s16 新增】key 只用"语义输入"算,不含序号/时间/线程:
        # kind|label|prompt|schema(排序后的 JSON)。所以并行分支谁先跑完、
        # pipeline 交错到什么程度,都不影响 resume 命中。
        # 坑:改 prompt 一个字、改 label、改 schema 都会换 key => 该步重跑,
        # 这是刻意行为(内容变了就该重算)。
        basis = f"{kind}|{label}|{prompt}|{json.dumps(schema, sort_keys=True)}"
        return f"{kind}-{_stable_hash(basis) % 10**10:010d}"

    def cached(self, key):
        return self.cache.get(key, MISS)

    def record(self, key, value):
        self._f.write(json.dumps({"key": key, "value": value}) + "\n")
        self._f.flush()
        self.cache[key] = value

    def close(self):
        self._f.close()


# -- Token Budget --
class Budget:
    """budget.total / spent() / remaining(). Once spent reaches total, agent()
    calls raise instead of silently overspending."""

    # 【s16 新增】与 s15 的 CONTEXT_LIMIT(防止上下文爆炸、靠压缩解决)不同,
    # 这是"钱"的预算:total 为 None 表示不限;add() 一旦超限直接抛错,
    # 所以 agent() 里既要先查 remaining() <= 0 提前拦,也要靠 add 兜底。

    def __init__(self, total=None):
        self.total = total
        self._spent = 0

    def add(self, n):
        if self.total is not None and self._spent + n > self.total:
            raise WorkflowInputError(
                f"token budget exceeded ({self._spent + n} > {self.total})"
            )
        self._spent += n

    def spent(self):
        return self._spent

    def remaining(self):
        return float("inf") if self.total is None else max(0, self.total - self._spent)


# -- Workflow Task Lifecycle --
class LocalWorkflowTask:
    """Hold workflow status, usage, and progress events."""

    # 【s16 新增】工作流自己的"任务对象",但刻意做得比 s15 的 Task 轻:
    # 只有 status / usage / progress,没有 blockedBy、没有 owner、不落 .tasks/。
    # 原因:它不需要被别的 agent 认领,只是本次 run 的进度面板
    # (最后由 serialize_task 序列化进 <runId>.json 快照)。

    def __init__(self, task_id, run_id, meta):
        self.task_id = task_id
        self.run_id = run_id
        self.meta = meta
        self.status = "running"
        self.usage = {"agents": 0, "tokens": 0}
        self.progress = []

    def event(self, name, **data):
        line = " ".join(f"{k}={v}" for k, v in data.items())
        print(f"  event      {name:<18} {line}")

    def progress_event(self, ptype, **data):
        self.progress.append({"type": ptype, **data})
        line = " ".join(f"{k}={v}" for k, v in data.items())
        print(f"  progress   {ptype:<16} {line}")


# -- Workflow Primitives --
class ExecutionLimits:
    """Shared run-wide limits, including nested workflows."""

    # 【s16 新增】注意这个名字里的 "limits" 有两层:
    #   agents     全 run 共享的调用计数器(嵌套子工作流也共用,所以能真正
    #              兜住"递归套娃炸掉"的情况)
    #   semaphore  CONCURRENCY=8 的并发闸门,跨 parallel/pipeline 生效
    # 关键设计:子工作流不新建 limits,而是把父的传下去(见 workflow())。
    def __init__(self):
        self.agents = 0
        self.semaphore = asyncio.Semaphore(CONCURRENCY)

    def claim_agent(self):
        self.agents += 1
        if self.agents > AGENT_CAP:
            raise WorkflowInputError(f"agent() cap reached ({AGENT_CAP})")


class ExecutionState:
    """Injected into the workflow script with the orchestration primitives."""

    # 【s16 新增】这就是脚本里那个 ctx:把 journal / runner / budget / args
    # 四个依赖"注入"给工作流脚本,脚本因此不碰全局变量,可测试、可 resume。
    # 对照 s15:宿主是"模型 + 工具 + 消息历史"驱动的 agent_loop;
    # 这里是"代码驱动"的确定性编排,模型只在每个叶子 agent() 里出现一次。

    def __init__(self, task, journal, runner, budget, args, depth=0, limits=None):
        self.task = task
        self.journal = journal
        self.runner = runner
        self.budget = budget
        self.args = args
        self._depth = depth
        self._phase = None
        self._phases_seen = set()
        self._limits = limits or ExecutionLimits()

    def phase(self, title):
        """Start a phase; subsequent agent()s group under it. Upsert: emitting the
        same phase again (e.g. from each pipeline item) does not re-announce it."""

        # 【s16 新增】阶段只是"打标签":设置 self._phase,后续 agent() 未显式
        # 传 phase 时用它归类进度。_phases_seen 做幂等,pipeline 里每个 item
        # 都调 ctx.phase("Verify") 也只播报一次。
        self._phase = title
        if title not in self._phases_seen:
            self._phases_seen.add(title)
            self.task.progress_event("workflow_phase", title=title)

    def log(self, message):
        """Emit a workflow_log progress line."""
        self.task.progress_event("workflow_log", message=message)

    async def agent(self, prompt, schema=None, label=None, phase=None):
        """Spawn one subagent. With a schema, force StructuredOutput + validate
        (retry once). On resume, a cached key short-circuits the run."""

        # 【s16 新增】整个运行时的核心一步,顺序非常重要:
        #   1. claim_agent() 计数 -> 超 AGENT_CAP 立刻失败
        #   2. 预算预检 -> remaining() <= 0 直接抛,不白跑
        #   3. 算 key + 查 journal -> 命中则校验后直接返回(status="cached")
        #   4. 信号量内 asyncio.to_thread(runner.run) -> 同步 SDK 调用塞进线程池,
        #      避免阻塞事件循环(这是"并发 8 路"能真并发的原因)
        #   5. 有 schema 就校验,失败带 "\n\nReturn valid JSON." 重试一次,
        #      两次都不过才抛错
        # 坑:重试的 token 也计入 budget,但 key 不变,所以 resume 命中缓存时
        # 拿到的只是最终值,不知道当时重试过。
        label = label or (prompt[:24] + "...")
        self._limits.claim_agent()
        if self.budget.remaining() <= 0:
            raise WorkflowInputError("token budget exceeded")

        key = self.journal.key("agent", label, prompt, schema)
        cached = self.journal.cached(key)
        if cached is not MISS:
            if schema is not None:
                ok, err = SimpleJsonSchema(schema).validate(cached)
                if not ok:
                    raise WorkflowInputError(
                        f"cached agent output failed schema validation: {err}"
                    )
            self.task.progress_event("workflow_agent", label=label,
                                     phase=phase or self._phase, status="cached")
            return cached

        async with self._limits.semaphore:
            run = await asyncio.to_thread(
                self.runner.run, prompt, schema, label
            )
            result = run.value
            tokens = run.tokens

        if schema is not None:
            ok, err = SimpleJsonSchema(schema).validate(result)
            if not ok:
                retry = await asyncio.to_thread(
                    self.runner.run,
                    prompt + "\n\nReturn valid JSON.",
                    schema,
                    label,
                )
                result = retry.value
                tokens += retry.tokens
                ok, err = SimpleJsonSchema(schema).validate(result)
                if not ok:
                    raise WorkflowInputError(f"agent({{schema}}) invalid output: {err}")

        self.budget.add(tokens)
        self.task.usage["agents"] += 1
        self.task.usage["tokens"] += tokens
        self.journal.record(key, result)
        self.task.progress_event("workflow_agent", label=label,
                                 phase=phase or self._phase, status="done")
        return result

    async def parallel(self, thunks):
        """BARRIER: run all thunks concurrently and fail if any thunk fails."""
        # Keep the journal open until every started branch has settled.

        # 【s16 新增】屏障式并发:thunks 全是无参协程工厂(gather 时要现调),
        # return_exceptions=True 保证"有分支炸了也要等其他分支收尾"再统一抛,
        # 否则 gather 立即抛错会让 journal 提前关闭、后台线程写已关闭文件。
        # 注意抛出的是 BaseException(含 CancelledError),不只是 Exception。
        results = await asyncio.gather(
            *[thunk() for thunk in thunks], return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results

    async def pipeline(self, items, *stages):
        """Per-item staged flow, NO barrier between stages: item A can be in
        stage 3 while item B is still in stage 1. Each stage gets
        (prev_result, original_item, index). A throwing stage fails the workflow."""

        # 【s16 新增】这是 s16 相对 s15 在"编排效率"上的关键一文:
        # parallel 是屏障(全等最慢的),pipeline 是逐项流水(谁快谁先走下一步),
        # 4 个维度 × 2 阶段用 pipeline 能把总耗时压到接近单条链路。
        # 约定:每个 stage 签名 (prev, original_item, index),用
        # lambda it=it, i=i: ... 绑定循环变量,否则闭包会全部捕获最后一个值。
        async def run_item(item, idx):
            value = item
            for stage in stages:
                value = await stage(value, item, idx)
            return value
        return await self.parallel([
            lambda it=it, i=i: run_item(it, i) for i, it in enumerate(items)
        ])

    async def workflow(self, name, args=None):
        """Run a saved workflow inline as a child (one level), sharing this run's
        journal + budget + agent counter."""

        # 【s16 新增】嵌套只允许一层,超了直接抛 —— 防脚本互相调用成环/递归爆炸。
        # 子状态共享 task(进度打在同一份面板)、journal(同一份日志)、
        # budget、limits;只有 depth 加一。
        # 坑:因为共享 journal 且 key 里不含工作流名,两个不同子工作流
        # 若 label/prompt/schema 完全相同,会命中同一缓存条目(幂等,但也可能不合预期)。
        if self._depth >= 1:
            raise WorkflowInputError("workflow() nesting is one level only")
        if name not in WORKFLOWS:
            raise WorkflowInputError(f"unknown workflow '{name}'")
        meta, fn = WORKFLOWS[name]
        child = ExecutionState(self.task, self.journal, self.runner, self.budget,
                               args or {}, depth=self._depth + 1,
                               limits=self._limits)
        return await fn(child, args or {})


# -- Workflow Tool --
class WorkflowTool:
    """The Workflow tool. .call() validates meta, runs the permission check,
    creates runId/taskId, registers a LocalWorkflowTask, and emits lifecycle
    events while executing the script. It returns the result and task state and
    supports resume."""

    # 【s16 新增】把"跑一次工作流"包装成一个完整的工具调用语义:
    # 校验 -> 权限 -> 定 runId(新跑要抢名 / 续跑要校验) -> 上锁 ->
    # 发 async_launched / task_started 事件 -> 执行脚本 -> 落快照 -> 发
    # task_notification。这与 s15 里 create_task/claim_task 那套"任务生命周期"
    # 是同一思路,但这里一次调用就覆盖整轮 run,不需要认领。

    async def call(self, meta, script_fn, args=None, resume_from_run_id=None):
        validate_meta(meta)
        check_permission(meta)
        resuming = resume_from_run_id is not None
        if resuming:
            run_id = validate_run_id(resume_from_run_id)
        else:
            run_id = reserve_run_id(meta)
        with workflow_run_lock(run_id):
            return await self._call_locked(
                meta, script_fn, args, run_id, resuming
            )

    async def _call_locked(self, meta, script_fn, args, run_id, resuming):
        # 【s16 新增】resume 的三重一致本校验(缺一不可):
        #   1. runId 必须合法且快照存在(否则不是本机的 run)
        #   2. 快照里的 workflowName 必须等于本次 meta.name(防止拿 A 的名字续 B)
        #   3. args 必须与原始 run 完全相等(防止改参数续跑导致缓存语义错乱)
        # 之后才用 resume=True 打开 journal 建缓存。
        if resuming:
            snapshot = _read_snapshot(run_id)
            if snapshot.get("workflowName") != meta["name"]:
                raise WorkflowInputError("resume runId does not match workflow meta")
            saved_args = snapshot.get("args", {})
            if args is None:
                args = saved_args
            elif args != saved_args:
                raise WorkflowInputError("resume args do not match the original run")
            journal = WorkflowJournal(run_id, resume=True)
        else:
            args = args or {}
            journal = WorkflowJournal(run_id, resume=False)
        task_id = create_task_id(run_id)

        task = LocalWorkflowTask(task_id, run_id, meta)
        # Record the launch envelope before workflow execution starts.
        launched = {"status": "async_launched", "taskId": task_id,
                    "taskType": "local_workflow", "runId": run_id,
                    "workflowName": meta["name"]}
        task.event("async_launched", runId=run_id, taskId=task_id)
        task.event("task_started", workflow=meta["name"],
                   phases=",".join(meta.get("phases", [])) or "-",
                   resume=resuming)
        _write_json(STORE / f"{run_id}.json", {
            "runId": run_id,
            "workflowName": meta["name"],
            "args": args,
            "task": serialize_task(task),
        })

        try:
            # 【s16 新增】这里才真正实例化 runner(用 RUNNER_FACTORY),
            # budget 从 args["budget"] 读(None 表示不限)。
            # 坑:脚本里任何异常都被下面 except Exception 吃掉变成
            # {"error": str(e)},task 置 failed —— 调用方拿不到 traceback,
            # 教学项目这样处理是为了"一次 run 总能产出结果文件"。
            ctx = ExecutionState(
                task, journal, RUNNER_FACTORY(), Budget(args.get("budget")), args
            )
            result = await script_fn(ctx, args)
            task.status = "completed"
        except Exception as e:                          # failed / stopped close the loop too
            task.status = "failed"
            result = {"error": str(e)}
        finally:
            journal.close()

        _write_json(STORE / f"{run_id}.output.json", result)
        _write_json(STORE / f"{run_id}.json", {
            "runId": run_id,
            "workflowName": meta["name"],
            "args": args,
            "task": serialize_task(task),
        })
        _save_last_run(run_id)
        task.event("task_notification", status=task.status,
                   agents=task.usage["agents"], tokens=task.usage["tokens"],
                   outputFile=f".runtime/{run_id}.output.json")
        return {"launched": launched, "result": result, "task": task}


def _write_json(path, value):
    # 【s16 新增】原子写:先写 <name>.tmp 再 os.replace(同盘 rename 是原子的)。
    # 防的是"进程在写快照时被杀 -> 留下半个 JSON -> resume 直接崩"。
    # 对照 s15 的 save_task:那边靠 fcntl 文件锁串行化写入,这里靠临时文件。
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, default=str), encoding="utf-8")
    os.replace(temporary, path)


def _read_snapshot(run_id):
    # 【s16 新增】读回 <runId>.json:不存在、JSON 坏、顶层不是 dict 都统一报
    # WorkflowInputError。resume 的第一步依赖它。
    path = STORE / f"{run_id}.json"
    if not path.exists():
        raise WorkflowInputError(f"resume snapshot not found for {run_id}")
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WorkflowInputError(f"invalid resume snapshot for {run_id}") from exc
    if not isinstance(snapshot, dict):
        raise WorkflowInputError(f"invalid resume snapshot for {run_id}")
    return snapshot


def _save_last_run(run_id):
    # 【s16 新增】把最近一次 runId 记在 .runtime/last_run.txt,
    # 让 CLI 的 `resume` 子命令不用手抄 runId。
    (STORE / "last_run.txt").write_text(run_id, encoding="utf-8")


def _read_last_run():
    p = STORE / "last_run.txt"
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


# -- Sample Workflow --
# 【s16 新增】示例工作流"多维度审查 + 逐条对抗校验"。
# 两个 schema 既是"给子 agent 的输出契约",也是 MockAgentRunner 的分布依据。
FINDINGS_SCHEMA = {
    "type": "object", "required": ["findings"],
    "properties": {"findings": {"type": "array", "items": {
        "type": "object", "required": ["title", "severity"],
        "properties": {
            "title": {"type": "string"},
            "severity": {
                "type": "string", "enum": ["high", "medium", "low"]
            },
        }}}},
}
VERDICT_SCHEMA = {
    "type": "object", "required": ["isReal", "reason"],
    "properties": {"isReal": {"type": "boolean"}, "reason": {"type": "string"}},
}

SAMPLE_META = {
    # 【s16 新增】工作流元数据三件套:name(注册表键 + 进文件名 + 工具 enum)、
    # description(会被拼进 Workflow 工具描述,模型据此选择)、phases(仅展示)。
    "name": "review-changes",
    "description": "Review changed files across dimensions, verify each finding",
    "phases": ["Review", "Verify"],
}

DIMENSIONS = ["correctness", "security", "performance", "style"]
DEMO_CHANGES = (
    "def load_user(user_id):\n"
    "    query = f\"SELECT * FROM users WHERE id = {user_id}\"\n"
    "    return db.execute(query).fetchone()\n"
)


async def sample_workflow(ctx, args):
    """pipeline over review dimensions (audit -> verify-each), then keep only the
    findings a verifier confirms. The plan is code, not a chat turn."""

    # 【s16 新增】示例脚本 = 本章的"教科书用法":
    #   pipeline(4 个维度) -> 每个维度 audit 一次 -> 该维度的每条 finding
    #   再并行开一个"对抗校验"agent -> 只保留 isReal 的。
    # 注意 verify 里 ctx.parallel 是"每条 finding 一个 agent",fan-out 层级
    # 由数据驱动;总并发仍受 ExecutionLimits.semaphore 约束。
    ctx.phase("Review")
    changes = args.get("changes", "")
    if not isinstance(changes, str):
        raise WorkflowInputError("args.changes must be a string")
    review_input = changes.strip() or "No change context was supplied."

    async def audit(_value, dimension, _idx):
        out = await ctx.agent(
            f"Review this change context for {dimension} issues. "
            "Report only issues supported by the supplied text.\n\n"
            f"{review_input}",
            schema=FINDINGS_SCHEMA, label=f"audit:{dimension}", phase="Review")
        return {"dimension": dimension, "findings": out["findings"]}

    async def verify(audited, dimension, _idx):
        ctx.phase("Verify")
        # Each finding is verified by its own adversarial subagent, concurrently.
        verdicts = await ctx.parallel([
            (lambda f=f: ctx.agent(
                f"Adversarially verify this {dimension} finding against the "
                "supplied change context.\n\n"
                f"Change context:\n{review_input}\n\n"
                f"Finding:\n{json.dumps(f, ensure_ascii=True)}",
                schema=VERDICT_SCHEMA, label=f"verify:{dimension}:{f['title']}", phase="Verify"))
            for f in audited["findings"]])
        confirmed = [f for f, v in zip(audited["findings"], verdicts)
                     if v and v.get("isReal")]
        return {"dimension": dimension, "confirmed": confirmed}

    results = await ctx.pipeline(DIMENSIONS, audit, verify)
    confirmed = [{"dimension": r["dimension"], **f}
                 for r in results if r for f in r["confirmed"]]
    confirmed.sort(key=lambda f: {"high": 0, "medium": 1, "low": 2}.get(f["severity"], 3))
    ctx.log(f"confirmed {len(confirmed)} real finding(s)")
    return {"confirmed": confirmed}


# Saved workflow registry
# 【s16 新增】注册表 name -> (meta, script_fn)。模型永远只能按 name 调用,
# 真正的代码从这张表里取(run_workflow 的注释也强调 "trusted code from
# the host registry")—— 这是本章的安全边界:不让模型提交/执行任意脚本。
WORKFLOWS = {SAMPLE_META["name"]: (SAMPLE_META, sample_workflow)}

# 【s16 新增】Workflow 工具的 schema:name 用 enum 锁死为注册表里的名字,
# args 是自由 object,resume_from_run_id 可选(传了就续跑)。
# 这是 s15 工具池之外唯一新增的工具。
WORKFLOW_TOOL = {
    "name": "Workflow",
    "description": (
        "Run a saved workflow by name. Pass input in args. Available workflows:\n"
        + "\n".join(
            f"{name}: {meta['description']}" for name, (meta, _) in WORKFLOWS.items()
        )
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "enum": list(WORKFLOWS)},
            "args": {"type": "object"},
            "resume_from_run_id": {"type": "string"},
        },
        "required": ["name"],
        "additionalProperties": False,
    },
}


def serialize_task(task):
    # 【s16 新增】把 LocalWorkflowTask 拍平成可 JSON 的 dict,写进快照文件
    # 也作为工具返回值的一部分回给模型。
    # 对照 s15 的 Task 序列化:那边还有 owner/blockedBy/worktree 等编排字段,
    # 这里只有 status/usage/progress(progress 是完整事件列表,可能很长)。
    return {
        "taskId": task.task_id,
        "taskType": "local_workflow",
        "runId": task.run_id,
        "workflowName": task.meta["name"],
        "status": task.status,
        "usage": dict(task.usage),
        "progress": list(task.progress),
    }


async def run_workflow(name, args=None, resume_from_run_id=None):
    """Model-facing adapter: resolve trusted code from the host registry."""

    # 【s16 新增】模型唯一入口:只接受"名字 + 参数",脚本本体从 WORKFLOWS 取。
    # 三处类型校验都在最外层做,后面的 WorkflowTool 才能假定输入干净。
    if not isinstance(name, str):
        raise WorkflowInputError("workflow name must be a string")
    if name not in WORKFLOWS:
        raise WorkflowInputError(f"unknown workflow '{name}'")
    if args is not None and not isinstance(args, dict):
        raise WorkflowInputError("workflow args must be an object")
    meta, script_fn = WORKFLOWS[name]
    out = await WorkflowTool().call(
        meta,
        script_fn,
        args=args,
        resume_from_run_id=resume_from_run_id,
    )
    return {
        "launched": out["launched"],
        "result": out["result"],
        "task": serialize_task(out["task"]),
    }


WORKFLOW_HANDLERS = {"Workflow": run_workflow}
# 【s16 新增】显式声明"其余工具都来自 s15" —— 本章不再重复抄一遍 bash/read/
# write/edit/glob 与任务、团队、cron、MCP 等几十个工具的定义。
INHERITS_TOOLS_FROM = "s15"


def run_workflow_sync(**tool_input):
    """Bridge the synchronous host dispatcher to the async workflow runtime."""

    # 【s16 新增】适配器:s15 的工具分发是同步的(execute_tool 直接调 handler),
    # 而工作流运行时全是协程,所以这里 asyncio.run 起一个独立事件循环跑完,
    # 再把结果 JSON 序列化(默认 str)成 tool_result 字符串。
    # 坑:每次调用都新建事件循环,不能在里面复用宿主已跑的 asyncio 循环;
    # 且 WorkflowInputError 只转成 "Error: ..." 文本,其它异常会直接冒泡。
    try:
        return json.dumps(asyncio.run(run_workflow(**tool_input)), default=str)
    except WorkflowInputError as exc:
        return f"Error: {exc}"


def install_workflow_tool(host):
    """Extend the s15 host tool pool without changing its dispatch loop."""

    # 【s16 新增】本章最"取巧"的一处:不改 s15 一行代码,而是把宿主的
    # assemble_tool_pool 换成包装版(闭包保留原函数),在返回结果上追加
    # Workflow 工具与 handler。因为 s15 的 agent_loop 每轮都会调它,
    # 追加就自动生效。
    # 同时把 RUNNER_FACTORY 换成真实 runner(用宿主的 client / MODEL),
    # 保证工作流子 agent 与宿主用同一套 API 配置。
    # 幂等:_workflow_tool_installed 标记防止重复包装(否则每调一次多套一层)。
    global RUNNER_FACTORY
    RUNNER_FACTORY = lambda: AnthropicAgentRunner(host.client, host.MODEL)
    if getattr(host, "_workflow_tool_installed", False):
        return
    base_assemble = host.assemble_tool_pool

    def assemble_with_workflow():
        tools, handlers = base_assemble()
        if not any(tool.get("name") == "Workflow" for tool in tools):
            tools.append(WORKFLOW_TOOL)
        handlers["Workflow"] = run_workflow_sync
        return tools, handlers

    host.assemble_tool_pool = assemble_with_workflow
    host._workflow_tool_installed = True


def load_integrated_host():
    """Load s15 lazily so deterministic workflow tests need no API key."""

    # 【s16 新增】用 importlib 按文件路径加载 s15/code.py 得到宿主模块。
    # 为什么懒加载:s15 顶层就构造 Anthropic client、读 MODEL_ID,
    # 一 import 就要 .env 与网络配置;demo 模式下完全不碰它。
    # 坑:必须手动塞进 sys.modules(spec.name),否则 s15 内部若有
    # dataclass / 相对导入相关逻辑会失败;模块名固定为 "integrated_host"。
    path = Path(__file__).resolve().parents[1] / "s15_integrated_harness" / "code.py"
    spec = importlib.util.spec_from_file_location("integrated_host", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load integrated host from {path}")
    host = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = host
    spec.loader.exec_module(host)
    return host


# -- CLI --
async def run_demo(argv):
    # 【s16 新增】离线演示入口:`demo` 跑一次,`resume` 接着上次的 runId 续跑。
    # 全程用 MockAgentRunner,不需要 API key —— 第二次跑时所有 agent() 都会
    # 从 journal 命中缓存,输出同样的结果但 agents 计数为 0,这就是 resume 的可见证据。
    resume_id = None
    if argv and argv[0] == "resume":
        resume_id = _read_last_run()
        if not resume_id:
            print("nothing to resume; run `python code.py demo` first.")
            return
        print(f"resuming {resume_id}; unchanged agent() calls use the journal cache\n")
    else:
        print("launching workflow `review-changes`\n")

    out = await WORKFLOW_HANDLERS["Workflow"](
        name="review-changes",
        args={"budget": None, "changes": DEMO_CHANGES},
        resume_from_run_id=resume_id,
    )

    print("\nresult:")
    for f in out["result"].get("confirmed", []):
        print(f"  [{f['severity']:<6}] {f['dimension']}: {f['title']}")
    task = out["task"]
    usage = task["usage"]
    print(f"\nstatus={task['status']}  agents={usage['agents']}  "
          f"tokens={usage['tokens']}  journal=.runtime/{task['runId']}.journal.jsonl")


PROMPT = "\033[36ms16 >> \033[0m"
# \001/\002 tell Readline the ANSI escapes have zero display width.
READLINE_PROMPT = "\001\033[36m\002s16 >> \001\033[0m\002"


def run_cli():
    """Run the cumulative s15 host with Workflow added to its tool pool."""

    # 【s16 新增】交互入口。注意这里的"主循环"其实是 s15 __main__ 那段代码
    # 的搬家 + 加 host. 前缀(console/agent_lock/trigger_hooks/agent_loop/
    # update_context/print_turn_assistants 全部来自宿主):
    #   - 额外多两步:install_workflow_tool(host) 注入工具,
    #     host.CONSOLE.set_prompt / host.CLI_ACTIVE = True 让宿主的终端输出
    #     与 readline 提示符切到 s16 风格
    #   - 后台线程仍跑宿主的 async_event_loop(cron / 团队事件 / 后台任务)
    # 坑:host.CLI_ACTIVE 是模块级全局,置 True 后宿主的等待式输入才生效。
    host = load_integrated_host()
    install_workflow_tool(host)
    host.CONSOLE.set_prompt(PROMPT, READLINE_PROMPT)
    host.CLI_ACTIVE = True
    host.start_runtime_services()
    print("s16: workflow runtime")
    print("Enter a question, press Enter to send. Type q to quit.\n")
    history = []
    context = host.update_context({}, history)
    session_state = {"active_user_request": "(no active user request)"}
    threading.Thread(
        target=host.async_event_loop,
        args=(history, context, session_state),
        daemon=True,
    ).start()
    while True:
        try:
            query = host.CONSOLE.ask()
        except (EOFError, KeyboardInterrupt):
            break
        if not query.strip():
            continue
        if query.strip().lower() in ("q", "exit"):
            break
        with host.agent_lock:
            host.trigger_hooks("UserPromptSubmit", query)
            turn_start = len(history)
            session_state["active_user_request"] = query
            history.append({"role": "user", "content": query})
            host.agent_loop(history, context, query)
            context = host.update_context(context, history)
            host.print_turn_assistants(history, turn_start)
        print()


if __name__ == "__main__":
    # 【s16 新增】两条入口并存:s16 demo / s16 resume 走离线工作流演示,
    # 其它(无参数)走加载 s15 宿主的交互 CLI。
    # s15 的 __main__ 只有后者。
    if sys.argv[1:] and sys.argv[1] in {"demo", "resume"}:
        asyncio.run(run_demo(sys.argv[1:]))
    else:
        run_cli()
