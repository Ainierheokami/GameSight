"""没允许 agent 看远程画面时，把它挡在 WebUI 这边。

MCP 是另一个进程，画面在这里，所以在这里判断。能用 agent 的人不一定是能看对方屏幕的人：
MCP 可能接在聊天里。来的不是浏览器就当成 agent，旧版 MCP 也一样挡住。
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re

MESSAGE = "没有允许 agent 看远程画面。要用的话，让用户到 GameSight 的「设置 → 远程画面」里打开。"

# 选不选着远程来源都不给 agent：远程画面的设置、直接选远程来源
_REMOTE_PATHS = re.compile(r"/api/(settings/remote-source|capture/remote|capture/source/remote:)")
# 选着远程来源时，agent 只剩这些；别的（截图、日志、运行记录、跑脚本、求助……）都可能带出画面内容
_HARMLESS = re.compile(
    r"GET /api/(health|execution/status|capture/status|capture/sources|stamina/status|games/[^/]+/stamina)"
    r"|PUT /api/games/[^/]+/stamina"
    r"|POST /api/(execution/stop|capture/auto-bind|capture/source/window:[^/]+)"
    r"|(GET|POST) /api/agent/prompts(/.*)?"
)


# 允许 agent 看也不等于能让它操作对方的游戏：申请和动手都只能由用户在网页上来
_OPERATE_PATHS = re.compile(r"/api/capture/remote/control")
_ACT_PATHS = re.compile(r"/api/(scripts|steps|tasks)/(.*/)?run|/api/execution/assist/[^/]+/(act|finish)|/api/execution/resume")
OPERATE_MESSAGE = "远程窗口只能由用户在 GameSight 网页上操作，agent 不能申请，也不能在上面跑脚本。"


def is_agent(scope: dict) -> bool:
    agent = next((value for key, value in scope["headers"] if key == b"user-agent"), b"")
    return not agent.startswith(b"Mozilla/")


def refused(method: str, path: str, watching: bool) -> bool:
    if _REMOTE_PATHS.match(path):
        return True
    return watching and path.startswith("/api/") and not _HARMLESS.fullmatch(f"{method} {path}")


class AgentAccessMiddleware:
    def __init__(self, app: Callable, allowed: Callable[[], bool], watching: Callable[[], bool], operating: Callable[[], bool]) -> None:
        self._app = app
        self._allowed = allowed
        self._watching = watching
        self._operating = operating

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] == "http" and is_agent(scope):
            method, path, problem = scope["method"], scope["path"], ""
            if not self._allowed():
                scope["hide_remote"] = True  # 放行的几个接口自己把远程的内容去掉
                problem = MESSAGE if refused(method, path, self._watching()) else ""
            elif _OPERATE_PATHS.match(path) or (method == "POST" and _ACT_PATHS.fullmatch(path) and self._operating()):
                problem = OPERATE_MESSAGE
            if problem:
                body = json.dumps({"detail": problem}, ensure_ascii=False).encode()
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)
