"""轮次边界的 handoff 决策与执行。

决策只消费 ``zusage`` / ``zhandoff`` 的结果，不在 ac 内复制成本公式：

- ``zhandoff --session <backend_session_id> --remaining-turns R --json`` 给出
  ``context``、``threshold``（C*）、``hard_guard``、``savings`` 和 ``verdict``；
- ac 只把数值映射成 ``continue`` / ``handoff``，并保留 zhandoff 原文便于审计。

没有 zusage 数据（非 ZCode、数据库不可用、超时、解析失败）时一律降级为
``continue``，并记录 ``degraded`` 与原因；队列不能被观测失败阻塞。

handoff 只在轮次边界执行：新会话先收到一条交接提示（引用 INTENT/HANDOFF），
旧会话的 pending 消息保持 id 迁移过去，随后由同一个驱动继续消费。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .inbox import DONE, InboxMessage, SessionInbox
from .runtime import prepare_session
from .store import SessionRecord, SessionStore

CONTINUE = "continue"
HANDOFF = "handoff"

DEFAULT_REMAINING_TURNS = 5
DEFAULT_TIMEOUT = 5.0
# 接近阈值时只提示，不改变 action；真正 handoff 仍以 C*(R) 与硬护栏为准。
READY_RATIO = 0.8
HANDOFF_STATUS = "handoff"


@dataclass(frozen=True)
class HandoffDecision:
    """一次 continue/handoff 判断的结构化结果。"""

    conversation_id: str
    action: str
    reason: str
    context: int | None = None
    remaining_turns: int | None = None
    r_source: str = "default"
    requests_per_turn: float | None = None
    cache_hit_rate: float | None = None
    threshold: float | None = None
    hard_guard: int | None = None
    savings: float | None = None
    zhandoff_verdict: str | None = None
    degraded: bool = False
    error: str | None = None
    # 观测来源：C/q/h 来自哪个 zhandoff 二进制。测试替身（AC_ZHANDOFF_BIN
    # 覆盖）必须显式标记，避免把模拟数字当真实会话上下文写进交接。
    zhandoff_bin: str | None = None
    zhandoff_overridden: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.conversation_id,
            "action": self.action,
            "reason": self.reason,
            "context": self.context,
            "remaining_turns": self.remaining_turns,
            "r_source": self.r_source,
            "requests_per_turn": self.requests_per_turn,
            "cache_hit_rate": self.cache_hit_rate,
            "threshold": self.threshold,
            "hard_guard": self.hard_guard,
            "savings_usd": self.savings,
            "zhandoff_verdict": self.zhandoff_verdict,
            "zhandoff_bin": self.zhandoff_bin,
            "zhandoff_overridden": self.zhandoff_overridden,
            "degraded": self.degraded,
            "error": self.error,
        }


def observation_note(decision: HandoffDecision) -> str | None:
    """返回给日志/交接提示用的观测来源说明；覆盖默认二进制时明确标注。"""

    if not decision.zhandoff_bin:
        return None
    if decision.zhandoff_overridden:
        return (
            f"{decision.zhandoff_bin}（AC_ZHANDOFF_BIN 覆盖默认 zhandoff，"
            "可能是测试替身；C/q/h 不代表真实会话测量值）"
        )
    return decision.zhandoff_bin


@dataclass(frozen=True)
class BoundarySwitch:
    """驱动在轮次边界切换会话的信号。"""

    new_session_id: str
    reason: str


@dataclass(frozen=True)
class HandoffOutcome:
    old_session_id: str
    new_session_id: str
    moved_messages: int
    prompt_message_id: str
    decision: HandoffDecision
    goal_id: str | None = None
    root_session_id: str | None = None


def resolve_remaining_turns(
    explicit: int | None,
    pending: int,
    max_turns: int = 0,
    turns_completed: int = 0,
) -> tuple[int, str]:
    """估计剩余轮次 R 及其来源。

    优先级：显式参数 > ``--max-turns`` 剩余 > 队列深度 > 默认 5。
    R 无法从会话数据直接读出，来源必须随决策一起输出，避免误读。
    """

    if explicit is not None:
        return max(1, int(explicit)), "explicit"
    if max_turns and max_turns > turns_completed:
        return max(1, int(max_turns) - int(turns_completed)), "max_turns"
    if pending > 0:
        return max(1, int(pending)), "pending"
    return DEFAULT_REMAINING_TURNS, "default"


def _binary_info(name: str, env_name: str) -> tuple[str, bool]:
    override = os.environ.get(env_name, "").strip()
    if override:
        return override, True
    return name, False


def _run_zhandoff(
    session_id: str,
    remaining_turns: int,
    *,
    timeout: float,
    price_mode: str | None = None,
    binary: str = "zhandoff",
) -> dict[str, Any]:
    command = [
        binary,
        "--session",
        session_id,
        "--remaining-turns",
        str(remaining_turns),
        "--json",
    ]
    if price_mode:
        command.extend(["--price-mode", price_mode])
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:300]
        raise RuntimeError(f"zhandoff 退出码 {completed.returncode}：{detail}")
    payload = json.loads(completed.stdout)
    if not isinstance(payload, dict):
        raise TypeError("zhandoff 输出不是 JSON 对象")
    return payload


def decide(
    conversation_id: str,
    *,
    backend: str,
    backend_session_id: str | None,
    remaining_turns: int = DEFAULT_REMAINING_TURNS,
    r_source: str = "default",
    timeout: float = DEFAULT_TIMEOUT,
    price_mode: str | None = None,
) -> HandoffDecision:
    """判断继续当前会话还是 handoff；任何观测失败都降级为 continue。

    硬护栏优先于 R≤1：上下文进入压缩风险区时，即使只剩一轮也先交接，
    避免在一轮中途触发 compact 或溢出。
    """

    binary, overridden = _binary_info("zhandoff", "AC_ZHANDOFF_BIN")
    if backend != "zcode":
        return HandoffDecision(
            conversation_id=conversation_id,
            action=CONTINUE,
            reason=f"后端 {backend} 没有 zusage 会话用量数据，降级为继续",
            remaining_turns=remaining_turns,
            r_source=r_source,
            degraded=True,
        )
    if not backend_session_id:
        return HandoffDecision(
            conversation_id=conversation_id,
            action=CONTINUE,
            reason="会话尚未产生 backend session，没有上下文数据，降级为继续",
            remaining_turns=remaining_turns,
            r_source=r_source,
            degraded=True,
            zhandoff_bin=binary,
            zhandoff_overridden=overridden,
        )

    try:
        payload = _run_zhandoff(
            backend_session_id,
            remaining_turns,
            timeout=timeout,
            price_mode=price_mode,
            binary=binary,
        )
        context = payload.get("context")
        if context is None:
            raise RuntimeError("zhandoff 输出缺少 context")
        context = int(context)
    except Exception as exc:  # noqa: BLE001 - 观测失败不能阻塞队列
        return HandoffDecision(
            conversation_id=conversation_id,
            action=CONTINUE,
            reason=f"zusage/zhandoff 不可用，降级为继续：{type(exc).__name__}: {exc}",
            remaining_turns=remaining_turns,
            r_source=r_source,
            degraded=True,
            error=str(exc)[:500],
            zhandoff_bin=binary,
            zhandoff_overridden=overridden,
        )

    threshold = payload.get("threshold")
    threshold = float(threshold) if threshold is not None else None
    hard_guard = payload.get("hard_guard")
    hard_guard = int(hard_guard) if hard_guard is not None else None
    savings = payload.get("savings")
    savings = float(savings) if savings is not None else None
    common = {
        "context": context,
        "remaining_turns": remaining_turns,
        "r_source": r_source,
        "requests_per_turn": payload.get("q"),
        "cache_hit_rate": payload.get("hit"),
        "threshold": threshold,
        "hard_guard": hard_guard,
        "savings": savings,
        "zhandoff_verdict": payload.get("verdict"),
        "zhandoff_bin": binary,
        "zhandoff_overridden": overridden,
    }

    if hard_guard is not None and context >= hard_guard:
        return HandoffDecision(
            conversation_id=conversation_id,
            action=HANDOFF,
            reason=f"上下文 {context} ≥ 硬护栏 {hard_guard}（约 60% 窗口）",
            **common,
        )
    if remaining_turns <= 1:
        return HandoffDecision(
            conversation_id=conversation_id,
            action=CONTINUE,
            reason="R≤1：剩余轮次为一轮，handoff 无成本收益，收尾即可",
            **common,
        )
    if threshold is not None and context >= threshold:
        return HandoffDecision(
            conversation_id=conversation_id,
            action=HANDOFF,
            reason=f"上下文 {context} ≥ C*(R={remaining_turns})={threshold:.0f}",
            **common,
        )
    if threshold is not None and context >= READY_RATIO * threshold:
        return HandoffDecision(
            conversation_id=conversation_id,
            action=CONTINUE,
            reason=(
                f"上下文 {context} 已达 C* 的 {context / threshold:.0%}，"
                "先更新 INTENT/HANDOFF，下个边界再交接"
            ),
            **common,
        )
    return HandoffDecision(
        conversation_id=conversation_id,
        action=CONTINUE,
        reason=f"上下文 {context} 低于阈值，继续当前会话",
        **common,
    )


# ---- handoff 执行 ----


def next_session_id(base: str, store: SessionStore, *, limit: int = 100) -> str:
    """返回 ``<base>-N`` 形式的空闲会话 ID；已存在则递增，绝不覆盖。"""

    for index in range(2, limit + 2):
        suffix = f"-{index}"
        candidate = base[: 128 - len(suffix)] + suffix
        if store.get(candidate) is None:
            return candidate
    raise ValueError(f"找不到空闲的 handoff 会话名：{base}-N（尝试到 {limit + 1}）")


def build_handoff_prompt(
    *,
    old_session_id: str,
    new_session_id: str,
    decision: HandoffDecision,
    turn: int = 0,
    pending: int = 0,
    last_result: str = "",
    intent_path: str | None = None,
    handoff_doc: str | None = None,
    goal_id: str | None = None,
) -> str:
    """生成新会话的第一条消息：要求先读交接文件并复述状态。"""

    lines = [
        f"[ac handoff] 会话 {old_session_id} 已在第 {turn} 轮后交接给本会话 {new_session_id}。",
        "",
        f"触发原因：{decision.reason}",
    ]
    if goal_id:
        lines.extend(
            [
                f"[goal] {goal_id}",
                "目标模式：继续推进该目标；不要自行宣布目标完成，完成由控制面 verifier 判定。",
            ]
        )
    if decision.context is not None:
        detail = f"上一会话上下文 C={decision.context} tokens"
        if decision.remaining_turns is not None:
            detail += f"，R={decision.remaining_turns}（{decision.r_source}）"
        if decision.requests_per_turn is not None:
            detail += f"，q={decision.requests_per_turn:.1f} 请求/轮"
        if decision.cache_hit_rate is not None:
            detail += f"，缓存命中 {decision.cache_hit_rate:.1%}"
        if decision.threshold is not None:
            detail += f"，C*(R)={decision.threshold:.0f}"
        lines.append(detail)
    if last_result:
        summary = " ".join(last_result.split())
        lines.extend(["", f"上一轮结果摘要：{summary[:1200]}"])

    note = observation_note(decision)
    if note:
        lines.append(f"判定数据来源：{note}")

    documents = []
    if intent_path:
        documents.append(f"- INTENT：{intent_path}")
    if handoff_doc:
        documents.append(f"- HANDOFF：{handoff_doc}")
    lines.append("")
    if documents:
        lines.append("先用 Read 读取以下交接文件（绝对路径，不要全库搜索）：")
        lines.extend(documents)
        lines.append("")
        lines.append("然后：")
    else:
        lines.append("没有提供交接文件路径，请根据上面的摘要和队列消息继续。然后：")
    lines.extend(
        [
            "1. 复述当前目标、已完成、禁改范围与下一步（逐条、简短）；",
            "2. 继续执行 HANDOFF 的「下一步」；",
            "3. 每完成一个阶段，追加更新 INTENT 的「## 进展」与 HANDOFF 的交接项（不覆盖历史）。",
        ]
    )
    if pending > 0:
        lines.extend(["", f"队列中还有 {pending} 条消息将在本会话按序执行。"])
    return "\n".join(lines)


def build_continue_prompt(
    *,
    old_session_id: str,
    new_session_id: str,
    instruction: str,
    context: int | None = None,
    hard_guard: int | None = None,
    handoff_tokens: int | None = None,
    intent_path: str | None = None,
    handoff_doc: str | None = None,
    goal_id: str | None = None,
) -> str:
    """``ac continue`` 切换新会话时的首条 prompt（不含轮次/计数）。"""

    lines = [
        f"[ac continue] 会话 {old_session_id} 的上下文已切换到本会话 {new_session_id}。",
        "",
    ]
    if goal_id:
        lines.extend(
            [
                f"[goal] {goal_id}",
                "目标模式：继续推进该目标；不要自行宣布目标完成，完成由控制面 verifier 判定。",
                "",
            ]
        )
    if context is not None:
        detail = f"上一会话上下文 C={context}"
        if hard_guard is not None:
            detail += f"，硬护栏 {hard_guard}"
        if handoff_tokens:
            detail += f"，切换阈值 {handoff_tokens}"
        lines.extend([detail, ""])

    documents = []
    if intent_path:
        documents.append(f"- INTENT：{intent_path}")
    if handoff_doc:
        documents.append(f"- HANDOFF：{handoff_doc}")
    if documents:
        lines.append("先读以下交接文件（绝对路径，不要全库搜索）：")
        lines.extend(documents)
        lines.append("")
        lines.append("然后复述当前目标、已完成、禁改范围与下一步，并继续执行。")
    else:
        lines.append("没有提供交接文件路径；请先确认当前目标与已完成状态，然后继续执行。")
    lines.extend(["", f"下一步：{instruction}"])
    return "\n".join(lines)


def measure_context(
    backend_session_id: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    price_mode: str | None = None,
) -> dict[str, Any]:
    """读取当前上下文 C 与硬护栏，供 ``ac continue`` 路由使用。"""

    binary, overridden = _binary_info("zhandoff", "AC_ZHANDOFF_BIN")
    payload = _run_zhandoff(
        backend_session_id,
        remaining_turns=2,
        timeout=timeout,
        price_mode=price_mode,
        binary=binary,
    )
    payload["zhandoff_bin"] = binary
    payload["zhandoff_overridden"] = overridden
    return payload


def perform_handoff(
    record: SessionRecord,
    decision: HandoffDecision,
    *,
    store: SessionStore,
    inbox: SessionInbox,
    prompt: str | None = None,
    intent_path: str | None = None,
    handoff_doc: str | None = None,
    goal_id: str | None = None,
    turn: int = 0,
    last_result: str = "",
) -> HandoffOutcome:
    """创建新会话、投递交接提示、迁移剩余队列并标记旧会话。

    顺序很重要：交接提示先入队（seq 1），随后迁移的 pending 消息保持原有
    顺序排在后面；迁移使用 ``UPDATE conversation_id``，消息 id 不变，因此
    ``ac send --wait`` 仍能跟着消息找到新会话。
    """

    pending = inbox.pending_count(record.conversation_id)
    goal_id = goal_id or record.goal_id
    root_session_id = record.root_session_id or record.conversation_id
    new_session_id = next_session_id(root_session_id, store)
    prepare_session(
        new_session_id,
        backend=record.backend,
        model=record.model,
        cwd=record.cwd,
        server_url=record.server_url,
        goal_id=goal_id,
        root_session_id=root_session_id,
        store=store,
    )
    text = prompt or build_handoff_prompt(
        old_session_id=record.conversation_id,
        new_session_id=new_session_id,
        decision=decision,
        turn=turn,
        pending=pending,
        last_result=last_result,
        intent_path=intent_path,
        handoff_doc=handoff_doc,
        goal_id=goal_id,
    )
    message = inbox.enqueue(new_session_id, text)
    moved = inbox.move_pending(record.conversation_id, new_session_id)
    store.update(record.conversation_id, status=HANDOFF_STATUS)
    outcome = HandoffOutcome(
        old_session_id=record.conversation_id,
        new_session_id=new_session_id,
        moved_messages=moved,
        prompt_message_id=message.id,
        decision=decision,
        goal_id=goal_id,
        root_session_id=root_session_id,
    )
    HandoffLog(inbox.db_path).record(outcome, turn=turn, pending=pending)
    return outcome


def make_boundary(
    *,
    inbox: SessionInbox | None = None,
    store: SessionStore | None = None,
    remaining_turns: int | None = None,
    max_turns: int = 0,
    intent_path: str | None = None,
    handoff_doc: str | None = None,
    price_mode: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> Callable[[str, Any, InboxMessage], BoundarySwitch | None]:
    """构造 ``ac serve --auto-handoff`` 的轮次边界回调。

    回调只在有 pending 消息时被驱动调用；决策或 handoff 失败一律返回
    ``None``（继续当前会话），保证队列不被中断。
    """

    inbox = inbox or SessionInbox()
    store = store or SessionStore()
    log = log or (lambda line: None)

    def boundary(
        session_id: str, stats: Any, message: InboxMessage
    ) -> BoundarySwitch | None:
        record = store.get(session_id)
        if record is None:
            return None
        pending = inbox.pending_count(session_id)
        remaining, r_source = resolve_remaining_turns(
            remaining_turns,
            pending,
            max_turns,
            int(getattr(stats, "turns_completed", 0)),
        )
        decision = decide(
            session_id,
            backend=record.backend,
            backend_session_id=record.backend_session_id,
            remaining_turns=remaining,
            r_source=r_source,
            timeout=timeout,
            price_mode=price_mode,
        )
        log(
            f"[ac] handoff decision session={session_id} action={decision.action} "
            f"C={decision.context if decision.context is not None else '-'} "
            f"R={remaining}({r_source}) q={decision.requests_per_turn} "
            f"h={decision.cache_hit_rate} C*={decision.threshold} "
            f"src={observation_note(decision) or '-'} "
            f"reason={decision.reason}"
        )
        if decision.action != HANDOFF:
            return None

        previous = inbox.list(session_id, limit=1, statuses=(DONE,))
        last_result = (previous[0].result_text or "") if previous else ""
        try:
            outcome = perform_handoff(
                record,
                decision,
                store=store,
                inbox=inbox,
                intent_path=intent_path,
                handoff_doc=handoff_doc,
                turn=int(getattr(stats, "turns_completed", 0)),
                last_result=last_result,
            )
        except Exception as exc:  # noqa: BLE001 - handoff 失败必须回退到继续
            log(f"[ac] handoff failed: {type(exc).__name__}: {exc}；继续当前会话")
            return None
        log(
            f"[ac] handoff done {outcome.old_session_id} -> {outcome.new_session_id} "
            f"moved={outcome.moved_messages} prompt={outcome.prompt_message_id}"
        )
        return BoundarySwitch(
            new_session_id=outcome.new_session_id,
            reason=decision.reason,
        )

    return boundary


# ---- handoff 审计 ----


class HandoffLog:
    """记录 old→new 的交接事件，供 ``ac inbox`` 展示状态流转。"""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(
            db_path or os.environ.get("AC_STATE_DB", "") or SessionStore().db_path
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self):
        import sqlite3

        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_handoff (
                    id TEXT PRIMARY KEY,
                    old_session_id TEXT NOT NULL,
                    new_session_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    turn INTEGER,
                    context INTEGER,
                    threshold REAL,
                    remaining_turns INTEGER,
                    pending_moved INTEGER,
                    zhandoff_bin TEXT,
                    goal_id TEXT,
                    root_session_id TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(session_handoff)")
            }
            for name, ddl in (
                ("zhandoff_bin", "TEXT"),
                ("goal_id", "TEXT"),
                ("root_session_id", "TEXT"),
            ):
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE session_handoff ADD COLUMN {name} {ddl}"
                    )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS session_handoff_old_idx
                ON session_handoff(old_session_id, created_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS session_handoff_new_idx
                ON session_handoff(new_session_id, created_at)
                """
            )

    def record(
        self,
        outcome: HandoffOutcome,
        *,
        turn: int = 0,
        pending: int = 0,
    ) -> None:
        decision = outcome.decision
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO session_handoff
                    (id, old_session_id, new_session_id, reason, turn, context,
                     threshold, remaining_turns, pending_moved, zhandoff_bin,
                     goal_id, root_session_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"hof_{uuid.uuid4().hex[:24]}",
                    outcome.old_session_id,
                    outcome.new_session_id,
                    decision.reason[:500],
                    turn,
                    decision.context,
                    decision.threshold,
                    decision.remaining_turns,
                    outcome.moved_messages or pending,
                    observation_note(decision),
                    outcome.goal_id,
                    outcome.root_session_id,
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                ),
            )

    def for_session(self, session_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT * FROM session_handoff
                WHERE old_session_id = ? OR new_session_id = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (session_id, session_id, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def latest_target(self, session_id: str) -> str | None:
        """旧会话已交接时返回最新新会话 ID，用于 ``ac send`` 定向提示。"""

        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT new_session_id FROM session_handoff
                WHERE old_session_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (session_id,),
            ).fetchone()
        return str(row["new_session_id"]) if row else None