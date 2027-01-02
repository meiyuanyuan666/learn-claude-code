#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
github_agent/feishu_bot.py -- 飞书 ↔ github-agent 适配器（长连接 WebSocket，无需公网 IP）。

   飞书群消息 -> 长连接 -> 本适配器 -> agent_loop(git_*/gh_*) -> 卡片回帖
                                      └-> 写/危险操作 -> 交互卡片「允许/拒绝」-> 等回调

用法:
    pip install lark-oapi                       # 唯一新增依赖(其余见 requirements.txt)
    python -m github_agent.feishu_bot            # 启动(读 .env 里的 FEISHU_APP_ID/SECRET)
    python -m github_agent.feishu_bot --check    # 离线自检:配置/卡片/权限层,不联网
    python -m github_agent.feishu_bot --auto-approve   # 全放行,仅限完全信任的环境

飞书侧配置(开放平台):
    1. 创建企业自建应用 -> 添加「机器人」能力
    2. 权限: im:message, im:message:send_as_bot
    3. 事件与回调 -> 订阅方式选「长连接」, 添加事件 im.message.receive_v1
       (卡片按钮回调 card.action.trigger 走同一通道, 无需额外配置)
    4. 创建版本并发布 -> 把机器人拉进群

环境变量(.env):
    FEISHU_APP_ID / FEISHU_APP_SECRET     必填,飞书自建应用凭证
    FEISHU_ALLOWED_CHATS                 可选,逗号分隔的 chat_id 白名单;留空=不限制
    FEISHU_WORKSPACE_ROOT                可选,每个群的工作区根目录(default ./feishu_workspaces)
    FEISHU_APPROVAL_TIMEOUT              可选,授权卡片等待秒数(default 300)
    FEISHU_AUTO_APPROVE                  可选,=1 时跳过所有审批(等价 --auto-approve)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from github_agent import agent as A
    from github_agent import code as C
else:
    from . import agent as A
    from . import code as C

LARK_IMPORT_ERROR: str = ""
try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import (
        CreateMessageRequest,
        CreateMessageRequestBody,
        PatchMessageRequest,
        PatchMessageRequestBody,
    )
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        CallBackCard,
        CallBackToast,
        P2CardActionTrigger,
        P2CardActionTriggerResponse,
    )
except Exception as e:  # noqa: BLE001  # pragma: no cover
    lark = None  # type: ignore
    LARK_IMPORT_ERROR = f"{type(e).__name__}: {e}"

HELP = """可用命令:
  /status   查看工作区、模型、工具数、授权状态
  /trust    查看本群授权状态; /trust on 写操作全放行; /trust off 恢复确认
  /reset    清空本群对话历史
  /help     显示本帮助
其余内容都作为任务交给 github-agent。写操作会发授权卡片,点「允许」才执行;
选「本群免问此工具」或「本群写操作全放行」后,后续消息不再重复弹卡。"""

MAX_CARD_CHARS = 9000


# --------------------------------------------------------------------------
# 卡片构造(飞书卡片 JSON 2.0)
# --------------------------------------------------------------------------
def _clip(text: str, limit: int = MAX_CARD_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n… (已截断, 共 {len(text)} 字符;完整结果见服务端日志)"


def _card(title: str, template: str, elements: list[dict]) -> dict:
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": _clip(title, 200)}, "template": template},
        "body": {"elements": elements},
    }


def progress_card(task: str) -> dict:
    return _card(
        "github-agent · 处理中",
        "blue",
        [
            {"tag": "markdown", "content": f"**任务**\n{_clip(task, 1200)}"},
            {"tag": "markdown", "content": "<font color='grey'>正在调用工具, 写操作会单独发授权卡片…</font>"},
        ],
    )


def result_card(answer: str, model: str, elapsed: float, tool_hint: str = "") -> dict:
    body = [{"tag": "markdown", "content": _clip(answer) or "(没有返回文本)"}]
    if tool_hint:
        body.append({"tag": "markdown", "content": f"<font color='grey'>{tool_hint}</font>"})
    body.append({"tag": "markdown", "content": f"<font color='grey'>{model} · {elapsed:.1f}s</font>"})
    return _card("github-agent · 完成", "green", body)


def error_card(title: str, detail: str) -> dict:
    return _card(title, "red", [{"tag": "markdown", "content": _clip(detail)}])


def _button(text: str, kind: str, value: dict) -> dict:
    return {"tag": "button", "text": {"tag": "plain_text", "content": text}, "type": kind, "value": value}


def approval_card(req: str, name: str, kw: dict, level: str) -> dict:
    preview = json.dumps(
        {k: (v[:200] + "…" if isinstance(v, str) and len(v) > 200 else v) for k, v in kw.items()},
        ensure_ascii=False,
        indent=2,
    )
    tag = "DANGER" if level == "danger" else "WRITE"

    def val(act: str) -> dict:
        return {"req": req, "act": act, "tool": name, "level": level}

    elements = [
        {
            "tag": "markdown",
            "content": f"**{name}**  `{tag}`\n```json\n{_clip(preview, 2000)}\n```",
        },
        {
            "tag": "column_set",
            "horizontal_spacing": "default",
            "columns": [
                {"tag": "column", "width": "auto",
                 "elements": [_button("允许本次", "primary", val("once"))]},
                {"tag": "column", "width": "auto",
                 "elements": [_button("拒绝", "danger", val("deny"))]},
            ],
        },
        {
            "tag": "column_set",
            "horizontal_spacing": "default",
            "columns": [
                {"tag": "column", "width": "auto",
                 "elements": [_button("本群免问此工具", "default", val("session"))]},
                {"tag": "column", "width": "auto",
                 "elements": [_button("本群写操作全放行", "default", val("trust"))]},
            ],
        },
        {"tag": "markdown",
         "content": "<font color='grey'>本群免问=该工具在本群不再弹卡;全放行=所有写操作不再弹卡;"
                    "危险操作(reset --hard / force push / 删仓库)仍会每次确认。</font>"},
    ]
    return _card(f"需要授权 · {tag}", "orange" if tag == "WRITE" else "red", elements)


def approval_done_card(name: str, level: str, act: str) -> dict:
    mapping = {
        "once": ("已授权（本次）", "green"),
        "session": ("已授权（本群此工具免问）", "green"),
        "trust": ("已授权（本群写操作免问）", "green"),
        "deny": ("已拒绝", "red"),
        "timeout": ("等待超时，按拒绝处理", "red"),
    }
    label, template = mapping.get(act, ("已处理", "grey"))
    return _card(
        f"{name} · {label}",
        template,
        [{"tag": "markdown", "content": f"级别 `{level.upper()}` · 结果 **{label}**"}],
    )


def text_card(text: str) -> dict:
    return _card("github-agent", "blue", [{"tag": "markdown", "content": _clip(text, 4000)}])


# --------------------------------------------------------------------------
# 授权请求登记表:agent 线程在此阻塞, 卡片回调线程负责唤醒
# --------------------------------------------------------------------------
class Approvals:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def open(self, chat_id: str, name: str) -> tuple[str, threading.Event]:
        req = uuid.uuid4().hex[:10]
        ev = threading.Event()
        with self._lock:
            self._items[req] = {"event": ev, "act": None, "chat": chat_id, "tool": name}
        return req, ev

    def attach_message(self, req: str, message_id: str | None) -> None:
        with self._lock:
            if req in self._items:
                self._items[req]["message_id"] = message_id

    def resolve(self, req: str, act: str) -> bool:
        with self._lock:
            item = self._items.get(req)
        if not item or item["event"].is_set():
            return False
        item["act"] = act
        item["event"].set()
        return True

    def outcome(self, req: str) -> tuple[str, str | None]:
        with self._lock:
            item = self._items.get(req) or {}
        return item.get("act") or "timeout", item.get("message_id")

    def discard(self, req: str) -> None:
        with self._lock:
            self._items.pop(req, None)


class FeishuPermission(A.Permission):
    """把 agent 的三级权限映射到飞书交互卡片。

    read 直接放行; write 走卡片: 本次 / 该工具本群免问 / 本群写操作免问; danger 每次都问。
    批准结果持久化在 Bot 上(按 chat_id),所以同一条消息里的多个工具、以及后续消息都不再重复打扰。
    等待超时按拒绝处理,因此不会出现无人值守时静默执行。
    """

    def __init__(self, bot: "Bot", chat_id: str, auto_approve: bool = False) -> None:
        super().__init__(auto_approve=auto_approve, interactive=False)
        self.bot = bot
        self.chat_id = chat_id
        # 复用本群已获批的工具,而不是每次从空集开始
        self.session_ok = set(bot.tool_trust.get(chat_id, ()))

    def check(self, name: str, kw: dict) -> tuple[bool, str]:
        level = A.classify(name, kw)
        if level == "read" or self.auto_approve:
            return True, level
        if level != "danger" and self.chat_id in self.bot.chat_trust:
            return True, level
        if name in self.session_ok and level != "danger":
            return True, level
        return self.bot.ask_approval(self.chat_id, name, kw, level, self)


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, client=None, auto_approve: bool = False) -> None:
        self.client = client
        self.auto_approve = auto_approve
        self.sessions: dict[str, list[dict]] = {}
        self.approvals = Approvals()
        # 按群持久化的授权结果: tool_trust=某工具本群免问; chat_trust=本群写操作全免问
        self.tool_trust: dict[str, set[str]] = {}
        self.chat_trust: set[str] = set()
        # G.WORKDIR 是进程级全局,所以同一时刻只跑一个任务,避免两个群互相改工作区
        self.run_lock = threading.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self.workspace_root = Path(os.getenv("FEISHU_WORKSPACE_ROOT") or "./feishu_workspaces")
        self.allowed = {c.strip() for c in (os.getenv("FEISHU_ALLOWED_CHATS") or "").split(",") if c.strip()}
        try:
            self.approval_timeout = float(os.getenv("FEISHU_APPROVAL_TIMEOUT") or 300)
        except ValueError:
            self.approval_timeout = 300.0

    # ---------------- 飞书 API ----------------
    def send_card(self, chat_id: str, card: dict) -> str | None:
        if not self.client:
            return None
        body = (CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build())
        req = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        try:
            resp = self.client.im.v1.message.create(req)
        except Exception as e:  # noqa: BLE001
            print(f"[feishu] send_card failed: {type(e).__name__}: {e}", flush=True)
            return None
        if not resp.success():
            print(f"[feishu] send_card rejected: {resp.code} {resp.msg}", flush=True)
            return None
        return resp.data.message_id if resp.data else None

    def update_card(self, message_id: str, card: dict) -> None:
        if not self.client or not message_id:
            return
        # 卡片原地更新必须用 PATCH /im/v1/messages/:id, body 只带 content:
        # PUT 会返回 99992402 field validation failed, 带 msg_type 则 230001 invalid msg_type
        body = PatchMessageRequestBody.builder() \
            .content(json.dumps(card, ensure_ascii=False)) \
            .build()
        req = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
        try:
            resp = self.client.im.v1.message.patch(req)
        except Exception as e:  # noqa: BLE001
            print(f"[feishu] update_card failed: {type(e).__name__}: {e}", flush=True)
            return
        if not resp.success():
            print(f"[feishu] update_card rejected: {resp.code} {resp.msg}", flush=True)

    # ---------------- 授权 ----------------
    def ask_approval(self, chat_id: str, name: str, kw: dict, level: str,
                     perm: FeishuPermission) -> tuple[bool, str]:
        req, ev = self.approvals.open(chat_id, name)
        mid = self.send_card(chat_id, approval_card(req, name, kw, level))
        self.approvals.attach_message(req, mid)
        print(f"[feishu] approval asked: {name} ({level}) req={req}", flush=True)

        granted = ev.wait(self.approval_timeout)
        act, message_id = self.approvals.outcome(req)
        self.approvals.discard(req)
        if message_id:
            self.update_card(message_id, approval_done_card(name, level, act if granted else "timeout"))
        if not granted:
            print(f"[feishu] approval timeout: {name}", flush=True)
            return False, level
        if act == "session":
            perm.session_ok.add(name)
            self.tool_trust.setdefault(chat_id, set()).add(name)
        elif act == "trust":
            self.chat_trust.add(chat_id)
            perm.session_ok.add(name)
            self.tool_trust.setdefault(chat_id, set()).add(name)
        ok = act in ("once", "session", "trust")
        print(f"[feishu] approval {act}: {name} -> {ok}", flush=True)
        return ok, level

    def on_card_action(self, data: "P2CardActionTrigger") -> "P2CardActionTriggerResponse":
        resp = P2CardActionTriggerResponse()
        try:
            action = data.event.action
            value = (action.value or {}) if action else {}
            req, act = value.get("req"), value.get("act")
            if not req or act not in ("once", "session", "trust", "deny"):
                resp.toast = CallBackToast({"type": "warning", "content": "无效的授权请求"})
                return resp
            if self.approvals.resolve(req, act):
                text = {"once": "已允许本次", "session": "本群该工具已免问",
                        "trust": "本群写操作已全放行", "deny": "已拒绝"}[act]
                resp.toast = CallBackToast({"type": "success", "content": text})
                resp.card = CallBackCard({"type": "raw", "data": approval_done_card(
                    value.get("tool", "tool"), value.get("level", "write"), act)})
            else:
                resp.toast = CallBackToast({"type": "info", "content": "该请求已处理或已超时"})
        except Exception as e:  # noqa: BLE001
            print(f"[feishu] on_card_action failed: {type(e).__name__}: {e}", flush=True)
            resp.toast = CallBackToast({"type": "error", "content": "处理失败"})
        return resp

    # ---------------- 消息入口 ----------------
    def on_message(self, data) -> None:
        """事件回调必须尽快返回,真正的 agent 执行放到后台线程。"""
        try:
            event = data.event
            msg = event.message
            sender_type = getattr(getattr(event, "sender", None), "sender_type", "user")
            if sender_type and sender_type != "user":
                return
            if self._dup(msg.message_id):
                return
            chat_id = msg.chat_id
            if self.allowed and chat_id not in self.allowed:
                self.send_card(chat_id, error_card("未授权", f"该会话不在 FEISHU_ALLOWED_CHATS 白名单内: `{chat_id}`"))
                return
            text = extract_text(msg)
            if not text:
                self.send_card(chat_id, text_card("目前只支持文本消息,请直接发文字任务。"))
                return
            low = text.strip().lower()
            if low in ("/reset", "/clear"):
                self.sessions.pop(chat_id, None)
                self.send_card(chat_id, text_card("已清空本群对话历史。"))
                return
            if low == "/help":
                self.send_card(chat_id, text_card(HELP))
                return
            if low == "/status":
                self.send_card(chat_id, text_card(self.status_text(chat_id)))
                return
            if low.startswith("/trust"):
                self.send_card(chat_id, text_card(self.trust_command(chat_id, low[6:].strip())))
                return
            threading.Thread(target=self.run_task, args=(chat_id, text), daemon=True).start()
        except Exception as e:  # noqa: BLE001
            print(f"[feishu] on_message failed: {type(e).__name__}: {e}", flush=True)

    def trust_command(self, chat_id: str, arg: str) -> str:
        if arg == "on":
            self.chat_trust.add(chat_id)
            return "本群**写操作已全放行**（危险操作仍会每次确认）。发 `/trust off` 恢复。"
        if arg == "off":
            self.chat_trust.discard(chat_id)
            self.tool_trust.pop(chat_id, None)
            return "已恢复卡片确认，并清空本群此前的免问记录。"
        return (f"**当前状态**: {'写操作全放行' if chat_id in self.chat_trust else '卡片确认'}\n"
                f"**免问工具**: {', '.join(sorted(self.tool_trust.get(chat_id) or [])) or '(无)'}\n\n"
                "`/trust on` 本群写操作全放行（危险操作仍问）\n"
                "`/trust off` 恢复确认并清空免问记录")

    def _dup(self, message_id: str) -> bool:
        """飞书会重推未 ack 的事件,按 message_id 去重。"""
        if not message_id:
            return False
        if message_id in self._seen:
            return True
        self._seen[message_id] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return False

    def status_text(self, chat_id: str) -> str:
        ws = self.workspace_root / chat_id
        hist = len(self.sessions.get(chat_id) or [])
        trusted = len(self.tool_trust.get(chat_id) or ())
        if self.auto_approve:
            approval = "全放行(--auto-approve)"
        elif chat_id in self.chat_trust:
            approval = "本群写操作全放行(危险操作仍确认)"
        else:
            approval = f"卡片确认, 超时 {self.approval_timeout:.0f}s, 本群免问工具 {trusted} 个"
        return (f"**工作区** `{ws}`\n"
                f"**模型** `{os.getenv('MODEL_ID') or 'claude-sonnet-4-6'}`\n"
                f"**GitHub** {'token set' if os.getenv('GITHUB_TOKEN') else 'no GITHUB_TOKEN'}\n"
                f"**工具** {len(A.TOOLS)} 个\n"
                f"**历史** {hist} 条消息\n"
                f"**审批** {approval}")

    def run_task(self, chat_id: str, text: str) -> None:
        placeholder = self.send_card(chat_id, progress_card(text))
        session = self.sessions.setdefault(chat_id, [])
        with self.run_lock:
            mark = len(session)
            session.append({"role": "user", "content": text})
            started = time.time()
            model = os.getenv("MODEL_ID") or "claude-sonnet-4-6"
            try:
                C.setup(self.workspace_root / chat_id)
                client, model = C.make_client()
                perm = FeishuPermission(self, chat_id, auto_approve=self.auto_approve)
                answer = A.agent_loop(client, model, session, perm)
            except SystemExit as e:
                del session[mark:]
                answer = f"启动失败: {e}"
                card = error_card("github-agent · 启动失败", answer)
            except Exception as e:  # noqa: BLE001
                del session[mark:]
                print(f"[feishu] run_task failed: {type(e).__name__}: {e}", flush=True)
                answer = f"运行出错: {type(e).__name__}: {e}"
                card = error_card("github-agent · 运行出错", answer)
            else:
                card = result_card(answer or "(没有返回文本)", model, time.time() - started,
                                   tool_hint=f"workspace `{self.workspace_root / chat_id}`")
            print(f"[feishu] done chat={chat_id} in {time.time() - started:.1f}s", flush=True)
        if placeholder:
            self.update_card(placeholder, card)
        else:
            self.send_card(chat_id, card)


def extract_text(msg) -> str:
    if getattr(msg, "message_type", "") != "text":
        return ""
    try:
        payload = json.loads(getattr(msg, "content", "") or "{}")
    except (TypeError, ValueError):
        return ""
    text = (payload.get("text") or "").strip()
    return re.sub(r"@_user_\d+", "", text).strip()


# --------------------------------------------------------------------------
# 离线自检(--check):不需要飞书凭证,不联网
# --------------------------------------------------------------------------
def self_test() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail[:200]}" if detail and not ok else ""))

    check("lark-oapi import", not LARK_IMPORT_ERROR, LARK_IMPORT_ERROR)
    if LARK_IMPORT_ERROR:
        return 1

    for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        print(f"[{'INFO' if not os.getenv(key) else 'PASS'}] {key}"
              + ("" if os.getenv(key) else " -- 未配置, 启动前需写入 .env"))

    for fn, card in (
        ("progress_card", progress_card("clone octocat/Hello-World")),
        ("result_card", result_card("done", "claude-sonnet-4-6", 1.23)),
        ("approval_card", approval_card("req1", "git_push", {"remote": "origin", "branch": "main"}, "write")),
        ("approval_done_card", approval_done_card("git_push", "write", "once")),
        ("error_card", error_card("出了点问题", "detail")),
    ):
        raw = json.dumps(card, ensure_ascii=False)
        check(f"{fn} json", card.get("schema") == "2.0" and "elements" in card["body"], raw[:120])

    # 权限:read 放行,write 无审批则拒绝,卡片批准后放行,超时按拒绝处理
    bot = Bot(client=None)
    bot.send_card = lambda *a, **k: None  # type: ignore[assignment]
    bot.update_card = lambda *a, **k: None  # type: ignore[assignment]
    bot.approval_timeout = 0.2
    perm = FeishuPermission(bot, "oc_test")
    check("read 直接放行", perm.check("git_status", {"path": "."})[0] is True)
    check("write 无人批准 -> 拒绝", perm.check("git_commit", {"message": "x"})[0] is False)

    def approve_later(act: str) -> None:
        for _ in range(100):
            reqs = list(bot.approvals._items)
            if reqs:
                bot.approvals.resolve(reqs[0], act)
                return
            time.sleep(0.01)

    threading.Thread(target=approve_later, args=("once",), daemon=True).start()
    perm2 = FeishuPermission(bot, "oc_test")
    check("write 卡片批准 -> 放行", perm2.check("git_commit", {"message": "x"})[0] is True)

    threading.Thread(target=approve_later, args=("session",), daemon=True).start()
    perm3 = FeishuPermission(bot, "oc_test")
    perm3.check("git_add", {})
    check("免问该工具生效", "git_add" in perm3.session_ok
          and perm3.check("git_add", {})[0] is True)
    check("免问跨消息持久", "git_add" in bot.tool_trust.get("oc_test", set())
          and FeishuPermission(bot, "oc_test").check("git_add", {})[0] is True)

    threading.Thread(target=approve_later, args=("trust",), daemon=True).start()
    perm4 = FeishuPermission(bot, "oc_trust")
    perm4.check("gh_upload_file", {})
    check("本群全放行覆盖其它写工具", "oc_trust" in bot.chat_trust
          and FeishuPermission(bot, "oc_trust").check("write_file", {"path": "a.txt", "content": "x"})[0] is True)
    check("全放行不放过 danger", FeishuPermission(bot, "oc_trust").check("gh_delete_repo", {"repo": "a/b"})[0] is False)

    threading.Thread(target=approve_later, args=("deny",), daemon=True).start()
    check("卡片拒绝 -> 拒绝", FeishuPermission(bot, "oc_test").check("git_push", {"branch": "main"})[0] is False)

    check("danger 每轮都问", A.classify("git_push", {"force": True}) == "danger")
    check("auto_approve 全放行", FeishuPermission(bot, "oc", auto_approve=True).check("gh_delete_repo", {"repo": "a/b"})[0] is True)

    class _Msg:
        message_type = "text"
        content = json.dumps({"text": "@_user_1 clone octocat/Hello-World"}, ensure_ascii=False)

    check("text 提取(@ 清洗)", extract_text(_Msg()) == "clone octocat/Hello-World", extract_text(_Msg()))

    failed = [c for c in checks if not c[1]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="github-agent-feishu", description="飞书长连接适配器")
    ap.add_argument("--check", action="store_true", help="离线自检,不连接飞书")
    ap.add_argument("--auto-approve", action="store_true", help="跳过授权卡片,全部放行(危险)")
    args = ap.parse_args(argv)

    if args.check:
        return self_test()

    if LARK_IMPORT_ERROR:
        print(f"需要 lark-oapi: pip install lark-oapi  ({LARK_IMPORT_ERROR})")
        return 2

    app_id = os.getenv("FEISHU_APP_ID")
    secret = os.getenv("FEISHU_APP_SECRET")
    if not (app_id and secret):
        print("Error: 请在 .env 里配置 FEISHU_APP_ID / FEISHU_APP_SECRET(见 .env.example)")
        return 2

    auto = args.auto_approve or os.getenv("FEISHU_AUTO_APPROVE") == "1"
    client = lark.Client.builder().app_id(app_id).app_secret(secret).build()
    bot = Bot(client=client, auto_approve=auto)

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(bot.on_message)
               .register_p2_card_action_trigger(bot.on_card_action)
               .build())

    print(f"""github-agent 飞书适配器(长连接)
  app_id    : {app_id}
  工作区根  : {bot.workspace_root.resolve()}
  白名单    : {', '.join(sorted(bot.allowed)) if bot.allowed else '(不限制)'}
  审批      : {'全放行 --auto-approve' if auto else f'卡片确认, 超时 {bot.approval_timeout:.0f}s'}
  工具      : {len(A.TOOLS)} 个(git_* / gh_* / 工作区)
  模型      : {os.getenv('MODEL_ID') or 'claude-sonnet-4-6'}
Ctrl+C 退出""", flush=True)

    ws = lark.ws.Client(app_id, secret, event_handler=handler, log_level=lark.LogLevel.INFO)
    try:
        ws.start()
    except KeyboardInterrupt:
        print("\nbye", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
