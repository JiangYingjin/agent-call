"""Codex 线程与线程项的人类可读格式化。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any


def format_thread_summary(thread: dict[str, Any]) -> str:
    """一行摘要，用于 ``ac thread list``。"""

    thread_id = str(thread.get("id") or "-")
    nickname = thread.get("agentNickname") or "-"
    role = thread.get("agentRole") or "-"
    parent = thread.get("parentThreadId") or "-"
    cwd = thread.get("cwd") or "-"
    updated = _format_unix(thread.get("updatedAt") or thread.get("recencyAt") or thread.get("createdAt"))
    label = str(thread.get("name") or thread.get("preview") or "").replace("\n", " ").strip()
    parts = [
        thread_id,
        f"nickname={nickname}",
        f"role={role}",
        f"parent={parent}",
        f"updated={updated}",
        f"cwd={cwd}",
    ]
    if label:
        parts.append(label[:120])
    return "\t".join(parts)


def format_thread_item(entry: dict[str, Any]) -> str:
    """把一个 ``thread/items/list`` 条目格式化为单块文本。"""

    item = entry.get("item") if isinstance(entry, dict) and isinstance(entry.get("item"), dict) else entry
    if not isinstance(item, dict):
        return _compact(item)
    item_type = str(item.get("type") or "unknown")
    if item_type == "agentMessage":
        return f"[assistant] {item.get('text') or ''}".rstrip()
    if item_type == "userMessage":
        return f"[user] {_content_text(item.get('content'))}".rstrip()
    if item_type == "reasoning":
        text = _reasoning_text(item)
        return f"[reasoning] {text}".rstrip()
    if item_type == "plan":
        return f"[plan] {item.get('text') or ''}".rstrip()
    if item_type == "commandExecution":
        command = item.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        line = f"[command] {command or ''} status={item.get('status') or '?'}"
        if item.get("exitCode") is not None:
            line += f" exit={item.get('exitCode')}"
        output = item.get("aggregatedOutput")
        if output:
            line += f"\n{_truncate(str(output), 1000)}"
        return line
    if item_type == "fileChange":
        changes = item.get("changes") or []
        paths = []
        if isinstance(changes, list):
            for change in changes[:10]:
                if isinstance(change, dict):
                    paths.append(str(change.get("path") or change.get("file") or _compact(change, 80)))
                else:
                    paths.append(str(change))
        suffix = f" {', '.join(paths)}" if paths else ""
        return f"[fileChange] status={item.get('status') or '?'}{suffix}"
    if item_type in ("mcpToolCall", "dynamicToolCall"):
        name = item.get("tool") or item.get("name") or "?"
        server = item.get("server")
        label = f"{server}.{name}" if server else str(name)
        line = f"[{item_type}] {label} status={item.get('status') or '?'}"
        if item.get("error"):
            line += f" error={_compact(item.get('error'), 500)}"
        elif item.get("result") is not None:
            line += f" result={_compact(item.get('result'), 500)}"
        elif item.get("arguments") is not None:
            line += f" args={_compact(item.get('arguments'), 300)}"
        return line
    if item_type == "functionCallOutput":
        return f"[functionCallOutput] {item.get('name') or '?'} {_compact(item.get('output'), 500)}"
    if item_type == "collabAgentToolCall":
        receivers = item.get("receiverThreadIds") or []
        line = f"[collabAgentToolCall] tool={item.get('tool') or '?'} status={item.get('status') or '?'}"
        if receivers:
            line += f" receivers={','.join(str(value) for value in receivers)}"
        if item.get("agentsStates"):
            line += f" agents={_compact(item.get('agentsStates'), 500)}"
        return line
    if item_type == "subAgentActivity":
        line = (
            f"[subAgentActivity] kind={item.get('kind') or '?'} "
            f"agentThreadId={item.get('agentThreadId') or '?'}"
        )
        if item.get("agentPath"):
            line += f" path={item.get('agentPath')}"
        if item.get("model"):
            line += f" model={item.get('model')}"
        if item.get("reasoningEffort"):
            line += f" effort={item.get('reasoningEffort')}"
        return line
    if item_type == "webSearch":
        query = item.get("query") or ""
        results = item.get("results")
        count = len(results) if isinstance(results, list) else 0
        line = f"[webSearch] {query}".rstrip()
        if count:
            line += f" results={count}"
        return line
    if item_type == "imageView":
        return f"[imageView] {item.get('path') or ''}".rstrip()
    if item_type == "sleep":
        return f"[sleep] durationMs={item.get('durationMs') or '?'}"
    if item_type == "contextCompaction":
        return "[contextCompaction]"
    return f"[{item_type}] {_compact(item, 800)}"


def _reasoning_text(item: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("summary", "content"):
        value = item.get(key)
        if isinstance(value, list):
            for block in value:
                text = _content_text([block]) if isinstance(block, dict) else str(block)
                if text:
                    parts.append(text)
        elif isinstance(value, str) and value:
            parts.append(value)
    return " ".join(parts).strip()


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict):
                chunks.append(
                    str(
                        block.get("text")
                        or block.get("input_text")
                        or block.get("output_text")
                        or ""
                    )
                )
        return "".join(chunks)
    if isinstance(content, dict):
        return str(content.get("text") or content.get("input_text") or content.get("output_text") or "")
    return ""


def _format_unix(value: Any) -> str:
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return "-"
    if timestamp <= 0:
        return "-"
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _compact(value: Any, limit: int = 500) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(value)
    return _truncate(text, limit)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"
