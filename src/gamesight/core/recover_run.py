"""任务跑到一半游戏没了，重新登录后从中断的脚本接着跑。

任务声明了 ``recover`` 才启用。只在说得清是闪退、掉线时恢复：用户关的游戏、点了停止、
接口关的游戏，以及说不清怎么没的，都停下说明原因，不再打开。
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any

from gamesight.core import view_only
from gamesight.core.logging_service import log_service
from gamesight.core.managed import game_process_name, program_key
from gamesight.core.recovery import DEFAULT_LIMIT, GameInterrupted
from gamesight.core.run_params import launch_phase, task_script_ids

# 窗口没了但进程还在：等它退干净，或者等窗口回来
_WINDOW_WAIT_SECONDS = 20.0
_POLL_SECONDS = 0.5
# 这么短的时间里又退回标题，多半是有人在别处登录，再登就是在抢号
_TITLE_AGAIN_SECONDS = 600.0
# 游戏闪退后脚本这么久还没反应：先记下它停在哪，再久就不等了
_NO_REACTION_LOG_SECONDS = 60.0
_NO_REACTION_FAIL_SECONDS = 180.0
_REACTION_POLL_SECONDS = 2.0
_STILL_ACTIVE = 259
_CTRL_C_EXIT = 0xC000013A


def is_crash_code(code: int) -> bool:
    """退出码是不是异常崩溃（0xC0000005 这类）。正常退出是 0，被任务管理器结束是 1。"""
    code &= 0xFFFFFFFF
    return code >= 0x80000000 and code != _CTRL_C_EXIT


class GameWatch:
    """盯着游戏进程：它没了以后还能问到退出码，才分得清是闪退还是有人关掉的。"""

    def __init__(self) -> None:
        self.pid = 0
        self._handle = 0
        self._code: int | None = None
        self._exited = False

    def refresh(self, process_name: str) -> None:
        """还没盯上，或原来的已经退出、现在有新的，就换成现在这个。"""
        if sys.platform != "win32" or (self.pid and not self.exited()):
            return
        pid = _find_pid(process_name)
        if not pid or pid == self.pid:
            return
        self.close()
        self.pid, self._code, self._exited = pid, None, False
        open_process = ctypes.windll.kernel32.OpenProcess
        open_process.restype = ctypes.c_void_p
        self._handle = int(open_process(0x1000, False, pid) or 0)  # 只能查询，不能操作它

    def exited(self) -> bool:
        if self._exited or not self.pid:
            return self._exited
        if self._handle:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(ctypes.c_void_p(self._handle), ctypes.byref(code)):
                if code.value != _STILL_ACTIVE:
                    self._exited, self._code = True, int(code.value)
                    self.close()
                return self._exited
        import psutil

        self._exited = not psutil.pid_exists(self.pid)
        return self._exited

    def exit_code(self) -> int | None:
        return self._code if self.exited() else None

    def close(self) -> None:
        handle, self._handle = self._handle, 0
        if handle:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def _find_pid(process_name: str) -> int:
    import psutil

    key = program_key(process_name)
    found = [
        item.info for item in psutil.process_iter(["pid", "name", "create_time"]) if key and program_key(item.info.get("name") or "") == key
    ]
    return int(max(found, key=lambda info: info.get("create_time") or 0)["pid"]) if found else 0


class RecoverGame(Exception):
    """交给 run_task：可以恢复，重新登录后接着跑。"""

    def __init__(self, cause: GameInterrupted) -> None:
        super().__init__(str(cause))
        self.cause = cause


@dataclass
class RecoverPlan:
    """这次任务运行的恢复设置和已经用掉的次数。"""

    limit: int = DEFAULT_LIMIT
    enter: str = ""
    used: int = 0
    title_at: float | None = None
    watch: GameWatch = field(default_factory=GameWatch)
    ended: threading.Event = field(default_factory=threading.Event)


class RecoverMixin:
    """依赖 ScriptRunner 的 _lock、_current_status、_profile_registry 等成员。"""

    def _init_recover(self) -> None:
        self._recover: RecoverPlan | None = None
        # 游戏 id -> 谁关的："user" 是网页、MCP 关的，"script" 是脚本里的关闭步骤
        self._closed_games: dict[str, str] = {}

    def _start_recover(self, task: Any, game: Any | None) -> None:
        self._closed_games.clear()
        spec = getattr(task, "recover", None) or {}
        # 看着远程画面时本机的游戏开没开都不相干，不能去重新打开它
        on = spec.get("enabled") and game is not None and not view_only.active()
        self._recover = RecoverPlan(int(spec.get("limit") or DEFAULT_LIMIT), str(spec.get("enter") or "")) if on else None
        if self._recover is not None:
            args = (self._recover, game, threading.get_ident())
            threading.Thread(target=self._watch_reaction, args=args, name="gamesight-crash-watch", daemon=True).start()

    def _watch_reaction(self, plan: RecoverPlan, game: Any, thread_id: int) -> None:
        """游戏闪退后，跑脚本的线程可能卡在系统调用里出不来，看着还在跑。记下卡在哪，把这次运行判失败。"""
        lost: tuple[int, int] | None = None
        since, logged = 0.0, False
        while not plan.ended.wait(_REACTION_POLL_SECONDS):
            watch, now = plan.watch, time.monotonic()
            here = (watch.pid, plan.used)
            waiting = not self._pause_event.is_set() or self._assist_desk.snapshot() is not None
            if not watch.pid or not watch.exited() or self._closed_by(game) or waiting:
                lost = None
                continue
            if here != lost:
                lost, since, logged = here, now, False
            if now - since >= _NO_REACTION_LOG_SECONDS and not logged:
                logged = True
                frame = sys._current_frames().get(thread_id)
                where = "".join(traceback.format_stack(frame)[-12:]) if frame is not None else "线程已经不在了"
                log_service.error("SCRIPT", f"🧊 游戏没了 {now - since:.0f} 秒，脚本还没反应，停在：\n{where}")
            if now - since >= _NO_REACTION_FAIL_SECONDS:
                self._give_up_stuck_run()
                return

    def _give_up_stuck_run(self) -> None:
        message = "游戏闪退后脚本卡住了，没能自动恢复。日志里记了卡在哪；要重启 GameSight 才能再跑，玩法里的进度由游戏自己存着。"
        with self._lock:
            status = self._current_status
            if not status.is_running:
                return
            status.is_running, status.status, status.error_message = False, "failed", message
            status.elapsed_seconds = round(time.time() - status.started_at, 1)
        self._stop_event.set()
        if (recorder := self._recorder()) is not None:
            recorder.finish("failed", message)
        log_service.error("SCRIPT", f"🧊 {message}")

    def _end_recover(self) -> None:
        plan, self._recover = self._recover, None
        if plan is not None:
            plan.ended.set()
            plan.watch.close()

    def _watch_game(self, game: Any | None) -> None:
        if self._recover is not None and game is not None:
            try:
                self._recover.watch.refresh(game_process_name(game))
            except Exception as error:
                log_service.debug("SCRIPT", f"没能盯住游戏进程: {error}")

    def _closed_by(self, game: Any | None) -> str:
        return self._closed_games.get(str(getattr(game, "id", "") or ""), "")

    def _note_closed(self, game: Any | None, by: str) -> None:
        game_id = str(getattr(game, "id", "") or "")
        if game_id and self._closed_by(game) != "user":
            self._closed_games[game_id] = by

    def _allow_launch(self, game: Any | None) -> None:
        """恢复途中用户又把游戏关了，就不再打开；脚本自己关掉再开的照常。"""
        if self._closed_by(game) == "user" and self._recover is not None and self._recover.used:
            raise RuntimeError("恢复途中游戏被手动关掉了，不再自动打开。")
        if self._closed_by(game) == "script":
            self._closed_games.pop(str(game.id), None)

    def _can_recover(self) -> bool:
        return self._recover is not None and self._recover.used < self._recover.limit

    def _lost_game(self, game: Any | None) -> bool:
        """游戏进程或窗口已经没了（只看一眼）。"""
        from gamesight.core import script_runner as runner

        if self._recover is None or game is None:
            return False
        self._wait_while_sheltered()  # 藏着的窗口看起来像没了
        name = game_process_name(game)
        return not runner._process_is_running(name) or not runner._find_window_by_process(name, str(getattr(game, "name", "") or ""))

    def _why_interrupted(self, error: Exception, script_id: str, game: Any | None, stop_event: Any) -> tuple[GameInterrupted | None, str]:
        """这次失败是不是因为游戏断了。返回（能恢复的原因, 断了但不恢复的说明）；都空就是普通失败。"""
        plan = self._recover
        if plan is None or game is None:
            return None, ""
        cause, refusal = self._look_for_loss(error, script_id, game, stop_event)
        if cause is None:
            return None, refusal
        if plan.used >= plan.limit:
            return None, f"{cause}，已经自动恢复过 {plan.used} 次，到上限了，停下等你看"
        if cause.kind == "title":
            now = time.monotonic()
            if plan.title_at is not None and now - plan.title_at < _TITLE_AGAIN_SECONDS:
                return None, "刚重新登录不久又退回标题，可能有人在别的设备上登录这个账号，不再自动登录"
            plan.title_at = now
        if cause.kind != "left" and not launch_phase(self._profile_registry, game):
            return None, f"{cause}，但这个游戏没有配置启动脚本，没法自动重新登录"
        return cause, ""

    def _look_for_loss(self, error: Exception, script_id: str, game: Any, stop_event: Any) -> tuple[GameInterrupted | None, str]:
        from gamesight.core import script_runner as runner

        self._wait_while_sheltered(stop_event)
        watch = self._recover.watch
        name, title = game_process_name(game), str(getattr(game, "name", "") or "")

        def window() -> bool:
            return bool(runner._find_window_by_process(name, title))

        running = runner._process_is_running(name)
        window_lost = running and not watch.exited() and not window()
        if window_lost:
            deadline = time.monotonic() + _WINDOW_WAIT_SECONDS
            while time.monotonic() < deadline and not stop_event.is_set():
                running = runner._process_is_running(name)
                if not running or watch.exited() or window():
                    break
                time.sleep(_POLL_SECONDS)
        if stop_event.is_set():
            return None, ""
        if not running or watch.exited():
            return self._judge_exit(game)
        if window_lost:
            if window():
                return GameInterrupted("游戏窗口中途消失过，又重新出现了", kind="window"), ""
            return None, "游戏窗口没了，但进程还在，说不清是卡住了还是正在被关掉，没有自动处理"
        if isinstance(error, GameInterrupted):
            return error, ""
        if isinstance(error, runner.GameHungError) or getattr(error, "expected", False):
            return None, ""
        if script_id in launch_phase(self._profile_registry, game):
            return None, ""  # 还在登录，停在标题不算退回去
        try:
            rule, _seen = self._recognize_screen(self._screen_rules(game), game)
        except Exception as failure:
            log_service.debug("SCRIPT", f"没能看清是不是退回了标题: {failure}")
            return None, ""
        if rule is not None and rule.id == "title":
            return GameInterrupted("游戏中途退回了标题界面", kind="title"), ""
        return None, ""

    def _judge_exit(self, game: Any) -> tuple[GameInterrupted | None, str]:
        watch = self._recover.watch
        closed = self._closed_by(game)
        if closed:
            return None, "游戏是手动关掉的，不自动打开" if closed == "user" else "游戏是脚本自己关掉的，不自动打开"
        if not watch.pid:
            return None, ""  # 这次运行里从没见它开着，是没启动起来，不是断了
        code = watch.exit_code()
        if code is None:
            return None, "游戏进程没了，查不到是怎么退出的，没有自动打开"
        if is_crash_code(code):
            return GameInterrupted(f"游戏闪退了（退出码 0x{code & 0xFFFFFFFF:08X}）", kind="gone"), ""
        if code == 0:
            return None, "游戏是正常退出的，应该是有人关掉了，没有自动打开"
        return None, f"游戏进程被结束了（退出码 {code}），分不清是有人关的还是出错，没有自动打开"

    def _begin_recovery(self, cause: GameInterrupted, script: Any) -> None:
        plan = self._recover
        plan.used += 1
        action = "回到刚才的玩法" if cause.kind == "left" else "重新登录"
        entry = {
            "at": round(time.time(), 3),
            "kind": cause.kind,
            "reason": str(cause),
            "script_id": script.id,
            "script_name": script.name,
        }
        with self._lock:
            self._current_status.recoveries.append(entry)
            self._current_status.current_step_hint = f"{cause}，正在{action}"
        if (recorder := self._recorder()) is not None:
            recorder.recovery(entry)
        log_service.warn("TASK", f"🔁 {cause}。{action}后从「{script.name}」接着跑（第 {plan.used} / {plan.limit} 次）。")
        if self._overlay:
            self._overlay.write(f"自动恢复: {script.name}")

    def _recovery_lead(self, cause: GameInterrupted, task: Any, resume_id: str, game: Any, scripts: dict[str, Any]) -> list[Any]:
        """接着跑之前先跑哪些：启动登录，再回到原来的玩法。"""
        ids = task_script_ids(task)
        lead = [] if cause.kind == "left" else [str(getattr(game, "launch_script", "") or "")]
        enter = self._recover.enter
        before = enter in ids and resume_id in ids and ids.index(resume_id) <= ids.index(enter)
        if enter and enter != resume_id and not before:
            lead.append(enter)
        return [scripts[item] for item in lead if item in scripts]
