# Codex app-server 后端与桌面 Work 项目集成

创建日期：2026-09-23
最后更新日期：2026-12-16

## 目标与现状

`ac --backend codex` 通过 Codex app-server 的本地 Unix-domain WebSocket 控制 socket 执行真实 Codex thread。它不是启动一个独立的无头模型调用，也不是把结果复制到桌面数据库；它复用桌面端可见的共享 app-server，因此真实 thread 可以被 Codex Desktop 发现。

本次验证的版本与源代码：

- Codex CLI：`0.156.1`（更早/更晚版本的 app-server 协议可能不同，排查时先看 `daemon version`）。
- `ac` 项目：本仓库。
- 默认控制 socket：`~/.codex/app-server-control/app-server-control.sock`。
- 官方协议说明：<https://developers.openai.com/codex/app-server>。

## 调用链

```text
ac --backend codex PROMPT
  │
  ├─ 外层 ac session_id → ~/.local/state/ac/state.db
  │                         └─ backend_session_id = Codex thread.id
  │
  ├─ Unix WebSocket Upgrade
  │     └─ ~/.codex/app-server-control/app-server-control.sock
  │
  ├─ initialize → initialized
  ├─ 新会话：thread/start(cwd=~/work, sandbox=workspace-write)
  │  续接：thread/resume(threadId)
  ├─ turn/start(input=[{type:text,text:PROMPT}])
  └─ item/agentMessage/delta … turn/completed
```

`CodexBackend` 只收集公开的 `agentMessage` 文本与生命周期/工具事件；它不读取或伪造隐藏思维链。新 thread 的 `cwd` 默认是 `~/work`，因此 Codex Desktop 会把它归到 Work 项目（当前项目 ID 由桌面端动态返回，不写死在 `ac`）。

## 参数与边界

| 配置 | 默认值 | 作用 |
|---|---|---|
| `AC_CODEX_SERVER` | `unix://` | 默认 socket；也支持 `unix:///绝对路径`、`ws://`、`wss://` |
| `AC_CODEX_MODEL` | `default` | 不覆盖 app-server 的默认模型 |
| `AC_CODEX_APPROVAL_POLICY` | `never` | `thread/start` 审批策略 |
| `AC_CODEX_SANDBOX` | `workspace-write` | `thread/start` 沙箱模式 |
| `AC_CODEX_CLIENT_NAME` | `agent-call` | `initialize.clientInfo.name` |

以下行为明确不属于 `ac` 后端：

1. 不启动第二个 app-server，不重启或关闭桌面端进程。
2. 不写 Codex Desktop 的私有缓存、项目数据库或手动排序数组。
3. 不直接调用当前 Codex Desktop agent 才拥有的 `codex_app__*` Connector。
4. 不保证每个 shell 进程都能改变桌面侧排序；排序由 Desktop sidebar 偏好决定。

## app-server 的生命周期与重启入口

app-server 由 `codex app-server daemon` 托管：control socket 在
`~/.codex/app-server-control/app-server-control.sock`（软链到 `/tmp/codex-daemon-0/<hash>`），
`config.toml` 的 `model`/`model_provider`/`[mcp_servers.*]` 在进程启动时读取。

**不要用 `kill` + `nohup codex ... app-server --listen unix://` 手工重启**：

- 已有 control socket 时，手工实例会报 `app-server control socket is already in use` 并立即退出；
- `SSH_AUTH_SOCK` 指向不存在的转发 sock 时同样会静默退出，日志可能为空；
- 结果是旧实例已停、新实例没起来，`daemon version` 仍可能报 running，而后端实际不可用。

正确操作：

```bash
codex app-server daemon version    # status / socketPath / cliVersion / appServerVersion
codex app-server daemon restart    # 改完 config.toml（MCP/provider/model）后让配置生效
codex app-server daemon start | stop
codex app-server daemon bootstrap  # SSH 驱动场景的持久化管理（新机器）
```

切换默认 provider/model 时改 `~/.codex/config.toml` 后执行 `daemon restart`；如果你有自己的
profile 切换脚本，也应优先复用 `daemon restart`，不要 kill 进程。

2026-11-16 实测：一次手工 `kill <pid>` 后以 `SSH_AUTH_SOCK=<不存在的 sock> nohup codex ...`
重启，新进程立即退出；期间 `ac --backend codex` 不可用，最终靠 daemon 重建才恢复。等价的一条
`codex app-server daemon restart` 即可完成。

判断"是否真在受管状态"不能只看 `daemon version` 的 `status: running`：

```bash
codex app-server daemon version          # 含 socketPath 与 managedCodexPath
ls -l "$HOME/.codex/packages/app-server-daemon/current/bin/codex"   # 受管二进制是否真实存在
pgrep -af 'app-server --listen unix://'  # 实际在跑的是哪个二进制
```

若 `managedCodexPath` 不存在、但仍有 Homebrew 版 app-server 在跑，说明运行的是手工实例，
`status: running` 只反映 control socket 可用。切换/修复时用 `daemon restart`，不要再用 kill。

## 桌面 Work 项目与排序

桌面端通过 `list_projects` 根据路径识别项目，通过共享 thread 的 `cwd=~/work` 建立归属。当前探索得到的桌面侧设置接口是：

```text
codex_app__update_sidebar_preferences({sorting: {projects: "updated_at"}})
```

`projects=updated_at` 让项目按最近更新时间排序；`manual` 则使用保存的手动顺序。这不是 app-server 协议参数，不能在 `thread/start` 中传入。当前 `ac` 负责真实创建/更新 thread，桌面 agent 或未来 Desktop-side bridge 负责调用 Connector 更新偏好。这样能避免把与桌面版本绑定的内部 UI 状态误写进项目目录或全局配置。

## 真实验收证据

使用以下命令完成过真实调用：

```bash
PYTHONPATH=. python3 -m agent_call \
  --backend codex --cwd ~/work --model gpt-5.6-luna --timeout 120 --json \
  '只回复：ac Codex backend smoke test OK。不要读取、修改或执行任何项目文件。'
```

结果：

- `status=completed`。
- `cwd=~/work`。
- `backend=codex`。
- Codex thread ID 已写入 `sessions.backend_session_id`。
- 返回文本：`ac Codex backend smoke test OK`。
- 桌面端 `list_projects` 将该 thread 识别到 Work 项目。
- 桌面端 `list_threads` 中该 thread 出现在非置顶会话列表第 1 位。
- 桌面侧 `projects=updated_at` 已通过 Connector 更新并读回确认。

## 后续演进

如果未来需要做到“每一次 shell `ac` 成功后都自动修改 Desktop 排序”，应增加一个明确的 Desktop-side bridge，而不是让 `ac` 猜测或修改私有缓存。推荐边界：

```text
ac 成功完成
  → 写入结构化 sync event（thread_id、cwd、updated_at）
  → Desktop-side bridge 读取 event
  → bridge 调用 codex_app__update_sidebar_preferences
```

在该 bridge 尚未成为稳定公开接口前，真实 thread 的创建与 Work 项目归属已经自动完成，而排序偏好需要在 Desktop 侧设置一次或由当前 Desktop agent 更新。若把 bridge 独立成项目，建议单独仓库维护，不要放进任何全局缓存目录。

## 子 agent（spawn_agent）与线程记录读取

2026-12-16 在 Codex CLI `0.177.4` 实测：`multi_agent` 特性默认启用（feature 列表为 `deprecated true`），Codex 可在 turn 内调用 `spawn_agent` 创建子线程；子线程有独立 `thread.id`，其 `source` 为 `{"subagent":{"thread_spawn":{"parent_thread_id":...,"agent_nickname":...,"agent_path":...}}}`。

### 事件隔离

Codex app-server 在核心新建线程时会通知所有已连接客户端（`codex-rs/core/src/agent/control/spawn.rs` 的 `notify_thread_created`；`codex-rs/app-server/src/lib.rs` 把新线程 listener 挂到所有连接），因此 `ac` 的 WebSocket 会同时收到父线程与子线程事件。

`CodexBackend` 现在：

- 按 `params.threadId` 与 `turnId` 过滤：只有活动父线程/活动 turn 的 `item/agentMessage/delta`、`item/completed`、`turn/completed` 会进入父结果或结束父轮；
- 父线程条目 `subAgentActivity` / `collabAgentToolCall` 中出现的子线程 ID 会记入 `_subagent_thread_ids`，并发出一次 `subagent_thread` 事件（`-v` 显示为 `[subagent] thread=<id> ...`）；
- 已关联子线程的事件带 `subagent: true` 旁路转发（`-v` 显示为 `[subagent] <tool> ...` / `[subagent] step finished ...`），不拼入父文本，也不设置父轮终态；
- 未关联线程（同连接上其它桌面线程的新建事件）直接忽略。

实测（修复前/后）：`ac -b codex` 让 Codex 起子 agent 回复 `SUBAGENT_OK`、父线程回复 `PARENT_DONE`；修复前返回 `SUBAGENT_OK` 并在子线程 `turn/completed` 提前结束；修复后返回 `PARENT_DONE`，`-v` 输出 `[subagent] thread=...`。

### 读取最新记录

```bash
# 父线程的子线程列表（thread/list + parentThreadId，需要 experimentalApi）
ac thread list -s ac_codex_task --json
ac thread list <parent-thread-id>

# 子线程最新记录（thread/items/list，倒序分页）
ac thread items <child-thread-id> --limit 20
ac thread items <child-thread-id> --limit 1 --json
```

协议要点：

- `thread/items/list` 参数 `threadId`、`limit`（1-100）、`sortDirection=desc`、可选 `turnId`/`cursor`；返回 `data` 条目含 `turnId`、`startedAtMs`/`completedAtMs`、`item`，以及 `nextCursor`/`backwardsCursor`。实测对子线程取到最新 `agentMessage`（`SUBAGENT_OK`）。
- `thread/turns/list`（`itemsView=full`）与 `thread/read`（元数据含 `parentThreadId`）也可用；`thread/read` 的 `includeTurns=true` 已被 Codex 标为 deprecated，优先分页接口。
- `thread/list` 默认只返回交互线程；列子线程要传 `parentThreadId`（需 initialize `capabilities.experimentalApi=true`）或显式 `sourceKinds: ["subAgent", ...]`。子线程 ID 也可从本地 `~/.codex/state_5.sqlite` 的 `threads` / `thread_spawn_edges` 或父线程 items 里的 `agentThreadId` / `receiverThreadIds` 获取。
- `transcripts codex` 的索引已改为优先用 rollout 的 `session_meta.id` 作为会话 ID（子线程 rollout 的 `session_meta.session_id` 指向父线程），`transcripts codex view <child-id>` 可单独查看子线程。
