# ZCode core channel 后端与桌面端可见性

创建日期：2026-11-25
最后更新日期：2026-12-07
状态：现行（基于 ZCode 4.0.0 实测，core 数据目录默认 `~/.zcode/server`）

本文记录 `ac -b zcode` 的实现依据：ZCode 的 core 进程、v4 channel 协议、`zcode-agent` 方法集，以及「为什么只有走 core 才能让 ZCode 桌面端实时看到会话」的实测证据。代码实现见 `agent_call/zcode_backend.py`。

> 整体架构（桌面端 GUI / core / 数据 / 协议的分层与全量 channel、方法面）见 `~/.agents/docs/zcode/zcode-ade-architecture.md`。

---

## 一、结论先行

| 问题 | 结论 |
|------|------|
| `ac` 怎么触发 ZCode 会话 | 连接 core 的 `ws://127.0.0.1:<port>/ws`，在 `zcode-agent` channel 上调 `createSession` / `sendPrompt` / `readSession` |
| 桌面端为什么能看到 | 会话由 core 创建，core 同时写 `tasks` 索引并推送 sessions-index 增量，桌面端任务列表实时刷新 |
| 能不能绕开 core 自起 runtime | 可以跑通对话，但桌面端任务列表**不会**自动出现（见第五节） |
| 需要哪些前置 | core 正在运行；`run/status.json` 有端口；`run/ingress-token` 可读；remote workspace 需要已有 project |

---

## 二、core 与协议

### 2.1 进程与入口

```text
桌面端（Electron，可多端）
        │ SSH 隧道 / 本机
        ▼
core 主机: server-cli.js serve --supervisor   # 守护 + control.sock（status/stop/restart/update）
        └── server-core.js                    # Hono HTTP + WS，127.0.0.1:<port>
              ├── /ws                          # web-remote-replayable 客户端（手机/网页/ac）
              ├── /ws/host                     # desktop-continuous（需 host capability）
              └── zcode-cli 子进程             # 每个 workspace 一个 agent runtime
```

- 端口：`~/.zcode/server/run/status.json` 的 `host` / `port`（随机端口，随版本与启动次数变化，不要写死；`ac` 的 `ws://` 哨兵即读此文件）。
- 认证：除 `/api/server-info` 外，所有 `/mcp` 无关请求都要 `Authorization: Bearer <run/ingress-token>`；loopback 不豁免。
- `run/control.sock`（换行 JSON）只提供 supervisor 命令（`status` / `stop` / `restart` / `update` / `prepare-update` / `uninstall` 等），**没有**会话控制能力。

### 2.2 传输层：SocketProtocol

`/ws` 上的消息是二进制帧，13 字节头 + body：

| 偏移 | 长度 | 含义 |
|------|------|------|
| 0 | 1 | 帧类型，`1` = Regular |
| 1 | 4 | id（uint32BE，客户端发送时为 0） |
| 5 | 4 | ack（uint32BE） |
| 9 | 4 | body 长度（uint32BE） |

### 2.3 应用层：VS Code channel 序列化

body 是两个连续的序列化值：`serialize(header) + serialize(arg)`。

- `header = [100, id, channelName, method]`
- `arg` = 参数数组（服务端 `method.apply(service, arg)`）
- 响应：`[201, id] + result`（成功）、`[202, id] + error`、`[203, id] + errorObj`、`[200]`（连接建立时的 initialize）

序列化标记（与 `@zcode` bundle 内的 `serialize/deserialize` 一致）：

| 标记 | 类型 | 编码 |
|------|------|------|
| 0 | undefined | 无 |
| 1 | string | varint 长度 + UTF-8 |
| 2 | Buffer | varint 长度 + 字节 |
| 3 | VSBuffer | 同上 |
| 4 | Array | varint 长度 + 逐项 |
| 5 | Object | varint 长度 + JSON 文本 |
| 6 | Int | LEB128 varint |

varint 为小端 7-bit（LEB128）。**布尔值归入 Object**（JSON `true`/`false`），不占 Int 分支——这与 VS Code 原实现一致，写错会导致服务端 schema 校验失败。

### 2.4 `zcode-agent` 方法集（本次实测用到）

| 方法 | 参数（第一个元素） | 返回 |
|------|--------------------|------|
| `createSession` | `{workspacePath, workspaceKey, workspaceIdentity?, projectId?, mode, persistence}` | `{session:{sessionId,...}, settings, messages, projection}` |
| `sendPrompt` | `{workspacePath, workspaceIdentity?, sessionId, content, modelSelection?}` | `{sessionId, accepted, stateRevision}` |
| `readSession` | `{sessionId, messageLimit, runtimePolicy?}` | `{messages:[{info:{role,...},parts:[...]}], projection:{status,...}, ...}` |
| `readSessionMessages` | `{sessionId, limit, direction, afterMessageId?}` | `{messages:[...]}` |
| `listSessions` | `{workspace...}` | 会话摘要 |

其它可用方法：`forkSession`、`compactSession`、`goalSession`、`closeSession`、`previewSessionDeletion`、`executeSessionDeletion`、`subscribeSessionsIndexV4` 等（见 bundle 内 `createZCodeAgentService` 的 service 对象）。

### 2.5 消息与 part 结构

`readSession` 返回的消息结构：

```json
{
  "info": {"messageId": "...", "role": "user|assistant", "time": {...}},
  "parts": [
    {"type": "text", "partId": "...", "text": "..."},
    {"type": "reasoning", "partId": "...", "text": "..."},
    {"type": "tool", "callID": "...", "tool": "Bash", "state": {"status": "running|completed|error", "input": {...}}},
    {"type": "step-start"},
    {"type": "step-finish", "reason": "stop", "tokens": {...}}
  ]
}
```

**role 在 `info.role` 里**，不在消息顶层——只读顶层会得到空文本（`ac` 首次冒烟就是这样丢掉了最终答案）。

### 2.6 停止回合（stopGeneration）

`zcode-agent` channel **没有** `interruptSession`（2026-12-04 实测返回 `Method not found: interruptSession`）。可用的停止入口在 `zcode-task` channel：

```text
channel: zcode-task
method:  stopGeneration
params:  {taskId: <sessionId>, workspacePath, workspaceIdentity?, runId?}
结果:    null（facade 内部发 v4 `stop` 命令并 assert ack）
```

- facade 内部调用 `sendConversationCommandV4({type:"stop", payload:{expectedForegroundExecutionId?}, sessionId})`；`expectedForegroundExecutionId` 缺省表示无条件停止。
- `taskId` 就是 ZCode 的 `sessionId`（`sess_*`）；带 `workspacePath` 时 facade 直接构造 target，不依赖桌面端先打开过该任务。
- **stop 是软停**：实测在一次前台 `sleep` 工具执行中调用，projection 先短暂 `idle`，随后 agent 可能开一个新内部 turn 补一句「工具被拒绝」的收尾文本；也可能直接结束且没有任何 assistant 文本。`projection.status` 不一定会变成 `interrupted`。
- `ac` 的处理：中断由执行进程内的 watchdog 调 `stopGeneration`，`AgentResult.interrupted` 标记本轮实际触发过停止；driver 把消息记为 `interrupted` 并丢弃软停后的收尾文本。收尾文本仍留在 ZCode 会话历史里，后续轮次可以看到。
- 用户从桌面端停止时，`zcode-agent` 会话的 `projection.status` 通常会变成 `interrupted`；`ac` 的 `_wait_for_turn` 同时覆盖 `interrupted`、`stop` 后 idle 无文本、正文含中断提示三种收口。

### 2.7 会话重命名与 fork 的通道边界（2026-12-25 实测）

`zcode-agent` 通道可用 `createSession` / `sendPrompt` / `readSession` / `resumeSession`，但**没有** `renameSession` / `forkSession`（调用返回 `Method not found`）。两者都属于 app-control / v4 命令：

- rename：CLI 侧 `app.setCustomSessionTitle`；host 侧通过 v4 `renameSession` 命令转发。
- fork：v4 `forkAssistant`，target 需要 `{rowId: number, entityId: string}`，且要求该行是 `canFork` 的稳定边界；rowId 来自桌面端 conversation projection，`ac` 无法可靠构造。
- TUI `/fork` 是 checkpoint 语义，不等价于按消息边界分叉。

因此 `ac` 提供 `ac rename`（显示层），实现见 `agent_call/session_rename.py`：直接更新 `~/.zcode/cli/db/db.sqlite` 的 `session.title/title_source='custom'` 与 `~/.zcode/v2/tasks-index.sqlite` 的 `tasks.title/title_overridden=1`；只改标题，桌面端刷新后可见。`ac fork` 未实现，需要分叉时使用桌面端或 TUI `/fork`。

---

## 三、桌面端可见性机制

桌面端任务列表的数据源是客户端本地 `~/.zcode/v2/tasks-index.sqlite`，由 core 通过 sessions-index 订阅增量维护。core 只有在**自己创建会话**时才会同步写入：

```text
core createSession
  → prepareSessionCreation → ProjectRepository.reserveCreatedTask(tasks 行)
  → agent runtime session/create
  → sessions-index 推送增量 → 桌面端 UI 实时显示
```

外部的 agent 直接写 `cli/db/db.sqlite` 不会触发这条链路。反过来，core 的 session store 直接读同一个 `db.sqlite`，所以它能看到外部写入的会话——但客户端只对账自己已知的 session id（`sessionsIndexReconcile`），不会主动「发现」新会话。

### 3.1 workspace 身份（决定会话归属）

| 字段 | 值示例 | 说明 |
|------|--------|------|
| `workspacePath` | `<project-dir>` | 项目根目录 |
| `workspaceIdentity` | `remote:server:<host-id>:<project-dir>` | 远端项目身份，桌面端的 `workspace_key` |
| `workspaceKey` | 同 identity（缺省回退 path） | core 的 `resolveWorkspaceKey = identity \|\| path` |

没有 identity 的会话 `workspace_id` 为空，属于「本地会话」，不会出现在 remote 项目任务列表。`ac` 默认从 `tasks-index.sqlite` 的 `workspace_alias`（或 `tasks` 表）按路径反查 identity。

### 3.2 projectId（remote 项目必填）

`ProjectRepository.reserveCreatedTask` 对 remote host 会校验：

- `project` 必须存在（否则 `project.remote-project-required`）；
- 项目必须只有一个 root，且 `root_path === workspacePath`（否则 `cwd-not-in-roots`）。

`ac` 从 `projects JOIN project_roots` 按 `root_path` 反查；也可以显式设置 `AC_ZCODE_PROJECT_ID`。

**自动注册（2026-11-27 起）**：首次用某个新 cwd 时，`createSession` 会被 core 以
`project.remote-project-required` 拒绝，`ac` 随即在 `project` channel 上
`readProjects` → `saveProject({name, roots:[cwd]})` 注册项目（同名冲突时加 `-2`、`-3`
后缀），然后带新 `projectId` 重试。因此 `ac -b zcode --cwd <任意目录>` 不再要求
先在桌面端手动加项目；设 `AC_ZCODE_AUTO_PROJECT=0` 可关闭自动注册并保留原报错。
自动注册的项目会出现在桌面端项目列表，不需要时可在桌面端删除。

---

## 四、`ac` 的调用链

> 不传 `--cwd` 时默认目录由 `AC_ZCODE_DEFAULT_CWD` 决定（默认 `~/.agents`），建议改成你在桌面端已注册的项目目录。

```text
ac -b zcode "任务"
  → ZCodeBackend.run()
  → _resolve_endpoint()       # status.json 端口 + ingress-token
  → WS /ws (Bearer)
  → createSession(workspace + projectId + mode)      # 无 backend_session_id 时
  → sendPrompt(workspace + sessionId + content)
  → 轮询 readSession(profile=full, messageLimit=500)
      ├─ 事件 diff：reasoning / tool / step-finish / status → -v
      ├─ 中断请求（ac interrupt/steer/stop）→ watchdog → zcode-task.stopGeneration
      └─ projection.status ∈ {idle, completed} 且出现 assistant 文本 → 完成
  → stdout 最终文本；backend_session_id = ZCode sessionId
```

续接时 `ac` 先 `readSession` 拿已有消息数作为基线，只提取新增的 assistant 消息。

不传 `--cwd` 时，ZCode 后端使用 `AC_ZCODE_DEFAULT_CWD`（默认 `~/.agents`），
不随执行目录漂移；显式 `--cwd` 与已绑定会话仍优先。该默认由
`agent_call/runtime.py::_resolve_cwd` 决定，Codex 后端为 `~/work`，其它后端为当前目录。

---

## 五、为什么不走 app-server（实测记录）

两条备选路线都试过：

1. `zcode --prompt ... --json --surface desktop`
   - 能落库、能输出 JSON（sessionId/response/usage），但 `session.workspace_id` 为空；`ZCODE_WORKSPACE_IDENTITY` 环境变量不影响持久化。
2. `zcode.cjs app-server --stdio --surface desktop` + `session/create`
   - 传 `workspace.workspaceIdentity` 后 `workspace_id` 正确（可与桌面端会话同构），但桌面端任务列表**不会出现**；刷新 UI 之后仍然没有（`tasks-index` 里查不到）。
   - 附带成本：需要自己响应反向 RPC（`session/requestRuntimePreferences`、`session/readReplyLanguage`、`interaction/requestOfficialMcpAuthHeaders` 等），协议面更大。

因此最终选择 core channel：它一次解决「真实会话 + 桌面端可见 + 流式事件」。

---

## 六、运维与排查

| 现象 | 检查 |
|------|------|
| `无法读取 ZCode core 状态` | core 是否在跑：`status.json` 的 `state=ready`；主机重启后 core 通常不自启，需要桌面端重连拉起 |
| `401 Ingress authentication required` | `run/ingress-token` 是否可读；`AC_ZCODE_TOKEN_FILE` 是否指对 |
| `project.remote-project-required` | 该目录还没有桌面端项目；`ac` 会自动注册并重试（`AC_ZCODE_AUTO_PROJECT=0` 时关闭）；也可先在桌面端打开工作区或设 `AC_ZCODE_PROJECT_ID` |
| `ZCode Agent runtime is not running` | 会话所属 workspace 还没有 runtime；`ac` 用 `start-if-needed` 会自动拉起，`existing-only` 只读接口会报这个错 |
| 会话创建了但桌面端看不到 | 检查会话 `workspace_id` 是否等于 `tasks-index` 的 `workspace_key`；`ac` 的 `-v` 会显示 status 事件但不会打印 identity |
| 桌面端看到空标题任务 | `createSession` 已写 tasks 行；`sendPrompt` 后才会产生标题与消息 |

### 6.1 手工探测

```bash
# 端口 / 版本 / runningTaskCount
cat ~/.zcode/server/run/status.json

# 最近任务（桌面端 UI 同源）
sqlite3 "file:$HOME/.zcode/v2/tasks-index.sqlite?mode=ro" \
  "SELECT task_id, substr(title,1,24), task_status FROM tasks ORDER BY updated_at DESC LIMIT 5;"

# 会话正文（含 workspace_id）
sqlite3 "file:$HOME/.zcode/cli/db/db.sqlite?mode=ro" \
  "SELECT id, directory, workspace_id, substr(title,1,24) FROM session ORDER BY time_created DESC LIMIT 5;"
```

### 6.2 版本敏感性

- 协议来自 4.0.0 的 `server-core.js`（`SocketProtocol` / `ChannelServer` / `ProxyChannel`）与 `@zcode/session-control` 包；升级 ZCode 后建议重跑一次真实冒烟（`ac -b zcode --cwd 项目目录 "只回复 OK"`）并确认任务出现在桌面端。
- `createSession` 的 `persistence: immediate` 表示创建即落库；若改成 `deferred`，会话在第一条输入前不会写 `session` 表。
- 同一 workspace 的多个 `ac` 会话可并行；同一 ac 外层会话仍由文件锁串行。

---

## 七、实测证据（2026-11-25）

| 步骤 | 证据 |
|------|------|
| core 通道 | `createSession` 返回 `sess_*`，`sendPrompt` 返回 `accepted=true` |
| 落库 | `session` 表 `workspace_id=remote:server:<host-id>:<project-dir>` |
| 任务索引 | `tasks` 表出现对应 `sess_*`，`title=只回复两个字：收到`，`task_status=completed` |
| 桌面端 UI | 桌面端项目任务列表出现「只回复两个字：收到」且标记为刚刚完成 |
| ac 冒烟 | `ac -b zcode --cwd <project-dir> "只回复两个字：收到"` → stdout `收到`，rc=0 |
| ac 续接 | 同一 `-s` 再问「刚才我说了什么？」→ 回答原句，上下文连续 |
| app-server 对照 | 同参数创建会话后刷新桌面端，UI 不出现该任务（`tasks` 表无记录） |
| 自动注册项目（2026-11-27） | `ac -b zcode --cwd ~/work/zcode-ac-autoproj "只回复两个字：收到"` → 首次 createSession 报 `project.remote-project-required`，自动 `saveProject` 后重试成功，`projects` 表出现 `zcode-ac-autoproj`，stdout `收到` |
