"""Kilo 与 OpenCode 的最小后端适配。"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class BackendError(RuntimeError):
    """后端调用失败。"""


@dataclass(frozen=True)
class BackendResult:
    text: str
    backend_session_id: str
    events: list[dict[str, Any]] = field(default_factory=list)


class KiloBackend:
    def __init__(self, server_url: str, timeout: float = 0):
        self.server_url = server_url
        self.timeout = timeout
        self.username = os.environ.get("AC_KILO_USERNAME", "kilo")
        # Kilo 的 systemd 服务默认密码是 kilo；使用独立变量，避免当前
        # 交互式 Kilo 客户端注入的同名变量污染 headless 调用。
        self.password = os.environ.get("AC_KILO_PASSWORD", "kilo")

    def run(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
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
            "kilo",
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
            raise BackendError("kilo 执行超时") from exc
        finally:
            if timer is not None:
                timer.cancel()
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
        self.username = os.environ.get("OPENCODE_SERVER_USERNAME", "opencode")
        self.password = os.environ.get("OPENCODE_SERVER_PASSWORD", "")

    def run(
        self,
        prompt: str,
        *,
        backend_session_id: str | None,
        cwd: str,
        model: str,
    ) -> BackendResult:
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

        payload: dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
        if "/" in model:
            provider_id, model_id = model.split("/", 1)
            payload["model"] = {"providerID": provider_id, "modelID": model_id}
        response = self._request(
            f"/session/{quote(session_id, safe='')}/message?directory={quote(cwd, safe='')}",
            method="POST",
            payload=payload,
        )
        info = response.get("info") or {}
        response_session_id = str(info.get("sessionID") or session_id)
        texts = [
            str(part.get("text"))
            for part in response.get("parts", [])
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
        ]
        return BackendResult(
            "".join(texts),
            response_session_id,
            events=[{"type": part.get("type"), **part} for part in response.get("parts", []) if isinstance(part, dict)],
        )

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
            raise BackendError(f"OpenCode HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise BackendError(f"无法连接 OpenCode：{exc.reason}") from exc
        try:
            value = json.loads(decoded)
        except json.JSONDecodeError as exc:
            raise BackendError("OpenCode 返回了非 JSON 响应") from exc
        if not isinstance(value, dict):
            raise BackendError("OpenCode 返回的响应不是对象")
        return value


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
        raise BackendError(f"无法连接 Agent 服务：{exc.reason}") from exc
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
