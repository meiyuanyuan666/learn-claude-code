#!/usr/bin/env python3
"""
s01_agent_loop.py - The Agent Loop

The entire secret of an AI coding agent in one pattern:

    while True:
        response = LLM(messages, tools)
        if response contains no tool_use:
            break
        execute tools
        append results

    +----------+      +-------+      +---------+
    |   User   | ---> |  LLM  | ---> |  Tool   |
    |  prompt  |      |       |      | execute |
    +----------+      +---+---+      +----+----+
                          ^               |
                          |   tool_result |
                          +---------------+
                          (loop continues)

This is the core loop: feed tool results back to the model
until the model decides to stop. Later chapters add policy,
hooks, and lifecycle controls around it.

中文说明:
    AI 编程 Agent 的全部秘密就是一个循环——
    调用模型 -> 模型是否要求调用工具? -> 是则执行工具并把结果回喂给模型 -> 再调用模型,
    直到模型不再请求工具(只输出文本)为止,循环结束。
    后续章节会在这个循环外面加上策略、钩子和生命周期控制。

Usage:
    pip install anthropic python-dotenv
    ANTHROPIC_API_KEY=... python s01_agent_loop/code.py
"""

import os           # 读取/修改环境变量、获取当前工作目录、判断操作系统类型
import subprocess   # 以子进程方式执行 shell 命令并捕获输出

try:
    import readline  # 交互式输入的编辑能力(方向键、历史记录、中文输入)
    # #143 UTF-8 backspace fix for macOS libedit
    readline.parse_and_bind('set bind-tty-special-chars off')  # 关闭终端特殊字符绑定,避免退格键吃掉字符
    readline.parse_and_bind('set input-meta on')               # 允许输入 8 位字符(保证中文等非 ASCII 输入可用)
    readline.parse_and_bind('set output-meta on')              # 允许输出 8 位字符
    readline.parse_and_bind('set convert-meta off')            # 关闭 meta 位转换,防止中文被转义成乱码
except ImportError:
    pass  # Windows 等平台默认没有 readline 模块,导入失败直接跳过,不影响主流程

from anthropic import Anthropic  # Anthropic 官方 SDK 客户端,负责发起 messages 请求
from dotenv import load_dotenv   # 从 .env 文件加载环境变量(API Key、模型 ID 等)

load_dotenv(override=True)  # 加载 .env 配置,并覆盖进程里已存在的同名变量

if os.getenv("ANTHROPIC_BASE_URL"):
    # 走第三方/代理网关(base_url)时清掉 AUTH_TOKEN,避免它与 API_KEY 冲突导致鉴权失败
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))  # 创建客户端;未配置 base_url 时使用官方默认地址
MODEL = os.environ["MODEL_ID"]  # 模型 ID 必须由环境变量提供,缺失会直接抛 KeyError 提前暴露配置问题

ENVIRONMENT_PROMPT = (  # 告诉模型"当前系统里 shell 是什么",避免它用错命令语法
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax"
    if os.name == "nt"  # nt 表示 Windows:子进程实际由 cmd.exe 执行
    else "Unix-like: the bash tool runs the system shell"  # 其他系统使用系统默认 shell
)
SYSTEM = (  # 系统提示词:身份 + 工作目录 + 环境约束 + 行为要求
    f"You are a coding agent at {os.getcwd()}. Environment: {ENVIRONMENT_PROMPT}. "  # 注入当前工作目录与运行环境
    "Use bash to solve tasks. Act, don't explain."  # 要求模型直接动手执行,而不是长篇解释
)

# -- Tool definition: just bash --
# 工具定义:只给模型一个 bash 工具,结构遵循 Anthropic 的工具声明格式
TOOLS = [{
    "name": "bash",                     # 工具名,模型按这个名字发起调用
    "description": "Run a shell command.",  # 工具描述,模型靠它判断何时该用这个工具
    "input_schema": {                   # 入参的 JSON Schema,约束模型如何传参
        "type": "object",               # 入参是一个对象
        "properties": {"command": {"type": "string"}},  # 对象里只有一个字符串字段 command
        "required": ["command"],        # command 为必填,缺失时 SDK/服务端会报错
    },
}]


# -- Tool execution --
def run_bash(command: str) -> str:
    """执行模型给出的 shell 命令,并把 stdout/stderr 合并成字符串返回给模型。"""
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]  # 明确禁止的高危命令片段
    if any(d in command for d in dangerous):  # 只要命中任一危险片段就直接拦截
        return "Error: Dangerous command blocked"  # 用文本返回错误,模型会看到并自行调整策略
    try:
        r = subprocess.run(command, shell=True, cwd=os.getcwd(),  # shell=True 让命令交由系统 shell 解析;固定在工作目录执行
                           capture_output=True, text=True, errors="replace", timeout=120)  # 捕获输出、以文本返回、非法编码替换、最多跑 120 秒
        out = (r.stdout + r.stderr).strip()  # 合并标准输出与标准错误,并去掉首尾空白
        return out[:50000] if out else "(no output)"  # 截断到 5 万字符防止撑爆上下文;无输出时给占位提示
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"  # 超时:返回错误文本,让模型知道命令没跑完
    except (FileNotFoundError, OSError) as e:
        return f"Error: {e}"  # 其他执行异常同样转成文本返回,保证循环不中断


# -- The core pattern: a while loop that calls tools until the model stops --
def agent_loop(messages: list):
    """Agent 主循环:反复调用模型 -> 执行工具 -> 回喂结果,直到模型不再请求工具。"""
    while True:  # 无限循环,退出条件在循环体内判断
        response = client.messages.create(  # 把完整对话历史发给模型,让它决定下一步
            model=MODEL, system=SYSTEM, messages=messages,  # 指定模型、系统提示词、消息历史
            tools=TOOLS, max_tokens=8000,  # 挂上可用工具;限制单次回复长度
        )

        # Append assistant turn
        messages.append({"role": "assistant", "content": response.content})  # 先把模型这一轮回复(含 text/tool_use 块)写回历史

        # If the model didn't call a tool, we're done
        tool_calls = [
            block for block in response.content if block.type == "tool_use"  # 挑出所有工具调用块
        ]
        if not tool_calls:  # 没有任何工具调用 => 模型只输出文本,任务结束
            return  # 退出循环,把控制权交回调用方

        # Execute each tool call, collect results
        results = []  # 收集本轮所有工具的执行结果
        for block in tool_calls:  # 依次执行模型请求的每个工具调用
            print(f"\033[33m$ {block.input['command']}\033[0m")  # 黄色打印待执行命令,方便观察 Agent 在做什么
            output = run_bash(block.input["command"])  # 实际执行命令
            print(output[:200])  # 终端只回显前 200 字符,避免刷屏
            results.append({
                "type": "tool_result",   # 消息块类型:工具结果
                "tool_use_id": block.id,  # 必须对应发起调用的 tool_use 块 id,模型据此匹配"这条结果是哪次调用"
                "content": output,        # 完整输出作为结果内容回喂给模型
            })

        # Feed tool results back, loop continues
        messages.append({"role": "user", "content": results})  # 工具结果以 user 角色回喂,然后进入下一轮循环


# -- Entry point --
if __name__ == "__main__":  # 仅当脚本被直接运行时才启动交互式界面
    print("s01: Agent Loop")  # 打印章节标题
    print("Enter a question, press Enter to send. Type q to quit.\n")  # 使用提示

    history = []  # 跨轮次保留的对话历史(整个会话只维护这一份)
    while True:  # 交互式主循环:每一行输入都是一次独立的任务请求
        try:
            # \001/\002 tell Readline the ANSI escapes have zero display width.
            query = input("\001\033[36m\002s01 >> \001\033[0m\002")  # 青色提示符;\001/\002 告诉 readline 颜色转义符不占显示宽度,避免光标错位
        except (EOFError, KeyboardInterrupt):
            break  # Ctrl+D 或 Ctrl+C 时干净退出
        if not query.strip():  # 空输入直接跳过,不发给模型
            continue
        if query.strip().lower() in ("q", "exit"):  # q / exit 表示退出程序
            break
        history.append({"role": "user", "content": query})  # 把用户输入追加进历史
        agent_loop(history)  # 进入 Agent 循环,直到模型给出最终回答
        # Print the model's final text response
        response_content = history[-1]["content"]  # 循环结束后,历史最后一条就是模型的最终回复(循环内无工具调用时已 append)
        if isinstance(response_content, list):  # 正常情况是内容块列表
            for block in response_content:
                if getattr(block, "type", None) == "text":  # 只打印文本块,跳过 tool_use 等块
                    print(block.text)
        print()  # 输出一个空行,和下一轮提问分隔开
