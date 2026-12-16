"""Codex app-server 后端适配。

默认通过 Codex 的 Unix-domain WebSocket 控制 socket 连接现有共享
app-server。这里保留一个很薄的 JSON-RPC/WebSocket 客户端，避免启动第二个
app-server；持久化 thread ID 由 runtime 写入 ac 的会话映射表。
"""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Callable
from typing import Any

from .codex_rpc import unix_socket_path

try:
    import websocket
except ImportError:  # pragma: no cover - exercised in an unprovisioned environment
    websocket = None  # type: ignore[assignment]


EventCallback = Callable[[dict[str, Any]], None]


class CodexBackend:
    """通过 app-server 协议执行一轮 Codex，并保留可恢复的 thread。"""

    def __init__(self, server_url: str, timeout: float = 0):
        self.server_url = server_url or "unix://"
        self.timeout = timeout or 3600
        self.client_name = os.environ.get("AC_CODEX_CLIENT_NAME", "agent-call")
        self.approval_policy = os.environ.get("AC_CODEX_APPROVAL_POLICY", "never")
        self.sandbox = os.environ.get("AC_CODEX_SANDBOX", "workspace-write")
        self._request_id = 0
        self._ws = None
        self._events: list[dict[str, Any]] = []
        self._text_by_item: dict[str, str] = {}
        self._text_order: list[str] = []
        self._terminal: dict[str, Any] | None = None
        self._active_thread_id = ""
        self._active_turn_id = ""
        # 当前轮里由父线程 spawn 出来的子线程；子线程事件单独归类，不进入父结果。
        self._subagent_thread_ids: list[str] = []
        self._seen_subagents: set[str] = set()

    def interrupt(self) -> bool:
        """通过第二条连接发送 ``turn/interrupt``。

        运行中的连接由 run 线程独占读取，watchdog 不能复用，否则会与
        ``_receive`` 抢同一 WebSocket 的帧。中断是一次性控制请求，单独
        建连最稳。
        """

        thread_id = self._active_thread_id
        turn_id = self._active_turn_id
        if not thread_id or not turn_id:
            return False
        helper = self._spawn_helper()
        try:
            helper._ws = helper._connect()
            helper._request(
                "initialize",
                {
                    "clientInfo": {
                        "name": helper.client_name,
                        "title": "agent-call interrupt",
                        "version": "0.1.0",
                    }
                },
                None,
            )
            helper._send({"method": "initialized", "params": {}})
            helper._request(
                "turn/interrupt",
                {"threadId": thread_id, "turnId": turn_id},
                None,
            )
            return True
        except Exception:
            return False
        finally:
            helper._close()

    def _spawn_helper(self) -> CodexBackend:
        """中断用独立连接；测试可覆写为共享假连接。"""

        return CodexBackend(self.server_url, timeout=min(self.timeout, 15))

    def run(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
        on_event: EventCallback | None = None,
    ):
        from .backends import BackendError, BackendResult

        if websocket is None:
            raise BackendError(
                "Codex 后端缺少 websocket-client；请重新安装 agent-call 依赖"
            )
        self._events = []
        self._text_by_item = {}
        self._text_order = []
        self._terminal = None
        self._subagent_thread_ids = []
        self._seen_subagents = set()
        try:
            self._ws = self._connect()
            self._request(
                "initialize",
                {
                    "clientInfo": {
                        "name": self.client_name,
                        "title": "agent-call",
                        "version": "0.1.0",
                    }
                },
                on_event,
            )
            self._send({"method": "initialized", "params": {}})

            session_id = backend_session_id
            if session_id:
                self._request(
                    "thread/resume",
                    {"threadId": session_id},
                    on_event,
                )
            else:
                params: dict[str, Any] = {
                    "cwd": cwd,
                    "approvalPolicy": self.approval_policy,
                    "sandbox": self.sandbox,
                    "sessionStartSource": "startup",
                }
                if model and model != "default":
                    params["model"] = _codex_model(model, BackendError)
                result = self._request("thread/start", params, on_event)
                session_id = str((result.get("thread") or {}).get("id") or "")
                if not session_id:
                    raise BackendError("Codex thread/start 没有返回 thread.id")

            turn_params: dict[str, Any] = {
                "threadId": session_id,
                "input": [{"type": "text", "text": prompt}],
            }
            if model and model != "default":
                turn_params["model"] = _codex_model(model, BackendError)
            self._active_thread_id = session_id
            turn_result = self._request("turn/start", turn_params, on_event)
            turn_id = str((turn_result.get("turn") or {}).get("id") or "")
            self._active_turn_id = turn_id
            self._wait_for_terminal(on_event, session_id, turn_id)
            terminal_turn = (self._terminal or {}).get("turn") or {}
            status = terminal_turn.get("status")
            if status and status != "completed":
                from .errors import StreamInterrupted

                if status in ("interrupted", "cancelled", "canceled", "aborted"):
                    raise StreamInterrupted(
                        f"Codex turn 被中断（status={status}）",
                        partial=bool(self._text_order),
                        backend_session_id=session_id,
                    )
                raise BackendError(f"Codex turn 结束状态为 {status}")
            text = "".join(self._text_by_item[item_id] for item_id in self._text_order)
            if not text:
                raise BackendError("Codex turn/completed 未收到 agentMessage 文本")
            return BackendResult(text, session_id, events=self._events)
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError(f"Codex app-server 调用失败：{exc}") from exc
        finally:
            self._active_thread_id = ""
            self._active_turn_id = ""
            self._close()

    def _connect(self):
        assert websocket is not None
        if self.server_url == "unix://" or self.server_url.startswith("unix:///"):
            path = unix_socket_path(self.server_url)
            raw_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw_socket.settimeout(min(self.timeout, 15))
            try:
                raw_socket.connect(path)
                return websocket.create_connection(
                    "ws://localhost",
                    socket=raw_socket,
                    timeout=min(self.timeout, 15),
                    suppress_origin=True,
                    http_no_proxy=["localhost"],
                )
            except Exception:
                raw_socket.close()
                raise
        if self.server_url.startswith(("ws://", "wss://")):
            return websocket.create_connection(
                self.server_url,
                timeout=min(self.timeout, 15),
            )
        raise ValueError(
            "Codex server 必须是 unix://、unix:///绝对路径、ws:// 或 wss://"
        )

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        on_event: EventCallback | None,
    ) -> dict[str, Any]:
        from .backends import BackendError

        request_id = self._next_id()
        self._send({"method": method, "id": request_id, "params": params})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            message = self._receive(deadline)
            if message.get("id") == request_id:
                if message.get("error"):
                    error = message["error"]
                    detail = error.get("message") if isinstance(error, dict) else error
                    raise BackendError(f"Codex {method} 错误：{detail}")
                result = message.get("result")
                return result if isinstance(result, dict) else {}
            self._consume(message, on_event)
        from .errors import BackendTimeout

        raise BackendTimeout(f"Codex {method} 等待响应超时")

    def _wait_for_terminal(
        self,
        on_event: EventCallback | None,
        thread_id: str,
        turn_id: str,
    ) -> None:
        from .backends import BackendError

        deadline = time.monotonic() + self.timeout
        while self._terminal is None and time.monotonic() < deadline:
            message = self._receive(deadline)
            if message.get("id") is not None:
                if message.get("error"):
                    raise BackendError(f"Codex 请求错误：{message['error']}")
                continue
            self._consume(message, on_event)
        if self._terminal is None:
            from .errors import BackendTimeout

            raise BackendTimeout(
                f"Codex turn/completed 等待超时：thread={thread_id} turn={turn_id}"
            )

    def _consume(self, message: dict[str, Any], on_event: EventCallback | None) -> None:
        from .backends import BackendError

        method = message.get("method")
        params = message.get("params") or {}
        if message.get("id") is not None and method:
            self._send(
                {
                    "id": message["id"],
                    "error": {
                        "code": -32601,
                        "message": "agent-call 不支持 server-initiated 请求",
                    },
                }
            )
            raise BackendError(f"Codex 要求未支持的 server 请求：{method}")
        if not method:
            return
        thread_id = _notification_thread_id(params)
        if thread_id and self._active_thread_id and thread_id != self._active_thread_id:
            self._consume_subagent(method, params, thread_id, on_event)
            return
        if method == "item/agentMessage/delta":
            if not self._matches_active_turn(params.get("turnId")):
                return
            item_id = str(params.get("itemId") or "")
            delta = str(params.get("delta") or "")
            if item_id and item_id not in self._text_by_item:
                self._text_by_item[item_id] = ""
                self._text_order.append(item_id)
            if item_id:
                self._text_by_item[item_id] += delta
            self._emit(
                on_event,
                {
                    "type": "text_delta",
                    "threadId": params.get("threadId"),
                    "turnId": params.get("turnId"),
                    "itemId": item_id,
                    "text": delta,
                },
            )
            return
        if method == "item/completed":
            if not self._matches_active_turn(params.get("turnId")):
                return
            item = params.get("item") or {}
            self._note_subagent_item(item, on_event)
            if item.get("type") == "agentMessage":
                item_id = str(item.get("id") or "")
                if item_id and item_id not in self._text_by_item:
                    self._text_by_item[item_id] = str(item.get("text") or "")
                    self._text_order.append(item_id)
            elif item:
                self._emit(
                    on_event,
                    {
                        "type": "tool_use",
                        "tool": item.get("type", "item"),
                        "state": {"status": "completed"},
                        "item": item,
                        "threadId": thread_id or None,
                    },
                )
            return
        if method == "item/started":
            if not self._matches_active_turn(params.get("turnId")):
                return
            item = params.get("item") or {}
            if item:
                self._note_subagent_item(item, on_event)
                self._emit(
                    on_event,
                    {
                        "type": "tool_use",
                        "tool": item.get("type", "item"),
                        "state": {"status": "started"},
                        "item": item,
                        "threadId": thread_id or None,
                    },
                )
            return
        if method == "turn/completed":
            turn = params.get("turn") or {}
            if not self._matches_active_turn(turn.get("id") or params.get("turnId")):
                return
            self._terminal = params
            self._emit(
                on_event,
                {
                    "type": "step_finish",
                    "reason": turn.get("status", "completed"),
                    "threadId": thread_id or None,
                },
            )
            return
        if method in ("thread/started", "turn/started"):
            if method == "turn/started":
                turn = params.get("turn") or {}
                if not self._matches_active_turn(turn.get("id") or params.get("turnId")):
                    return
            self._emit(on_event, {"type": "step_start", "threadId": thread_id or None})

    def _matches_active_turn(self, turn_id: Any) -> bool:
        """同线程事件只在活动 turn 上生效；缺少 turnId 的旧协议消息保持兼容。"""

        if not turn_id:
            return True
        active = self._active_turn_id
        return not active or str(turn_id) == active

    def _consume_subagent(
        self,
        method: str,
        params: dict[str, Any],
        thread_id: str,
        on_event: EventCallback | None,
    ) -> None:
        """子线程事件只做旁路观测，不影响父线程文本与结束判定。"""

        if thread_id not in self._seen_subagents:
            # 可能是同连接上其它桌面线程的新建事件；未在父线程里确认关联前忽略。
            return
        if method == "item/agentMessage/delta":
            self._emit(
                on_event,
                {
                    "type": "text_delta",
                    "threadId": thread_id,
                    "turnId": params.get("turnId"),
                    "itemId": str(params.get("itemId") or ""),
                    "text": str(params.get("delta") or ""),
                    "subagent": True,
                },
            )
            return
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if item and item.get("type") != "agentMessage":
                self._emit(
                    on_event,
                    {
                        "type": "tool_use",
                        "tool": item.get("type", "item"),
                        "state": {
                            "status": "started" if method == "item/started" else "completed"
                        },
                        "item": item,
                        "threadId": thread_id,
                        "subagent": True,
                    },
                )
            return
        if method == "turn/completed":
            self._emit(
                on_event,
                {
                    "type": "step_finish",
                    "reason": (params.get("turn") or {}).get("status", "completed"),
                    "threadId": thread_id,
                    "subagent": True,
                },
            )

    def _note_subagent_item(
        self,
        item: dict[str, Any],
        on_event: EventCallback | None,
    ) -> None:
        """从父线程的 collab/subAgent 条目里提取子线程 ID 并通知一次。"""

        item_type = item.get("type")
        if item_type == "subAgentActivity":
            child = str(item.get("agentThreadId") or "")
            self._note_subagent_thread(
                child,
                on_event,
                kind=item.get("kind"),
                agentPath=item.get("agentPath"),
                model=item.get("model"),
                reasoningEffort=item.get("reasoningEffort"),
            )
            return
        if item_type == "collabAgentToolCall":
            for child in item.get("receiverThreadIds") or []:
                self._note_subagent_thread(
                    str(child),
                    on_event,
                    tool=item.get("tool"),
                    status=item.get("status"),
                )

    def _note_subagent_thread(
        self,
        child_thread_id: str,
        on_event: EventCallback | None,
        **info: Any,
    ) -> None:
        if (
            not child_thread_id
            or child_thread_id == self._active_thread_id
            or child_thread_id in self._seen_subagents
        ):
            return
        self._seen_subagents.add(child_thread_id)
        self._subagent_thread_ids.append(child_thread_id)
        event: dict[str, Any] = {
            "type": "subagent_thread",
            "threadId": child_thread_id,
            "parentThreadId": self._active_thread_id or None,
        }
        event.update({key: value for key, value in info.items() if value is not None})
        self._emit(on_event, event)

    def _emit(self, callback: EventCallback | None, event: dict[str, Any]) -> None:
        self._events.append(event)
        if callback is None:
            return
        try:
            callback(event)
        except Exception:
            pass

    def _send(self, message: dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("Codex WebSocket 尚未建立")
        self._ws.send(json.dumps(message, ensure_ascii=False))

    def _receive(self, deadline: float) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("Codex WebSocket 已关闭")
        remaining = max(0.1, deadline - time.monotonic())
        self._ws.settimeout(min(5.0, remaining))
        try:
            raw = self._ws.recv()
        except Exception as exc:
            if websocket is not None and isinstance(exc, websocket.WebSocketTimeoutException):
                if time.monotonic() < deadline:
                    return self._receive(deadline)
            from .errors import ConnectionFailed

            raise ConnectionFailed(f"Codex WebSocket 读取失败：{exc}") from exc
        if raw is None:
            from .errors import ConnectionFailed

            raise ConnectionFailed("Codex WebSocket 提前关闭")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Codex app-server 返回的消息不是对象")
        return value

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _close(self) -> None:
        if self._ws is None:
            return
        try:
            self._ws.close()
        finally:
            self._ws = None


def _notification_thread_id(params: dict[str, Any]) -> str:
    thread_id = params.get("threadId")
    if thread_id:
        return str(thread_id)
    thread = params.get("thread")
    if isinstance(thread, dict) and thread.get("id"):
        return str(thread["id"])
    return ""


def _codex_model(model: str, backend_error: type[RuntimeError]) -> str:
    if model.startswith(("gateway/", "kilo/")):
        raise backend_error(
            f"Codex backend 不接受网关模型名 {model!r}；请传 Codex 模型名，或省略 --model 使用默认模型"
        )
    return model
