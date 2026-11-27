"""verbose 模式的人类可读事件格式化。"""

from __future__ import annotations

import json
from typing import Any


def format_event(event: dict[str, Any]) -> list[str]:
    event_type = event.get("type")
    if event_type in ("reasoning", "reasoning_delta"):
        text = event.get("text") or (event.get("part") or {}).get("text")
        return [f"[reasoning] {text}"] if text else []
    if event_type == "tool_use":
        part = event.get("part") or event
        state = part.get("state") or {}
        tool = part.get("tool") or "?"
        status = state.get("status") or "?"
        line = f"[tool] {tool} status={status}"
        if state.get("input"):
            line += f" input={_compact(state['input'])}"
        if state.get("output"):
            line += f" output={_compact(state['output'])}"
        return [line]
    if event_type in ("step_start", "step-start"):
        return ["[agent] step started"]
    if event_type in ("step_finish", "step-finish"):
        part = event.get("part") or event
        reason = part.get("reason") or "?"
        tokens = part.get("tokens") or {}
        cost = part.get("cost")
        suffix = f" tokens={tokens.get('total', 0)}" if tokens else ""
        if cost is not None:
            suffix += f" cost=${cost:.6f}"
        return [f"[agent] step finished reason={reason}{suffix}"]
    if event_type == "session_status":
        return [f"[agent] status={event.get('status') or '?'}"]
    if event_type == "error":
        return [f"[agent] error={event.get('message') or '?'}"]
    if event_type == "session_idle":
        return ["[agent] idle"]
    if event_type == "agent_exit":
        return [f"[agent] exit={event.get('returncode', '?')}"]
    return []


def _compact(value: Any, limit: int = 1200) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(value)
    if len(text) > limit:
        return text[:limit] + "…"
    return text
