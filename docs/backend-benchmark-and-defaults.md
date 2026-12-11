# agent-call 后端选择、基准测试与默认配置

创建日期：2026-09-15
最后更新日期：2026-12-11

本文件的性能结论仍只比较 Kilo/OpenCode；Codex app-server 接入与桌面 Work 项目验收见 `CODEX.md`，不要把不同协议和模型配置的耗时混入下面的历史基准。

## 结论摘要

**当前（2026-12-11 起）**：默认后端为 `zcode`；ZCode 实际使用 `DEFAULT_ZCODE_MODEL=main`。`DEFAULT_MODEL=gateway/kilo` 仍是 OpenCode/Kilo 的通用默认值，不再代表默认组合。

```text
backend = zcode
model   = main（ZCode；AC_ZCODE_MODEL）
```

**历史（2026-09-15）**：曾将默认后端从 `kilo` 切换为 `opencode`，默认模型保留 `gateway/kilo`；该组合在 2026-12-09~11 因 OpenCode `Model unavailable: gateway/kilo` 连续失败，因此改为 zcode。`luna-fast` 仍不是默认模型；需要时使用 `ac --model luna-fast ...`。

## 背景

默认后端需要在本机常驻 Agent 服务之间做选择。判断依据是同一提示词、同一模型、同一工作目录下的端到端完成时间，而不是接口形态或主观偏好；因此用一组可重复的短提示词对比 Kilo 与 OpenCode，再决定默认值。

## Kilo 与 OpenCode 基准

### 测试方法

- 模型参数统一为 `luna-fast`，两个后端最终都使用 `gateway/luna-fast`。
- 使用相同工作目录（一个已有仓库的检出目录）。
- 使用相同简单提示：`请仅回复 OK。`。
- 每次创建新会话，测量从 `ac` 进程启动到调用完成的端到端耗时。
- 不开启 verbose，不把过程 SSE/事件输出混入结果解析。
- 这里测的是完成时间，不是首 token 延迟（TTFT）；复杂工具任务的差异可能不同。

### 第一轮有效样本：3 次/后端

| 后端 | 耗时（秒） | 成功率 | 平均 | 中位数 |
|------|------------|--------|------|--------|
| Kilo | 8.354、7.093、5.918 | 3/3 | 7.12 | 7.09 |
| OpenCode | 7.788、5.231、4.083 | 3/3 | 5.70 | 5.23 |

这一轮 OpenCode 平均快约 20%。

### 第二轮复测：5 次/后端

| 后端 | 耗时（秒） | 成功率 | 平均 | 中位数 |
|------|------------|--------|------|--------|
| Kilo | 7.952、8.648、8.596、6.949、7.140 | 5/5 | 7.86 | 7.95 |
| OpenCode | 5.965、3.611、4.136、4.346、5.291 | 5/5 | 4.67 | 4.35 |

第二轮 OpenCode 平均快约 41%，每次约节省 3.19 秒；两种后端在有效样本中均未出现调用失败。两轮方向一致，但样本量仍不足以推断所有网络状态和复杂任务，因此结论应理解为本机当前服务状态下的工程选择，而不是永久 SLA。

### 测试过程中的校正

最初的批量记录脚本把 shell 保留变量名 `status` 和 stdout/stderr 混在一起，导致记录器自身报错；其中一次 Kilo 调用实际已发出，但不计入有效样本。随后改为分离 stdout 与 stderr、单独解析 JSON、同时记录退出码和完成状态后复测。最终报告只使用后续严格记录的 3×2 和 5×2 有效样本。

## 为什么 OpenCode 更快

两种后端调用的是同一网关模型，主要差异在 `ac` 到 Agent 服务的执行链路：

1. Kilo 路径每次调用会启动 `kilo run` 子进程，通过 `--attach` 连接 Kilo 服务，读取 JSONL 事件并等待子进程结束。它包含 CLI 进程创建、参数装配、attach 和 JSONL 解析成本。
2. OpenCode 路径直接向常驻的 OpenCode Web/API 服务（默认 `127.0.0.1:8036`）发送 HTTP 请求。`ac` 会探测服务代际：2.x 走 v2 API（创建 `/api/session`、发送 `/api/session/{id}/prompt`、等待 `/api/experimental/session/{id}/wait`、读取 `/api/session/{id}/message`），1.x 回退 `/session/{id}/message`。非 verbose 调用不启动额外的 SSE 观测线程。
3. 因此，简单请求中 OpenCode 省掉了每次调用的 CLI 子进程生命周期，收益会被直接体现为更短完成时间。这个解释与两轮同方向实测相符。

这不等于 OpenCode 在所有场景都必然更快：如果任务大量依赖后端专有工具、事件观测或不同的错误恢复路径，差距可能缩小，甚至需要按任务类型重新测量。Kilo 保留为可显式指定的备用后端：`ac --backend kilo ...`。

## 默认配置决策

### 已实施

- **2026-12-11：`agent_call/cli.py` 与 `agent_call/runtime.py` 的 `DEFAULT_BACKEND` 从 `opencode` 改为 `zcode`。** 原因是当前 OpenCode 的 `gateway/kilo` 模型不可用（`ac bg` 会 15s 失败），而 ZCode 是本机主用、已验证可用的后端；历史基准结论保留在本文上半部分。
- 早期：`agent_call/runtime.py` 的 `DEFAULT_BACKEND` 从 `kilo` 改为 `opencode`。
- `DEFAULT_MODEL` 保持 `gateway/kilo`：默认后端切换不隐含默认模型切换。
- README 与本目录下的命令参考同步更新，避免代码默认值与文档分叉。

### 使用规则

```bash
# 当前默认组合：ZCode + main（OpenCode 仍可显式 -b opencode 使用）
ac "检查当前项目"

# 使用此前测试的 luna-fast
ac --model luna-fast "检查当前项目"

# 临时回退到 Kilo
ac --backend kilo "检查当前项目"
```

环境变量和显式 CLI 参数可以覆盖代码默认值；已有外层会话会固定其 backend、model、cwd 和 server，切换默认值不会改写历史会话。

## 探活调用的代价

定时调用一次短提示词也会消耗 token 和额度。若只是为了探活，提示应尽量短，并把它计入正常用量而不是当作无成本操作。

## 可复核验收

默认值可用以下命令检查：

```bash
python3 -c 'from agent_call.runtime import DEFAULT_BACKEND, DEFAULT_MODEL; print(DEFAULT_BACKEND, DEFAULT_MODEL)'
```

预期输出（`DEFAULT_MODEL` 是 OpenCode/Kilo 的通用默认；ZCode 实际使用 `DEFAULT_ZCODE_MODEL=main`）：

```text
zcode gateway/kilo
```

后续若要把默认模型也改成 `gateway/luna-fast`，应单独评估：默认模型变化会影响未显式指定模型的新会话，不能仅因为 OpenCode 基准更快就隐式切换。

## 过程反思与可复用约束

本次最重要的过程教训是，性能比较必须把“调用结果”和“记录器结果”分开验证。后续同类基准固定遵守以下约束：

- stdout 只承载机器可解析 JSON，stderr 单独保存日志；禁止把两者合并后再解析。
- 每次记录后同时校验退出码、JSON 状态、后端、模型和耗时；失败样本单独列出，不伪装成成功样本。
- 两个后端必须保持 prompt、cwd、model、会话新旧状态和 timeout 一致，并报告样本数、平均值、中位数和成功率。
- 明确区分端到端完成时间、TTFT 和吞吐量；不能用一个指标替代另一个指标。
- 修改默认配置后同步代码、README、命令参考和本报告，并用 import 常量、测试和一次可控调用完成闭环。

## 相关文档

- `docs/CODEX.md`（Codex app-server 后端、默认 `~/work` 与桌面 Work 项目集成）
- `docs/COMMANDS.md`（命令与默认参数）
- `docs/ARCHITECTURE.md`（外层会话和后端架构）
- `docs/STRUCTURE.md`（代码地图与修改入口）
- `README.md`（安装与使用说明）
- `agent_call/runtime.py`（默认值与会话绑定实现）
- `agent_call/backends.py`（Kilo/OpenCode 请求链路）
