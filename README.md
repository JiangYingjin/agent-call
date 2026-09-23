# agent-call / `ac`

`ac` 是一个最小的有状态 Agent 调用原语：它把稳定的外层会话 ID 映射到 Kilo、OpenCode 或 Codex app-server 的具体会话，并让同一会话可以跨进程连续执行。

## 安装

```bash
uv tool install --editable ~/proj/agent-call
```

前置条件：

- Kilo 后端：本机可执行 `kilo`，并连接 `kilo serve`（默认 `http://127.0.0.1:8038`）。
- OpenCode 后端：本机 OpenCode Web/API 监听 8036，并设置 `OPENCODE_SERVER_PASSWORD`。
- Codex 后端：本机已有 Codex app-server Unix 控制 socket；默认复用 `~/.codex/app-server-control/app-server-control.sock`，不启动第二个 app-server。

## 快速开始

```bash
# 默认使用 OpenCode；没有会话 ID 时创建新会话
ac "分析当前项目结构"

# 显式继续一个 ac 外层会话
ac -s ac_xxx "根据刚才的分析继续实施"

# 在 Flow 中串行复用同一个会话
(
  export AC_SESSION_ID=researcher
  export AC_STATE_DB="$HOME/.local/state/ac/state.db"
  ac "完成第一步调研"
  ac "继续调研并整理结论"
)

# 选择 OpenCode 8036
ac --backend opencode --model luna-fast "检查当前项目"

# 选择 Codex app-server；省略 --cwd 时默认使用 ~/work
ac --backend codex --model gpt-5.6-luna "检查当前项目"

# 查看 Agent 公开返回的 reasoning、工具调用和生命周期事件
# 过程信息写 stderr，最终答案仍写 stdout
ac -v --backend opencode --model luna-fast "检查当前项目"
```

没有 `-s/--session` 且没有 `AC_SESSION_ID` 时，`ac` 自动创建新的外层会话。`-s` 优先于环境变量；二者同时存在但不一致时会报错。同一编排任务必须使用同一个 `AC_STATE_DB`，否则外层 ID 找不到原来的后端映射，会被当作新会话。

## 配置

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `AC_STATE_DB` | `~/.local/state/ac/state.db` | 外层会话映射数据库 |
| `AC_SESSION_ID` | 空 | 默认使用的外层会话 ID |
| `AC_BACKEND` | `opencode` | 默认后端 |
| `AC_MODEL` | `gateway/kilo` | 默认模型；`luna-fast` 会规范化为 `gateway/luna-fast` |
| `AC_KILO_SERVER` | `http://127.0.0.1:8038` | Kilo 服务地址 |
| `AC_OPENCODE_SERVER` | `http://127.0.0.1:8036` | OpenCode 服务地址 |
| `AC_CODEX_SERVER` | `unix://` | Codex app-server 地址；`unix://` 表示默认 Unix socket，也支持 `unix:///绝对路径`、`ws://`、`wss://` |
| `AC_CODEX_MODEL` | `default` | Codex 默认模型；省略时交给 app-server 的配置决定 |
| `AC_CODEX_CLIENT_NAME` | `agent-call` | app-server `initialize` 的客户端名 |
| `AC_CODEX_APPROVAL_POLICY` | `never` | 新 Codex thread 的审批策略 |
| `AC_CODEX_SANDBOX` | `workspace-write` | 新 Codex thread 的沙箱模式 |
| `KILO_SERVER_PASSWORD` | 由 Kilo 读取 | 不由 `ac` 写入或打印 |
| `OPENCODE_SERVER_USERNAME` | `pass opencode/web/username` 或 `opencode` | OpenCode Basic auth 用户名，环境变量优先 |
| `OPENCODE_SERVER_PASSWORD` | `pass opencode/web/password` 或空 | OpenCode Basic auth 密码，环境变量优先 |

认证信息只从环境变量或后端自身配置读取，不通过命令行参数传递。

当前默认组合为 OpenCode 后端与 `gateway/kilo` 模型。需要调用 `luna-fast` 时显式使用
`ac --model luna-fast ...`，或设置 `AC_MODEL=luna-fast`。

Codex 后端的会话默认工作目录是 `~/work`，并把 Codex 返回的 thread ID 写入同一份 SQLite 会话映射；因此后续 `ac -s ...` 会继续原 Codex thread。只要桌面端把该目录识别为 Work 项目，app-server 创建的 thread 会自动出现在该项目中。桌面端排序由其 sidebar 偏好控制，推荐设置 `projects=updated_at`；`ac` 本身不伪造或直接写桌面端私有状态。

## 输出与故障排除

默认模式将 Agent 文本写入 stdout，会话信息和错误写入 stderr。`--json` 输出单个 JSON 对象，适合 Flow 或其他脚本解析；后端错误（包括 OpenCode 将下游 WebSocket 错误伪装成文本的情况）退出码非零，并包含外层会话 ID。

`-v/--verbose` 会把后端实际返回的公开 reasoning 片段、工具调用、step 状态和结束信息格式化到 stderr；它不保证存在，也不代表模型未公开的隐藏思维链。stdout 仍只保留最终答案，因此可以安全地与管道组合。Kilo 从 JSONL 事件读取过程，OpenCode 通过带 `directory` 参数的全局 SSE `/event` 读取过程。

如果出现上下文串线，先检查是否错误继承了 `AC_SESSION_ID`，以及是否有两个进程同时使用同一个会话。`ac` 会对同一外层会话加锁，并固定其 backend、model、cwd 和 server。

OpenCode 返回 401 时，确认 `pass opencode/web/password` 与 `opencode-web` 一致，或临时用 `OPENCODE_SERVER_PASSWORD` 覆盖；用户名默认是 `opencode`，需要时用 `OPENCODE_SERVER_USERNAME` 覆盖。PM2 中的服务环境不会自动注入到另一个终端进程。

## 技术文档

- [代码结构](docs/STRUCTURE.md)
- [架构与设计决策](docs/ARCHITECTURE.md)
- [命令参考](docs/COMMANDS.md)
- [Codex app-server 后端与桌面 Work 项目集成](docs/CODEX.md)
