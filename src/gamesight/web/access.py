"""本机接口的访问限制。

WebUI 以管理员权限运行且不需要登录，光监听 127.0.0.1 不够：
浏览器里打开的任意网页能向它发请求，Docker 会把容器的流量转成本机连接。
"""

from __future__ import annotations

import ctypes
import json
import sys
from collections.abc import Callable
from ctypes import wintypes
from urllib.parse import urlsplit

from gamesight.core.logging_service import log_service

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_VITE_DEV_PORT = 5173
# 这些进程替容器 / 虚拟机转发连接，真正的来源不是本机程序
_RELAY_PROGRAMS = {"com.docker.backend", "com.docker.vpnkit", "vpnkit", "vpnkit-bridge", "wslrelay", "wslhost"}


def _host_and_port(value: str) -> tuple[str, int | None]:
    try:
        parts = urlsplit(value if "//" in value else f"//{value}")
        return (parts.hostname or "").lower(), parts.port
    except ValueError:
        return "", None


def connection_owner(client_port: int, server_port: int) -> int | None:
    """这条本机连接是哪个进程发起的；连接已经没了返回 None。"""

    get_table = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = wintypes.DWORD(0)
    get_table(None, ctypes.byref(size), False, 2, 4, 0)
    for _attempt in range(5):
        size.value += 4096  # 两次调用之间可能又多了连接
        table = (wintypes.DWORD * (size.value // 4))()
        result = get_table(table, ctypes.byref(size), False, 2, 4, 0)
        if result == 0:
            break
        if result != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise OSError(result, "GetExtendedTcpTable failed")
    else:
        raise OSError("GetExtendedTcpTable kept growing")

    def port(value: int) -> int:
        return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)

    for row in range(table[0]):
        _state, _local, local_port, _remote, remote_port, pid = table[1 + row * 6 : 7 + row * 6]
        if port(local_port) == client_port and port(remote_port) == server_port:
            return int(pid) or None
    return None


def _relayed(client_port: int, server_port: int) -> bool:
    import psutil

    try:
        pid = connection_owner(client_port, server_port)
    except OSError as error:
        log_service.debug("SYSTEM", f"查不到连接来源，按本机处理: {error}")
        return False
    if pid is None:
        return True  # 发完就断开的连接查不到来源，正常的网页和工具都会等结果
    try:
        name = psutil.Process(pid).name()
    except psutil.Error:
        return True
    return name.lower().removesuffix(".exe") in _RELAY_PROGRAMS


class LocalAccessMiddleware:
    def __init__(self, app: Callable, relayed: Callable[[int, int], bool] | None = None) -> None:
        self._app = app
        self._relayed = relayed or (_relayed if sys.platform == "win32" else lambda *_: False)

    def refusal(self, scope: dict) -> str | None:
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        host, port = _host_and_port(headers.get("host", ""))
        if host not in _LOOPBACK_HOSTS:
            return "只接受用 127.0.0.1 或 localhost 打开"
        origin = headers.get("origin")
        if origin is not None:
            origin_host, origin_port = _host_and_port(origin)
            if origin_host not in _LOOPBACK_HOSTS or origin_port not in {port, _VITE_DEV_PORT}:
                return "不接受其他网页发来的请求"
        if headers.get("sec-fetch-site") == "cross-site" and (
            scope["path"].startswith("/api") or headers.get("sec-fetch-dest") in {"iframe", "frame", "embed", "object"}
        ):
            return "不接受其他网页发来的请求"
        client, server = scope.get("client"), scope.get("server")
        if client and server and client[0] == "127.0.0.1" and self._relayed(int(client[1]), int(server[1])):
            return "不接受容器或虚拟机转发来的请求"
        return None

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] in {"http", "websocket"}:
            reason = self.refusal(scope)
            if reason is not None:
                log_service.warn("SYSTEM", f"🛡️ 已拒绝访问 {scope['path']}: {reason}")
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = json.dumps({"detail": reason}, ensure_ascii=False).encode()
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)
