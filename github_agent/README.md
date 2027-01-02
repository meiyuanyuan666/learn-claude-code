# github-agent — 能操作本地 git 与 GitHub 的 AI Agent

一个可以直接 **访问 / 下载 / 上传 GitHub**、并 **执行本地全部 git 指令** 的 AI Agent。
沿用本仓库 `s01–s17` 的最小闭环架构，只是把工具换成了 git + GitHub：

```
user -> agent_loop -> LLM -> tool_use -> permission -> dispatch -> tool_result -> ...
```

## 目录结构

```
github_agent/
├── code.py        入口:CLI / 交互 REPL / 离线自检(--self-test)
├── agent.py       54 个工具的 schema、分发器、权限分级、agent 循环、系统提示
├── git_ops.py     本地 git 操作层(subprocess 参数列表调用,不经 shell)
├── gh_api.py      GitHub REST API 层(仅标准库 urllib,无额外依赖)
├── workspace.py   通用工作区工具: bash / read_file / write_file / edit_file / list_dir
├── feishu_bot.py  飞书适配器(长连接收群消息, 写操作发授权卡片)
└── README.md
```

## 快速开始

1) 配置 `.env`(放在仓库根目录或工作区目录):

```ini
# LLM(与 s01–s17 相同)
ANTHROPIC_API_KEY=sk-ant-xxx
MODEL_ID=claude-sonnet-4-6
# ANTHROPIC_BASE_URL=https://api.anthropic.com

# GitHub(操作私有仓库 / 调用 REST API / https 推送时需要)
GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxx
# GITHUB_API_URL=https://api.github.com
```

`GITHUB_TOKEN` 是 GitHub Personal Access Token：
经典 token 勾 `repo`(需要 Actions 再勾 `workflow`)；fine-grained token 给 `Contents / Issues / Pull requests: Read and write`。
只 clone 公开仓库时可以不配 token。

2) 运行:

```bash
python -m github_agent.code                                 # 交互模式,工作区=当前目录
python -m github_agent.code -w D:\repos -y "把当前改动提交并推到 origin/main"
python -m github_agent.code "clone octocat/Hello-World 并总结项目结构"
python -m github_agent.code --self-test                     # 离线自检(git 工具链,不联网/不调 LLM)
python -m github_agent.code --list-tools                    # 列出 54 个工具 + 权限分级
```

交互模式下的斜杠命令:`/help` `/tools` `/status` `/reset` `/exit`。

## 工具清单(54 个)

### 1. 本地 git(覆盖日常全部指令)

| 工具 | 对应 git 命令 |
|---|---|
| `git_init` | `git init -b <branch>` |
| `git_clone` | `git clone`(支持 `owner/repo` 简写、`branch`、`depth` 浅克隆) |
| `git_status` | `git status --short --branch` |
| `git_diff` | `git diff`(`staged` / `ref` / `file` / `stat`) |
| `git_log` | `git log`(oneline / verbose、`ref`、`file`、`limit`) |
| `git_show` | `git show <ref>`(`patch=true` 带 diff) |
| `git_add` | `git add`(`files` 模式或 `-A`) |
| `git_commit` | `git commit -m`(可带 `files` 先 stage、`all=true`→`-a`) |
| `git_branch` | `git branch`(list / current / create / delete / rename) |
| `git_checkout` | `git checkout`(`create=true`→`-b`) |
| `git_merge` | `git merge`(`no_ff` / `squash` / `message` / `abort`) |
| `git_rebase` | `git rebase`(`onto` / `cont` / `abort` / `skip`) |
| `git_stash` | `git stash`(list / push / pop / apply / drop / clear) |
| `git_tag` | `git tag`(list / create / delete) |
| `git_remote` | `git remote`(list / add / remove / set-url) |
| `git_config` | `git config`(读 / 写 / `--global` / `--list`) |
| `git_fetch` | `git fetch`(`prune` / `--all`) |
| `git_pull` | `git pull`(`rebase=true`) |
| `git_push` | `git push -u remote HEAD:refs/heads/<branch>`(`tags` / `dry_run` / `force`→`--force-with-lease`) |
| `git_reset` | `git reset --soft/--mixed/--hard` |
| `git_restore` | `git restore`(`--staged` / `--source=`) |
| `git_revert` | `git revert --no-edit` |
| `git_cherry_pick` | `git cherry-pick`(`abort` / `cont`) |
| `git_run` | 任意其它 git 子命令(如 `worktree add ../wt feature`、`blame`、`reflog`) |

### 2. GitHub REST API(访问 / 下载 / 上传)

| 工具 | 作用 |
|---|---|
| `gh_whoami` | 当前 token 对应账号 + API 配额 |
| `gh_repo_info` | 仓库元信息 |
| `gh_list_repos` / `gh_search_repos` / `gh_search_code` | 列仓库、搜仓库、搜代码 |
| `gh_create_repo` / `gh_delete_repo` | 创建 / 删除仓库(支持 org、private、gitignore、license) |
| `gh_list_contents` / `gh_get_file` | 浏览目录、读远端文件 |
| `gh_download_file` | 把远端单个文件**下载**到工作区 |
| `gh_upload_file` | 用 Contents API **上传**文件(自动取 sha 做更新,支持 `local_path` 二进制、`branch`) |
| `gh_delete_file` | 删除远端文件(产生 commit) |
| `gh_list_branches` / `gh_create_branch` | 列分支 / 服务端建分支 |
| `gh_list_commits` | 远端提交历史 |
| `gh_list_issues` / `gh_get_issue` / `gh_create_issue` / `gh_comment` / `gh_close_issue` | Issue 全流程 |
| `gh_list_prs` / `gh_create_pr` / `gh_merge_pr` | PR 全流程 |
| `gh_api` | 任意 REST 调用的逃生通道(method + path + body) |
| `gh_fetch_url` | 直接 GET `github.com` / `raw.githubusercontent.com` 内容(白名单域名) |

### 3. 工作区

`bash`、`read_file`、`write_file`、`edit_file`、`list_dir`
（所有路径被限制在工作区内,越界直接报错）

## 权限模型(读 / 写 / 危险三级)

* **read** — `git_status`/`git_log`/`gh_get_file`/`git_run log` 等,直接放行。
* **write** — `git_commit`/`git_push`/`gh_upload_file` 等,交互模式下询问一次,可选 `y`(本次)/ `s`(本次会话内该工具不再问)/ `N`。
* **danger** — `git_reset --hard`、`force` push、`gh_delete_repo`、`gh_merge_pr`、`git_run push --force …` 等,**每次都会问**。

非交互(单次任务)模式下默认拒绝未批准的写/危险操作;加 `-y` 全部放行。

其它安全设计:

* git 一律用参数列表调用(不拼 shell),并设置 `GIT_TERMINAL_PROMPT=0`,不会卡在交互认证。
* token 只通过环境变量传给 git,输出统一经 `_mask()` 脱敏,不会回灌进上下文。
* https 认证失败时自动用 `x-access-token:<GITHUB_TOKEN>@github.com` 重试一次(输出已脱敏)。
* `force` 推送用 `--force-with-lease`,不会静默覆盖别人的提交。
* `bash` 拦截 `rm -rf /`、`format <盘符>`、`diskpart` 等破坏性模式。

## 典型任务示例

```
# 下载仓库并分析
clone torvalds/linux depth 1 到 linux 目录,列出顶层目录结构

# 本地提交后推送到 GitHub
在 demo 目录初始化仓库,提交所有文件,新建 GitHub 仓库 demo(私有),
用 https 推送 main 分支

# 不 clone 直接改远端文件
读一下 me/notes 仓库的 README.md,在末尾加上 "## 更新日志" 一节并提交

# 走一遍 PR 流程
在 me/app 仓库:新建分支 fix-typo 并切过去 -> 修掉 README 里的拼写 -> 提交 -> 推送 -> 开 PR 到 main

# 看 issue 并回复
列出 me/app 的 open issue,把 #3 的正文读出来,写一条排查建议后关闭它
```

## 飞书接入(长连接,无需公网 IP)

`feishu_bot.py` 把同一个 agent 循环挂到飞书上:群里 @机器人 发一句话,它就在该群专属工作区里干活,结果用卡片回帖;每次 `commit` / `push` / 删仓库都会先发一张授权卡片,点「允许本次 / 本会话允许 / 拒绝」才执行。

```bash
pip install lark-oapi                    # 唯一新增依赖
python -m github_agent.feishu_bot --check   # 离线自检:配置 + 卡片 + 权限层,不联网
python -m github_agent.feishu_bot           # 启动长连接
```

飞书开放平台配置:

1. 创建**企业自建应用** → 添加「机器人」能力。
2. 权限:`im:message`、`im:message:send_as_bot`。
3. 事件与回调 → 订阅方式选**长连接**,添加事件 `im.message.receive_v1`(卡片按钮回调走同一通道)。
4. 创建版本并发布 → 把机器人拉进群,`@机器人 列出 me/app 仓库的 open issue`。

`.env` 需要新增(见 `.env.example`):

```ini
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=xxx
# FEISHU_ALLOWED_CHATS=oc_aaa,oc_bbb     # 白名单,留空=不限制
# FEISHU_WORKSPACE_ROOT=./feishu_workspaces
# FEISHU_APPROVAL_TIMEOUT=300            # 授权卡片等待秒数,超时按拒绝
# FEISHU_AUTO_APPROVE=0                  # =1 跳过所有审批(危险)
```

群内命令:`/reset` 清空本群历史、`/status` 看工作区与审批状态、`/help`。

行为要点:

* **会话隔离** — 每个 `chat_id` 有自己的 messages 与工作区目录;`G.WORKDIR` 是进程级全局,所以任务串行执行(第二个任务排队,不会串改目录)。
* **无人值守安全** — 等待授权超时即拒绝,不会静默执行写操作;`--auto-approve` / `FEISHU_AUTO_APPROVE=1` 才会全放行。
* **事件重推去重** — 按 `message_id` 去重;事件回调立刻返回,agent 在后台线程跑,进度卡片完成后原地更新。
* 只处理文本消息;卡片正文上限约 9000 字符,超长会截断并提示。

## 自检与测试

```bash
python -m github_agent.code --self-test      # 37 项离线检查(真实建仓库/提交/分支/合并/打标签…)
python -m pytest tests/test_github_agent.py -q   # 12 个 pytest 用例
```
