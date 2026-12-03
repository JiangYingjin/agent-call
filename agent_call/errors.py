"""错误分类：区分「可重试的传输失败」与「会话级失败」。

可重试错误（流式中断、超时、连接失败）重试时通常能恢复；权限、
参数、业务拒绝等错误重试无意义，必须直接失败。
"""

from __future__ import annotations


class AcError(RuntimeError):
    """ac 的统一错误基类。"""

    retryable = False
    kind = "error"
    partial = False

    def __init__(self, message: str, *, backend_session_id: str | None = None):
        super().__init__(message)
        self.backend_session_id = backend_session_id


class BackendError(AcError):
    """后端调用失败；可携带已创建的 backend session，便于失败后继续。"""


class RetryableBackendError(BackendError):
    """可重试的后端失败基类。"""

    retryable = True
    kind = "retryable"


class StreamInterrupted(RetryableBackendError):
    """流式响应被远端中断；`partial` 表示中断前已收到部分输出。"""

    kind = "stream_interrupted"

    def __init__(
        self,
        message: str,
        *,
        partial: bool = False,
        backend_session_id: str | None = None,
    ):
        super().__init__(message, backend_session_id=backend_session_id)
        self.partial = partial


class BackendTimeout(RetryableBackendError):
    """等待后端响应或回合完成超时。"""

    kind = "timeout"


class ConnectionFailed(RetryableBackendError):
    """连接后端（WebSocket/HTTP/socket）失败。"""

    kind = "connection"