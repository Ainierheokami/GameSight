"""agent（MCP）能碰什么，都在 WebUI 这边判断：MCP 是另一个进程，画面和键鼠在这里。

带身份票据的，按那个人的权限来：远程电脑看 Foxran 里的分享，本机的游戏看他能不能用这台电脑。
带着网页 cookie 的是用户自己，见 web_user.py；浏览器标识谁都能写，不看它。
两样都没有的：填过令牌就只给看有没有在跑；没填令牌、或者用户关了「必须说明是谁在用」，本机的照旧能用，
远程画面默认看不到，更不能操作。
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
from typing import Any

import anyio

from gamesight.core.callers import HEADER, LOCAL, NOBODY, Acting, Caller, acting, is_remote_source
from gamesight.web.desk import WEB_USER, Desk, InUse

MESSAGE = "没有允许 agent 看远程画面。要用的话，让用户到 GameSight 的「设置 → 远程画面」里打开。"

# 选不选着远程来源都不给没有票据的 agent：远程画面的设置、直接选远程来源
_REMOTE_PATHS = re.compile(r"/api/(settings/remote-source|capture/remote|capture/source/remote:)")
# 选着远程来源时，没有票据的 agent 只剩这些；别的（截图、日志、运行记录、跑脚本、求助……）都可能带出画面内容
_HARMLESS = re.compile(
    r"GET /api/(health|execution/status|capture/status|capture/sources|stamina/status|games/[^/]+/stamina|runs/[^/]+/outcome)"
    r"|PUT /api/games/[^/]+/stamina"
    r"|POST /api/(execution/stop|capture/auto-bind|capture/source/window:[^/]+)"
    r"|(GET|POST) /api/agent/prompts(/.*)?"
)


# 允许没有票据的 agent 看，也不等于能让它操作对方的游戏
_OPERATE_PATHS = re.compile(r"/api/capture/remote/(control|games)")
_ACT_PATHS = re.compile(r"/api/(scripts|steps|tasks)/(.*/)?run|/api/execution/assist/[^/]+/(act|finish)|/api/execution/resume")
OPERATE_MESSAGE = "远程窗口只能由用户在 GameSight 网页上操作；agent 没说明是谁在用，不能申请，也不能在上面跑脚本。"

# ---- 带票据的 ----

# 不带画面的只读，谁都行；里面和远程、运行有关的内容由接口自己按权限去掉
_OPEN = re.compile(r"GET /api/(health|execution/status|capture/(status|sources)|runs/(?!stats$)[^/]+(/outcome)?)|POST /api/stealth-bar/activity")
SETTINGS_MESSAGE = "远程画面的设置只能由用户在网页上改。"
_USER_ONLY = re.compile(r"/api/settings/remote-source(/.*)?")
_CHOOSE = re.compile(r"POST /api/capture/source/(.+)")
# 对着现在那台电脑做的事：看，或者操作
_LOOK = re.compile(r"GET /api/(capture/(frame|preview|remote/windows)|execution/assist/[^/]+/screenshot)|POST /api/capture/stop")
_ACT = re.compile(
    r"POST /api/((scripts|tasks)/[^/]+/run|scripts/step/run|steps/run|execution/(stop|pause|resume|toggle-pause)"
    r"|execution/assist/[^/]+/(act|finish)|capture/remote/(control(/stop)?|games))"
)
# 用本机画面但不改来源的；和 _LOOK 一样，途中换了来源就不把结果给出去
_LOCAL_PICTURE = re.compile(r"(GET|POST) /api/(live/|vision/|games/.*(identify|inspect-frame|calibrate)$)")
_QUIET_POSTS = re.compile(r"/api/(agent/prompts|logs|stealth-bar)(/.*)?")  # 用不着画面和键鼠

# 网页上的这些操作算用户在用
_WEB_USES = re.compile(r"/api/(capture/(source|auto-bind|remote)|execution|macro|((scripts|tasks|steps)/.*run)|games/[^/]+/(launch|goto|terminate|stamina/run-now))")


# 用口令换 cookie 的，谁都能来；口令不对什么也换不到。
# 空闲时重启也不用说明是谁：更新代码的程序要用，它不带参数，有人在用时接口自己会拒绝
_ENTRY = re.compile(r"GET /api/enter|(GET|POST) /api/web-session|POST /api/system/restart-when-idle")
# 必须说明是谁时，没说的只剩这些。Foxran 的程序自己来查结果时不带票据，所以留着只有文字状态的；
# 提问要拿着编号才能查，编号猜不到
_NOBODY = re.compile(r"GET /api/(health|system/info|execution/status|runs/[^/]+/outcome|agent/prompts/prompt-[\w-]+)")


def refused(method: str, path: str, watching: bool) -> bool:
    if _REMOTE_PATHS.match(path):
        return True
    return watching and path.startswith("/api/") and not _HARMLESS.fullmatch(f"{method} {path}")


def _ticket(scope: dict) -> str | None:
    name = HEADER.lower().encode()
    return next((value.decode("latin-1") for key, value in scope["headers"] if key.lower() == name), None)


class _Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


async def _say(send: Callable, status: int, message: str) -> None:
    body = json.dumps({"detail": message}, ensure_ascii=False).encode()
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


class AgentAccessMiddleware:
    """``selected`` 返回现在选着的来源对象，用来看途中换没换。"""

    def __init__(
        self,
        app: Callable,
        allowed: Callable[[], bool],
        watching: Callable[[], bool],
        operating: Callable[[], bool],
        resolve: Callable[[str], Caller],
        desk: Desk,
        selected: Callable[[], Any],
        checkable: Callable[[], bool],
        required: Callable[[], bool],
        is_user: Callable[[dict], bool],
    ) -> None:
        self._app = app
        self._allowed = allowed
        self._watching = watching
        self._operating = operating
        self._resolve = resolve
        self._desk = desk
        self._selected = selected
        self._checkable = checkable
        self._required = required
        self._is_user = is_user

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] == "websocket" and not self._is_user(scope) and await anyio.to_thread.run_sync(self._required):
            await send({"type": "websocket.close", "code": 1008})
        elif scope["type"] != "http" or _ENTRY.fullmatch(f"{scope['method']} {scope['path']}"):
            await self._app(scope, receive, send)
        elif (ticket := _ticket(scope)) is not None and await anyio.to_thread.run_sync(self._checkable):
            await self._for_caller(ticket, scope, receive, send)
        elif self._is_user(scope):
            await self._for_user(scope, receive, send)
        elif await anyio.to_thread.run_sync(self._required):
            await self._for_nobody(scope, receive, send)
        else:
            await self._for_stranger(scope, receive, send)

    # ---- 网页上的用户：不拦，只记着他在用 ----

    async def _for_user(self, scope: dict, receive: Callable, send: Callable) -> None:
        ok = await self._pass(scope, receive, send)
        if ok and scope["method"] != "GET" and _WEB_USES.match(scope["path"]):
            await anyio.to_thread.run_sync(self._desk.note, WEB_USER)
        elif ok and scope["path"] == "/api/capture/preview":
            await anyio.to_thread.run_sync(self._desk.still_watching)

    async def _pass(self, scope: dict, receive: Callable, send: Callable) -> bool:
        status = 500

        async def watch(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        await self._app(scope, receive, watch)
        return status < 400

    # ---- 必须说明是谁，却没说的 ----

    async def _for_nobody(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["path"].startswith("/api/") and not _NOBODY.fullmatch(f"{scope['method']} {scope['path']}"):
            await _say(send, 403, NOBODY.problem)
            return
        scope["caller"] = NOBODY  # 运行状态只剩文字
        await self._app(scope, receive, send)

    # ---- 不用说明是谁时，没有票据的 agent ----

    async def _for_stranger(self, scope: dict, receive: Callable, send: Callable) -> None:
        method, path, problem, status = scope["method"], scope["path"], "", 403
        scope["no_remote_runs"] = True  # 对着远程跑的只说文字状态
        if not self._allowed():
            scope["hide_remote"] = True  # 放行的几个接口自己把远程的内容去掉
            problem = MESSAGE if refused(method, path, self._watching()) else ""
        elif _USER_ONLY.fullmatch(path):
            problem = SETTINGS_MESSAGE  # 能改地址和令牌，就等于能给自己发权限
        elif _OPERATE_PATHS.match(path) or (method == "POST" and _ACT_PATHS.fullmatch(path) and self._operating()):
            problem = OPERATE_MESSAGE
        acts = method == "POST" and path != "/api/execution/stop" and not _QUIET_POSTS.fullmatch(path)
        if not problem and acts and (name := self._desk.held_for_someone()):
            problem, status = f"{name}正在用 GameSight，等用完再来。", 409
        if problem:
            await _say(send, status, problem)
            return
        ok = await self._pass(scope, receive, send)
        if ok and acts and _WEB_USES.match(path):
            await anyio.to_thread.run_sync(self._desk.note, "另一个 agent")

    # ---- 带票据的 agent ----

    async def _for_caller(self, ticket: str, scope: dict, receive: Callable, send: Callable) -> None:
        caller = await anyio.to_thread.run_sync(self._resolve, ticket)
        scope["caller"] = caller
        request = f"{scope['method']} {scope['path']}"
        try:
            source, done = await anyio.to_thread.run_sync(self._admit, caller, scope["method"], scope["path"])
        except _Refused as error:
            await _say(send, error.status, str(error))
            return
        except InUse as error:
            await _say(send, 409, str(error))
            return
        token = acting.set(Acting(caller, source))
        ok = False
        try:
            if _LOOK.fullmatch(request) and scope["method"] == "GET" or _LOCAL_PICTURE.match(request):
                ok = await self._same_picture(scope, receive, send)
            else:
                ok = await self._pass(scope, receive, send)
        finally:
            acting.reset(token)
            if done is not None:
                await anyio.to_thread.run_sync(done, ok)

    async def _same_picture(self, scope: dict, receive: Callable, send: Callable) -> bool:
        """先不发出去；途中换了来源，拿到的可能是别人的画面，就不给。"""
        before, kept = self._selected(), []

        async def keep(message: dict) -> None:
            kept.append(message)

        # 放行之后、记下来源之前可能刚换过，再核对一次
        now = getattr(before, "id", "")
        if (now if is_remote_source(now) else LOCAL) != acting.get().source:
            await _say(send, 409, "画面来源刚换了，再试一次。")
            return False
        ok = await self._pass(scope, receive, keep)
        if self._selected() is not before:
            await _say(send, 409, "画面来源刚换了，再试一次。")
            return False
        for message in kept:
            await send(message)
        return ok

    def _admit(self, caller: Caller, method: str, path: str) -> tuple[str, Callable[[bool], None] | None]:
        """放不放行。返回对着哪台电脑，和做完以后要调用的函数。"""
        request = f"{method} {path}"
        self._desk.seen(caller)
        if _OPEN.fullmatch(request) or not path.startswith("/api/"):
            return self._desk.source(), None
        if _USER_ONLY.fullmatch(path):
            raise _Refused(403, SETTINGS_MESSAGE)
        if choose := _CHOOSE.fullmatch(request):
            source = choose[1] if is_remote_source(choose[1]) else LOCAL
            self._require(caller.may_watch(source), caller, source)
            return source, self._desk.take(source, caller)
        operate = _ACT.fullmatch(request) is not None
        if operate or _LOOK.fullmatch(request):
            source = self._desk.source()
            if (caller.may_operate if operate else caller.may_watch)(source):
                return source, self._desk.take(source, caller)
            if source != LOCAL and caller.local and not path.startswith("/api/capture/remote/"):
                return LOCAL, self._desk.take(LOCAL, caller)  # 别人用剩下的远程画面，没人在用就放开
            if source == LOCAL and not caller.problem and caller.devices:
                raise _Refused(403, "现在没有选着你能用的远程电脑，先用 list_capture_sources 找到它，再用 auto_bind_capture(source_id=...) 选。")
            if source != LOCAL and source not in caller.devices and (name := self._desk.user()):
                raise InUse(f"{name}正在用 GameSight，等用完再来。")
            raise _Refused(403, caller.why_not(source))
        self._require(caller.local, caller, LOCAL)
        if method == "POST" and not _QUIET_POSTS.fullmatch(path) or _LOCAL_PICTURE.match(request):
            return LOCAL, self._desk.take(LOCAL, caller)
        return LOCAL, None

    @staticmethod
    def _require(allowed: bool, caller: Caller, source: str) -> None:
        if not allowed:
            raise _Refused(403, caller.why_not(source))
