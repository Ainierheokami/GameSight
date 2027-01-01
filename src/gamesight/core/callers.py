"""这次是谁让 agent 来用的，他能用哪些设备。

Foxran 调用 MCP 时在请求的附带说明里放一张票据，MCP 用请求头转给 WebUI；两边都拿它去问 Foxran，
换回名字和权限。模型看不到票据，也改不了。票据只在内存里，不进日志和运行记录。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import threading
import time
from typing import Any

from gamesight.capture.remote import SOURCE_PREFIX, FeedClient, FeedError, RemoteSettings, RemoteSettingsStore

META_KEY = "foxran/caller"
HEADER = "X-GameSight-Caller"
LOCAL = ""  # 本机的来源；远程的写成 remote:<协助编号>
FRESH_SECONDS = 5.0
_TICKET = re.compile(r"[\x21-\x7e]{1,512}")
_MAX_KEPT = 200


@dataclass(frozen=True, slots=True)
class Device:
    name: str
    watch: bool = False
    operate: bool = False
    why: str = ""


@dataclass(frozen=True, slots=True)
class Caller:
    name: str = ""
    local: bool = False
    devices: dict[str, Device] = field(default_factory=dict)  # 来源 -> 能做什么
    ticket: str = field(default="", repr=False)
    problem: str = ""  # 没认出来的原因；认出来了就是空的
    who: str = ""  # 这个人固定的编号。名字会重，也会改；旧版 Foxran 不给
    trusted: bool = False  # 本来能用这台电脑，只是这一次限在远程。旧版 Foxran 不给

    @property
    def person(self) -> tuple[str, str]:
        """认是不是同一个人用的：有编号按编号，没有才按名字。"""
        return ("who", self.who) if self.who else ("name", self.name)

    def may_watch(self, source: str) -> bool:
        if source == LOCAL:
            return self.local
        device = self.devices.get(source)
        return device is not None and device.watch

    def may_operate(self, source: str) -> bool:
        return self.may_watch(source) and (source == LOCAL or self.devices[source].operate)

    def may_edit(self, game: Any) -> bool:
        """能不能改这个游戏的脚本和素材。用不了这台电脑的，只能改不会在这台电脑上跑的，而且要是自己登记的。"""
        if self.local:
            return True
        mine = self.trusted or bool(self.who) and self.who == getattr(game, "added_by", "")
        return not self.problem and bool(getattr(game, "remote_only", False)) and mine

    def why_not(self, source: str) -> str:
        """不能用这台设备时给人看的说明。"""
        if self.problem:
            return self.problem
        if source == LOCAL:
            return "你没有这台电脑（运行 GameSight 的）上的游戏的使用权，只能用自己的或别人分享给你的远程电脑。"
        device = self.devices.get(source)
        if device is None:
            return "你没有这台远程电脑的权限，要它的主人在 Foxran 里分享给你。"
        return f"你在「{device.name}」上没有这个权限。{device.why}"


# 没带票据，而设置里写着必须说明是谁
NOBODY = Caller(
    problem="没说明是谁在用，GameSight 不给用。网页要从启动窗口里带口令的链接进；"
    "别的 MCP 客户端要用，让用户到 GameSight 的「设置 → 远程画面」里关掉「必须说明是谁在用」。"
)


@dataclass(frozen=True, slots=True)
class Acting:
    """WebUI 正在处理的这次请求：谁、放行的是哪个来源。"""

    caller: Caller
    source: str


acting: ContextVar[Acting | None] = ContextVar("gamesight_acting", default=None)


def is_remote_source(source: object) -> bool:
    return isinstance(source, str) and source.startswith(SOURCE_PREFIX)


def _line(value: object, most: int) -> str:
    return " ".join(value.split())[:most] if isinstance(value, str) else ""


def _read(answer: dict[str, Any], ticket: str) -> Caller:
    devices = {}
    for item in answer.get("assists") if isinstance(answer.get("assists"), list) else []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
            devices[SOURCE_PREFIX + item["id"]] = Device(
                _line(item.get("name"), 60) or item["id"], item.get("watch") is True, item.get("operate") is True, _line(item.get("why"), 200)
            )
    return Caller(_line(answer.get("name"), 40) or "没有名字的人", answer.get("local") is True, devices, ticket, who=_line(answer.get("who"), 200),
                  trusted=answer.get("trusted") is True)


class CallerBook:
    """拿票据换身份，记 5 秒。换不到一律当没有权限。"""

    def __init__(self, store: RemoteSettingsStore) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._known: dict[tuple[str, str, str], tuple[float, Caller]] = {}

    def ready(self) -> bool:
        """填过令牌才核对得了；没填的带着票据来也按没带算。"""
        return bool(self._store.load().token)

    def required(self) -> bool:
        """没说明是谁在用的，连这台电脑也不给用。"""
        return self._store.load().must_identify

    def resolve(self, ticket: object) -> Caller:
        if not isinstance(ticket, str) or not _TICKET.fullmatch(ticket):
            return Caller(problem="Foxran 给的身份票据不对，没认出是谁在用。")
        settings = self._store.load()
        key = (ticket, settings.base_url, settings.token)
        with self._lock:
            kept = self._known.get(key)
        if kept is not None and time.monotonic() - kept[0] < FRESH_SECONDS:
            return kept[1]
        caller = self._ask(settings, ticket)
        now = time.monotonic()
        with self._lock:
            self._known = {item: value for item, value in self._known.items() if now - value[0] < FRESH_SECONDS}
            if len(self._known) < _MAX_KEPT:
                self._known[key] = (now, caller)
        return caller

    @staticmethod
    def _ask(settings: RemoteSettings, ticket: str) -> Caller:
        if not settings.token:
            return Caller(problem="没法核对是谁在用：GameSight 的「设置 → 远程画面」里还没填 Foxran 的令牌。")
        client = FeedClient(settings)
        try:
            return _read(client.caller(ticket), ticket)
        except FeedError as error:
            if error.status == 404:
                return Caller(problem="没认出是谁在用：身份票据过期了，再说一句话让她重新来。")
            return Caller(problem=f"没认出是谁在用，先不给用：{str(error).replace(ticket, '')}")
        finally:
            client.close()
