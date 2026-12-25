"""主进程这一边：告诉守护进程要看住哪些窗口，把它报来的情况写进日志，启动时接回虚拟屏。"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from gamesight.core.logging_service import log_service
from gamesight.shelter import state

_POLL_SECONDS = 0.25
_SPAWN_AGAIN_SECONDS = 5.0
_HANDOVER_SECONDS = 4.0


def spawn(folder: Path) -> None:
    """独立启动：主进程的控制台关了、主进程被杀，它都还在。"""

    source = Path(__file__).resolve().parents[2]
    command = [sys.executable, "-m", "gamesight.shelter.process", str(folder)]
    # DETACHED_PROCESS | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB；有的环境不许脱离作业，那就不脱离
    for flags in (0x00000008 | 0x00000200 | 0x01000000, 0x00000008 | 0x00000200):
        try:
            subprocess.Popen(
                command,
                cwd=str(source.parent),
                env={**os.environ, "PYTHONPATH": str(source)},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
            return
        except PermissionError:
            continue


class Shelter:
    def __init__(
        self,
        folder: Path,
        manager: Any,
        *,
        armed: Callable[[], bool],
        programs: Callable[[], list[str]],
        released: Callable[[], None],
        start: Callable[[Path], None] = spawn,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.folder, self.manager = folder, manager
        self._armed, self._programs, self._released, self._start = armed, programs, released, start
        self._clock = clock
        self._have = state.Reader(folder / state.HAVE)
        self._me = state.me()
        self._seqs = {"show_seq": 0, "reclaim_seq": 0}
        self._sent: dict[str, Any] = {}
        self._spawned_at = float("-inf")
        self._hidden_since: float | None = None
        self._was_released = False
        self._last_event: tuple[Any, int] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    # ---- 启停 ----

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        try:
            self.take_back()
        except Exception as error:
            log_service.warn("CAPTURE", f"🛡️ 没能接回上次的虚拟屏：{error}")
        self._thread = threading.Thread(target=self._run, name="gamesight-shelter", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(_POLL_SECONDS):
            try:
                self.tick()
            except Exception as error:
                log_service.debug("CAPTURE", f"和守护进程对状态出错: {error}")

    def take_back(self) -> bool:
        """上次退出时游戏还在虚拟屏上：从守护进程手里接回来。"""

        have, want = self._have.read(), state.Reader(self.folder / state.WANT).read()
        self._seqs = {key: int(want.get(key) or 0) for key in self._seqs}
        if not state.alive(have.get("guard")) or not have.get("windows"):
            return False
        display = have.get("display") or want.get("display") or {}
        state.write(self.folder / state.WANT, {**want, "main": self._me})
        deadline = time.monotonic() + _HANDOVER_SECONDS
        while self._have.read().get("owner") == "guard" and time.monotonic() < deadline:
            display = self._have.data.get("display") or display
            time.sleep(0.05)
        windows = [(int(item["hwnd"]), int(item["pid"])) for item in have["windows"]]
        taken = self.manager.adopt(display, windows)
        if taken:
            log_service.info("CAPTURE", "🛡️ 接回了上次的虚拟屏，游戏还在上面。")
        return taken

    def leave(self) -> bool:
        """主进程要退出。虚拟屏上还有游戏就不拔屏，留给守护进程；返回有没有留下。"""

        self._stop.set()
        with self._lock:
            if not self._sent.get("armed") or not self._sent.get("windows") or not self.guard_alive():
                return False
            self.tick(leaving=True)
            self.manager.let_go()
        return True

    # ---- 每一拍 ----

    def guard_alive(self) -> bool:
        return state.alive(self._have.read().get("guard"))

    def tick(self, *, leaving: bool = False) -> None:
        with self._lock:
            if self._stop.is_set() and not leaving:
                return
            display = self.manager.display_state()
            windows = [{"hwnd": item.hwnd, "pid": item.pid or 0} for item in self.manager.managed_windows()]
            # 换一块虚拟屏的空当里游戏可能正藏着，这时不能撒手
            armed = bool(self._armed()) and (bool(display["indices"]) or self.hidden())
            programs = sorted(self._programs()) if armed else []
            want = {"main": self._me, "armed": armed and bool(windows or programs or self.hidden()), "programs": programs, "windows": windows}
            want |= {"display": display, **self._seqs}
            if want != self._sent and state.write(self.folder / state.WANT, want):
                self._sent = want
            if want["armed"] and not self.guard_alive() and self._clock() - self._spawned_at >= _SPAWN_AGAIN_SECONDS:
                self._spawned_at = self._clock()
                self._start(self.folder)
            self._hear()

    def _hear(self) -> None:
        have = self._have.read()
        guard = have.get("guard")
        seen = self._last_event[1] if self._last_event and self._last_event[0] == guard else 0
        for event in have.get("events") or ():
            if event["id"] > seen:
                seen = event["id"]
                log_service.info("CAPTURE", f"🛡️ {event['text']}")
        self._last_event = (guard, seen)
        released = bool(have.get("released"))
        if released and not self._was_released:
            self._released()
        self._was_released = released
        if not self.hidden():
            self._hidden_since = None
        elif self._hidden_since is None:
            self._hidden_since = self._clock()

    def ready(self, seconds: float = 8.0) -> bool:
        """启动游戏前调：等守护进程起来，窗口一出现就有人看着。"""

        if sys.platform != "win32":
            return False
        deadline = time.monotonic() + seconds
        self.tick()
        while not self.guard_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.guard_alive()

    # ---- 给别处用 ----

    def hidden(self) -> bool:
        """游戏现在是不是藏着：藏着时不操作、不看画面。"""

        have = self._have.read()
        return bool(have.get("hidden")) and state.alive(have.get("guard"))

    def out(self) -> bool:
        """用户把游戏拿到自己屏幕上看了。"""

        have = self._have.read()
        return bool(have.get("released")) and state.alive(have.get("guard"))

    def show(self) -> None:
        """把游戏显示到主屏，随后不再管它。"""

        self._bump("show_seq")

    def reclaim(self) -> None:
        """脚本要继续了，可以把游戏放回虚拟屏。"""

        if self.out():
            self._bump("reclaim_seq")

    def _bump(self, name: str) -> None:
        with self._lock:
            self._seqs[name] += 1
            self.tick()

    def json(self) -> dict[str, Any]:
        since = self._hidden_since
        return {
            "hidden": self.hidden(),
            "seconds": round(self._clock() - since) if since is not None else 0,
            "problem": self.manager.problem,
            "shown": self.out(),
            "guarding": bool(self._sent.get("windows")) and bool(self._sent.get("armed")),
        }
