# agent-call 架构

创建日期：2026-09-14
最后更新日期：2026-12-07

## 定位

`agent-call` 提供一个稳定的、有状态的 Agent 调用原语。`ac` 负责会话身份、后端路由、配置绑定和结果输出；Kilo/OpenCode/Codex app-server/ZCode core 负责 Agent 推理、工具执行和真实会话上下文。Flow 只负责顺序、分支和多个 Agent 会话之间的编排。

## 核心模型

```text
用户 / Flow
    │  ac prompt + 外层 conversation_id
    ▼
agent-call
    │  conversation_id → backend_session_id
    ├── Kilo CLI → kilo serve :8038
    ├── OpenCode HTTP → opencode web :8036
    ├── Codex Unix WebSocket → app-server control socket
    └── ZCode v4 channel → core /ws → zcode-agent（会话写 tasks-index，桌面端实时可见）
```

外层 ID 由 `ac` 生成或由调用方提供；后端 ID 永远是内部映射。一次 Flow 可以有一个 `flow_run_id`，但每个 Agent 角色应有自己的 `conversation_id`，避免不同角色上下文串联。

## 设计决策

| 主题 | 选择 | 理由 |
|------|------|------|
| CLI 名称 | `ac`，同时提供 `agent-call` | 日常调用短，完整名称仍便于发现 |
| 会话入口 | `ac "..."` 与 `ac -s ID "..."` | 无额外 `--new` 模式，默认和显式续接语义清楚 |
| 编排传播 | `AC_SESSION_ID` | 串行 Shell/Flow 可以低成本传播上下文 |
| 状态存储 | SQLite | 零额外依赖，跨进程稳定保存映射 |
| 并发控制 | 外层会话文件锁 | 同一 Agent 会话必须串行，不影响不同会话并行 |
| 后端协议 | Kilo CLI + OpenCode HTTP + Codex app-server WebSocket + ZCode core channel | 复用现有服务，不为 `ac` 创建第二个常驻 app-server |
| Codex 默认目录 | `~/work` | 让无显式 `--cwd` 的 Codex thread 自动归入桌面 Work 项目 |
| ZCode 默认目录 | `AC_ZCODE_DEFAULT_CWD`（默认 `~/.agents`） | 落在桌面端已注册项目，不随执行目录漂移；显式 `--cwd` 与已绑定会话优先 |
| ZCode 入口 | core `zcode-agent` channel，而非自起 app-server | 只有 core 创建会话才会写 tasks 索引；这是桌面端实时可见的唯一路径 |
| 桌面可见性 | 真实后端会话 + cwd/workspace 映射 | 不复制消息、不直接写 Desktop 私有缓存 |
| 认证 | 后端环境变量 / 本机 token 文件 | 避免密码进入 shell 历史和进程参数 |
| LLM 管道 | 保持在 `llm` CLI | `llm` 是无状态文本原语，不与 Agent session 混合 |
| 中断控制 | SQLite 控制面 + 进程内 watchdog | 控制命令不需要知道驱动 PID/后端会话 ID；前台、`ac bg`、`ac serve` 三种形态统一 |
| 中断投递 | 后端原生停止（ZCode/OpenCode/Codex/Kilo 子进程） | 直接杀驱动会留下孤儿进程或远端继续执行；原生停止才真正释放资源 |
| 插队语义 | steer = 中断当前轮 + 高优先级入队 | 跨四个后端可统一；与 ZCode 原生 guide（注入同一 product turn）不同，ac 明确结束当前轮 |
| 中断结算 | `interrupted` 终态 + 丢弃软停收尾文本 | 用户意图是停止，不能把后端停止后补的客套话当正常答案 |

## 会话生命周期

```text
无 ID
  → 生成 ac_* 外层 ID
  → 写入 starting 映射
  → 后端创建真实 session
  → 写入 ready 映射

已有 ID
  → 加锁
  → 读取真实 backend_session_id
  → 发送下一轮指令
  → 更新状态
```

会话首次创建时绑定 backend、model、cwd 和 server；后续调用如果显式改变这些字段会失败，并提示创建新的会话。后端失败时保留外层 ID 和失败状态，便于诊断与恢复。

默认状态库是本机用户目录下的 SQLite 文件。编排任务应固定 `AC_STATE_DB`；跨机器共享外层 ID 不属于本地 SQLite 的能力范围，不能通过同步正在写入的数据库实现。

## 事件与结果

Kilo 的 JSONL 事件、OpenCode 的 SSE 事件和 Codex app-server 的 JSONL-over-WebSocket 通知被适配为统一的最小事件结构。OpenCode **v2** 订阅 `/api/event`，事件为 `session.*`（`execution.*`、`step.*`、`text.*`、`reasoning.delta`、`tool.*`、`idle`），按 `data.sessionID` 过滤；**v1** 订阅 `/event?directory=<cwd>`，按 `properties.sessionID` 过滤。Codex 则读取 `item/agentMessage/delta`、`item/completed` 和 `turn/completed`。

当前 CLI 默认只输出最终文本，`--json` 输出外层 ID、后端 ID、配置和文本，避免诊断信息污染 stdout。`-v/--verbose` 将后端实际公开返回的 reasoning、工具调用、step 状态和 session 状态写入 stderr，stdout 契约不变；未公开的隐藏思维链不会被推测或伪造。

```text
Kilo JSONL ───────────────┐
                          ├→ 统一事件 → -v → stderr
OpenCode /api/event SSE ──┘              └→ 最终结果 → stdout
Codex WebSocket events ───┘
```

## 中断与插队控制面

```text
ac interrupt / ac steer / ac stop -s
    │  写 session_control（interrupt_seq / stop_seq 单调递增）
    ▼
run_agent（前台 / bg / serve 任一进程）
    │  watchdog 每 0.5s 读取控制面
    │  发现 seq 增长 → backend.interrupt()
    ├── ZCode: zcode-task.stopGeneration（独立 WS 连接）
    ├── OpenCode v2: POST /api/session/{id}/interrupt
    ├── Codex: turn/interrupt（第二条 app-server 连接）
    └── Kilo: terminate `kilo run` 子进程
    ▼
driver 结算：目标消息 → interrupted；发生 stop → 驱动退出（143）
```

关键约束：

- **单调计数代替布尔标志**：每个回合开始时记下 `interrupt_seq` / `stop_seq` 基线，只有基线之后的增长才算本轮请求；迟到的中断不会误伤下一轮。
- **watchdog 必须在持有后端连接的进程内**：新会话首轮的后端 session ID 只有执行进程知道；外部 CLI 无法可靠地在"会话创建前"定位目标。watchdog 与 `run()` 同进程，后端在拿到活动 ID 后写入实例属性，`interrupt()` 直接使用。
- **后端中断用独立连接**：Codex/ZCode 的读循环独占主连接，watchdog 另起连接发送控制请求，避免与事件读取抢帧；OpenCode 是无状态 HTTP，可直接并发。
- **软停兜底**：ZCode 的 stop 可能中断当前步骤后继续产出收尾文本。`AgentResult.interrupted` 记录本轮是否实际触发过中断，driver 据此把消息记为 `interrupted` 并丢弃收尾文本。
- **会话停止与轮次中断分离**：`interrupt`/`steer` 只影响当前轮，驱动继续消费队列；`stop -s` 置停止位，驱动结算当前轮后退出，pending 默认保留以便下次 `ac serve` 续跑。

## 边界

- `ac` 不复制或重放完整对话历史，真实上下文由 Kilo/OpenCode 保存。
- `ac` 不实现 Flow checkpoint、分支策略或多 Agent DAG。
- Codex 后端不直接操作 Codex Desktop 的 Connector API；桌面端通过共享 app-server thread、cwd→项目映射和 sidebar 偏好发现新任务。`projects=updated_at` 是桌面侧排序设置，不是 app-server 协议字段。
- 本地 SQLite 映射只保证本机稳定；若要跨机器复用同一个外层 ID，需要将映射迁移到共享服务或统一数据库，不能直接 rsync 正在写入的 SQLite。
