"""画面来源和键鼠只有一份，谁先用着就是谁的。

一次只对着一台电脑（本机，或一台远程的）。别人正用着就不能换走；停下来、对方那边结束，
或者 5 分钟没动静才放开。用户自己在网页上点的不受这里限制。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import threading
import time
from typing import Any

from gamesight.core.callers import LOCAL, Caller, is_remote_source
from gamesight.core.logging_service import log_service

IDLE_SECONDS = 300.0
_TICK_SECONDS = 1.0
WEB_USER = "网页上的用户"
_REASON_SECONDS = 60.0  # 对方那边结束以后，原因再留这么久给人看


class InUse(RuntimeError):
    """别人正在用。"""


@dataclass(slots=True)
class _Holder:
    source: str
    name: str
    person: tuple[str, str] | None  # 没有票据的是 None
    at: float
    settled: bool = True  # 刚占上、来源还没换过去时是假
    ticket: str = field(default="", repr=False)


@dataclass(slots=True)
class _Run:
    """带着身份启动的一次运行。"""

    run_id: str
    source: str
    name: str
    person: tuple[str, str]
    operating: bool
    ticket: str = field(default="", repr=False)


class Desk:
    """``manager``、``runner`` 是取当前捕获管理器和执行器的函数，``resolve`` 拿票据换身份。"""

    def __init__(
        self,
        manager: Callable[[], Any],
        runner: Callable[[], Any],
        resolve: Callable[[str], Caller],
        playing: Callable[[], bool] = lambda: False,
    ) -> None:
        self._manager, self._runner, self._resolve, self._playing = manager, runner, resolve, playing
        self._lock = threading.RLock()
        self._holder: _Holder | None = None
        self._run: _Run | None = None
        self._quit = threading.Event()

    # ---- 现在是谁的 ----

    def source(self) -> str:
        """现在对着哪台电脑：正在跑的那次对着的，没在跑就是选着的。"""
        running = self._running()
        if running is not None:
            return running
        selected = self._manager().selected
        chosen = getattr(selected, "id", "")
        return chosen if is_remote_source(chosen) else LOCAL

    def _running(self) -> str | None:
        running = self._runner().running_source()
        return running if running is not None else LOCAL if self._playing() else None

    def _active(self) -> _Holder | None:
        """正在用的人；没人在用返回 None。"""
        holder, running = self._holder, self._running()
        if running is not None:
            if holder is not None and holder.source == running:
                return holder
            return _Holder(running, "正在跑的脚本", None, time.monotonic())
        if holder is None or time.monotonic() - holder.at >= IDLE_SECONDS:
            return None
        if holder.settled and is_remote_source(holder.source):
            if self.source() != holder.source or self._manager().remote_ended:
                return None  # 已经换走，或者对方那边结束了
        return holder

    def user(self) -> str:
        with self._lock:
            active = self._active()
            return active.name if active is not None else ""

    # ---- 占用 ----

    def take(self, source: str, caller: Caller) -> Callable[[bool], None]:
        """要用这台电脑。别人在用别的就抛 InUse。返回的函数在做完后调用，说做成没有。"""
        with self._lock:
            active, before = self._active(), self._holder
            if active is not None and active.source != source:
                same = active.person == caller.person and caller.may_watch(active.source)
                if not same:
                    raise InUse(f"{active.name}正在用 GameSight，等用完再来（停下或 5 分钟没动静就会放开）。")
                if self._running() is not None:
                    raise InUse("你在另一台电脑上的脚本还在跑，等它结束或先 stop_run。")
            if before is not None and active is before and before.person is None and before.source == source:
                before.at = time.monotonic()  # 用户自己开着的，一起用，不算换了人
                return lambda _ok: None
            mine = self._holder = _Holder(source, caller.name, caller.person, time.monotonic(), False, caller.ticket)
            if source == LOCAL and is_remote_source(self.source()):
                self._manager().clear()  # 没人在用的远程画面，放开

        def done(ok: bool) -> None:
            with self._lock:
                if self._holder is not mine:
                    return
                if ok or before is not None and before.source == source:
                    mine.settled, mine.at = True, time.monotonic()
                else:
                    self._holder = before

        return done

    def note(self, name: str) -> None:
        """没有票据的人（网页上的用户、别的 agent）刚做了件事。"""
        with self._lock:
            active, now = self._active(), self.source()
            if active is None or active.person is None or active.source != now:
                self._holder = _Holder(now, name, None, time.monotonic())

    def still_watching(self) -> None:
        """用户自己选的画面，网页还开着看，不算没动静。"""
        with self._lock:
            if self._holder is not None and self._holder.person is None and self._holder.source == self.source():
                self._holder.at = time.monotonic()

    def held_for_someone(self) -> str:
        """有身份的人正在用远程电脑时是他的名字；没有身份的 agent 这时不能动。"""
        with self._lock:
            active = self._active()
            return active.name if active is not None and active.person is not None and is_remote_source(active.source) else ""

    # ---- 权限没了就停 ----

    def run_starting(self, run_id: str, source: str, caller: Caller) -> None:
        operating = self._manager().remote_control.get("state") == "ready"
        with self._lock:
            self._run = _Run(run_id, source, caller.name, caller.person, operating, caller.ticket)

    def seen(self, caller: Caller) -> None:
        """同一个人又来了，用他新的票据接着核对；旧的 10 分钟就过期。"""
        with self._lock:
            run = self._run
            if run is not None and caller.person == run.person and caller.may_operate(run.source):
                run.ticket = caller.ticket

    def _lost(self, run: _Run) -> str:
        if is_remote_source(run.source):
            manager = self._manager()
            if getattr(manager.selected, "id", "") != run.source:
                return "远程画面已经不在了"
            if ended := manager.remote_ended:
                return ended
            control = manager.remote_control
            if run.operating and control.get("state") != "ready":
                return str(control.get("problem") or "不能再操作对方的窗口了")
        caller = self._resolve(run.ticket)
        if caller.problem:
            return ""  # 票据过期或一时问不到；协助和分享真没了，Foxran 会把那一场停掉，上面看得到
        if caller.may_operate(run.source):
            return ""
        device = caller.devices.get(run.source)
        return (device.why if device is not None else "") or "权限收回了，或者协助结束了"

    def check(self) -> None:
        """隔一会儿看一次：在跑的人还有没有权限，占着的人是不是走了。"""
        with self._lock:
            run = self._run
        if run is not None and self._runner().current_run_id() == run.run_id and (why := self._lost(run)):
            if self._runner().current_run_id() == run.run_id:
                self._runner().stop(f"{run.name}不能再用这台电脑了：{why}")
        with self._lock:
            holder, manager = self._holder, self._manager()
            if holder is None or holder.person is None or not holder.settled or self._active() is not None:
                return
            mine = is_remote_source(holder.source) and self.source() == holder.source
            if mine and manager.remote_ended and time.monotonic() - holder.at < _REASON_SECONDS:
                return
            self._holder = None
            if mine:
                log_service.info("CAPTURE", f"「{holder.name}」用完了，或者有一会儿没动静，远程画面已经放开。")
                manager.clear()

    def _watch(self) -> None:
        while not self._quit.wait(_TICK_SECONDS):
            try:
                self.check()
            except Exception as error:
                log_service.warn("SYSTEM", f"核对谁在用设备时出错：{type(error).__name__}: {error}")

    def start(self) -> None:
        self._quit.clear()
        threading.Thread(target=self._watch, name="device-desk", daemon=True).start()

    def stop(self) -> None:
        self._quit.set()
