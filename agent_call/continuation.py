"""任务内继续：模型调用 ``ac continue``，由 ac 决定同会话还是新会话。

这里不引入轮次/计数：是否继续由模型根据 INTENT 与验收标准判断；ac 只负责
在调用点测量上下文，并在需要时切换到新会话，然后启动下一次单次执行。
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .handoff import (
    DEFAULT_TIMEOUT,
    HANDOFF_STATUS,
    HandoffDecision,
    HandoffLog,
    HandoffOutcome,
    build_continue_prompt,
    measure_context,
    next_session_id,
)
from .inbox import driver_alive
from .jobs import JobSpec, create_job
from .runtime import prepare_session
from .store import SessionRecord, SessionStore

DEFAULT_HANDOFF_TOKENS = 400_000
SAME = "same"
HANDOFF = "handoff"
DEGRADED = "degraded"

Spawn = Callable[[JobSpec, str], Any]


@dataclass(frozen=True)
class ContinueOutcome:
    requested_session_id: str
    session_id: str
    backend_session_id: str | None
    action: str
    reason: str
    job_id: str
    context: int | None = None
    hard_guard: int | None = None
    handoff_tokens: int | None = None
    new_session_id: str | None = None
    zhandoff_bin: str | None = None
    zhandoff_overridden: bool = False
    goal_id: str | None = None
    root_session_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_session_id": self.requested_session_id,
            "session_id": self.session_id,
            "backend_session_id": self.backend_session_id,
            "action": self.action,
            "reason": self.reason,
            "job_id": self.job_id,
            "context": self.context,
            "hard_guard": self.hard_guard,
            "handoff_tokens": self.handoff_tokens,
            "new_session_id": self.new_session_id,
            "zhandoff_bin": self.zhandoff_bin,
            "zhandoff_overridden": self.zhandoff_overridden,
            "goal_id": self.goal_id,
            "root_session_id": self.root_session_id,
        }


def _spec(record: SessionRecord, session_id: str) -> JobSpec:
    return JobSpec(
        session_id=session_id,
        backend=record.backend,
        model=record.model,
        cwd=record.cwd,
        server_url=record.server_url,
    )


def _run_continue_gate(command: str, *, session_id: str | None = None,
                       goal_id: str | None = None) -> None:
    """执行续跑闸门命令；非零退出即拒绝继续（0 与 2 放行，2 表示读不到状态 fail-open）。

    会话/目标通过环境变量传给闸门，使 `tower gate-check` 能同时识别局部暂停
    （目标子树 paused/archived）；不设置环境变量时闸门只查全局暂停。
    """
    env = os.environ.copy()
    if session_id:
        env["AC_CONTINUE_SESSION"] = session_id
    if goal_id:
        env["AC_CONTINUE_GOAL"] = goal_id
    proc = subprocess.run(
        command, shell=True, capture_output=True, text=True, timeout=15, env=env,
    )
    if proc.returncode in (0, 2):
        return
    detail = (proc.stderr or proc.stdout or "").strip() or f"exit={proc.returncode}"
    raise ValueError(f"自动续跑已被暂停：{detail}")


def continue_session(
    record: SessionRecord,
    instruction: str,
    *,
    store: SessionStore,
    handoff_tokens: int = DEFAULT_HANDOFF_TOKENS,
    intent_path: str | None = None,
    handoff_doc: str | None = None,
    goal_id: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    price_mode: str | None = None,
    spawn: Spawn | None = None,
    continue_gate: str | None = None,
) -> ContinueOutcome:
    """为下一次执行铺路：同会话、新会话或降级同会话。

    ``spawn`` 默认是 :func:`agent_call.jobs.create_job`；测试可注入假实现。
    ``goal_id`` 是不透明标签，只随会话链复制，不参与 ac 的调度判断。
    ``continue_gate`` 是可选的续跑闸门命令（见 :func:`_run_continue_gate`）。
    """

    instruction = instruction.strip()
    if not instruction:
        raise ValueError("下一步指令不能为空")
    requested = record.conversation_id
    goal_id = goal_id or record.goal_id
    if continue_gate:
        _run_continue_gate(continue_gate, session_id=requested, goal_id=goal_id)
    spawn = spawn or (lambda spec, prompt: create_job(spec, prompt))
    root_session_id = record.root_session_id or requested

    if goal_id and record.goal_id != goal_id:
        record = store.update(requested, goal_id=goal_id)

    if record.status == HANDOFF_STATUS:
        target = HandoffLog(store.db_path).latest_target(requested)
        hint = f"；请改用 ac continue -s {target}" if target else ""
        raise ValueError(f"会话 {requested} 已交接{hint}")
    if driver_alive(requested, db_path=store.db_path):
        raise ValueError(
            f"会话 {requested} 有 live serve 驱动；目标模式链不要用 serve，"
            "或先 ac stop 该驱动"
        )

    context: int | None = None
    hard_guard: int | None = None
    source_bin: str | None = None
    source_overridden = False
    action = SAME
    reason = "同会话继续"

    if record.backend == "zcode" and record.backend_session_id:
        try:
            payload = measure_context(
                record.backend_session_id,
                timeout=timeout,
                price_mode=price_mode,
            )
            value = payload.get("context")
            context = int(value) if value is not None else None
            guard = payload.get("hard_guard")
            hard_guard = int(guard) if guard is not None else None
            source_bin = payload.get("zhandoff_bin")
            source_overridden = bool(payload.get("zhandoff_overridden"))
        except Exception as exc:  # noqa: BLE001 - 观测失败不能阻塞继续
            action = DEGRADED
            reason = f"上下文观测不可用，按同会话继续：{type(exc).__name__}: {exc}"
    else:
        action = DEGRADED
        reason = f"后端 {record.backend} 没有 zusage 上下文数据，按同会话继续"

    if action != DEGRADED and context is not None:
        over_threshold = handoff_tokens > 0 and context >= handoff_tokens
        over_guard = hard_guard is not None and context >= hard_guard
        if over_threshold or over_guard:
            action = HANDOFF
            reason = (
                f"上下文 {context} ≥ 硬护栏 {hard_guard}"
                if over_guard
                else f"上下文 {context} ≥ 切换阈值 {handoff_tokens}"
            )

    if action == HANDOFF:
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
        prompt = build_continue_prompt(
            old_session_id=requested,
            new_session_id=new_session_id,
            instruction=instruction,
            context=context,
            hard_guard=hard_guard,
            handoff_tokens=handoff_tokens,
            intent_path=intent_path,
            handoff_doc=handoff_doc,
            goal_id=goal_id,
        )
        job = spawn(_spec(record, new_session_id), prompt)
        store.update(requested, status=HANDOFF_STATUS)
        decision = HandoffDecision(
            conversation_id=requested,
            action=HANDOFF,
            reason=reason,
            context=context,
            threshold=float(handoff_tokens) if handoff_tokens > 0 else None,
            hard_guard=hard_guard,
            zhandoff_bin=source_bin,
            zhandoff_overridden=source_overridden,
        )
        HandoffLog(store.db_path).record(
            HandoffOutcome(
                old_session_id=requested,
                new_session_id=new_session_id,
                moved_messages=0,
                prompt_message_id="",
                decision=decision,
                goal_id=goal_id,
                root_session_id=root_session_id,
            )
        )
        return ContinueOutcome(
            requested_session_id=requested,
            session_id=new_session_id,
            backend_session_id=None,
            action=action,
            reason=reason,
            job_id=str(getattr(job, "job_id", "")),
            context=context,
            hard_guard=hard_guard,
            handoff_tokens=handoff_tokens,
            new_session_id=new_session_id,
            zhandoff_bin=source_bin,
            zhandoff_overridden=source_overridden,
            goal_id=goal_id,
            root_session_id=root_session_id,
        )

    job = spawn(_spec(record, requested), instruction)
    return ContinueOutcome(
        requested_session_id=requested,
        session_id=requested,
        backend_session_id=record.backend_session_id,
        action=action,
        reason=reason,
        job_id=str(getattr(job, "job_id", "")),
        context=context,
        hard_guard=hard_guard,
        handoff_tokens=handoff_tokens,
        zhandoff_bin=source_bin,
        zhandoff_overridden=source_overridden,
        goal_id=goal_id,
        root_session_id=root_session_id,
    )