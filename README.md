# agent-call / `ac`

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/JiangYingjin/agent-call/actions/workflows/ci.yml/badge.svg)](https://github.com/JiangYingjin/agent-call/actions/workflows/ci.yml)

`ac` 是一个最小的有状态 Agent 调用原语：它把稳定的外层会话 ID 映射到 Kilo、OpenCode、Codex app-server 或 ZCode core 的具体会话，并让同一会话可以跨进程连续执行。

**主仓库：[gitea.jyj.cx/j/agent-call](https://gitea.jyj.cx/j/agent-call)** · 镜像：[github.com/JiangYingjin/agent-call](https://github.com/JiangYingjin/agent-call)

## 安装

```bash
git clone https://gitea.jyj.cx/j/agent-call.git
cd agent-call
uv tool install --editable .
```

开发时可用 `uv run --with pytest pytest`，或先 `uv sync --group dev` 再 `uv run pytest`。

## 选择后端（只需一个）

四个后端彼此独立：**只启动你要用的那一个即可工作**，其余后端只有显式 `-b/--backend` 选择时才会连接。下面的环境变量都可以写进 shell 配置或 `~/.config/agent-call/config.json`。

### OpenCode（可选后端）

```bash
export AC_BACKEND=opencode
export AC_OPENCODE_SERVER=http://127.0.0.1:8036   # OpenCode Web/API 地址
export OPENCODE_SERVER_USERNAME=opencode           # 可选，默认 opencode
export OPENCODE_SERVER_PASSWORD=<your-password>    # 服务端启用了 Basic auth 时必填
export AC_MODEL=<provider>/<model>                 # 你的 OpenCode provider 与模型，例如 anthropic/claude-sonnet-4

ac --cwd "$PWD" "只回复两个字：收到"
```

### Kilo

```bash
export AC_BACKEND=kilo
export AC_KILO_SERVER=http://127.0.0.1:8038        # kilo serve 地址
export AC_KILO_BIN=kilo                            # kilo 可执行文件路径
export AC_KILO_USERNAME=kilo                       # 可选，服务端默认 kilo/kilo
export AC_KILO_PASSWORD=kilo
export AC_MODEL=<model>                            # Kilo 服务端提供的模型名

ac --cwd "$PWD" "只回复两个字：收到"
```

### ZCode（默认后端；本机装有 ZCode 桌面端时）

```bash
export AC_BACKEND=zcode
export AC_ZCODE_SERVER=ws://                       # ws:// 表示从 ~/.zcode/server/run/status.json 自动探测
export AC_ZCODE_MODEL=<provider>/<model>           # 也可写 model$reasoningLevel
# token 默认读取 ~/.zcode/server/run/ingress-token；也可用 AC_ZCODE_TOKEN 或 AC_ZCODE_TOKEN_FILE

ac --cwd "$PWD" "只回复两个字：收到"
```

ZCode 后端会复用常驻 core，不会启动第二个 agent；`--cwd` 指向的目录需要已在 ZCode 桌面端注册为项目（`AC_ZCODE_AUTO_PROJECT=1` 时 ac 会自动注册）。

### Codex（本机装有 Codex app-server 时）

```bash
export AC_BACKEND=codex
export AC_CODEX_SERVER=unix://                     # 或 unix:///绝对路径、ws://、wss://
export AC_CODEX_MODEL=<codex-model>                # 省略时使用 app-server 默认模型

ac --cwd "$PWD" "只回复两个字：收到"
```

## 快速开始

```bash
# 默认后端是 ZCode；未传 -b 时走 ZCode
ac --cwd "$PWD" "分析当前项目结构"

# 显式选择其它后端
ac -b opencode -m <provider>/<model> --cwd "$PWD" "分析当前项目结构"

# 显式继续一个 ac 外层会话
ac -s ac_xxx "根据刚才的分析继续实施"

# 在 Flow 中串行复用同一个会话
(
  export AC_SESSION_ID=researcher
  export AC_STATE_DB="$HOME/.local/state/ac/state.db"
  ac "完成第一步调研"
  ac "继续调研并整理结论"
)

# 选择 Codex app-server；-b 是 --backend 的简写
ac -b codex --model <codex-model> "检查当前项目"

# 选择 ZCode core：会话由 core 创建，ZCode 桌面端任务列表实时出现
ac -b zcode --cwd "$PWD" "梳理这个项目的状态"

# 查看 Agent 公开返回的 reasoning、工具调用和生命周期事件
# 过程信息写 stderr，最终答案仍写 stdout
ac -v -b opencode -m <provider>/<model> "检查当前项目"
```

> 模型名必须匹配所选后端的实际命名：OpenCode 使用 `provider/model`；Kilo 使用服务端模型名；ZCode 使用 `provider/model` 或 `model$level`；Codex 使用 Codex 模型名。仓库里的默认模型值（`gateway/kilo` / `main`）是作者环境的示例别名，换环境时请用 `-m/--model` 或 `AC_MODEL` 覆盖。

## 后台任务（jobs）

```bash
# 立即返回 job id，worker 在独立会话里运行
ac --detach -b zcode --cwd "$PWD" -s ac_task_1 "整理今天的调研结论"
ac bg -b zcode --cwd "$PWD" -s ac_task_2 "生成周报草稿"     # 等价别名

ac jobs                        # 最近任务：id/session/backend/status/耗时
ac status <job>                # 状态、退出码、session、attempts
ac log <job>                   # 输出日志
ac log <job> -f                # 跟随到结束
ac wait <job>                  # 阻塞等待；普通 job 等终态，serve job 队列清空即返回 idle；退出码 = 真实/最近消息结果
ac stop <job>                  # SIGTERM，必要时 SIGKILL
ac interrupt -s <session>      # 中断正在跑的 bg 回合（job -> interrupted, exit 130）
ac rename -s <session> "<标题>"   # 重命名 ZCode 会话标题（写会话库 + tasks-index，桌面端刷新后可见）
```

- job 目录：`~/.local/state/agent-call/jobs/<job_id>/`，含 `meta.json`、`output.log`、成功时的 `result.json`。
- `meta.json` 只记 `prompt_sha256`，不存明文 prompt。
- `ac wait <job>` 对普通 job 等 worker 终态；对 `kind=serve` 的常驻驱动（`ac steer`/`ac send` 自动启动的 serve job）在队列清空（inbox 无 pending/running 消息）时返回 `status=idle`（`wait_result=idle`，退出码 0=最近消息 done 或无消息、1=最近消息失败/中断），不再等 idle_timeout；要停常驻驱动用 `ac stop`。
- 同一 session 的 job 串行（复用会话锁），不同 session 可并行。
- `--retry N`：只重试可重试错误（流式中断、超时、连接失败）；每次尝试写入 `attempts`。中断前已有部分输出时会切换会话（记为 `session_switched_to`）。
- `ac stop <job>` 是进程级停止（本地 worker 结束，远端回合可能短暂继续）；要按后端原生语义停当前回合用 `ac interrupt -s <session>`，job 会记为 `interrupted`、exit 130。
- prompt 恰好是子命令词（`jobs`/`status`/…）时，用 `ac -- "jobs"` 强制按 prompt 处理。
- `ac rename` 是 ZCode 专用：core 的 `zcode-agent` 通道没有 `renameSession`，ac 直接更新 `~/.zcode/cli/db/db.sqlite` 的 `session.title` 与 `~/.zcode/v2/tasks-index.sqlite` 的 `tasks.title`；只改显示标题，不触发桌面端实时事件，刷新任务列表后可见。

没有 `-s/--session` 且没有 `AC_SESSION_ID` 时，`ac` 自动创建新的外层会话。`-s` 优先于环境变量；二者同时存在但不一致时会报错。同一编排任务必须使用同一个 `AC_STATE_DB`，否则外层 ID 找不到原来的后端映射，会被当作新会话。

## 读取 Codex 线程与子 agent 记录（thread）

Codex 在对话中调用 `spawn_agent` 时会创建子线程；`ac` 的 Codex 后端会按 `threadId`/`turnId` 过滤事件，子线程事件以 `[subagent]` 标记旁路输出，不会混入父线程答案，也不会让父回合提前结束。父线程事件里出现子线程 ID 时会打印一行 `[subagent] thread=<id> ...`。

```bash
# 列出某次 ac 会话对应 Codex 父线程的直接子线程
ac thread list -s ac_codex_task
ac thread list <parent-thread-id> --json

# 倒序读取子线程最新记录（默认 --limit 20，最新在前）
ac thread items <child-thread-id> --limit 20
ac thread items <child-thread-id> --limit 1 --json
ac thread items <child-thread-id> --turn <turn-id> --asc
```

- `thread list` 走 app-server `thread/list` + `parentThreadId`（initialize 自动声明 `experimentalApi` 能力）。
- `thread items` 走 `thread/items/list` 倒序分页，直接返回最新记录，不解析 rollout 文件；`--json` 输出 `thread_id/data/nextCursor/backwardsCursor`。
- `-s <ac-session>` 会从 `AC_STATE_DB` 解析该会话绑定的 Codex 线程 ID；`--server` 可覆盖 app-server 地址。

## 会话队列（serve / send / inbox / interrupt / steer / stop -s）

同一个外层会话可以由一个常驻驱动按序消费消息：**当前轮结束后才取下一条，运行中追加的消息不会打断当前轮**。需要打断当前轮时用 `ac interrupt`；要"停下当前任务并立刻改指令"用 `ac steer`。队列与控制面在 `ac` 层实现，Kilo / OpenCode / Codex / ZCode 行为一致。

```bash
# 1. 初始化会话并拉起常驻驱动（后台 job，立即返回）
ac serve -s task1 -b zcode --cwd "$PWD" --idle-timeout 3600

# 2. 投递消息；驱动忙时自动排队，不打断当前轮
ac send -s task1 "第一步：跑完整实验"
ac send -s task1 --wait "第二步：基于上一步结果写报告"   # 等这条执行完并输出结果

# 3. 打断当前轮 / 插队 / 停止会话
ac interrupt -s task1                  # 只停当前回合，驱动与队列保留
ac steer -s task1 "先改成方案 B"       # 中断当前轮，并让这条消息成为下一条
ac stop -s task1 --discard-pending     # 停驱动并清空排队消息

# 4. 查看队列与结果
ac inbox -s task1
ac inbox -s task1 --json
ac log <serve-job> -f
```

要点：

- `ac send` 在无驱动时自动拉起（会话必须已由 `ac serve` 初始化）；`--no-start` 关闭自动拉起。
- 驱动每轮仍走 `run_agent`，复用同一后端会话 ID，因此上下文连续；ZCode 桌面端仍能看到该会话。
- 一个会话同时只有一个驱动（独立文件锁）；重复 `ac serve` 会报错。
- `--idle-timeout` 默认 3600 秒，0 表示常驻；`--max-turns` 限制处理轮数；`--stop-on-error` 遇错停止。
- 驱动异常退出时，执行中的消息标记 `failed`，**不自动重跑**（避免重复副作用）；`ac requeue <msg>` 可重新入队。
- `ac stop <serve-job>` 向驱动发 SIGTERM；当前轮超过 10 秒宽限会被 SIGKILL，未结算消息按上一条处理。按会话停止用 `ac stop -s`，它通过控制面让驱动结算当前轮后退出，pending 默认保留。
- 被用户中断的消息进入 `interrupted` 终态（不是 `failed`）；`ac steer` 的消息以 `kind=steer`、高优先级排在普通 pending 之前。
- 消息存在 `AC_STATE_DB` 的 `session_input` 表，中断/停止请求存在同库的 `session_control` 表；驱动锁在数据库同级的 `drivers/` 目录。
- 中断由执行回合的进程内 watchdog 调后端原生停止完成（ZCode `stopGeneration`、OpenCode `/interrupt`、Codex `turn/interrupt`、Kilo 终止子进程），不依赖驱动 PID，也不留远端孤儿执行。
- ZCode 自带的 "运行中输入排队" 由桌面客户端负责 drain；`ac serve` 不依赖它，因此无头会话同样可用。

与 `ac bg` 的分工：`ac bg` 是一次性委派（一轮一个 job）；`ac serve + ac send` 是同会话连续多轮，适合长任务中途追加指令。

## 轮次边界 handoff（should-handoff / handoff / serve --auto-handoff）

`ac` 在轮次边界判断「继续当前会话」还是「写交接并新建会话」。决策只消费 `zusage` / `zhandoff` 的结果（上下文 C、每轮请求数 q、缓存命中 h、剩余轮次 R、成本阈值 C\*(R)），不在 ac 内复制价格或成本公式；ZCode 以外的后端和观测失败一律降级为 `continue`，不阻塞队列。

```bash
# 只读决策：输出 action / C / R / q / h / C* / reason
ac should-handoff -s task1 --remaining-turns 5
ac should-handoff -s task1 --remaining-turns 5 --json

# 常驻驱动在轮次边界自动决策（每轮结束、取下一队列消息前）
ac serve -s task1 -b zcode --cwd "$PWD" --auto-handoff --remaining-turns 5 \
  --handoff-intent $PWD/intents/<task>/INTENT.md \
  --handoff-doc $PWD/intents/<task>/HANDOFF.md

# 手工立即交接（不等待阈值）
ac handoff -s task1 --intent $PWD/intents/<task>/INTENT.md \
  --handoff-doc $PWD/intents/<task>/HANDOFF.md
```

判定规则（`zhandoff` 给出数值，ac 只做映射）：

- `context ≥ 硬护栏（约 60% 窗口）` 或 `context ≥ C*(R)` → `handoff`；
- `R ≤ 1` → `continue`（收尾）；硬护栏优先于 `R ≤ 1`，进入压缩风险区时先交接；
- 达到 C\*(R) 的 80% → `continue`，但 reason 提示先更新 INTENT/HANDOFF；
- R 优先级：`--remaining-turns` > `--max-turns` 剩余 > 队列深度（pending 条数）> 5，`--json` 的 `r_source` 标明来源。队列只剩 1 条时 R=1 会继续；长任务建议显式传 R。

handoff 执行语义：

- 新会话 ID 为 `<session>-N`（递增、已存在则跳过，绝不覆盖），沿用原 backend/model/cwd/server；
- 新会话首条消息引用 INTENT/HANDOFF 绝对路径，要求先复述状态再继续；
- 旧会话的 pending 消息**保持消息 id** 迁移到新会话（先交接提示、后旧消息）；
- 旧会话 `status=handoff`：`ac send -s <旧会话>` 会拒绝并提示新会话；`ac send --wait` 仍按消息 id 跟随到新会话；
- `ac inbox` 文本模式在末尾显示 `handoff →/←` 事件（moved、观测来源与原因）；
- 决策或交接失败（zusage 超时、二进制缺失、建会话失败）只记日志并继续当前会话。

`AC_ZHANDOFF_BIN=/path/to/fake` 可替换观测命令用于测试；决策的 `--json`、驱动日志、`ac inbox` 审计和交接提示都会记录观测来源，覆盖默认 zhandoff 时明确标注「可能是测试替身，C/q/h 不代表真实会话」，避免把模拟数字写进交接记录。单次观测默认超时 5 秒，`--handoff-timeout` 可调。

## 任务内继续（ac continue / next）

模型在目标/长任务模式下，按 INTENT 的验收标准判断“还没结束”，就调用一次：

```bash
ac continue -s task1 "<下一步指令>" [--handoff-tokens 400000] \
  [--intent .../INTENT.md] [--handoff-doc .../HANDOFF.md] [--json]
ac next ...   # 别名
```

- 不调用 `ac continue` 就表示停止；**没有轮次/计数**，停止条件是验收通过、阻塞或人工停止。
- ac 按当前上下文 C 决定同会话还是新会话：`C ≥ 400000`（默认）或 `≥ 629K` 硬护栏且 ZCode → 新会话 `<session>-N`，交接 prompt 引用 INTENT/HANDOFF 并包含下一步；否则同会话。
- 用现有后台 job 执行下一次单次调用，立即返回 job id；**不支持 `--wait`**（下一次执行会等当前回合释放会话锁）。
- 同会话不需要更新 HANDOFF；新会话由交接 prompt 自动引用 INTENT/HANDOFF。
- 非 ZCode/观测失败降级同会话；已 `handoff` 会话或存在 live `serve` 驱动时会拒绝。
- 目标模式链不要用 `ac serve` 当入口；serve 只负责外部消息队列。跨会话棒次接力仍用 `agent-call-intent.sh --relay`。

## 配置

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `AC_STATE_DB` | `~/.local/state/ac/state.db` | 外层会话映射数据库 |
| `AC_CONFIG` | `~/.config/agent-call/config.json` | 用户配置文件路径 |
| `AC_JOBS_DIR` | `~/.local/state/agent-call/jobs` | 后台 job 目录 |
| `AC_SESSION_ID` | 空 | 默认使用的外层会话 ID |
| `AC_BACKEND` | `zcode` | 默认后端 |
| `AC_CWD` | 空 | 未传 `--cwd` 时的默认工作目录（高于后端内置默认） |
| `AC_MODEL` | `gateway/kilo`（作者环境示例） | OpenCode/Kilo 默认模型；无 provider 前缀时会规范化为 `gateway/<model>`。换环境请显式覆盖 |
| `AC_KILO_SERVER` | `http://127.0.0.1:8038` | Kilo 服务地址 |
| `AC_KILO_BIN` | `kilo` | Kilo CLI 可执行文件 |
| `AC_KILO_USERNAME` / `AC_KILO_PASSWORD` | `kilo` / `kilo` | Kilo 服务 Basic auth；仅用于 headless 调用 |
| `AC_OPENCODE_SERVER` | `http://127.0.0.1:8036` | OpenCode 服务地址 |
| `AC_CODEX_SERVER` | `unix://` | Codex app-server 地址；`unix://` 表示默认 Unix socket，也支持 `unix:///绝对路径`、`ws://`、`wss://` |
| `AC_CODEX_MODEL` | `default` | Codex 默认模型；省略时交给 app-server 的配置决定 |
| `AC_CODEX_CLIENT_NAME` | `agent-call` | app-server `initialize` 的客户端名 |
| `AC_CODEX_APPROVAL_POLICY` | `never` | 新 Codex thread 的审批策略 |
| `AC_CODEX_SANDBOX` | `workspace-write` | 新 Codex thread 的沙箱模式 |
| `AC_ZCODE_SERVER` | `ws://` | ZCode core 地址；`ws://` 表示从 `~/.zcode/server/run/status.json` 自动探测端口 |
| `AC_ZCODE_SERVER_ROOT` | `~/.zcode/server` | ZCode core 数据目录（读取 status 与 ingress token） |
| `AC_ZCODE_TOKEN` / `AC_ZCODE_TOKEN_FILE` | `run/ingress-token` | core 的 Bearer token |
| `AC_ZCODE_WORKSPACE_IDENTITY` | 自动查 `tasks-index.sqlite` | 会话的 remote workspace key；决定桌面端是否可见 |
| `AC_ZCODE_PROJECT_ID` | 自动查 `tasks-index.sqlite` | remote 项目 id；桌面端已在项目里打开过该目录时自动解析 |
| `AC_ZCODE_AUTO_PROJECT` | `1` | cwd 未注册为 ZCode 项目时自动通过 `project` channel 注册并重试；设 `0` 关闭 |
| `AC_ZCODE_MODE` | `yolo` | 每条 prompt 的权限模式：`build` / `guarded` / `yolo`（默认完全访问） |
| `AC_ZCODE_MODEL` | `main` | 默认模型；支持 `provider/model` 或 `model$level` |
| `AC_ZCODE_DEFAULT_CWD` | `~/.agents` | 未传 `--cwd` 时的 ZCode 默认目录，建议改成你的项目目录 |
| `AC_ZCODE_REASONING_LEVEL` | 模型目录的 `max` | 覆盖 reasoning level |
| `AC_ZCODE_PROVIDER` | 空 | `-m` 只给模型名时使用的 providerId |
| `KILO_SERVER_PASSWORD` | 由 Kilo 读取 | 不由 `ac` 写入或打印 |
| `OPENCODE_SERVER_USERNAME` | `opencode` | OpenCode Basic auth 用户名；环境变量优先，未设置时会尝试 `pass show opencode/web/username` |
| `OPENCODE_SERVER_PASSWORD` | 空 | OpenCode Basic auth 密码；环境变量优先，未设置时会尝试 `pass show opencode/web/password` |

认证信息只从环境变量、可选的本机 `pass` 条目或后端自身配置读取，不通过命令行参数传递。

`gateway/kilo`、`main`、`luna-fast` 等默认值只是作者环境的示例别名。换到自己的网关或后端时，用 `-m/--model`、`AC_MODEL`（或 `AC_CODEX_MODEL`、`AC_ZCODE_MODEL`）指定真实模型；OpenCode/Kilo 的裸模型名会被规范化为 `gateway/<model>`，如你的 provider 不叫 `gateway`，请直接写 `provider/model`。

Codex 后端的会话默认工作目录是 `~/work`，并把 Codex 返回的 thread ID 写入同一份 SQLite 会话映射；因此后续 `ac -s ...` 会继续原 Codex thread。只要桌面端把该目录识别为 Work 项目，app-server 创建的 thread 会自动出现在该项目中。桌面端排序由其 sidebar 偏好控制，推荐设置 `projects=updated_at`；`ac` 本身不伪造或直接写桌面端私有状态。

ZCode 后端默认使用模型 `main`（reasoning level 为模型目录里的 `max`）、权限模式 `yolo`（完全访问，工具调用无需审批）；纯模型名会从桌面端 `provider_config.json` 反查 provider，也可显式写 `provider/model` 或 `model$level`。ZCode 后端不自己启动 agent，而是复用 core 的 `zcode-agent` channel 创建会话并发送消息；会话由 core 写入 `tasks-index`，因此**ZCode 桌面端的任务列表会实时出现该会话**（实测 4.0.0）。不传 `--cwd` 时默认使用 `AC_ZCODE_DEFAULT_CWD`（默认 `~/.agents`，建议改成自己的项目目录）；显式 `--cwd` 与已绑定会话优先。`ac` 会从 `tasks-index.sqlite` 自动解析该目录的 remote workspace identity 与 project id；若该 cwd 还不是桌面端项目（remote host 会以 `project.remote-project-required` 拒绝），`ac` 通过 `project` channel 自动把它注册为项目后重试（`AC_ZCODE_AUTO_PROJECT=0` 可关闭）。自动注册的项目会出现在桌面端项目列表，不需要时可在桌面端删除。

## 配置文件

`~/.config/agent-call/config.json`（可用 `AC_CONFIG` 覆盖）只提供默认值，优先级低于命令行参数和环境变量：

```json
{
  "backend": "zcode",
  "cwd": "~/.agents",
  "detach_default": false
}
```

`detach_default: true` 时，未显式 `--no-detach` 的调用默认后台执行。文件不存在或无法解析时行为与之前一致。

推荐的 shell 配置：

```bash
export AC_BACKEND=zcode
export AC_CWD=~/.agents
```

## 输出与故障排除

默认模式将 Agent 文本写入 stdout，会话信息和错误写入 stderr。`--json` 输出单个 JSON 对象，适合 Flow 或其他脚本解析；后端错误（包括流式响应被远程中断、超时、连接失败，以及 OpenCode 将下游 WebSocket 错误伪装成文本的情况）一律退出码非零，并包含外层会话 ID；后台 job 的 `ac wait` 返回 worker 的真实退出码（`ac stop` 为 143/137）。

`-v/--verbose` 会把后端实际返回的公开 reasoning 片段、工具调用、step 状态和结束信息格式化到 stderr；它不保证存在，也不代表模型未公开的隐藏思维链。stdout 仍只保留最终答案，因此可以安全地与管道组合。Kilo 从 JSONL 事件读取过程；OpenCode 2.x 监听 `/api/event`，1.x 回退带 `directory` 参数的 SSE `/event`。

`--event-json` 把同样的过程事件以单行 `AC_EVENT <json>` 写到 stderr（仅前台，与 `-d` 互斥），供 Sortie 等编排器逐行消费；配合 `--json` 时最终结果仍在 stdout。`step_finish` 按 part id 去重，多次轮询不会重复累计 token。

如果出现上下文串线，先检查是否错误继承了 `AC_SESSION_ID`，以及是否有两个进程同时使用同一个会话。`ac` 会对同一外层会话加锁，并固定其 backend、model、cwd 和 server。

OpenCode 返回 401 时，确认 `OPENCODE_SERVER_PASSWORD` 与服务端一致（本机装了 `pass` 时会回退读取 `opencode/web/password` 条目）；用户名默认是 `opencode`，需要时用 `OPENCODE_SERVER_USERNAME` 覆盖。由进程管理器启动的服务，其环境变量不会自动注入到另一个终端进程。

## 技术文档

- [代码结构](docs/STRUCTURE.md)
- [架构与设计决策](docs/ARCHITECTURE.md)
- [命令参考](docs/COMMANDS.md)
- [Codex app-server 后端与桌面 Work 项目集成](docs/CODEX.md)
- [ZCode core channel 后端与桌面可见性](docs/ZCODE.md)
- [后端选型、基准测试与默认配置](docs/backend-benchmark-and-defaults.md)
