"""Kilo 与 OpenCode 的最小后端适配。"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .credentials import read_credential
from .errors import (
    BackendError,
    BackendTimeout,
    ConnectionFailed,
    RetryableBackendError,
    StreamInterrupted,
)

__all__ = [
    "BackendError",
    "BackendResult",
    "BackendTimeout",
    "ConnectionFailed",
    "EventCallback",
    "KiloBackend",
    "OpenCodeBackend",
    "RetryableBackendError",
    "StreamInterrupted",
]


@dataclass(frozen=True)
class BackendResult:
    text: str
    backend_session_id: str
    events: list[dict[str, Any]] = field(default_factory=list)


EventCallback = Callable[[dict[str, Any]], None]


class KiloBackend:
    def __init__(self, server_url: str, timeout: float = 0):
        self.server_url = server_url
        self.timeout = timeout
        self.binary = os.environ.get("AC_KILO_BIN", "kilo").strip() or "kilo"
        self.username = os.environ.get("AC_KILO_USERNAME", "kilo")
        # Kilo 的 systemd 服务默认密码是 kilo；使用独立变量，避免当前
        # 交互式 Kilo 客户端注入的同名变量污染 headless 调用。
        self.password = os.environ.get("AC_KILO_PASSWORD", "kilo")
        self._process: subprocess.Popen[str] | None = None

    def interrupt(self) -> bool:
        """终止 kilo 子进程；由 runtime 的中断 watchdog 调用。"""

        process = self._process
        if process is None or process.poll() is not None:
            return False
        _terminate(process)
        return True

    def run(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
        on_event: EventCallback | None = None,
    ) -> BackendResult:
        if not backend_session_id:
            created = _post_json(
                self.server_url + "/session?directory=" + quote(cwd, safe=""),
                {"title": prompt.strip()[:80] or "ac session"},
                username=self.username,
                password=self.password,
                timeout=self.timeout or 3600,
            )
            backend_session_id = str(created.get("id") or "")
            if not backend_session_id:
                raise BackendError("Kilo 创建 session 后没有返回 id")

        command = [
            self.binary,
            "run",
            "--format",
            "json",
            "--auto",
            "--attach",
            self.server_url,
            "--dir",
            cwd,
            "--model",
            model,
        ]
        if backend_session_id:
            command.extend(["--session", backend_session_id])
        command.append(prompt)

        try:
            child_env = os.environ.copy()
            child_env["KILO_SERVER_USERNAME"] = self.username
            child_env["KILO_SERVER_PASSWORD"] = self.password
            process = subprocess.Popen(
                command,
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise BackendError(f"无法启动 kilo：{exc}") from exc
        assert process.stdout is not None and process.stderr is not None
        self._process = process

        stderr_parts: list[str] = []
        stderr_thread = threading.Thread(
            target=_read_stderr,
            args=(process.stderr, stderr_parts),
            daemon=True,
        )
        stderr_thread.start()
        timer: threading.Timer | None = None
        if self.timeout > 0:
            timer = threading.Timer(self.timeout, _terminate, args=(process,))
            timer.start()

        events: list[dict[str, Any]] = []
        texts: list[str] = []
        session_id = backend_session_id or ""
        try:
            for line in process.stdout:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                events.append(event)
                _emit(on_event, event)
                session_id = _event_session_id(event) or session_id
                text = _kilo_text(event)
                if text:
                    texts.append(text)
            return_code = process.wait(timeout=10)
        except (KeyboardInterrupt, BrokenPipeError):
            _terminate(process)
            raise
        except subprocess.TimeoutExpired as exc:
            _terminate(process)
            raise BackendTimeout("kilo 执行超时") from exc
        finally:
            if timer is not None:
                timer.cancel()
            self._process = None
            stderr_thread.join(timeout=2)

        stderr = "".join(stderr_parts).strip()
        if return_code != 0:
            detail = f"；stderr: {stderr[:500]}" if stderr else ""
            raise BackendError(f"kilo 退出码为 {return_code}{detail}")
        if not session_id:
            raise BackendError("kilo 未返回 sessionID，无法建立可恢复会话映射")
        return BackendResult("".join(texts), session_id, events)


class OpenCodeBackend:
    def __init__(self, server_url: str, timeout: float = 0):
        self.server_url = server_url.rstrip("/")
        self.timeout = timeout or 3600
        self.username = read_credential("opencode/web/username", "OPENCODE_SERVER_USERNAME") or "opencode"
        self.password = read_credential("opencode/web/password", "OPENCODE_SERVER_PASSWORD")
        self._api_generation: int | None = None
        self._active_session_id = ""

    def interrupt(self) -> bool:
        """中断服务端正在执行的回合；v2 用原生 interrupt 端点。

        v1 没有稳定的中断接口，返回 False，由调用方决定降级策略。
        """

        session_id = self._active_session_id
        if not session_id:
            return False
        if self._generation() == 2:
            self._request_empty(
                f"/api/session/{quote(session_id, safe='')}/interrupt",
                method="POST",
                timeout=10,
            )
            return True
        try:
            self._request_empty(
                f"/session/{quote(session_id, safe='')}/abort",
                method="POST",
                timeout=10,
            )
            return True
        except BackendError:
            return False

    def run(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
        on_event: EventCallback | None = None,
    ) -> BackendResult:
        self._active_session_id = backend_session_id or ""
        if self._generation() == 2:
            return self._run_v2(
                prompt,
                backend_session_id=backend_session_id,
                cwd=cwd,
                model=model,
                on_event=on_event,
            )
        session_id = backend_session_id
        if not session_id:
            created = self._request(
                "/session?directory=" + quote(cwd, safe=""),
                method="POST",
                payload={"title": prompt.strip()[:80] or "ac session"},
            )
            session_id = str(created.get("id") or "")
            if not session_id:
                raise BackendError("OpenCode 创建 session 后没有返回 id")
        self._active_session_id = session_id

        payload: dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
        if "/" in model:
            provider_id, model_id = model.split("/", 1)
            payload["model"] = {"providerID": provider_id, "modelID": model_id}
        event_stream = None
        if on_event is not None:
            event_stream = _OpenCodeEventStream(self, session_id, cwd, on_event)
            event_stream.start()
        try:
            response = self._request(
                f"/session/{quote(session_id, safe='')}/message?directory={quote(cwd, safe='')}",
                method="POST",
                payload=payload,
            )
            if event_stream is not None:
                event_stream.wait_idle(timeout=2)
        finally:
            if event_stream is not None:
                event_stream.close()
        info = response.get("info") or {}
        response_session_id = str(info.get("sessionID") or session_id)
        texts = [
            str(part.get("text"))
            for part in response.get("parts", [])
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
        ]
        text = "".join(texts)
        if _is_interruption_text(text) and not info.get("error"):
            raise StreamInterrupted(
                f"OpenCode 流式响应被中断：{text[:200]}",
                backend_session_id=session_id,
            )
        error = _opencode_response_error(info, text)
        if error:
            raise BackendError(error)
        events = event_stream.events if event_stream and event_stream.events else [
            {"type": part.get("type"), **part}
            for part in response.get("parts", [])
            if isinstance(part, dict)
        ]
        return BackendResult(
            text,
            response_session_id,
            events=events,
        )

    def _generation(self) -> int:
        """探测服务端 API 代际：v2 的 /api/info 返回 JSON 且 version >= 2。"""
        if self._api_generation is not None:
            return self._api_generation
        try:
            request = Request(
                self.server_url + "/api/info",
                headers=self._auth_headers(),
                method="GET",
            )
            with urlopen(request, timeout=min(self.timeout, 10)) as response:
                raw = response.read(65536)
                content_type = (response.headers.get("Content-Type") or "").lower()
            if "json" in content_type:
                info = json.loads(raw.decode("utf-8"))
                version = str(info.get("version") or "")
                self._api_generation = 2 if version.startswith("2.") else 1
            else:
                self._api_generation = 1
        except (OSError, URLError, HTTPError, ValueError, AttributeError):
            self._api_generation = 1
        return self._api_generation

    def _run_v2(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
        on_event: EventCallback | None,
    ) -> BackendResult:
        session_id = backend_session_id
        model_ref = _opencode_v2_model_ref(model)
        if not session_id:
            payload: dict[str, Any] = {
                "title": prompt.strip()[:80] or "ac session",
                "location": {"directory": cwd},
            }
            if model_ref:
                payload["model"] = model_ref
            created = self._request("/api/session", method="POST", payload=payload)
            session_id = str(((created.get("data") or {}).get("id")) or "")
            if not session_id:
                raise BackendError("OpenCode 创建 session 后没有返回 id")
        self._active_session_id = session_id
        if model_ref and backend_session_id:
            try:
                self._request(
                    f"/api/session/{quote(session_id, safe='')}/model",
                    method="POST",
                    payload={"model": model_ref},
                )
            except BackendError:
                # 模型切换失败不阻断执行，沿用会话原模型。
                pass

        # 始终订阅事件流：即使调用方没要 -v，也要靠 stream 判断远端是否中断。
        event_stream = _OpenCodeV2EventStream(
            self, session_id, on_event or _noop_event
        )
        event_stream.start()
        try:
            try:
                sent = self._request(
                    f"/api/session/{quote(session_id, safe='')}/prompt",
                    method="POST",
                    payload={"text": prompt},
                )
            except BackendError as exc:
                if exc.backend_session_id is None:
                    exc.backend_session_id = session_id
                raise
            try:
                self._request_empty(
                    f"/api/experimental/session/{quote(session_id, safe='')}/wait",
                    method="POST",
                )
            except BackendError as exc:
                if exc.backend_session_id is None:
                    exc.backend_session_id = session_id
                # 等待失败（含超时）时尝试中断服务端执行，避免后台继续跑。
                try:
                    self._request_empty(
                        f"/api/session/{quote(session_id, safe='')}/interrupt",
                        method="POST",
                    )
                except BackendError:
                    pass
                raise
            event_stream.wait_idle(timeout=2)
            if event_stream.interrupted:
                raise StreamInterrupted(
                    "OpenCode 会话流式响应被远端中断（session.execution.interrupted）",
                    partial=event_stream.has_output,
                    backend_session_id=session_id,
                )
        finally:
            event_stream.close()

        try:
            messages = self._get_json(
                f"/api/session/{quote(session_id, safe='')}/message"
                "?type=assistant&order=desc&limit=20"
            )
        except BackendError as exc:
            if exc.backend_session_id is None:
                exc.backend_session_id = session_id
            raise
        items = [item for item in (messages.get("data") or []) if isinstance(item, dict)]
        user_created = ((sent.get("data") or {}).get("time") or {}).get("created") or 0
        assistants = [
            item
            for item in items
            if ((item.get("time") or {}).get("created") or 0) >= user_created
        ]
        if not assistants:
            # 服务端时钟缺失或跨秒抖动时，退回最新一条 assistant。
            assistants = items
        if not assistants:
            detail = event_stream.last_error if event_stream is not None else None
            suffix = f"：{detail}" if detail else ""
            raise BackendError(
                f"OpenCode 没有返回 assistant 消息{suffix}",
                backend_session_id=session_id,
            )
        last = assistants[0]
        error = last.get("error")
        if error:
            raise BackendError(
                f"OpenCode Agent 返回错误：{_structured_error(error) or '未知错误'}",
                backend_session_id=session_id,
            )

        texts: list[str] = []
        fallback_events: list[dict[str, Any]] = []
        for content in last.get("content") or []:
            if not isinstance(content, dict):
                continue
            content_type = content.get("type")
            if content_type == "text" and content.get("text"):
                texts.append(str(content["text"]))
            fallback_events.append({"type": content_type, **content})
        events = (
            event_stream.events
            if event_stream is not None and event_stream.events
            else fallback_events
        )
        return BackendResult("".join(texts), session_id, events=events)

    def _request_empty(self, path: str, *, method: str, timeout: float | None = None) -> None:
        request = Request(
            self.server_url + path,
            headers=self._auth_headers(),
            method=method,
        )
        try:
            with urlopen(request, timeout=timeout or self.timeout) as response:
                response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 401:
                detail = (
                    "请检查 OPENCODE_SERVER_PASSWORD；用户名默认是 opencode，"
                    "可用 OPENCODE_SERVER_USERNAME 覆盖"
                )
            raise BackendError(f"OpenCode HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            _raise_opencode_transport_error(exc, self.timeout)

    def _get_json(self, path: str) -> dict[str, Any]:
        request = Request(
            self.server_url + path,
            headers=self._auth_headers(),
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                decoded = response.read().decode("utf-8")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 401:
                detail = (
                    "请检查 OPENCODE_SERVER_PASSWORD；用户名默认是 opencode，"
                    "可用 OPENCODE_SERVER_USERNAME 覆盖"
                )
            raise BackendError(f"OpenCode HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            _raise_opencode_transport_error(exc, self.timeout)
        try:
            value = json.loads(decoded)
        except json.JSONDecodeError as exc:
            raise BackendError("OpenCode 返回了非 JSON 响应") from exc
        if not isinstance(value, dict):
            raise BackendError("OpenCode 返回的响应不是对象")
        return value

    def _request(self, path: str, *, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.password:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        request = Request(self.server_url + path, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                decoded = response.read().decode("utf-8")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 401:
                detail = (
                    "请检查 OPENCODE_SERVER_PASSWORD；用户名默认是 opencode，"
                    "可用 OPENCODE_SERVER_USERNAME 覆盖"
                )
            raise BackendError(f"OpenCode HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            _raise_opencode_transport_error(exc, self.timeout)
        try:
            value = json.loads(decoded)
        except json.JSONDecodeError as exc:
            raise BackendError("OpenCode 返回了非 JSON 响应") from exc
        if not isinstance(value, dict):
            raise BackendError("OpenCode 返回的响应不是对象")
        return value

    def _event_request(self, cwd: str) -> Request:
        headers = self._auth_headers()
        return Request(
            self.server_url + "/event?directory=" + quote(cwd, safe=""),
            headers=headers,
            method="GET",
        )

    def _auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.password:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        return headers


class _OpenCodeEventStream:
    """在发送 message 的同时读取 OpenCode 的全局 SSE 事件。"""

    def __init__(self, backend: OpenCodeBackend, session_id: str, cwd: str, callback: EventCallback):
        self.backend = backend
        self.session_id = session_id
        self.cwd = cwd
        self.callback = callback
        self.events: list[dict[str, Any]] = []
        self._ready = threading.Event()
        self._idle = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._response = None
        self._emitted_parts: dict[str, str] = {}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def wait_idle(self, timeout: float) -> None:
        self._idle.wait(timeout=timeout)

    def close(self) -> None:
        self._stop.set()
        if self._response is not None:
            try:
                self._response.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _read(self) -> None:
        try:
            with urlopen(self.backend._event_request(self.cwd), timeout=self.backend.timeout) as response:
                self._response = response
                self._ready.set()
                while not self._stop.is_set():
                    line = response.readline()
                    if not line:
                        break
                    if not line.startswith(b"data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    properties = event.get("properties") or {}
                    if properties.get("sessionID") != self.session_id:
                        continue
                    normalized = _normalize_opencode_event(event, self._emitted_parts)
                    if normalized is None:
                        continue
                    self.events.append(normalized)
                    _emit(self.callback, normalized)
                    if normalized.get("type") == "session_idle":
                        self._idle.set()
        except (OSError, URLError, AttributeError):
            # 事件流只负责观测，不能阻断 message 主请求。
            pass
        finally:
            self._ready.set()


class _OpenCodeV2EventStream:
    """v2 服务的事件流（/api/event）：既做 verbose 观测，也判定远端中断。"""

    def __init__(self, backend: OpenCodeBackend, session_id: str, callback: EventCallback):
        self.backend = backend
        self.session_id = session_id
        self.callback = callback
        self.events: list[dict[str, Any]] = []
        self.last_error: str | None = None
        self.interrupted = False
        self.has_output = False
        self._tool_names: dict[str, str] = {}
        self._ready = threading.Event()
        self._idle = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._response = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def wait_idle(self, timeout: float) -> None:
        self._idle.wait(timeout=timeout)

    def close(self) -> None:
        self._stop.set()
        if self._response is not None:
            try:
                self._response.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _read(self) -> None:
        try:
            request = Request(
                self.backend.server_url + "/api/event",
                headers=self.backend._auth_headers(),
                method="GET",
            )
            with urlopen(request, timeout=self.backend.timeout) as response:
                self._response = response
                self._ready.set()
                while not self._stop.is_set():
                    line = response.readline()
                    if not line:
                        break
                    if not line.startswith(b"data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    data = event.get("data") or {}
                    if data.get("sessionID") != self.session_id:
                        continue
                    event_type = event.get("type")
                    if event_type == "session.execution.interrupted":
                        self.interrupted = True
                        self.has_output = bool(self.events)
                    normalized = _normalize_opencode_v2_event(event, self._tool_names)
                    if normalized is None:
                        continue
                    if normalized.get("type") == "error":
                        self.last_error = normalized.get("message") or self.last_error
                    self.events.append(normalized)
                    _emit(self.callback, normalized)
                    if normalized.get("type") == "session_idle":
                        self._idle.set()
        except (OSError, URLError, AttributeError):
            pass
        finally:
            self._ready.set()


def _normalize_opencode_v2_event(
    event: dict[str, Any], tool_names: dict[str, str] | None = None
) -> dict[str, Any] | None:
    event_type = event.get("type")
    data = event.get("data") or {}
    session_id = data.get("sessionID")
    if event_type == "session.execution.started":
        return {"type": "session_status", "sessionID": session_id, "status": "running"}
    if event_type in ("session.execution.succeeded", "session.execution.interrupted"):
        return {"type": "session_idle", "sessionID": session_id}
    if event_type == "session.execution.failed":
        return {
            "type": "error",
            "sessionID": session_id,
            "message": _structured_error(data.get("error")) or "execution failed",
        }
    if event_type == "session.idle":
        return {"type": "session_idle", "sessionID": session_id}
    if event_type == "session.step.started":
        return {"type": "step_start", "sessionID": session_id, "part": {}}
    if event_type in ("session.step.ended", "session.step.failed"):
        tokens = data.get("tokens") or {}
        total = sum(int(tokens.get(key) or 0) for key in ("input", "output", "reasoning"))
        part = {
            "reason": data.get("finish") or ("error" if event_type.endswith("failed") else "?"),
            "tokens": {"total": total},
            "cost": data.get("cost"),
        }
        return {"type": "step_finish", "sessionID": session_id, "part": part}
    if event_type == "session.reasoning.delta":
        text = data.get("delta")
        if not text:
            return None
        return {
            "type": "reasoning_delta",
            "sessionID": session_id,
            "partID": (
                f"{data.get('assistantMessageID') or ''}:{data.get('ordinal') or 0}"
            ),
            "text": str(text),
        }
    if event_type == "session.tool.input.started":
        name = str(data.get("name") or "?")
        if tool_names is not None and data.get("id"):
            tool_names[str(data["id"])] = name
        return {
            "type": "tool_use",
            "sessionID": session_id,
            "part": {"tool": name, "state": {"status": "preparing"}},
        }
    if event_type in (
        "session.tool.called",
        "session.tool.success",
        "session.tool.failed",
    ):
        tool_id = str(data.get("id") or "")
        name = (tool_names or {}).get(tool_id) or tool_id or "?"
        if event_type == "session.tool.called":
            state = {"status": "running", "input": data.get("input")}
        elif event_type == "session.tool.success":
            state = {
                "status": "completed",
                "output": data.get("content"),
                "metadata": data.get("metadata"),
            }
        else:
            state = {
                "status": "error",
                "output": _structured_error(data.get("error")) or data.get("content"),
            }
        return {
            "type": "tool_use",
            "sessionID": session_id,
            "part": {"tool": name, "state": state},
        }
    if event_type == "session.retry.scheduled":
        return {"type": "session_status", "sessionID": session_id, "status": "retry"}
    if event_type == "session.compaction.started":
        return {"type": "session_status", "sessionID": session_id, "status": "compacting"}
    return None


def _structured_error(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        detail = value.get("message") or value.get("name") or value.get("type")
        if detail:
            return str(detail)
        try:
            return json.dumps(value, ensure_ascii=False)[:300]
        except (TypeError, ValueError):
            return str(value)[:300]
    return str(value)[:300]


def _normalize_opencode_event(
    event: dict[str, Any], emitted_parts: dict[str, str] | None = None
) -> dict[str, Any] | None:
    """将 OpenCode SSE 事件转换为 verbose 使用的最小事件结构。"""
    event_type = event.get("type")
    properties = event.get("properties") or {}
    session_id = properties.get("sessionID")
    if event_type == "message.part.delta":
        field = properties.get("field")
        delta = properties.get("delta")
        if field != "reasoning" or not delta:
            return None
        part_id = str(properties.get("partID") or "")
        delta_text = str(delta)
        previous = (emitted_parts or {}).get(part_id, "")
        if previous.endswith(delta_text):
            return None
        if emitted_parts is not None:
            emitted_parts[part_id] = previous + delta_text
        return {
            "type": "reasoning_delta",
            "sessionID": session_id,
            "partID": part_id,
            "text": delta_text,
        }
    if event_type == "message.part.updated":
        part = properties.get("part") or {}
        part_type = part.get("type")
        if part_type == "reasoning":
            text = str(part.get("text") or "")
            if not text:
                return None
            part_id = str(part.get("id") or "")
            previous = (emitted_parts or {}).get(part_id, "")
            if text.startswith(previous):
                visible = text[len(previous) :]
            elif previous.startswith(text):
                visible = ""
            else:
                visible = text
            if emitted_parts is not None:
                emitted_parts[part_id] = text
            if not visible:
                return None
            return {"type": "reasoning", "sessionID": session_id, **_without_type(part), "text": visible}
        if part_type == "tool":
            return {"type": "tool_use", "sessionID": session_id, **_without_type(part)}
        if part_type == "step-start":
            return {"type": "step_start", "sessionID": session_id, **_without_type(part)}
        if part_type == "step-finish":
            return {"type": "step_finish", "sessionID": session_id, **_without_type(part)}
        return None
    if event_type == "session.status":
        return {
            "type": "session_status",
            "sessionID": session_id,
            "status": properties.get("status"),
        }
    if event_type == "session.idle":
        return {"type": "session_idle", "sessionID": session_id}
    return None


def _without_type(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != "type"}


def _raise_opencode_transport_error(exc: BaseException, timeout: float) -> None:
    reason = getattr(exc, "reason", exc)
    text = str(reason).lower()
    if isinstance(reason, TimeoutError) or "timed out" in text or "timeout" in text:
        raise BackendTimeout(f"OpenCode 请求超时（{timeout:g}s）") from exc
    raise ConnectionFailed(f"无法连接 OpenCode：{reason}") from exc


_INTERRUPTION_MARKERS = (
    "流式响应被远程中断",
    "流式响应中断",
    "远程中断",
    "stream interrupted",
    "connection closed",
)


def _is_interruption_text(text: str) -> bool:
    """识别后端把「流式中断」写进正文、却没有标记 error 的响应。"""
    snippet = (text or "").strip()
    if not snippet or len(snippet) > 500:
        return False
    lowered = snippet.lower()
    return any(marker.lower() in lowered for marker in _INTERRUPTION_MARKERS)


def _opencode_v2_model_ref(model: str) -> dict[str, Any] | None:
    if "/" not in model:
        return None
    provider_id, model_id = model.split("/", 1)
    if not provider_id or not model_id:
        return None
    return {"providerID": provider_id, "id": model_id}


def _opencode_response_error(info: dict[str, Any], text: str) -> str | None:
    """识别 OpenCode 未标记 error、却把下游失败写入 text 的响应。"""
    response_error = info.get("error")
    if response_error:
        if isinstance(response_error, dict):
            detail = response_error.get("message") or response_error.get("name")
        else:
            detail = str(response_error)
        return f"OpenCode Agent 返回错误：{detail or '未知错误'}"
    known_prefixes = ("Codex WebSocket 请求失败：", "Codex WebSocket 建连失败：")
    if text.startswith(known_prefixes):
        return f"OpenCode 下游模型错误：{text}"
    return None


def _noop_event(event: dict[str, Any]) -> None:
    """不需要观测输出时仍订阅事件流，用于判定远端中断。"""


def _emit(callback: EventCallback | None, event: dict[str, Any]) -> None:
    if callback is None:
        return
    try:
        callback(event)
    except Exception:
        # 观测输出失败不能改变 Agent 任务结果。
        pass


def _read_stderr(stream, parts: list[str]) -> None:
    try:
        parts.append(stream.read() or "")
    except OSError:
        pass


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    username: str,
    password: str,
    timeout: float,
) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    request = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {token}",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            decoded = response.read().decode("utf-8")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise BackendError(f"Agent 服务 HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise ConnectionFailed(f"无法连接 Agent 服务：{exc.reason}") from exc
    try:
        value = json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise BackendError("Agent 服务返回了非 JSON 响应") from exc
    if not isinstance(value, dict):
        raise BackendError("Agent 服务返回的响应不是对象")
    return value


def _terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
        except OSError:
            pass


def _event_session_id(event: dict[str, Any]) -> str | None:
    for key in ("sessionID", "sessionId", "session_id"):
        value = event.get(key)
        if value:
            return str(value)
    return None


def _kilo_text(event: dict[str, Any]) -> str:
    if event.get("type") != "text":
        return ""
    part = event.get("part") or {}
    value = part.get("text")
    return str(value) if value else ""
