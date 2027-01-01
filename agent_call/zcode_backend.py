"""ZCode 后端：通过 core 的 v4 channel 协议操作真实 ZCode 会话。

与 Kilo/OpenCode 的后端不同，ac 不启动第二个 ZCode agent：它连接
``~/.zcode/server`` 常驻 core 的 ``/ws``（v4 SocketProtocol + channel RPC），
在 ``zcode-agent`` channel 上调用 ``createSession`` / ``sendPrompt`` /
``readSession``。会话由 core 创建并写入 tasks-index，因此 ZCode 桌面端
任务列表会实时出现该会话，而不是只在数据库里留一条孤立的 session 行。

协议细节（2026-11-25 对 ZCode 4.0.0 实测）：

- WebSocket 二进制帧：13 字节头（type=1, id, ack, 长度大端）+ body。
- body = VS Code channel 序列化：``serialize(header) + serialize(arg)``；
  ``header = [100, id, channelName, method]``，``arg`` 是参数数组。
- 响应：``[201, id] + result``、``[202, id] + error``、``[203, id] + error``。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

try:
    import websocket
except ImportError:  # pragma: no cover - exercised in an unprovisioned environment
    websocket = None  # type: ignore[assignment]

from .backends import BackendError, BackendResult, EventCallback, _is_interruption_text
from .errors import (
    BackendTimeout,
    ConnectionFailed,
    RetryableBackendError,
    StreamInterrupted,
)

CHANNEL = "zcode-agent"
TASK_CHANNEL = "zcode-task"
PROJECT_CHANNEL = "project"
DEFAULT_SERVER_ROOT = "~/.zcode/server"
DEFAULT_TASKS_INDEX = "~/.zcode/v2/tasks-index.sqlite"

# VS Code channel 序列化类型标记。
_T_UNDEFINED = 0
_T_STRING = 1
_T_BUFFER = 2
_T_VS_BUFFER = 3
_T_ARRAY = 4
_T_OBJECT = 5
_T_INT = 6

# 请求/响应类型标记。
_MSG_PROMISE = 100
_MSG_PROMISE_SUCCESS = 201
_MSG_PROMISE_ERROR = 202
_MSG_PROMISE_ERROR_OBJ = 203

_HEADER_SIZE = 13


class ZCodeBackend:
    """在 server 上触发 ZCode 会话，并让桌面端实时可见。"""

    def __init__(self, server_url: str, timeout: float = 0):
        self.server_url = server_url or "ws://"
        self.timeout = timeout or 3600
        # 默认完全访问：ac 的后台任务无人值守，权限弹窗会直接卡死流程。
        self.mode = os.environ.get("AC_ZCODE_MODE", "yolo").strip() or "yolo"
        self.server_root = Path(
            os.environ.get("AC_ZCODE_SERVER_ROOT", DEFAULT_SERVER_ROOT)
        ).expanduser()
        self.tasks_index = Path(
            os.environ.get("AC_ZCODE_TASKS_INDEX", DEFAULT_TASKS_INDEX)
        ).expanduser()
        self._ws: Any = None
        self._next_id = 1
        self._pending = b""
        # createSession/readSession 返回的模型目录：用于补齐 reasoningLevel。
        self._model_catalog: list[dict[str, Any]] = []
        # 当前回合的活动会话：中断时由 watchdog 读取。
        self._active_session_id = ""
        self._active_workspace: dict[str, Any] = {}

    # ---- 公共入口 ----

    def interrupt(self) -> bool:
        """中断当前回合：``zcode-task`` 通道的 ``stopGeneration``。

        ``zcode-agent`` 通道没有 interruptSession（实测 Method not found）；
        ``stopGeneration`` 会把 v4 ``stop`` 命令发给同一 core，语义等同于
        桌面端的停止按钮。用独立连接发送，避免与 run 线程抢帧。
        """

        session_id = self._active_session_id
        workspace = self._active_workspace
        if not session_id or not workspace:
            return False
        helper = self._spawn_helper()
        try:
            helper._connect()
            params = dict(workspace)
            params["taskId"] = session_id
            params["runId"] = f"ac-interrupt-{os.getpid()}"
            helper._call(
                "stopGeneration", [params], channel=TASK_CHANNEL, timeout=10
            )
            print(
                f"[ac] ZCode interrupt sent session={session_id}",
                file=sys.stderr,
                flush=True,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - watchdog 会重试并记录原因
            print(
                f"[ac] ZCode interrupt failed session={session_id}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return False
        finally:
            helper._close()

    def _spawn_helper(self) -> ZCodeBackend:
        """为中断单独建连；测试可覆写为共享假连接。"""

        return ZCodeBackend(self.server_url)

    def run(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
        on_event: EventCallback | None = None,
    ) -> BackendResult:
        workspace = self._workspace(cwd)
        self._active_workspace = workspace
        self._connect()
        try:
            session_id = backend_session_id
            base_count = 0
            resumed_fresh = False
            if session_id:
                try:
                    base_count = len(self._read_messages(workspace, session_id))
                except BackendError as exc:
                    if not _is_inactive_error(exc):
                        raise
                    # 回合结束后 core 会把 session 从 runtime 卸下。先
                    # resumeSession 把原会话连同消息历史捞回来（上下文不丢）；
                    # 只有 resume 也失败才新建会话，由调用方 prompt 自带目标。
                    if self._resume_session(workspace, session_id):
                        base_count = len(self._read_messages(workspace, session_id))
                    else:
                        session_id = self._create_session(workspace)
                        resumed_fresh = True
            else:
                session_id = self._create_session(workspace)
            self._active_session_id = session_id
            text = prompt
            if resumed_fresh:
                text = (
                    "[ac-resume] 上一 backend session 已不活跃，本回合在新会话继续。\n" + prompt
                )
            try:
                self._send_prompt(workspace, session_id, text, model)
            except BackendError as exc:
                if not _is_inactive_error(exc):
                    raise
                if self._resume_session(workspace, session_id):
                    self._send_prompt(workspace, session_id, text, model)
                else:
                    session_id = self._create_session(workspace)
                    base_count = 0
                    self._active_session_id = session_id
                    self._send_prompt(
                        workspace, session_id,
                        "[ac-resume] 上一 backend session 已不活跃，本回合在新会话继续。\n" + prompt,
                        model,
                    )
            text, events = self._wait_for_turn(workspace, session_id, base_count, on_event)
        finally:
            self._active_session_id = ""
            self._active_workspace = {}
            self._close()
        return BackendResult(text, session_id, events=events)

    # ---- core 协议 ----

    def _connect(self) -> None:
        if websocket is None:
            raise BackendError("缺少 websocket-client；请安装 agent-call 依赖")
        url, token = self._resolve_endpoint()
        headers = [f"Authorization: Bearer {token}"] if token else []
        try:
            self._ws = websocket.create_connection(url, header=headers, timeout=30)
        except Exception as exc:
            raise ConnectionFailed(f"无法连接 ZCode core（{url}）：{exc}") from exc

    def _close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except OSError:
                pass
            self._ws = None

    def _resolve_endpoint(self) -> tuple[str, str]:
        if self.server_url not in ("ws://", "wss://") and self.server_url.startswith(
            ("ws://", "wss://")
        ):
            url = self.server_url
        else:
            status_file = self.server_root / "run" / "status.json"
            try:
                status = json.loads(status_file.read_text(encoding="utf-8"))
                host = str(status.get("host") or "127.0.0.1")
                port = int(status.get("port") or 0)
            except (OSError, ValueError, TypeError) as exc:
                raise BackendError(
                    f"无法读取 ZCode core 状态（{status_file}）：{exc}"
                ) from exc
            if not port:
                raise BackendError("ZCode core 状态里没有监听端口")
            url = f"ws://{host}:{port}/ws"
        token = os.environ.get("AC_ZCODE_TOKEN", "").strip()
        if not token:
            token_file = Path(
                os.environ.get(
                    "AC_ZCODE_TOKEN_FILE", str(self.server_root / "run" / "ingress-token")
                )
            ).expanduser()
            try:
                token = token_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise BackendError(f"无法读取 ZCode ingress token：{exc}") from exc
        return url, token

    def _call(
        self,
        method: str,
        params: Any = None,
        *,
        timeout: float | None = None,
        channel: str = CHANNEL,
    ) -> Any:
        if self._ws is None:
            raise BackendError("ZCode core 连接尚未建立")
        request_id = self._next_id
        self._next_id += 1
        body = _serialize([_MSG_PROMISE, request_id, channel, method]) + _serialize(
            params if params is not None else []
        )
        frame = bytearray(_HEADER_SIZE + len(body))
        frame[0] = 1
        frame[1:5] = (0).to_bytes(4, "big")
        frame[5:9] = (0).to_bytes(4, "big")
        frame[9:13] = len(body).to_bytes(4, "big")
        frame[_HEADER_SIZE:] = body
        try:
            self._ws.send_binary(bytes(frame))
        except Exception as exc:
            raise ConnectionFailed(f"向 ZCode core 发送请求失败：{exc}") from exc

        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise BackendTimeout(f"ZCode 请求超时（{method}）")
            try:
                self._ws.settimeout(max(1.0, min(60.0, remaining)))
                chunk = self._ws.recv()
            except Exception as exc:
                if _is_socket_timeout(exc):
                    continue
                raise ConnectionFailed(f"读取 ZCode core 响应失败：{exc}") from exc
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            self._pending += chunk
            for header, data in self._drain_frames():
                kind = header[0]
                if kind == _MSG_PROMISE_SUCCESS and header[1] == request_id:
                    return data
                if kind in (_MSG_PROMISE_ERROR, _MSG_PROMISE_ERROR_OBJ) and header[1] == request_id:
                    raise BackendError(f"ZCode {method} 失败：{_error_text(data)}")

    def _drain_frames(self) -> list[tuple[list[Any], Any]]:
        frames: list[tuple[list[Any], Any]] = []
        while len(self._pending) >= _HEADER_SIZE:
            length = int.from_bytes(self._pending[9:13], "big")
            if len(self._pending) < _HEADER_SIZE + length:
                break
            frame_type = self._pending[0]
            body = self._pending[_HEADER_SIZE : _HEADER_SIZE + length]
            self._pending = self._pending[_HEADER_SIZE + length :]
            if frame_type != 1 or not body:
                continue
            try:
                header, data = _deserialize_pair(body)
            except ValueError:
                continue
            if isinstance(header, list) and header:
                frames.append((header, data))
        return frames

    # ---- zcode-agent 方法 ----

    def _create_session(self, workspace: dict[str, Any]) -> str:
        params: dict[str, Any] = dict(workspace)
        params["persistence"] = "immediate"
        params["mode"] = self.mode
        project_id = self._project_id(workspace)
        if project_id:
            params["projectId"] = project_id
        try:
            snapshot = self._call("createSession", [params])
        except BackendError as exc:
            # remote host（桌面的 SSH 项目）要求会话必须属于已注册项目；
            # 任意 cwd 首次使用时自动把该目录注册为项目并重试（可用
            # AC_ZCODE_AUTO_PROJECT=0 关闭），避免每次换目录都要在桌面端手加项目。
            if project_id or "project.remote-project-required" not in str(exc):
                raise
            params["projectId"] = self._register_project(workspace["workspacePath"])
            snapshot = self._call("createSession", [params])
        self._model_catalog = _model_catalog(snapshot) or self._model_catalog
        session_id = _session_id(snapshot)
        if not session_id:
            raise BackendError("ZCode 创建会话后没有返回 sessionId")
        return session_id

    def _register_project(self, path: str) -> str:
        """把 cwd 注册为 ZCode 项目；已注册则复用，失败时抛出带指引的错误。"""
        if os.environ.get("AC_ZCODE_AUTO_PROJECT", "1").strip() == "0":
            raise BackendError(
                f"cwd={path} 还没有 ZCode 项目：remote 工作区要求会话属于已注册项目。"
                "请先在桌面端把该目录添加为项目，或设置 AC_ZCODE_PROJECT_ID；"
                "也可去掉 AC_ZCODE_AUTO_PROJECT=0 让 ac 自动注册。"
            )
        try:
            projects = self._call("readProjects", [{}], channel=PROJECT_CHANNEL)
        except BackendError as exc:
            raise BackendError(
                f"cwd={path} 还没有 ZCode 项目，且读取项目列表失败：{exc}。"
                "请先在桌面端把该目录添加为项目，或设置 AC_ZCODE_PROJECT_ID。"
            ) from exc
        existing = projects if isinstance(projects, list) else []
        for project in existing:
            if not isinstance(project, dict) or project.get("deleted"):
                continue
            roots = [
                str(root.get("rootPath"))
                for root in project.get("roots") or []
                if isinstance(root, dict)
            ]
            if path in roots:
                return str(project.get("id") or "")
        name = Path(path).name or "workspace"
        taken = {str(project.get("name")) for project in existing if isinstance(project, dict)}
        candidate = name
        suffix = 2
        while candidate in taken:
            candidate = f"{name}-{suffix}"
            suffix += 1
        try:
            created = self._call(
                "saveProject",
                [{"name": candidate, "roots": [path]}],
                channel=PROJECT_CHANNEL,
            )
        except BackendError as exc:
            raise BackendError(
                f"cwd={path} 还没有 ZCode 项目，自动注册失败：{exc}。"
                "请先在桌面端把该目录添加为项目，或设置 AC_ZCODE_PROJECT_ID。"
            ) from exc
        project_id = str((created or {}).get("id") or "") if isinstance(created, dict) else ""
        if not project_id:
            raise BackendError(f"cwd={path} 自动注册 ZCode 项目后没有返回项目 ID")
        return project_id

    def _resume_session(self, workspace: dict[str, Any], session_id: str) -> bool:
        """把已卸下的 backend session 连消息历史一起恢复到 runtime。

        ZCode 4.1.2 的 ``zcode-agent`` 通道提供 ``resumeSession``（旧版没有，
        这也是 ac 早期直接新建会话的原因）。恢复失败不要抛，交给调用方决定
        是否降级新建会话。
        """

        params: dict[str, Any] = dict(workspace)
        params["sessionId"] = session_id
        try:
            snapshot = self._call("resumeSession", [params], timeout=120)
        except (BackendError, BackendTimeout, ConnectionFailed):
            return False
        if not isinstance(snapshot, dict):
            return False
        self._model_catalog = _model_catalog(snapshot) or self._model_catalog
        print(
            f"[ac] ZCode resume session={session_id} "
            f"messages={len(snapshot.get('messages') or [])}",
            file=sys.stderr,
            flush=True,
        )
        return True

    def _send_prompt(
        self,
        workspace: dict[str, Any],
        session_id: str,
        prompt: str,
        model: str,
    ) -> None:
        params: dict[str, Any] = dict(workspace)
        params["sessionId"] = session_id
        params["content"] = prompt
        # 权限模式随每条输入提交；新会话创建后再 setMode 对首次输入无效。
        if self.mode:
            params["mode"] = self.mode
        selection = _model_selection(model, self._model_catalog)
        if selection:
            params["modelSelection"] = selection
        result = self._call("sendPrompt", [params])
        if isinstance(result, dict) and result.get("accepted") is False:
            raise BackendError(f"ZCode 拒绝该输入：{_error_text(result)}")

    def _read_snapshot(self, workspace: dict[str, Any], session_id: str) -> dict[str, Any]:
        params: dict[str, Any] = dict(workspace)
        params["sessionId"] = session_id
        params["messageLimit"] = 500
        snapshot = self._call("readSession", [params])
        return snapshot if isinstance(snapshot, dict) else {}

    def _read_messages(self, workspace: dict[str, Any], session_id: str) -> list[dict[str, Any]]:
        snapshot = self._read_snapshot(workspace, session_id)
        self._model_catalog = _model_catalog(snapshot) or self._model_catalog
        messages = snapshot.get("messages") or []
        return [message for message in messages if isinstance(message, dict)]

    def _wait_for_turn(
        self,
        workspace: dict[str, Any],
        session_id: str,
        base_count: int,
        on_event: EventCallback | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        events: list[dict[str, Any]] = []
        emitted: dict[str, str] = {}
        seen_tools: set[str] = set()
        seen_steps: set[str] = set()
        last_status: str | None = None
        stable = 0
        seen_running = False
        idle_without_text = 0
        consecutive_failures = 0
        deadline = time.time() + self.timeout
        while True:
            try:
                snapshot = self._read_snapshot(workspace, session_id)
                consecutive_failures = 0
            except RetryableBackendError as exc:
                # prompt 已经发出，整轮重试会重复执行；这里只重试读取。
                consecutive_failures += 1
                if consecutive_failures >= 5 or time.time() >= deadline:
                    raise StreamInterrupted(
                        f"读取 ZCode 会话失败：{exc}",
                        partial=bool(events),
                        backend_session_id=session_id,
                    ) from exc
                time.sleep(1.0)
                continue

            messages = [
                message for message in (snapshot.get("messages") or []) if isinstance(message, dict)
            ]
            projection = snapshot.get("projection") or {}
            status = str(projection.get("status") or "")
            if status and status != last_status:
                last_status = status
                _record(events, on_event, {"type": "session_status", "status": status})

            # 只把本回合新增的消息映射成事件；续跑时历史消息的
            # step_finish/tool_use 不能再次上报，否则会被重复计费/重放。
            for event in _message_events(messages[base_count:], emitted, seen_tools, seen_steps):
                _record(events, on_event, event)

            assistant_texts = [
                _message_text(message)
                for message in messages[base_count:]
                if _message_role(message) == "assistant" and _message_text(message)
            ]
            text = assistant_texts[-1] if assistant_texts else ""

            if status == "interrupted":
                _record(events, on_event, {"type": "session_idle"})
                raise StreamInterrupted(
                    "ZCode 会话被中断（status=interrupted）",
                    partial=bool(text),
                    backend_session_id=session_id,
                )

            if status == "error":
                # 失败可能没有任何 assistant 文本（例如模型参数错误），
                # 不能等 assistant_texts 出现，否则会空转到超时。
                detail = (
                    _error_text(projection.get("lastError") or projection.get("error") or text)
                    or "未知错误"
                )
                if _is_interruption_text(detail):
                    raise StreamInterrupted(
                        f"ZCode 会话流式响应被中断：{detail[:500]}",
                        partial=False,
                        backend_session_id=session_id,
                    )
                raise BackendError(f"ZCode 会话执行失败：{detail[:500]}")

            if status == "completed" and not assistant_texts:
                raise BackendError("ZCode 会话已完成但没有返回文本")

            if status == "running":
                seen_running = True

            if status in ("idle", "completed") and assistant_texts:
                stable += 1
                idle_without_text = 0
                if stable >= 2 or status == "completed":
                    _record(events, on_event, {"type": "session_idle"})
                    if _is_interruption_text(text):
                        # 后端把中断写成正文、状态却是 idle/completed 的场景。
                        raise StreamInterrupted(
                            f"ZCode 会话流式响应被中断：{text[:500]}",
                            partial=False,
                            backend_session_id=session_id,
                        )
                    return text, events
            elif status == "idle" and seen_running:
                # 回合曾经运行过，又回到 idle 却没有新的 assistant 文本：
                # stop 之后 ZCode 会留下 user 中断标记并直接结束，不再产出
                # 收尾文本。继续等只会拖到 turn-timeout，这里按中断收口。
                stable = 0
                idle_without_text += 1
                if idle_without_text >= 2:
                    _record(events, on_event, {"type": "session_idle"})
                    raise StreamInterrupted(
                        "ZCode 回合在停止后结束，没有返回 assistant 文本",
                        partial=bool(events),
                        backend_session_id=session_id,
                    )
            else:
                stable = 0
                idle_without_text = 0

            if time.time() >= deadline:
                raise BackendTimeout(f"ZCode 会话执行超时（{session_id}）")
            time.sleep(0.8)

    # ---- 工作区与项目解析 ----

    def _workspace(self, cwd: str) -> dict[str, Any]:
        path = str(Path(cwd).expanduser().resolve())
        identity = os.environ.get("AC_ZCODE_WORKSPACE_IDENTITY", "").strip()
        if not identity:
            identity = self._lookup_identity(path)
        workspace: dict[str, Any] = {"workspacePath": path, "workspaceKey": identity or path}
        if identity:
            workspace["workspaceIdentity"] = identity
        return workspace

    def _lookup_identity(self, path: str) -> str:
        """从桌面端索引里找该目录的 remote workspace key（决定桌面端可见性）。"""
        if not self.tasks_index.exists():
            return ""
        queries = (
            "SELECT canonical_key FROM workspace_alias WHERE path = ?",
            "SELECT workspace_identity FROM tasks "
            "WHERE workspace_path = ? AND workspace_identity IS NOT NULL LIMIT 1",
        )
        try:
            connection = sqlite3.connect(
                f"file:{self.tasks_index}?mode=ro", uri=True, timeout=5
            )
        except sqlite3.Error:
            return ""
        try:
            for query in queries:
                try:
                    row = connection.execute(query, (path,)).fetchone()
                except sqlite3.Error:
                    continue
                if row and row[0]:
                    return str(row[0])
        finally:
            connection.close()
        return ""

    def _project_id(self, workspace: dict[str, Any]) -> str:
        explicit = os.environ.get("AC_ZCODE_PROJECT_ID", "").strip()
        if explicit:
            return explicit
        if not workspace.get("workspaceIdentity"):
            return ""
        if not self.tasks_index.exists():
            return ""
        try:
            connection = sqlite3.connect(
                f"file:{self.tasks_index}?mode=ro", uri=True, timeout=5
            )
        except sqlite3.Error:
            return ""
        try:
            row = connection.execute(
                "SELECT p.project_id FROM projects p "
                "JOIN project_roots r ON r.project_id = p.project_id "
                "WHERE r.root_path = ? AND p.deleted = 0 "
                "ORDER BY p.updated_at DESC LIMIT 1",
                (workspace["workspacePath"],),
            ).fetchone()
        except sqlite3.Error:
            return ""
        finally:
            connection.close()
        return str(row[0]) if row else ""


# ---- 协议编解码 ----


def _varint(value: int) -> bytes:
    if value == 0:
        return b"\x00"
    out = bytearray()
    while value:
        byte = value & 0x7F
        value >>= 7
        if value:
            byte |= 0x80
        out.append(byte)
    return bytes(out)


def _serialize(value: Any) -> bytes:
    if value is None:
        return bytes([_T_UNDEFINED])
    if isinstance(value, str):
        data = value.encode("utf-8")
        return bytes([_T_STRING]) + _varint(len(data)) + data
    if isinstance(value, (bytes, bytearray)):
        return bytes([_T_BUFFER]) + _varint(len(value)) + bytes(value)
    if isinstance(value, (list, tuple)):
        parts = [bytes([_T_ARRAY]), _varint(len(value))]
        parts.extend(_serialize(item) for item in value)
        return b"".join(parts)
    if isinstance(value, bool):
        # VS Code 的 serialize 只把整数走 Int 分支，布尔按 JSON 对象编码。
        data = (b"true" if value else b"false")
        return bytes([_T_OBJECT]) + _varint(len(data)) + data
    if isinstance(value, int):
        return bytes([_T_INT]) + _varint(value)
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return bytes([_T_OBJECT]) + _varint(len(data)) + data


def _deserialize_pair(body: bytes) -> tuple[Any, Any]:
    reader = _Reader(body)
    header = reader.read()
    data = reader.read() if reader.remaining else None
    return header, data


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0

    @property
    def remaining(self) -> int:
        return len(self.data) - self.offset

    def _varint(self) -> int:
        result = 0
        shift = 0
        while True:
            if self.offset >= len(self.data):
                raise ValueError("unexpected end of frame")
            byte = self.data[self.offset]
            self.offset += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    def _take(self, length: int) -> bytes:
        end = self.offset + length
        if end > len(self.data):
            raise ValueError("unexpected end of frame")
        chunk = self.data[self.offset : end]
        self.offset = end
        return chunk

    def read(self) -> Any:
        marker = self._take(1)[0]
        if marker == _T_UNDEFINED:
            return None
        if marker == _T_STRING:
            return self._take(self._varint()).decode("utf-8", errors="replace")
        if marker in (_T_BUFFER, _T_VS_BUFFER):
            return self._take(self._varint())
        if marker == _T_ARRAY:
            length = self._varint()
            return [self.read() for _ in range(length)]
        if marker == _T_OBJECT:
            return json.loads(self._take(self._varint()).decode("utf-8", errors="replace"))
        if marker == _T_INT:
            return self._varint()
        raise ValueError(f"unknown serialization marker {marker}")


# ---- 事件与文本提取 ----


def _record(
    events: list[dict[str, Any]], on_event: EventCallback | None, event: dict[str, Any]
) -> None:
    events.append(event)
    if on_event is None:
        return
    try:
        on_event(event)
    except Exception:
        # 观测输出失败不能改变 Agent 任务结果。
        pass


def _message_events(
    messages: list[dict[str, Any]],
    emitted: dict[str, str],
    seen_tools: set[str],
    seen_steps: set[str],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for message in messages:
        if _message_role(message) != "assistant":
            continue
        for part in message.get("parts") or []:
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            part_id = str(part.get("partId") or part.get("id") or "")
            if part_type == "reasoning":
                full = str(part.get("text") or "")
                delta = _delta_for(part_id, full, emitted)
                if delta:
                    events.append({"type": "reasoning_delta", "text": delta})
            elif part_type == "tool":
                key = str(part.get("callID") or part_id)
                if key in seen_tools:
                    continue
                state = part.get("state") or {}
                status = str(state.get("status") or "")
                # 只在工具到达终态时发一次；running 时先记下，等完成后再发，
                # 否则首轮 running 会把后续 completed 事件永久吞掉。
                if status not in ("completed", "success", "error", "failed"):
                    continue
                seen_tools.add(key)
                events.append({"type": "tool_use", "part": part})
            elif part_type == "step-finish":
                # 同一 part 会在多次轮询里重复出现，按 partId 去重，
                # 否则每个 token 数字会被重复计费。
                step_key = part_id or str(part.get("messageId") or "")
                if step_key and step_key in seen_steps:
                    continue
                if step_key:
                    seen_steps.add(step_key)
                events.append({"type": "step_finish", "part": part})
    return events


def _delta_for(part_id: str, full: str, emitted: dict[str, str]) -> str:
    previous = emitted.get(part_id, "")
    if full.startswith(previous):
        delta = full[len(previous) :]
    elif previous.startswith(full):
        delta = ""
    else:
        delta = full
    emitted[part_id] = full
    return delta


def _message_role(message: dict[str, Any]) -> str:
    info = message.get("info")
    if isinstance(info, dict) and info.get("role"):
        return str(info["role"])
    return str(message.get("role") or "")


def _message_text(message: dict[str, Any]) -> str:
    texts = [
        str(part.get("text") or "")
        for part in message.get("parts") or []
        if isinstance(part, dict) and part.get("type") == "text"
    ]
    return "".join(texts).strip()


def _session_id(snapshot: Any) -> str:
    if not isinstance(snapshot, dict):
        return ""
    session = snapshot.get("session") or {}
    if isinstance(session, dict):
        value = session.get("sessionId")
        if value:
            return str(value)
    value = snapshot.get("sessionId")
    return str(value) if value else ""


def _model_selection(
    model: str, catalog: list[dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """把 ``provider/model`` 或纯模型名转换为 ZCode 的 modelSelection。

    ZCode 的 reasoning 模型必须带 ``options.reasoningLevel``，否则会话
    直接报 invalid_model_request。级别从 createSession/readSession 返回的
    模型目录里取默认档位；也可用 ``-m main$max`` 或
    ``AC_ZCODE_REASONING_LEVEL`` 显式指定。
    """
    value = (model or "").strip()
    if not value:
        return None
    level_override = os.environ.get("AC_ZCODE_REASONING_LEVEL", "").strip()
    if "$" in value:
        value, _, suffix = value.partition("$")
        value = value.strip()
        level_override = suffix.strip() or level_override
    if not value:
        return None

    provider_id, model_id = _split_model(value, catalog)
    if not provider_id:
        return None
    level = level_override or _level_from_catalog(catalog, provider_id, model_id)
    selection: dict[str, Any] = {"providerId": provider_id, "modelId": model_id}
    if level:
        selection["options"] = {"reasoningLevel": level}
    return selection


def _split_model(
    value: str, catalog: list[dict[str, Any]] | None = None
) -> tuple[str, str]:
    """拆分 provider 与 model；``or/dsf`` 这类模型名不能被误拆。"""
    explicit = os.environ.get("AC_ZCODE_PROVIDER", "").strip()
    if explicit:
        return explicit, value
    # 先按「整个字符串就是 modelId」解析（gateway 的 or/dsf、ds/f 含斜杠）。
    provider = _provider_for_model(value)
    if provider:
        return provider, value
    if "/" in value:
        head, rest = value.split("/", 1)
        if head in _known_providers(catalog) or head:
            return head, rest
    return "", value


def _level_from_catalog(
    catalog: list[dict[str, Any]] | None, provider_id: str, model_id: str
) -> str:
    for entry in catalog or []:
        ref = entry.get("ref") or {}
        if str(ref.get("providerId")) != provider_id or str(ref.get("modelId")) != model_id:
            continue
        reasoning = entry.get("reasoning") or {}
        levels = [str(level.get("value")) for level in reasoning.get("levels") or []]
        if not levels:
            return ""
        # ac 默认要最高思考强度；模型不支持 max 时退回模型默认档位。
        if "max" in levels:
            return "max"
        default = str(reasoning.get("defaultLevel") or "")
        if default in levels:
            return default
        capable = [level for level in levels if level not in ("disabled", "none")]
        return capable[-1] if capable else levels[-1]
    return ""


def _model_catalog(snapshot: Any) -> list[dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return []
    settings = snapshot.get("settings") or {}
    model = settings.get("model") if isinstance(settings, dict) else None
    available = (model or {}).get("available") if isinstance(model, dict) else None
    if not isinstance(available, list):
        return []
    return [entry for entry in available if isinstance(entry, dict)]


def _known_providers(catalog: list[dict[str, Any]] | None = None) -> set[str]:
    providers = {
        str((entry.get("ref") or {}).get("providerId"))
        for entry in catalog or []
        if isinstance(entry, dict)
    }
    path = Path(
        os.environ.get(
            "AC_ZCODE_PROVIDER_CONFIG", "~/.zcode/v2/provider_config.json"
        )
    ).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {name for name in providers if name}
    config = data.get("config") if isinstance(data, dict) else None
    if isinstance(config, dict):
        providers.update(str(pid) for pid in (config.get("providerOrder") or []))
        rules = ((config.get("providerConfigRules") or {}).get("providerRules")) or []
        for rule in rules:
            if isinstance(rule, dict) and rule.get("providerId"):
                providers.add(str(rule["providerId"]))
    return {name for name in providers if name}


def _provider_for_model(model: str) -> str:
    """按 providerOrder 查找包含该模型的 provider id；找不到返回空串。"""
    path = Path(
        os.environ.get(
            "AC_ZCODE_PROVIDER_CONFIG", "~/.zcode/v2/provider_config.json"
        )
    ).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    config = data.get("config") if isinstance(data, dict) else None
    if not isinstance(config, dict):
        return ""
    rules = ((config.get("providerConfigRules") or {}).get("providerRules")) or []
    by_id = {
        str(rule.get("providerId")): rule
        for rule in rules
        if isinstance(rule, dict) and rule.get("providerId")
    }
    order = [str(pid) for pid in (config.get("providerOrder") or [])]
    for provider_id in order:
        if _provider_has_model(by_id.get(provider_id), model):
            return provider_id
    for provider_id, rule in by_id.items():
        if _provider_has_model(rule, model):
            return provider_id
    return ""


def _provider_has_model(rule: dict[str, Any] | None, model: str) -> bool:
    if not isinstance(rule, dict):
        return False
    config = rule.get("config") or {}
    if not isinstance(config, dict):
        return False
    for key in ("personalModelIds", "modelOrder"):
        values = config.get(key) or []
        if model in [str(value) for value in values]:
            return True
    return False


def _is_socket_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "timed out" in str(exc).lower()


_INACTIVE_MARKERS = (
    "not active",
    "not ready",
    "session not found",
    "session runtime is not ready",
)


def _is_inactive_error(exc: BaseException) -> bool:
    """core 卸下会话后 readSession/sendPrompt 的报错，可尝试 resumeSession。"""

    text = str(exc).lower()
    return any(marker in text for marker in _INACTIVE_MARKERS)


def _error_text(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error", "reason", "name"):
            value = payload.get(key)
            if value:
                if isinstance(value, dict):
                    return _error_text(value)
                return str(value)[:500]
        return json.dumps(payload, ensure_ascii=False)[:500]
    return str(payload)[:500]
