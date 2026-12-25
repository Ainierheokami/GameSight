"""安静模式：只在要发键鼠的一瞬间借用焦点，用户在用电脑时不抢。

这里只有判断和流程，碰系统的动作都在 ``QuietDesktop`` 后面（Windows 实现见 quiet_win.py），
测试时换成假桌面。

怎么分清是谁在操作：
- 不借焦点的时候我们不发任何输入，系统记录的「最后一次输入」只要晚于我们自己最后一次发送，就是用户的。
- 借着焦点的时候临时装钩子，自己发的都带 ``OWN_INPUT_TAG``，没带的一律算用户的。
  串流软件送来的输入也有「注入」标志，所以不看那个标志。
- 钩子装不上或收不到自己发的输入时，退回到比较时间。
分不清时算用户的：多等一会儿没关系，抢了用户的焦点不行。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
import threading
from typing import Any, NamedTuple, Protocol

from gamesight.core.logging_service import log_service
from gamesight.input.sendinput import OWN_INPUT_TAG
from gamesight.storage import AppPaths, app_paths, read_json, write_json

# 连续输入（战斗轴）中途让出的代价大，开始前要多确认一会儿用户真的停手了
BURST_IDLE_FACTOR = 2.5
# 连着的几下操作之间不来回切焦点；用户一动就立刻还，不等这个时间
HANDOVER_GRACE_SECONDS = 0.5
# 最后一下松开后，游戏要一点时间收到
_LAST_INPUT_SETTLE_SECONDS = 0.08
# 刚切到前台后，游戏要过几帧才开始接收输入
_ACTIVATION_SETTLE_SECONDS = 0.3
# 系统记录的输入时刻精度约 16 毫秒
_CLOCK_SLACK_SECONDS = 0.06
# 鼠标放着不动时传感器也会抖一两个像素
_MOUSE_NOISE_PIXELS = 2
_MOUSE_NOISE_WINDOW_SECONDS = 1.0
# 切换桌面后系统可能一直报某个键按着；这么久没有任何输入就不再信它
_HELD_KEY_TRUST_SECONDS = 120.0
_POLL_SECONDS = 0.05
_HUNG_WAIT_SECONDS = 15.0
_MAX_ACTIVATE_FAILURES = 3
_MAX_INTERRUPTIONS = 6


class InputInterrupted(RuntimeError):
    """发到一半让给了用户，这一下没有发出去；从安全的地方重来。

    ``rest`` 是没发完的部分（文字、鼠标位移），能接着发的步骤用。
    """

    def __init__(self, reason: str, rest: Any = None) -> None:
        super().__init__(reason)
        self.rest = rest


class InputAbandoned(RuntimeError):
    """``once`` 的那段借用途中让给了用户，剩下的不再做。"""


class InputCancelled(RuntimeError):
    """等待或发送途中收到了停止。"""


class InputWaitTimeout(RuntimeError):
    """等了太久用户都没停手，不强抢。"""


class QuietUnavailable(RuntimeError):
    """没有虚拟屏可用，安静模式下不能操作。"""


@dataclass(frozen=True, slots=True)
class QuietSettings:
    enabled: bool = True
    idle_seconds: float = 8.0
    max_wait_seconds: float = 600.0
    restore_mouse: bool = True

    def normalized(self) -> QuietSettings:
        return QuietSettings(
            enabled=bool(self.enabled),
            idle_seconds=max(1.0, min(600.0, float(self.idle_seconds))),
            max_wait_seconds=max(5.0, min(86400.0, float(self.max_wait_seconds))),
            restore_mouse=bool(self.restore_mouse),
        )

    def json(self) -> dict[str, Any]:
        return asdict(self)


class QuietSettingsStore:
    """本机设置 config/local/quiet.json。"""

    def __init__(self, path: Path | None = None, *, paths: AppPaths | None = None) -> None:
        self.path = path or (paths or app_paths).config_dir / "quiet.json"
        self._current: QuietSettings | None = None

    def load(self) -> QuietSettings:
        if self._current is None:
            raw = read_json(self.path, {})
            known = {key: raw[key] for key in QuietSettings.__slots__ if key in raw} if isinstance(raw, dict) else {}
            try:
                self._current = QuietSettings(**known).normalized()
            except (TypeError, ValueError):
                self._current = QuietSettings()
        return self._current

    def save(self, settings: QuietSettings) -> QuietSettings:
        normalized = settings.normalized()
        write_json(self.path, normalized.json())
        self._current = normalized
        return normalized


class HookEvent(NamedTuple):
    """钩子看到的一次输入；``pos`` 只有鼠标移动才有。"""

    tag: int
    pos: tuple[int, int] | None = None


class QuietDesktop(Protocol):
    """安静模式要用到的系统能力。"""

    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def last_input_at(self) -> float | None: ...
    def input_ready(self) -> bool: ...
    def foreground(self) -> int: ...
    def foreground_is_fullscreen(self) -> bool: ...
    def anything_pressed(self) -> bool: ...
    def cursor(self) -> tuple[int, int] | None: ...
    def set_cursor(self, pos: tuple[int, int]) -> None: ...
    def release_clip(self) -> None: ...
    def is_window(self, hwnd: int) -> bool: ...
    def is_hung(self, hwnd: int) -> bool: ...
    def unminimize(self, hwnd: int) -> None: ...
    def activate(self, hwnd: int, *, may_attach: bool) -> bool: ...
    def drain(self, hwnd: int) -> None: ...
    def window_centers(self, hwnd: int) -> list[tuple[int, int]]: ...
    def screen_area(self, hwnd: int) -> tuple[int, int, int, int] | None: ...
    def start_hook(self, callback: Callable[[HookEvent], None]) -> Callable[[], None] | None: ...
    def start_watch(self, tick: Callable[[], bool], kick: threading.Event) -> None: ...


class InputMonitor:
    """记着用户最近一次动键鼠是什么时候。"""

    def __init__(self, desktop: QuietDesktop) -> None:
        self._desktop = desktop
        self.user_at = float("-inf")
        self._own_at = float("-inf")
        self._echo_at = float("-inf")
        self._echo_due_at = float("-inf")
        self._stop_hook: Callable[[], None] | None = None
        self._anchor: tuple[int, int] | None = None
        self._anchor_at = float("-inf")
        self._recenter: list[tuple[int, int]] = []
        self.kick = threading.Event()

    @property
    def hook_live(self) -> bool:
        return self._stop_hook is not None

    def note_own(self, cursor: tuple[int, int] | None = None, *, echo: bool = False) -> None:
        """自己刚发过输入；``echo`` 表示钩子应该也看到了这一下。"""
        self._own_at = self._desktop.now()
        if echo:
            self._echo_due_at = self._own_at
        if cursor is not None:
            self._anchor, self._anchor_at = cursor, self._own_at

    def note_user(self) -> None:
        self.user_at = self._desktop.now()
        self.kick.set()

    def poll(self) -> None:
        now = self._desktop.now()
        if self.hook_live:
            if self._echo_at >= self._echo_due_at - _CLOCK_SLACK_SECONDS or now - self._echo_due_at < 0.3:
                return
            # 自己发的都没看到，说明钩子已经被系统摘掉了
            log_service.warn("INPUT", "输入钩子没有反应，改用系统的最后输入时间判断用户是否在操作。")
            self._drop_hook()
        last = self._desktop.last_input_at()
        if last is not None and last > self._own_at + _CLOCK_SLACK_SECONDS:
            self.user_at = max(self.user_at, last)

    def start_hook(self, recenter: list[tuple[int, int]]) -> None:
        self.poll()
        self.kick.clear()
        self._recenter = recenter
        self._anchor, self._anchor_at = self._desktop.cursor(), self._desktop.now()
        self._own_at = max(self._own_at, self._anchor_at - _CLOCK_SLACK_SECONDS)
        self._echo_due_at = float("-inf")
        self._stop_hook = self._desktop.start_hook(self._on_event)

    def stop_hook(self) -> None:
        if self.hook_live:
            self.poll()
        if self.hook_live:
            # 到此为止的输入钩子都分过了，别再按时间重复算一遍
            self._own_at = max(self._own_at, self._desktop.now())
        self._drop_hook()

    def _drop_hook(self) -> None:
        stop, self._stop_hook = self._stop_hook, None
        if stop is not None:
            stop()

    def _on_event(self, event: HookEvent) -> None:
        """在钩子回调里跑：只记时间，不加锁、不写日志。"""
        now = self._desktop.now()
        if event.tag == OWN_INPUT_TAG:
            self._echo_at = now
            if event.pos is not None:
                self._anchor, self._anchor_at = event.pos, now
            return
        if event.pos is not None and self._is_noise(event, now):
            return
        self.user_at = now
        self.kick.set()

    def _is_noise(self, event: HookEvent, now: float) -> bool:
        x, y = event.pos  # type: ignore[misc]
        for cx, cy in self._recenter:  # 3D 游戏会不停把鼠标拨回自己窗口正中
            if abs(x - cx) <= _MOUSE_NOISE_PIXELS and abs(y - cy) <= _MOUSE_NOISE_PIXELS:
                self._anchor, self._anchor_at = (x, y), now
                return True
        if self._anchor is None:
            return False
        if abs(x - self._anchor[0]) > _MOUSE_NOISE_PIXELS or abs(y - self._anchor[1]) > _MOUSE_NOISE_PIXELS:
            return False
        if now - self._anchor_at > _MOUSE_NOISE_WINDOW_SECONDS:
            self._anchor, self._anchor_at = (x, y), now
        return True


class LeaseHost(Protocol):
    """借焦点时要问执行器的事。"""

    def target_window(self) -> int: ...
    def place_window(self, hwnd: int) -> None: ...
    def owns_foreground(self) -> bool: ...
    def held_inputs(self) -> list[tuple[str, int | str]]: ...
    def send_up(self, kind: str, code: int | str) -> None: ...
    def send_down(self, kind: str, code: int | str) -> None: ...
    def lost_button(self, button: int | str) -> None: ...
    def is_paused(self) -> bool: ...
    def find_work_window(self) -> int: ...
    def borrowing(self, active: bool) -> None: ...
    def user_waited(self, seconds: float) -> None: ...


@dataclass(eq=False)
class InputSession:
    """``input_session`` 交出来的东西；``waited`` 是进来前等了用户多久，久了画面可能已经变了。"""

    kind: str
    waited: float = 0.0
    generation: int = -1
    sent: bool = False
    once: bool = False


class InputLease:
    """管着焦点什么时候借、什么时候还。发键鼠和归还用同一把锁，让出之后不会再漏出去一下。"""

    def __init__(self, desktop: QuietDesktop, host: LeaseHost, settings: Callable[[], QuietSettings]) -> None:
        self._desktop = desktop
        self._host = host
        self._settings = settings
        self.monitor = InputMonitor(desktop)
        self._lock = threading.RLock()
        # 同一时间只有一个线程在操作（脚本、宏回放）；同一线程可以套着进
        self._turn = threading.RLock()
        self._stack: list[InputSession] = []
        self._stopped: Callable[[], bool] = lambda: False
        self._held = False
        self._generation = 0
        self._hwnd = 0
        self._area: tuple[int, int, int, int] | None = None
        self._since = 0.0
        self._hand_back_at: float | None = None
        self._down: list[tuple[str, int | str]] = []
        self._suspended: list[tuple[str, int | str]] = []
        self._drag_lost = False
        self.aim: tuple[int, int, int] | None = None  # 脚本把鼠标放在了哪（x, y, 第几次借用）
        self._work_hwnd = 0
        self._work_pos: tuple[int, int] | None = None
        # 从上一次顺利发完算起，已经等了多久、被打断了几次
        self._waited_in_row = 0.0
        self._interruptions = 0
        self._gave_up = False
        self.waiting = False
        self.reason = ""
        self.waited_seconds = 0.0

    # ---- 状态 ----

    @property
    def held(self) -> bool:
        return self._held

    @property
    def generation(self) -> int:
        return self._generation

    def reset_run(self) -> None:
        with self._lock:
            self.waited_seconds = 0.0
            self._waited_in_row = 0.0
            self._interruptions = 0
            self._gave_up = False
            self._suspended = []
            self.aim = None
            self._drag_lost = False

    def remember_work(self, hwnd: int, pos: tuple[int, int] | None) -> None:
        """记下用户自己的窗口，还焦点时切回这里。"""
        with self._lock:
            if hwnd and not self._held:
                self._work_hwnd, self._work_pos = int(hwnd), pos

    # ---- 等用户停手 ----

    def busy_reason(self, idle_seconds: float) -> str:
        """用户现在不方便让出焦点的原因；方便时为空。"""
        self.monitor.poll()
        if not self._desktop.input_ready():
            return "电脑锁屏了，或正在弹系统确认框"
        since = self._desktop.now() - self.monitor.user_at
        if since < idle_seconds:
            return "用户正在操作"
        if since < _HELD_KEY_TRUST_SECONDS and self._desktop.anything_pressed():
            return "用户正按着键盘或鼠标"
        if self._desktop.foreground_is_fullscreen() and not self._host.owns_foreground():
            return "前台是用户的全屏程序"
        return ""

    def _wait_for_user(self, kind: str, max_wait: float | None) -> float:
        settings = self._settings()
        need = settings.idle_seconds * (BURST_IDLE_FACTOR if kind == "burst" else 1.0)
        limit = settings.max_wait_seconds if max_wait is None else max_wait
        if self._gave_up:  # 已经等满过一次，后面的步骤不再各等一遍
            limit = min(limit, need + 5.0)
        waited, before = 0.0, self._desktop.now()
        try:
            while True:
                if self._stopped():
                    raise InputCancelled("已停止")
                paused = self._host.is_paused()
                reason = "" if paused else self.busy_reason(need)
                now = self._desktop.now()
                if self.waiting and not paused:
                    waited += now - before
                    self.waited_seconds += now - before
                    self._waited_in_row += now - before
                before = now
                if not paused and not reason:
                    return waited
                if reason and not self.waiting:
                    log_service.info("INPUT", f"🤫 {reason}，先不抢焦点，等停手 {need:.0f} 秒再继续。")
                self.waiting, self.reason = bool(reason), reason
                if self._waited_in_row >= limit:
                    self._gave_up, self._waited_in_row = True, 0.0
                    raise InputWaitTimeout(f"{reason}，等了 {limit:.0f} 秒还没轮到，没有强行抢焦点。")
                self._desktop.sleep(_POLL_SECONDS)
        finally:
            self.waiting, self.reason = False, ""
            if waited:
                self._host.user_waited(waited)

    # ---- 借 ----

    @contextmanager
    def session(
        self,
        kind: str = "tap",
        reason: str = "",
        *,
        hwnd: int = 0,
        stopped: Callable[[], bool] | None = None,
        max_wait: float | None = None,
        once: bool = False,
    ) -> Iterator[InputSession]:
        if kind not in {"tap", "burst"}:
            raise ValueError(f"input_session 的 kind 只能是 tap 或 burst: {kind}")
        stopped = stopped or (lambda: False)
        while not self._turn.acquire(timeout=0.1):
            if stopped():
                raise InputCancelled("已停止")
        clean = gentle = False
        entered: InputSession | None = None
        previous_stop = self._stopped
        try:
            outer = self._stack[-1].kind if self._stack else ""
            inherited = bool(self._stack) and self._stack[-1].once
            if inherited and self.interrupted():
                with self._lock:
                    self._drag_lost, self._suspended = False, []
                raise InputAbandoned("操作途中用户动了键鼠，已经让出，剩下的没有做。")
            entered = InputSession("burst" if "burst" in {kind, outer} else kind, once=once or inherited)
            self._stopped = lambda: stopped() or previous_stop()
            self._stack.append(entered)
            # 连续输入只在开头要求停手更久，中途让出后按平常的时间等，免得战斗晾太久
            entered.waited = self._ensure_held("tap" if outer else kind, hwnd, max_wait, reason)
            entered.generation = self._generation
            yield entered
            clean = True
        except InputInterrupted:
            gentle = True  # 马上会重来，焦点没被收走的话先不还
            raise
        finally:
            try:
                self._leave(entered, clean, gentle)
            finally:
                self._stopped = previous_stop
                self._turn.release()

    def _ensure_held(self, kind: str, hwnd: int, max_wait: float | None, reason: str) -> float:
        waited = 0.0
        hung_since: float | None = None
        failures = 0
        while True:
            if self._stopped():
                raise InputCancelled("已停止")
            with self._lock:
                if self._held:
                    self._hand_back_at = None
                    if not hwnd or hwnd == self._hwnd:
                        return waited
                    self._hand_back()  # 要操作的是另一个窗口（如启动器），重新借
                if self._drag_lost:
                    self._drag_lost = False
                    raise RuntimeError("按着鼠标拖动时用户动了键鼠，已经松开让出，这次拖动没有完成。")
            if self._interruptions >= _MAX_INTERRUPTIONS:
                self._interruptions = 0
                raise InputWaitTimeout(f"连续 {_MAX_INTERRUPTIONS} 次刚拿到焦点就被打断，先不再抢。")
            waited += self._wait_for_user(kind, max_wait)
            target = hwnd or self._host.target_window()
            if not target:
                raise RuntimeError("找不到游戏窗口，没有发送键鼠操作。")
            if self._desktop.is_hung(target):
                hung_since = self._desktop.now() if hung_since is None else hung_since
                if self._desktop.now() - hung_since >= _HUNG_WAIT_SECONDS:
                    raise RuntimeError("游戏窗口没有响应，没有发送键鼠操作。")
                self._desktop.sleep(0.25)
                continue
            self._host.place_window(target)
            outcome = self._try_take(target)
            if outcome == "ok":
                if reason:
                    log_service.debug("INPUT", f"借用焦点：{reason}")
                return waited
            if outcome == "failed":
                failures += 1
                if failures >= _MAX_ACTIVATE_FAILURES:
                    raise RuntimeError("切不到游戏窗口，没有发送键鼠操作。")
                self._desktop.sleep(0.5)

    def _try_take(self, hwnd: int) -> str:
        """切到游戏。返回 ok / busy（用户又动了）/ failed（切不过去）。"""
        desktop, need = self._desktop, self._settings().idle_seconds
        with self._lock:
            self._hwnd = hwnd
            self._area = desktop.screen_area(hwnd)
            self.monitor.start_hook(desktop.window_centers(hwnd))
            try:
                if self.busy_reason(need):
                    self.monitor.stop_hook()
                    return "busy"
                previous = desktop.foreground()
                if previous and not self._host.owns_foreground():
                    self._work_hwnd, self._work_pos = previous, desktop.cursor()
                self._since = desktop.now()
                self._held = True
                self._generation += 1
                self._host.borrowing(True)
                if previous != hwnd:
                    activated = desktop.activate(hwnd, may_attach=not self._host.owns_foreground())
                    self.monitor.note_own()
                    if not activated:
                        self._hand_back()
                        return "failed"
                    desktop.drain(hwnd)
                    ready_at = desktop.now() + _ACTIVATION_SETTLE_SECONDS
                    while desktop.now() < ready_at and self.monitor.user_at <= self._since and not self._stopped():
                        desktop.sleep(0.02)
                if self._user_moved():
                    self._yield("用户动了键鼠")
                    return "busy"
                suspended, self._suspended = self._suspended, []
                for item in suspended:  # 被打断前脚本一直按着的键，接着按住
                    self._host.send_down(*item)
                    self._down.append(item)
                    self.monitor.note_own(echo=True)
            except BaseException:
                self._hand_back()
                raise
        desktop.start_watch(self.tick, self.monitor.kick)
        return "ok"

    def _leave(self, session: InputSession | None, clean: bool, gentle: bool) -> None:
        with self._lock:
            if session is None or session not in self._stack:
                return
            self._stack.remove(session)
            if clean and session.sent and self._held and session.generation == self._generation:
                self._waited_in_row, self._interruptions, self._gave_up = 0.0, 0, False
            if self._stack or not self._held:
                return
            held = self._host.held_inputs()
            self._release([item for item in self._down if item not in held])
            if not clean and not gentle:
                self._hand_back()
            elif not self._down:
                self._hand_back_at = self._desktop.now() + HANDOVER_GRACE_SECONDS

    # ---- 还 ----

    def _user_moved(self) -> bool:
        self.monitor.poll()
        return self.monitor.user_at > self._since

    def tick(self) -> bool:
        """后台每几十毫秒看一眼，用户一动会马上被叫醒。返回 False 表示已经还了，不用再看。"""
        with self._lock:
            if not self._held:
                return False
            if self._user_moved():
                self._yield("用户动了键鼠")
            elif not self._host.owns_foreground():
                self._yield("焦点被别的窗口拿走了")
            elif self._stopped() and self._stack:
                self._hand_back()
            elif self._hand_back_at is not None and self._desktop.now() >= self._hand_back_at:
                self._hand_back()
            return self._held

    def _yield(self, reason: str) -> None:
        kept = [item for item in self._down if item in self._host.held_inputs()]
        burst = bool(self._stack) and self._stack[-1].kind == "burst"
        if not burst and any(kind == "button" for kind, _ in kept):
            # 拖到一半不能换个时间接着拖，会拖到别的东西
            self._drag_lost = True
            for kind, code in kept:
                if kind == "button":
                    self._host.lost_button(code)
            kept = [item for item in kept if item[0] != "button"]
        self._suspended = kept
        if self._stack:
            self._interruptions += 1
        self._hand_back()
        log_service.info("INPUT", f"🤫 {reason}，已松开按键并让出焦点。")

    def _release(self, items: list[tuple[str, int | str]]) -> None:
        for item in reversed(items):
            if item in self._down:
                self._down.remove(item)
            try:
                self._host.send_up(*item)
            except Exception as error:
                log_service.warn("INPUT", f"松开 {item[1]} 失败: {error}")
            self.monitor.note_own(echo=True)

    def _hand_back(self) -> None:
        """松开按键、解除锁鼠、还焦点和鼠标。任何一步出错都接着做后面的。"""
        self._held = False
        self._hand_back_at = None
        self._generation += 1

        def release() -> None:
            if self._down:
                self._release(list(self._down))
            self._desktop.sleep(_LAST_INPUT_SETTLE_SECONDS)

        for action in (
            release,
            self.return_focus,
            self.monitor.stop_hook,
            lambda: self._host.borrowing(False),
        ):
            try:
                action()
            except Exception as error:
                log_service.warn("INPUT", f"归还焦点时出错: {error}")

    def return_focus(self) -> bool:
        """游戏还占着前台时切回用户原来的窗口；用户已经切到别处就不动。"""
        desktop = self._desktop
        with self._lock:
            desktop.release_clip()
            returned = True
            foreground = desktop.foreground()
            if not foreground or self._host.owns_foreground():
                work = self._work_hwnd if desktop.is_window(self._work_hwnd) else self._host.find_work_window()
                # 前台是游戏，不能去关联它的输入队列
                returned = bool(work) and desktop.activate(work, may_attach=False)
                self.monitor.note_own()
                if not returned:
                    log_service.warn("INPUT", "没能把焦点还给原来的窗口。")
                desktop.release_clip()  # 游戏失去焦点前可能又锁了一次
            if self._settings().restore_mouse and self._work_pos is not None and self._cursor_in_game_area():
                desktop.set_cursor(self._work_pos)
                self.monitor.note_own(self._work_pos)
            return returned

    def reclaim_focus(self) -> bool:
        """不是我们在用、游戏却占着前台时，还给用户。"""
        with self._lock:
            return not self._held and self._host.owns_foreground() and self.return_focus()

    def _cursor_in_game_area(self) -> bool:
        pos, area = self._desktop.cursor(), self._area
        return bool(
            pos and area and area[0] <= pos[0] < area[0] + area[2] and area[1] <= pos[1] < area[1] + area[3]
        )

    def give_way(self, reason: str) -> None:
        """外部得知用户要用电脑了（如串流刚连上）：马上让出，并重新开始数空闲时间。"""
        self.monitor.note_user()
        with self._lock:
            if self._held:
                self._yield(reason)
            elif self._host.owns_foreground():
                self.return_focus()

    def finish(self) -> None:
        """运行结束、停止或失败：松开所有键，该还的都还掉。"""
        with self._lock:
            self._suspended = []
            self._drag_lost = False
            if self._held:
                self._hand_back()
            elif self._host.owns_foreground():
                self.return_focus()

    # ---- 发 ----

    def _check(self) -> None:
        if self._stopped():
            raise InputCancelled("已停止")
        if not self._stack:
            raise RuntimeError("安静模式下发键鼠必须先进入 input_session。")
        session = self._stack[-1]
        if self._held and self._user_moved():
            self._yield("用户动了键鼠")
        elif self._held and not self._host.owns_foreground():
            self._yield("焦点被别的窗口拿走了")
        if not self._held or session.generation != self._generation:
            raise InputInterrupted("操作途中让给了用户")

    def send(
        self, action: Callable[[], Any], down: tuple[str, int | str] | None = None, *, echo: bool = False
    ) -> None:
        with self._lock:
            self._check()
            if down is not None:
                self._down.append(down)
            try:
                action()
            finally:
                self.monitor.note_own(echo=echo or down is not None)
            self._stack[-1].sent = True

    def send_up(self, item: tuple[str, int | str], action: Callable[[], Any]) -> None:
        with self._lock:
            if item in self._suspended:
                self._suspended.remove(item)
            if item not in self._down:
                return  # 让出时已经松开了
            self._down.remove(item)
            try:
                action()
            finally:
                self.monitor.note_own(echo=True)

    def interrupted(self) -> bool:
        """当前这一段借用已经被收回。"""
        with self._lock:
            return bool(self._stack) and (not self._held or self._stack[-1].generation != self._generation)

    def forget_suspended(self, item: tuple[str, int | str]) -> bool:
        """脚本要松开的键在让出时已经松过了，不用为它再借一次焦点。"""
        with self._lock:
            if item not in self._suspended:
                return False
            self._suspended.remove(item)
            return True


class QuietInputController:
    """安静模式下的键鼠出口：每一下都先确认焦点还是我们借着的。"""

    def __init__(self, inner: Any, lease: InputLease) -> None:
        self._inner = inner
        self._lease = lease

    def _back_to_aim(self) -> None:
        """归还焦点时鼠标也还给了用户；脚本分两步写「移动、再按下或滚动」时，先回到它放的地方。"""
        aim = self._lease.aim
        if aim is not None and aim[2] != self._lease.generation:
            self.move_to(*aim[:2])

    def key_down(self, scan_code: int) -> None:
        self._lease.send(lambda: self._inner.key_down(scan_code), ("key", scan_code))

    def key_up(self, scan_code: int) -> None:
        self._lease.send_up(("key", scan_code), lambda: self._inner.key_up(scan_code))

    def mouse_down(self, button: str) -> None:
        self._back_to_aim()
        self._lease.send(lambda: self._inner.mouse_down(button), ("button", button))

    def mouse_up(self, button: str) -> None:
        self._lease.send_up(("button", button), lambda: self._inner.mouse_up(button))

    def move_to(self, x: int, y: int) -> None:
        self._lease.send(lambda: self._inner.move_to(x, y))
        self._lease.aim = (x, y, self._lease.generation)

    def scroll(self, dx: int, dy: int) -> None:
        self._back_to_aim()
        self._lease.send(lambda: self._inner.scroll(dx, dy), echo=True)

    def type_text(self, text: str) -> None:
        for index, char in enumerate(text):
            try:
                self._lease.send(lambda char=char: self._inner.type_text(char), echo=True)
            except InputInterrupted as error:
                raise InputInterrupted(str(error), rest=text[index:]) from error

    def move_relative(self, dx: int, dy: int, *, steps: int = 1, interval_seconds: float = 0.0) -> None:
        segments = max(1, int(steps))
        sent_x = sent_y = 0
        for index in range(1, segments + 1):
            step_x, step_y = round(dx * index / segments) - sent_x, round(dy * index / segments) - sent_y
            try:
                if step_x or step_y:
                    self._lease.send(lambda: self._inner.move_relative(step_x, step_y))
            except InputInterrupted as error:
                raise InputInterrupted(str(error), rest=(dx - sent_x, dy - sent_y, segments - index + 1)) from error
            sent_x, sent_y = sent_x + step_x, sent_y + step_y
            if index < segments and interval_seconds > 0:
                self._lease._desktop.sleep(interval_seconds)
