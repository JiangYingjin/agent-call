# agent-call 代码结构

创建日期：2026-09-14
最后更新日期：2026-12-07

## 文件映射

| 文件 | 职责 | 如果你要…… |
|------|------|------------|
| `agent_call/cli.py` | 解析 `ac` / `agent-call` 参数并输出结果 | 修改命令参数或输出格式 |
| `agent_call/runtime.py` | 解析外层会话、绑定配置、串行执行 | 修改会话连续性、配置固定或 Python API |
| `agent_call/store.py` | SQLite 映射与每会话文件锁 | 修改状态存储或并发策略 |
| `agent_call/jobs.py` | 后台 job 创建、worker、重试、status/log/wait/stop | 修改后台任务语义或 job 目录结构 |
| `agent_call/inbox.py` | 会话收件箱（SQLite `session_input`）与驱动文件锁 | 修改排队语义、消息状态、steer 优先级或并发策略 |
| `agent_call/control.py` | 会话控制面（SQLite `session_control`）：中断/停止请求、活动回合登记 | 修改跨进程中断、停止语义或竞态基线 |
| `agent_call/driver.py` | 常驻会话驱动：按序消费收件箱、逐轮调用 `run_agent`、轮次边界切换会话、结算中断 | 修改同会话多轮执行、空闲退出或崩溃恢复 |
| `agent_call/handoff.py` | 轮次边界决策（消费 `zusage`/`zhandoff`）、handoff 执行与 `session_handoff` 审计 | 修改 continue/handoff 判定、会话命名、队列迁移或降级策略 |
| `agent_call/worker.py` | worker 入口（`python -m agent_call.worker <job_id>`） | 调试后台执行链路 |
| `agent_call/errors.py` | 可重试错误分类（中断/超时/连接失败） | 调整重试判定 |
| `agent_call/config.py` | 读取 `~/.config/agent-call/config.json` | 增加配置项 |
| `agent_call/backends.py` | Kilo 子进程、OpenCode HTTP 和后端公共类型 | 修改既有后端或公共事件类型 |
| `agent_call/codex_backend.py` | Codex app-server Unix/WebSocket JSON-RPC 适配 | 修改 Codex 握手、thread/turn 生命周期或事件提取 |
| `agent_call/zcode_backend.py` | ZCode core v4 channel（`/ws` + `zcode-agent`）适配 | 修改 ZCode 会话创建、桌面端可见性或协议编解码 |
| `agent_call/events.py` | verbose 事件的人类可读格式化 | 修改 reasoning、工具或生命周期输出 |
| `tests/test_runtime.py` | 外层 ID 到后端 ID 的连续性测试 | 修改运行时契约后先更新这里 |
| `tests/test_events.py` | OpenCode 事件归一化和 verbose 输出测试 | 修改事件格式后先更新这里 |
| `tests/test_opencode_v2.py` | OpenCode v2 事件、模型 ref 与 error 输出测试 | 修改 v2 事件映射或 verbose 输出时先更新这里 |
| `tests/test_cli.py` | CLI 参数别名和解析测试 | 修改命令行选项后先更新这里 |
| `tests/test_store.py` | SQLite 和锁测试 | 修改存储结构后先更新这里 |
| `tests/test_jobs.py` | job 元数据、worker、重试与停止测试 | 修改后台任务后先更新这里 |
| `tests/test_inbox.py` | 收件箱顺序、状态迁移、steer 优先级、legacy 迁移与驱动锁测试 | 修改排队存储后先更新这里 |
| `tests/test_control.py` | 控制面计数、目标消息、活动回合与中断判定测试 | 修改控制面语义后先更新这里 |
| `tests/test_interrupt_backends.py` | 四后端 interrupt 调用形态测试 | 修改后端停止实现后先更新这里 |
| `tests/test_driver.py` | 常驻驱动顺序、运行中追加、失败/中断/停止策略与空闲退出测试 | 修改驱动循环后先更新这里 |
| `tests/test_handoff.py` | 决策映射、降级、R 估计、handoff 执行、队列迁移与驱动切换测试 | 修改 handoff 语义后先更新这里 |
| `tests/test_codex_backend.py` | Codex app-server 协议、默认目录和默认 socket 测试 | 修改 Codex 适配时先更新这里 |
| `tests/test_zcode_backend.py` | ZCode v4 序列化、帧解析、workspace/project 解析与 fake core 流程 | 修改 ZCode 适配时先更新这里 |

## 关键函数

### `agent_call/cli.py`

- `build_parser()`：注册位置参数、`-s/--session`、backend、model、cwd、server、timeout、`-v/--verbose` 和 `--json`。
- `main(argv=None) -> int`：读取 prompt，调用 `run_agent()`，分离 stdout/stderr，并将异常转换为非零退出码。
- `_print_event(event)`：将公开的 reasoning、工具调用和生命周期事件写入 stderr；不输出最终 `text` 事件，避免与 stdout 重复。

### `agent_call/runtime.py`

- `run_agent(prompt, *, session_id=None, backend=None, model=None, cwd=None, server_url=None, timeout=0, store=None, on_event=None, message_id=None, control=None) -> AgentResult`：运行唯一入口；先锁外层 ID，再创建/读取映射，最后调用具体后端；`on_event` 用于实时观测；`message_id` 登记活动回合，`control` 注入控制面（默认同库）。
- `_InterruptWatchdog`：回合执行期间每 0.5s 读 `session_control`；`interrupt_seq`/`stop_seq` 增长时调用 `backend_runner.interrupt()`，失败保持 pending 下个 tick 重试。`AgentResult.interrupted` 记录本轮是否实际触发过中断。
- `Agent.run(prompt, prompt_file="") -> str`：Python API；调用后自动将 `Agent.session_id` 更新为外层会话 ID。
- `prepare_session(session_id, *, backend, model, cwd, server_url, store) -> SessionRecord`：创建或校验会话绑定但不执行回合，供 `ac serve` 初始化。
- `_resolve_session_id(explicit) -> str`：实现 `-s/--session > AC_SESSION_ID > 自动生成`。
- `_normalize_model(model, backend) -> str`：Kilo/OpenCode 将无 provider 前缀规范化为 `gateway/<model>`；Codex 使用 `default` 或原生 Codex 模型名；ZCode 原样保留（空值表示沿用工作区当前模型）。
- `_resolve_server(backend, requested, stored) -> str`：ZCode 的 `ws://` 是「自动探测 core 端口」哨兵，不能当真实 URL 使用。

### `agent_call/inbox.py`

- `SessionInbox.enqueue(conversation_id, text, *, kind="normal", priority=None)`：`BEGIN IMMEDIATE` 分配 `seq` 并写入 `session_input`；`kind=steer` 默认 `priority=100`。
- `next_pending`：按 `priority DESC, seq ASC` 取消息，steer 排在同会话普通 pending 之前。
- `mark_running / mark_done / mark_failed / mark_interrupted / requeue / cancel_pending`：消息状态机；`mark_running` 只允许 `pending → running`；`interrupted` 与 `failed` 分开结算。
- `fail_stale_running(...)`：驱动启动时把上次崩溃遗留的 `running` 标成 `failed`，不自动重跑。
- `driver_lock(...)` / `driver_alive(...)`：独立文件锁，保证同一会话只有一个常驻驱动。

### `agent_call/control.py`

- `SessionControl.state(conversation_id) -> ControlState`：读取中断/停止计数、目标消息和活动回合。
- `request_interrupt / request_stop`：`BEGIN IMMEDIATE` 递增 `interrupt_seq`（stop 同时递增 `stop_seq`），目标取请求时刻的 `active_message_id`。
- `set_active / clear_active`：登记当前回合（消息 ID + PID）；`clear_active(message_id)` 只清匹配项，避免误清下一轮。
- `interrupted_since / stop_requested_since`：用回合基线判断请求是否属于本轮；迟到的请求不会误伤下一轮。
- `clear_stop`：没有驱动/活动回合时清理残留停止位，避免下次 serve 立刻退出。

### `agent_call/driver.py`

- `drive(session_id, runner, *, inbox, idle_timeout, max_turns, stop_on_error, control, runner_for_message, ...) -> (code, turns, reason)`：纯循环，测试可注入 runner；无消息时按 `poll` 休眠，空闲超时/达到轮数/收到停止信号/控制面 stop 时退出。
- 每轮在标记 running 前记录控制面基线，标记 running 后 `set_active`；异常或 `AgentResult.interrupted` 时把消息结算为 `interrupted`，不触发 `stop_on_error`。日志用 `DriveStats.attempts` 编号。
- `main(job_id)`：serve job 入口；读取 meta、占用驱动锁、逐轮调用 `run_agent`，并把 `turns_completed`、`turns_failed`、`turns_interrupted`、`last_activity_at` 写回 job；`stop_requested` 以 143 退出。
- `run_foreground(...)`：`ac serve --foreground` 调试路径。

### `agent_call/store.py`

- `SessionStore.get(conversation_id) -> SessionRecord | None`：读取映射。
- `SessionStore.create(...) -> SessionRecord`：创建 `starting` 状态的外层会话。
- `SessionStore.update(...) -> SessionRecord`：写入 backend session、状态和错误。
- `SessionStore.lock(conversation_id)`：以 SQLite 之外的文件锁保证同一会话串行。

### `agent_call/backends.py`

- `KiloBackend.run(...) -> BackendResult`：执行 `kilo run --format json --auto --attach`，从 JSON 事件提取 `sessionID` 和文本；`interrupt()` 终止子进程。
- 四个后端的 `interrupt()`：Kilo 终止子进程；OpenCode v2 `POST /api/session/{id}/interrupt`（v1 回退 `/session/{id}/abort`）；Codex 第二条 app-server 连接发 `turn/interrupt`；ZCode `zcode-task.stopGeneration`（独立 WS 连接）。
- `OpenCodeBackend.run(...) -> BackendResult`：启动时探测 `/api/info` 判断 API 代际。**v2（2.x server，当前 8036）**走 `POST /api/session` 创建会话 → `POST /api/session/{id}/prompt` → `POST /api/experimental/session/{id}/wait` → `GET /api/session/{id}/message?type=assistant&order=desc`；verbose 时并行监听 `/api/event` SSE，等待失败（含超时）时调用 `/api/session/{id}/interrupt`。**v1（1.x server）**保留原链路：`POST /session` → `POST /session/{id}/message`，监听 `/event?directory=<cwd>`。
- `_normalize_opencode_event(...)` / `_normalize_opencode_v2_event(...)`：将 OpenCode v1/v2 的 reasoning、tool、step 和 session 事件归一化；v2 覆盖 `session.*.delta`、`session.tool.{input.started,called,success,failed}`、`session.execution.*`、`session.idle`。
- `BackendError(..., backend_session_id=...)`：失败时携带已创建的后端 session；`runtime` 会把它写回 `sessions.backend_session_id`，超时/中断后仍可用 `ac -s` 继续同一后端会话。
- `CodexBackend.run(...) -> BackendResult`：连接 Unix/WebSocket app-server，完成 `initialize`、`thread/start`/`thread/resume`、`turn/start`，读取增量消息直到 `turn/completed`。
- `ZCodeBackend.run(...) -> BackendResult`：连接 ZCode core 的 `/ws`，在 `zcode-agent` channel 上 `createSession` → `sendPrompt` → 轮询 `readSession`；会话由 core 写入 tasks-index，桌面端实时可见。协议细节见 `ZCODE.md`。

## 调用链

```text
ac prompt
  → cli.main()
  → runtime.run_agent()
  → SessionStore.lock()
  → SessionStore.get()/create()/update()
  → KiloBackend.run()、OpenCodeBackend.run()、CodexBackend.run() 或 ZCodeBackend.run()
  → 可选 on_event() → stderr verbose
  → AgentResult
  → stdout 文本或 --json

ac serve / ac send
  → cli._cmd_serve()：prepare_session() + create_driver_job()
  → driver.main()：driver_lock() + SessionInbox() + SessionControl()
  → 每条 pending 消息 → runtime.run_agent()（复用同一 backend_session_id）
  → mark_done/mark_failed/mark_interrupted + job meta 心跳

ac interrupt / ac steer / ac stop -s
  → cli._cmd_interrupt/_cmd_steer/_cmd_stop_session()
  → SessionControl.request_interrupt/request_stop（+ inbox steer 入队）
  → run_agent 的 _InterruptWatchdog 发现 seq 增长 → backend.interrupt()
  → driver 按控制面基线结算 interrupted / 退出
```

## 存储

默认数据库：`~/.local/state/ac/state.db`。表 `sessions` 保存外层 `conversation_id`、具体 `backend_session_id`、backend、model、cwd、server 和状态；密码不落库。锁文件位于数据库旁的 `locks/` 目录。

会话队列复用同一数据库：表 `session_input` 保存消息正文、`seq`、`kind`（`normal/steer`）、`priority`、状态（`pending/running/done/failed/interrupted/cancelled`）和结果；老库启动时自动 `ALTER TABLE` 补列。`drivers/` 下的文件锁保证同一会话只有一个常驻驱动。消息正文因此会落库（与 job 的 `prompt_sha256` 策略不同），只应写入允许持久化的指令。

控制面同库另一张表：`session_control` 每会话一行，保存 `interrupt_seq`、`interrupt_reason`、`interrupt_message_id`、`interrupt_at`、`stop_seq`、`stop_at`、`active_message_id`、`active_pid`、`active_started_at`。计数单调递增，不做"消费后清零"；宿主进程异常退出后残留的 `active_*` 不影响新一轮判定。

## 当前默认值

新建会话且没有显式参数或环境变量覆盖时，运行时使用：

```text
backend = opencode
model   = gateway/kilo
```

`ac -m luna-fast ...` 会使用 `gateway/luna-fast`；`ac --backend kilo ...` 可临时回退到 Kilo。已有会话的 backend、model、cwd 和 server 已绑定，修改默认值不会改写已有会话。

Codex 显式调用时的后端专用默认值：

```text
backend = codex
model   = default
cwd     = ~/work
server  = unix://
```

ZCode 显式调用时的后端专用默认值：

```text
backend = zcode
model   = （空，沿用工作区当前模型）
cwd     = AC_ZCODE_DEFAULT_CWD（默认 ~/.agents）
server  = ws://（从 ~/.zcode/server/run/status.json 自动探测）
mode    = yolo（AC_ZCODE_MODE 可改为 guarded / build）
```

## 迅速接手路径

1. 先读项目 README 和本文件，确认 CLI 契约与代码入口。
2. 再读 `ARCHITECTURE.md`，理解外层会话 ID 到后端 session/thread ID 的映射，以及 Kilo/OpenCode/Codex/ZCode 四条链路；ZCode 的协议与桌面端可见性见 `ZCODE.md`。
3. 读 `COMMANDS.md` 和 `backend-benchmark-and-defaults.md`，确认当前默认组合、性能证据与已知限制。
4. 修改后运行单元测试、`compileall` 和 `ac --help`；涉及真实后端时再做一次短提示词冒烟调用。
5. 改动 CLI、默认配置、后端协议或输出格式时，必须同步对应 README 与 docs 下的命令参考。

## 常见修改模式

- 新增 CLI 参数：修改 `agent_call/cli.py`，并在 `README.md`、`COMMANDS.md` 更新示例。
- 新增后端：为协议复杂或依赖独立传输的后端新增模块，保持 `BackendResult`/`BackendError` 契约，再在 `runtime.py` 的 `BACKENDS` 注册，并补协议级 fake transport 测试。
- 修改会话绑定规则：只改 `runtime.run_agent()` 的记录解析与校验，并补充 `tests/test_runtime.py`。
- 修改数据库字段：同步 `store.py` 的建表、`SessionRecord` 和文档中的表结构。

## 验证

```bash
uv run pytest -q
python3 -m compileall -q agent_call tests
ac --help
```
