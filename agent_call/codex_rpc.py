"""Codex app-server 的最小 JSON-RPC 客户端。

供 ``ac thread`` 读取线程与子 agent 历史使用。与 ``CodexBackend`` 共用同一
个 control socket，不启动第二个 app-server。
"""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path
from typing import Any

try:
    import websocket
except ImportError:  # pragma: no cover - exercised in an unprovisioned environment
    websocket = None  # type: ignore[assignment]


class CodexRpcError(RuntimeError):
    """Codex app-server 请求或连接失败。"""


def unix_socket_path(server_url: str) -> str:
    if server_url == "unix://":
        return str(Path.home() / ".codex" / "app-server-control" / "app-server-control.sock")
    return str(Path(server_url[len("unix://") :]).expanduser())


def connect(server_url: str, timeout: float = 15):
    """按 ``unix://`` / ``unix:///path`` / ``ws://`` / ``wss://`` 建立连接。"""

    if websocket is None:
        raise CodexRpcError("缺少 websocket-client；请重新安装 agent-call 依赖")
    if server_url == "unix://" or server_url.startswith("unix:///"):
        path = unix_socket_path(server_url)
        raw_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_socket.settimeout(timeout)
        try:
            raw_socket.connect(path)
            return websocket.create_connection(
                "ws://localhost",
                socket=raw_socket,
                timeout=timeout,
                suppress_origin=True,
                http_no_proxy=["localhost"],
            )
        except Exception:
            raw_socket.close()
            raise
    if server_url.startswith(("ws://", "wss://")):
        return websocket.create_connection(server_url, timeout=timeout)
    raise CodexRpcError("Codex server 必须是 unix://、unix:///绝对路径、ws:// 或 wss://")


class CodexRpcClient:
    """同步 JSON-RPC 客户端；初始化时声明 ``experimentalApi`` 能力。"""

    def __init__(
        self,
        server_url: str = "unix://",
        timeout: float = 15,
        client_name: str | None = None,
    ):
        self.server_url = server_url or "unix://"
        self.timeout = timeout or 15
        self.client_name = client_name or os.environ.get("AC_CODEX_CLIENT_NAME", "agent-call")
        self._ws = None
        self._request_id = 0

    def __enter__(self) -> "CodexRpcClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def connect(self) -> None:
        if self._ws is not None:
            return
        try:
            self._ws = connect(self.server_url, self.timeout)
            self._request(
                "initialize",
                {
                    "clientInfo": {
                        "name": self.client_name,
                        "title": "agent-call",
                        "version": "0.1.0",
                    },
                    "capabilities": {"experimentalApi": True},
                },
            )
            self._send({"method": "initialized", "params": {}})
        except Exception as exc:
            self.close()
            if isinstance(exc, CodexRpcError):
                raise
            raise CodexRpcError(f"Codex app-server 连接失败：{exc}") from exc

    def close(self) -> None:
        if self._ws is None:
            return
        try:
            self._ws.close()
        finally:
            self._ws = None

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._ws is None:
            self.connect()
        return self._request(method, params or {})

    def thread_list(
        self,
        *,
        parent_thread_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
        source_kinds: list[str] | None = None,
        sort_key: str = "updated_at",
        sort_direction: str = "desc",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "limit": limit,
            "sortKey": sort_key,
            "sortDirection": sort_direction,
        }
        if parent_thread_id:
            params["parentThreadId"] = parent_thread_id
        if cursor:
            params["cursor"] = cursor
        if source_kinds:
            params["sourceKinds"] = list(source_kinds)
        return self.request("thread/list", params)

    def thread_items(
        self,
        thread_id: str,
        *,
        limit: int = 20,
        turn_id: str | None = None,
        cursor: str | None = None,
        sort_direction: str = "desc",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "limit": limit,
            "sortDirection": sort_direction,
        }
        if turn_id:
            params["turnId"] = turn_id
        if cursor:
            params["cursor"] = cursor
        return self.request("thread/items/list", params)

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self._next_id()
        self._send({"method": method, "id": request_id, "params": params})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            message = self._receive(deadline)
            if message.get("id") == request_id:
                if message.get("error"):
                    error = message["error"]
                    detail = error.get("message") if isinstance(error, dict) else error
                    raise CodexRpcError(f"Codex {method} 错误：{detail}")
                result = message.get("result")
                return result if isinstance(result, dict) else {}
            if message.get("id") is not None and message.get("method"):
                self._send(
                    {
                        "id": message["id"],
                        "error": {
                            "code": -32601,
                            "message": "agent-call 不支持 server-initiated 请求",
                        },
                    }
                )
                raise CodexRpcError(f"Codex 要求未支持的 server 请求：{message['method']}")
        raise CodexRpcError(f"Codex {method} 等待响应超时")

    def _send(self, message: dict[str, Any]) -> None:
        if self._ws is None:
            raise CodexRpcError("Codex WebSocket 尚未建立")
        self._ws.send(json.dumps(message, ensure_ascii=False))

    def _receive(self, deadline: float) -> dict[str, Any]:
        if self._ws is None:
            raise CodexRpcError("Codex WebSocket 已关闭")
        remaining = max(0.1, deadline - time.monotonic())
        self._ws.settimeout(min(5.0, remaining))
        try:
            raw = self._ws.recv()
        except Exception as exc:
            if websocket is not None and isinstance(exc, websocket.WebSocketTimeoutException):
                if time.monotonic() < deadline:
                    return self._receive(deadline)
            raise CodexRpcError(f"Codex WebSocket 读取失败：{exc}") from exc
        if raw is None:
            raise CodexRpcError("Codex WebSocket 提前关闭")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CodexRpcError(f"Codex app-server 返回了非法 JSON：{exc}") from exc
        if not isinstance(value, dict):
            raise CodexRpcError("Codex app-server 返回的消息不是对象")
        return value

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id
