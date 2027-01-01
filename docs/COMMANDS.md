# `ac` 命令参考

创建日期：2026-09-14
最后更新日期：2027-01-01

## 主调用

```text
ac [OPTIONS] [PROMPT]
agent-call [OPTIONS] [PROMPT]
```

执行一轮 Agent 指令。没有 `-s/--session` 且没有 `AC_SESSION_ID` 时创建新的外层会话；有会话 ID 时继续该会话。

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `PROMPT` | 从 stdin 读取 | Agent 指令 |
| `-s, --session ID` | 空 | 显式指定 ac 外层逻辑会话 ID |
| `-b, --backend {kilo,opencode,codex,zcode}` | `AC_BACKEND` 或 `opencode` | 选择后端 |
| `-m, --model MODEL` | `AC_MODEL` 或 `gateway/kilo` | 模型；无 provider 前缀时自动加 `gateway/`（ZCode 后端不做该规范化） |
| `--cwd PATH` | `AC_CWD`；否则 **ZCode `~/.agents`**、Codex `~/work`、其他后端当前目录 | 首次创建会话时绑定工作目录；项目代码建议用绝对路径读写，避免把会话 cwd 绑定到单个仓库 |
| `--server URL` | 按 backend 选择 | 首次创建会话时绑定服务地址 |
| `--timeout SECONDS` | `0` | 执行超时；0 表示不限制 |
| `--retry N` | `0` | 只重试可重试错误（流式中断/超时/连接失败） |
| `-d, --detach` | 配置文件 `detach_default` | 后台执行并立即返回 job id；别名 `ac bg` |
| `--no-detach` | — | 强制前台执行，覆盖配置 |
| `-v, --verbose` | 关闭 | 将公开 reasoning、工具调用和生命周期事件写入 stderr |
| `--event-json` | 关闭 | 将结构化事件以 `AC_EVENT <json>` 行写入 stderr（仅前台，供编排器消费） |
| `--json` | 关闭 | 输出一个 JSON 对象 |

内置默认组合为 `backend=zcode`；ZCode 实际使用 `AC_ZCODE_MODEL=main`。`model=gateway/kilo` 仍是 OpenCode/Kilo 的通用默认值，接入自己的网关时请用 `AC_MODEL` 或 `--model` 指定实际模型名。

Codex 后端使用 `model=default` 作为内部占位值，表示不在 `thread/start` 和 `turn/start` 中覆盖模型，由 app-server 当前配置决定。传入 Codex 模型名时会原样传递；不能传 `gateway/...` 或 `kilo/...` 网关模型名。

ZCode 后端默认模型 `main`（`AC_ZCODE_MODEL` 可覆盖），默认权限模式 `yolo`（完全访问）。模型名支持三种写法：`main`（自动反查 provider）、`providerId/modelId`、`model$level`（例如 `main$max`）；reasoning level 默认取会话模型目录里的 `max`，可用 `AC_ZCODE_REASONING_LEVEL` 覆盖。

`--cwd` 指向桌面端已打开的项目目录时，`ac` 会从 `tasks-index.sqlite` 自动解析 workspace identity 与 project id，新会话会实时出现在桌面端任务列表；不是已注册项目时会通过 `project` channel 自动注册后重试（`AC_ZCODE_AUTO_PROJECT=0` 关闭）。

## 示例

新会话：

```bash
ac "分析当前项目结构"
```

显式续接：

```bash
ac -s ac_01k7abc "根据刚才的分析继续实施"
```

环境变量续接：

```bash
(
  export AC_SESSION_ID=researcher
  export AC_STATE_DB="$HOME/.local/state/ac/state.db"
  ac "完成第一步调研"
  ac "继续调研并形成结论"
)
```

`AC_STATE_DB` 在同一编排任务中必须保持不变；它保存外层 ID 到后端 `ses_*` ID 的映射。改变状态库会使相同外层 ID 看起来像新会话。

如果 OpenCode 返回 401，确认 `OPENCODE_SERVER_PASSWORD` 与 OpenCode 服务端一致（本机装了 `pass` 时会回退读取 `opencode/web/password` 条目）。OpenCode 默认用户名为 `opencode`，可用 `OPENCODE_SERVER_USERNAME` 覆盖。服务管理器注入的环境变量不会自动继承到手工启动的 `ac` 进程，必要时显式导出。

OpenCode（默认端口 8036）：

```bash
ac --backend opencode --model luna-fast --cwd ~/work "检查项目状态"
```

过程观测：

```bash
ac -v --backend opencode --model luna-fast "检查项目状态"
```

`-v` 的过程输出在 stderr，最终文本仍在 stdout；只有后端实际返回的公开 reasoning 事件才会显示，不承诺提供隐藏思维链。Kilo 读取 JSONL 事件；OpenCode v2 监听 `/api/event`（`session.reasoning.delta`、`session.tool.*`、`session.step.*`、`session.execution.*`），v1 监听 `/event?directory=<cwd>`。

`--event-json` 把同一批过程事件以单行 `AC_EVENT <json>` 写到 stderr，仅前台可用（与 `-d` 互斥），供 Sortie 等编排器逐行消费；事件类型包括 `session_status`、`reasoning_delta`、`tool_use`、`step_finish`、`error` 等，`step_finish` 按 part id 去重避免 token 重复累计。最终结果仍由 stdout 的 `--json` 对象给出。

OpenCode 后端会自动探测 API 代际（`/api/info`），v2 使用 `/api/session`、`/api/session/{id}/prompt`、`/api/experimental/session/{id}/wait`、`/api/session/{id}/message`。`--timeout` 到期会调用 `/api/session/{id}/interrupt`，并把已创建的后端 session 写回状态库，之后可用 `ac -s <外层会话> ...` 继续同一后端会话。

Codex app-server：

```bash
# 默认连接 ~/.codex/app-server-control/app-server-control.sock
ac --backend codex --model gpt-5.6-luna "只回复 OK"

# 显式指定工作目录；同一外层会话后续仍固定该目录
ac --backend codex --cwd ~/work -s codex_task "继续刚才的任务"
```

Codex 调用顺序是 `initialize` → `initialized` → `thread/start` 或 `thread/resume` → `turn/start`，随后读取 `item/agentMessage/delta` 与 `turn/completed`。Unix socket 传输使用 WebSocket Upgrade；不会为了每次 `ac` 调用再启动一个 Codex CLI 或 app-server。

ZCode core：

```bash
# 在桌面端已有项目目录里触发会话；任务会实时出现在 ZCode 桌面端
ac -b zcode --cwd <project-dir> "梳理这个项目的状态"

# 续接同一 ac 外层会话（映射到同一个 ZCode sessionId）
ac -s ac_xxx "接着刚才的结论继续"

# 只读探测 core 状态
cat ~/.zcode/server/run/status.json
```

ZCode 调用顺序是 `createSession` → `sendPrompt`（携带 `mode` 与 `modelSelection.options.reasoningLevel`）→ 轮询 `readSession` 直到 projection 进入 idle/completed 且出现 assistant 文本；`status=error` / `interrupted`、以及正文里的「流式响应被中断」都会抛错，不再空等到超时或伪装成功。连接地址来自 `run/status.json`（`AC_ZCODE_SERVER=ws://` 哨兵），认证来自 `run/ingress-token`。remote 项目目录必须先在桌面端打开过（存在 project 与 root），否则会报 `project.remote-project-required`。

JSON：

```bash
ac --json "输出当前项目的顶层目录"
```

成功时 stdout 类似：

```json
{"session_id":"ac_...","backend_session_id":"ses_...","backend":"opencode","model":"gateway/kilo","cwd":"~/work","status":"completed","text":"..."}
```

## 后台任务

```bash
ac --detach -b zcode --cwd ~/.agents -s task1 "指令"   # 返回 job id
ac bg -b zcode --cwd ~/.agents -s task2 "指令"          # 等价
ac jobs [--limit N] [--json]
ac status <job> [--json]
ac log <job> [-f]
ac wait <job> [--timeout S] [-q]
ac stop <job> [--force]
```

job 目录为 `~/.local/state/agent-call/jobs/<job_id>/`：`meta.json`（含 `attempts`、`prompt_sha256`，不含明文）、`output.log`、成功时 `result.json`。`<job>` 支持完整 id、唯一前缀和 `last`。同一 session 的 job 串行；不同 session 并行。

`ac wait` 对普通 job 等到 worker 终态（done/failed/interrupted）。对 `kind=serve` 的常驻驱动（`ac steer` / `ac send` 自动启动的 serve job），等到 inbox 队列清空（无 pending/running 消息）即返回 `status=idle`、`wait_result=idle`，不再等 `idle_timeout`；退出码 0 表示最近一条消息为 done 或尚无消息，1 表示最近消息失败/中断。要停常驻驱动用 `ac stop`。

## 会话队列（serve / send / inbox）

```bash
ac serve -s task1 [-b BACKEND] [-m MODEL] --cwd DIR \
  [--idle-timeout 3600] [--max-turns N] [--stop-on-error] [--foreground] [--json]
ac send -s task1 "指令" [--wait] [--timeout S] [--no-start] [--idle-timeout S] [--json]
ac queue -s task1 "指令"          # send 的别名
ac inbox -s task1 [--limit N] [--status STATE] [--json]
ac requeue <message-id>
ac interrupt -s task1 [--wait] [--timeout S] [--json]
ac steer -s task1 "指令" [--wait] [--timeout S] [--no-start] [--json]
ac stop -s task1 [--discard-pending] [--timeout S] [--json]
```

- `serve` 初始化/校验会话并拉起常驻驱动 job（`kind=serve`）；`--idle-timeout 0` 表示常驻，`--foreground` 仅调试用。
- `send` 入队后立即返回消息 ID；驱动忙时消息按 `seq` 排队，当前轮结束后才执行，不打断当前轮。驱动不在时自动拉起（`--no-start` 关闭）。
- 同一会话仅一个驱动，由 `<AC_STATE_DB 目录>/drivers/` 下的文件锁保证；消息正文存同一数据库的 `session_input` 表。消息状态为 `pending/running/done/failed/interrupted/cancelled`，`inbox --status` 可按其中任一过滤。
- `send --wait` 等待该消息进入终态并输出结果；成功 0，失败 1，等待超时非零。
- 驱动异常退出时，执行中的消息标记 `failed`，不自动重跑（避免重复副作用）；用 `requeue` 显式重新入队。
- `ac stop <serve-job>` 停驱动：SIGTERM 后宽限 10 秒，仍未退出则 SIGKILL；当前轮可能被强制中止。按会话停止用 `ac stop -s`（见下节），它走控制面而不是直接发信号。

## 中断、插队与停止（interrupt / steer / stop -s）

```bash
ac interrupt -s task1                 # 只停当前正在执行的回合，驱动和队列保留
ac interrupt -s task1 --wait          # 等当前回合真正退出（默认最多 30s）
ac steer -s task1 "先改成方案 B"      # 中断当前轮，并让这条消息成为下一条
ac steer -s task1 "..." --wait        # 等这条插队消息执行完并输出结果
ac stop -s task1                      # 停止整个会话驱动；当前轮中断，pending 保留
ac stop -s task1 --discard-pending    # 停止并取消所有排队消息
```

语义与状态：

- `interrupt`：请求停止当前回合。消息进入 `interrupted` 终态（不是 `failed`，不触发 `--stop-on-error`，也不计入完成轮次）。没有活动回合时是幂等 no-op。
- `steer`：先以高优先级入队（`kind=steer`、`priority=100`），再请求中断当前回合；驱动在中断收口后立即执行它，排在所有普通 pending 之前。没有活动回合时只做插队，不产生中断。
- `stop -s`：设置停止请求并中断当前回合；驱动在处理完当前轮后以 `stop_requested` 退出（job `status=interrupted`、exit 143）。pending 默认保留，之后重新 `ac serve` 可继续消费；`--discard-pending` 会把它们标成 `cancelled`。
- 控制面是同一 SQLite 库的 `session_control` 表：每会话一行，`interrupt_seq` / `stop_seq` 单调递增，带 `interrupt_reason`、目标消息和活动 PID。`ac` 的三种执行形态（前台 `ac -s`、`ac bg`、`ac serve`）都由 `run_agent` 内置的 watchdog 消费控制面，不依赖驱动 PID。
- 各后端中断实现：ZCode 用 `zcode-task.stopGeneration`（v4 `stop`，独立连接发送）；OpenCode v2 用 `POST /api/session/{id}/interrupt`；Codex 用 `turn/interrupt`（第二条连接）；Kilo 终止 `kilo run` 子进程。
- ZCode 的 stop 是"软停"：可能中断当前工具后仍补一句收尾文本。ac 一旦在当前轮实际触发过中断，就把该消息记为 `interrupted` 并丢弃这段收尾文本，避免它被当成正常答案。
- 中断/停止请求只影响请求时刻的活动回合；迟到请求不会误伤下一轮（每个回合在开始时记录 `interrupt_seq` 基线）。

## 轮次边界 handoff（should-handoff / handoff / --auto-handoff）

```bash
ac should-handoff -s task1 [--remaining-turns N] [--price-mode MODE] [--timeout S] [--json]
ac handoff -s task1 [--intent PATH] [--handoff-doc PATH] [--remaining-turns N] [--json]
ac serve -s task1 ... --auto-handoff [--remaining-turns N] [--handoff-intent PATH]
  [--handoff-doc PATH] [--handoff-price-mode MODE] [--handoff-timeout S]
```

- 决策消费 `zhandoff --session <backend_session_id> --remaining-turns N --json`（内部调用 `zusage`）；ac 不复制价格/成本公式。
- 输出字段：`action`（`continue|handoff`）、`context`、`remaining_turns`（`r_source`）、`requests_per_turn`、`cache_hit_rate`、`threshold`（C\*）、`hard_guard`、`savings_usd`、`zhandoff_verdict`、`zhandoff_bin`、`zhandoff_overridden`、`degraded`。
- 映射：`context ≥ hard_guard`（约 60% 窗口）或 `context ≥ C*` → `handoff`；`R≤1` → `continue`；达到 C* 的 80% 只提示准备交接。硬护栏优先于 `R≤1`。
- R 优先级：`--remaining-turns` > `--max-turns` 剩余 > pending 条数 > 5。队列深度只有 1 条时 R=1，会继续；长任务应显式传 R。
- 降级：非 ZCode 后端、无 backend session、zusage/zhandoff 缺失/超时/坏 JSON 一律 `continue`，`degraded=true`，不阻塞队列。
- `--auto-handoff` 只在“有下一条 pending、尚未标记 running”的轮次边界决策；`handoff` 时创建 `<session>-N`，新会话首条消息引用 INTENT/HANDOFF，旧 pending 消息保持 id 迁移，旧会话 `status=handoff`。
- 迁移后 `ac send --wait` 仍按消息 id 跟随；`ac send -s <旧会话>` 拒绝并提示新会话；`ac inbox` 末尾显示 `handoff →/←` 事件。
- 驱动切换后同时持有新会话驱动锁，避免 `ac send` 误判无驱动而重复拉起。
- 测试注入：`AC_ZHANDOFF_BIN=/path/to/fake`；决策、驱动日志、`session_handoff` 审计和交接提示都会记录 `zhandoff_bin`，覆盖默认二进制时标注「可能是测试替身，数字不代表真实会话」；默认观测超时 5 秒。

## 任务内继续（continue / next）

```bash
ac continue -s task1 "<下一步指令>" [--handoff-tokens 400000] \
  [--intent PATH] [--handoff-doc PATH] [--price-mode MODE] [--timeout S] [--json]
ac next ...   # 别名
```

- 模型/人调用一次表示“任务未完成，继续”；不调用表示停止。**没有轮次/计数**：停止条件是 INTENT 验收通过、阻塞或人工停止。
- 读 `zhandoff` 的当前上下文 C：`C ≥ --handoff-tokens`（默认 400000）或 `≥ hard_guard`（约 60% 窗口）且后端为 ZCode → 创建新会话 `<session>-N`，交接 prompt 引用 `--intent/--handoff-doc` 并包含下一步；否则在同一会话继续。
- 用现有 `create_job` 启动**一次**后台执行，立即返回 job id；**不支持 `--wait`**（下一次执行会等当前回合释放会话锁，`--wait` 会死锁）。
- 同会话继续不需要更新 HANDOFF；新会话由交接 prompt 自动引用 INTENT/HANDOFF。
- 降级：非 ZCode、无 backend session、zusage/zhandoff 失败 → 同会话继续，`action=degraded`。
- 拒绝：会话已 `status=handoff`；或该会话有 live `serve` 驱动（避免两个消费者）。目标模式链不要用 `ac serve` 当入口。
- 输出：`requested_session_id`、`session_id`、`backend_session_id`、`action`（`same|handoff|degraded`）、`reason`、`job_id`、`context`、`hard_guard`、`handoff_tokens`、`new_session_id`、`zhandoff_bin`、`zhandoff_overridden`。

## Codex 线程与子 agent 记录（thread）

```bash
ac thread list [PARENT_THREAD_ID | -s AC_SESSION] [--limit N] [--cursor C] [--server URL] [--json]
ac thread items [THREAD_ID | -s AC_SESSION] [--turn TURN_ID] [--limit N] [--cursor C] [--asc] [--server URL] [--json]
```

- `thread list`：列出 Codex 父线程的直接子线程（子 agent）。传 `-s <ac会话>` 时从状态库解析该会话绑定的 `backend_session_id`；也可直接传父线程 ID。内部调用 app-server `thread/list` 并带 `parentThreadId`，initialize 自动声明 `capabilities.experimentalApi=true`（该过滤需要 experimental 能力）。
- `thread items`：读取线程最新记录。默认 `--limit 20`、倒序（最新在前）；`--asc` 改正序；`--turn` 限定某个 turn；`--cursor` 翻页。内部调用 `thread/items/list`，不读 rollout 文件。
- `--json`：`thread list` 输出 `{"parent_thread_id": "...", "data": [...], "nextCursor": ...}`；`thread items` 输出 `{"thread_id": "...", "data": [...], "nextCursor": ..., "backwardsCursor": ...}`。
- 人类可读输出：每条记录按 `[assistant]` / `[user]` / `[reasoning]` / `[command]` / `[subAgentActivity]` / `[collabAgentToolCall]` 等标签展示；有下一页时在 stderr 打印 `[ac] next_cursor=...`。
- 子 agent 关联：`ac -b codex` 运行时，父线程事件里的 `subAgentActivity.agentThreadId` / `collabAgentToolCall.receiverThreadIds` 会触发一次 `[subagent] thread=<child-id> ...` 事件；子线程自身的工具/结束事件带 `subagent` 标记，不参与父线程文本拼接与 `turn/completed` 判定。

示例：

```bash
ac thread list -s ac_codex_subagent_probe_2
ac thread items 01a27c48-11f1-74e2-840e-b3916128f068 --limit 20
ac thread items 01a27c48-11f1-74e2-840e-b3916128f068 --limit 1 --json
```

## 配置文件

`~/.config/agent-call/config.json`（`AC_CONFIG` 可覆盖）：

```json
{
  "backend": "zcode",
  "model": "main",
  "cwd": "~/your-project",
  "detach_default": false,
  "servers": {"kilo": "http://127.0.0.1:8038", "opencode": "http://127.0.0.1:8036"}
}
```

`servers` 按后端登记服务地址，`model` 提供全局默认模型。优先级：命令行 > 环境变量（`AC_BACKEND` / `AC_MODEL` / `AC_CWD` / 各后端 `AC_*_SERVER`）> 配置文件 > 内置默认。

## 退出码

| 退出码 | 含义 |
|--------|------|
| `0` | Agent 成功完成 |
| `1` | 参数、会话映射、后端或网络错误；流式中断、超时、连接失败均为非零 |
| `2` | argparse 参数错误 |
| `130` | `ac bg` / `ac wait` 的回合被用户中断；`ac wait` 被 Ctrl-C 中断 |
| `137` / `143` | `ac stop` 强制/优雅停止 worker；`stop -s` 的驱动以 143 退出 |

`ac wait <job>` 的退出码等于 worker 的真实退出码；job 失败时 `meta.exit_code` 同样非零。`kind=serve` 的 job 在队列清空时返回 `status=idle`：退出码 0 = 最近消息 done 或无消息，1 = 最近消息失败/中断。

## Codex 与桌面 Work 项目

Codex thread 的 `cwd=~/work` 会被桌面端映射到 Work 项目；这是共享 app-server 的持久 thread 归属，不是把消息复制到另一个聊天数据库。桌面排序由 Codex Desktop 的 sidebar 偏好控制：`manual` 使用保存的手动顺序，`updated_at` 按项目/会话最近更新时间排序。当前桌面端可通过 `codex_app__update_sidebar_preferences` 设置 `projects=updated_at`；普通 shell 中的 `ac` 没有直接调用该桌面 Connector 的权限，因此代码只负责创建真实 thread，并保留桌面同步边界，不关闭桌面进程、不改全局私有缓存。
