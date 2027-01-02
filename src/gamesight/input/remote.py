"""把键鼠发给远程协助里对方的那一个游戏窗口。

只有对方同意以后才发得出去；只能动那一个窗口，由对方的程序自己把关。
坐标就是画面上的像素，对方按那一帧换回自己的桌面。
"""

from __future__ import annotations

from collections.abc import Callable
import threading
import time
from typing import Any

from gamesight.core.logging_service import log_service
from gamesight.input.combo import Beat
from gamesight.input.quiet import InputCancelled, InputInterrupted, InputWaitTimeout

_HOLD_SECONDS = 1.0
# 这么久没有新动作就不再替脚本说「还按着」：它多半卡住了，让对方那边松开
_HOLD_LIMIT_SECONDS = 120.0
_MAX_PAUSE_SECONDS = 600.0
# 对方断线后 Foxran 最多等它 60 秒，这里多等一点，让它先给出结论
_MAX_LOST_SECONDS = 70.0
_TURN_MS = 1000
# 连招一次发这么长：再长，点停止或对方要用电脑时就停得慢
_PLAY_SECONDS = 4.0
_PLAY_STEPS = 150
_TURN_PIXELS = 10000
_PAUSED_TEXT = {"user": "对方正在用电脑", "button": "对方点了暂停", "secure": "对方的电脑停在管理员确认或锁屏"}


def paused_text(why: str) -> str:
    return _PAUSED_TEXT.get(why, "对方那边暂停了")


class RemoteInputController:
    """``feed`` 是正在看的那场（``RemoteCapture``）：画面编号、暂停、还能不能操作都问它。"""

    def __init__(self, feed: Any, client: Any, hold_client: Any) -> None:
        self._feed = feed
        self._client = client
        self._hold_client = hold_client
        self._lock = threading.Lock()
        self._held: set[tuple[str, int | str]] = set()
        self._acted_at = 0.0
        self._aim: tuple[int, int] | None = None
        self._wake = threading.Event()
        self._holder: threading.Thread | None = None

    # ---- 发 ----

    def _send(self, steps: list[dict[str, Any]], on: int = 0) -> None:
        from gamesight.capture.remote import FeedError

        with self._lock:
            self._feed.require_operating()
            if why := self._feed.paused:
                raise InputInterrupted(f"{paused_text(why)}，等他停手")
            self._acted_at = time.monotonic()
            try:
                self._client.act(self._feed.assist_id, on, steps)
            except FeedError as error:
                if error.paused:
                    self._held.clear()  # 对方那边已经全松开了；不替脚本重新按下
                    self._feed.note_paused(error.paused)
                    raise InputInterrupted(f"{paused_text(error.paused)}，等他停手") from None
                if error.state == "lost" and not error.sent:
                    self._held.clear()
                    self._feed.note_lost()
                    raise InputInterrupted("对方断线了，等它连回来") from None
                self._feed.recheck()
                raise RuntimeError(f"没能操作对方的窗口：{error}") from None
            finally:
                self._acted_at = time.monotonic()

    def _press(self, item: tuple[str, int | str], step: dict[str, Any]) -> None:
        self._held.add(item)
        self._keep_holding()
        try:
            self._send([step])
        except InputInterrupted:
            self._held.discard(item)
            raise
        except Exception:
            self._release(item)  # 不知道按下去没有，按下去了的要松开
            raise

    def _release(self, item: tuple[str, int | str]) -> None:
        """松开随时都能发，还能不能操作、是不是暂停都不看。发不出去也没关系：对方 3 秒没消息会自己松。"""
        from gamesight.capture.remote import FeedError

        self._held.discard(item)
        step = {"do": "release", "scan": self._scan(int(item[1]))} if item[0] == "key" else {"do": "up", "button": item[1]}
        with self._lock:
            try:
                self._client.act(self._feed.assist_id, 0, [step])
            except FeedError as error:
                log_service.debug("INPUT", f"松开没有送到，对方那边会自己松开：{error}")

    @staticmethod
    def _scan(scan_code: int) -> int:
        """本机写法里高位不为 0 就是扩展键，对方要的是 0xE000。"""
        return 0xE000 | (scan_code & 0xFF) if scan_code & 0xFF00 else scan_code

    def key_down(self, scan_code: int) -> None:
        self._press(("key", scan_code), {"do": "press", "scan": self._scan(scan_code)})

    def key_up(self, scan_code: int) -> None:
        self._release(("key", scan_code))

    def mouse_down(self, button: str) -> None:
        self._press(("button", button), {"do": "down", "button": button})

    def mouse_up(self, button: str) -> None:
        self._release(("button", button))

    def play(self, beats: list[Beat], stopped: Callable[[], bool] = lambda: False) -> bool:
        """一串按键连同间隔一起发过去，由对方那边照时间做。

        一下一下发的话，每一下都要等网络来回，点一下会变成按住半秒。每一段里按下的都在同一段里松开。"""
        part: list[dict[str, Any]] = []
        length = 0.0
        for kind, item, seconds in beats:
            wait = {"do": "wait", "ms": round(seconds * 1000)}
            if kind == "wait":
                steps = [wait]
            elif kind == "key":
                scan = self._scan(int(item))
                steps = [{"do": "press", "scan": scan}, wait, {"do": "release", "scan": scan}]
            else:
                steps = [{"do": "down", "button": item}, wait, {"do": "up", "button": item}]
            if part and (length + seconds > _PLAY_SECONDS or len(part) + len(steps) > _PLAY_STEPS):
                if stopped():
                    return False
                self._send(part)
                part, length = [], 0.0
            part, length = part + steps, length + seconds
        if stopped():
            return False
        if part:
            self._send(part)
        return True

    def move_to(self, x: int, y: int) -> None:
        number, point = self._point(x, y)
        self._send([{"do": "move", **point, "ms": 0}], number)
        self._aim = (int(x), int(y))

    def _point(self, x: int, y: int) -> tuple[int, dict[str, int]]:
        number, (width, height) = self._feed.shown()
        return number, {"x": min(max(int(x), 0), width - 1), "y": min(max(int(y), 0), height - 1)}

    def scroll(self, dx: int, dy: int) -> None:
        if not dx and not dy:
            return
        # 接口要写在哪里滚：上次移到的地方，没移过就是画面中间
        _number, (width, height) = self._feed.shown()
        number, point = self._point(*(self._aim or (width // 2, height // 2)))
        limit = 100
        self._send([{"do": "scroll", **point, "dx": max(-limit, min(limit, int(dx))), "dy": max(-limit, min(limit, int(dy)))}], number)

    def type_text(self, text: str) -> None:
        raise PermissionError("远程窗口不能打字：免得打进聊天框。")

    def move_relative(self, dx: int, dy: int, *, steps: int = 1, interval_seconds: float = 0.0) -> None:
        """分成每段不超过 1 秒的几段发，途中停了知道还剩多少。"""
        dx, dy = int(dx), int(dy)
        steps = max(1, int(steps))
        total = round(max(0, steps - 1) * max(0.0, interval_seconds) * 1000)
        parts = max(1, -(-total // _TURN_MS), -(-max(abs(dx), abs(dy)) // _TURN_PIXELS))
        sent_x = sent_y = 0
        for index in range(1, parts + 1):
            to_x, to_y = round(dx * index / parts), round(dy * index / parts)
            try:
                self._send([{"do": "turn", "dx": to_x - sent_x, "dy": to_y - sent_y, "ms": round(total / parts)}])
            except InputInterrupted as error:
                left = max(1, round(steps * (parts - index + 1) / parts))
                raise InputInterrupted(str(error), rest=(dx - sent_x, dy - sent_y, left)) from error
            sent_x, sent_y = to_x, to_y
        self._aim = None

    # ---- 等和松开 ----

    @property
    def interrupted(self) -> bool:
        return bool(self._feed.paused)

    def wait_turn(self, stopped: Callable[[], bool]) -> float:
        """对方在用或暂停着就等，返回等了多久。"""
        began = time.monotonic()
        told = False
        while True:
            self._feed.require_operating()
            if self._feed.reconnecting:
                self._wait_back(stopped)
                told = True  # 断过线，画面可能变了，之前认出的位置要重新看
                continue
            why = self._feed.paused
            if not why:
                return time.monotonic() - began if told else 0.0
            if stopped():
                raise InputCancelled("已停止")
            if not told:
                told = True
                log_service.info("INPUT", f"{paused_text(why)}，等他停手再接着操作。")
            if time.monotonic() - began > _MAX_PAUSE_SECONDS:
                raise InputWaitTimeout(f"等了 {_MAX_PAUSE_SECONDS:.0f} 秒，{paused_text(why)}，没有接着操作。")
            time.sleep(0.05)

    def _wait_back(self, stopped: Callable[[], bool]) -> None:
        log_service.info("INPUT", "对方断线了，等它连回来再接着做。")
        end = time.monotonic() + _MAX_LOST_SECONDS
        while self._feed.reconnecting:
            if stopped():
                raise InputCancelled("已停止")
            if time.monotonic() > end:
                raise RuntimeError("对方断线后一直没有连回来，没有接着操作")
            time.sleep(0.05)

    def release_all(self) -> None:
        for item in list(self._held):
            self._release(item)

    def close(self) -> None:
        self.release_all()
        self._wake.set()
        self._client.close()

    def _keep_holding(self) -> None:
        if self._holder is None or not self._holder.is_alive():
            self._holder = threading.Thread(target=self._hold, name="remote-hold", daemon=True)
            self._holder.start()

    def _hold(self) -> None:
        """按着东西的时候每秒说一声还在，不然对方 3 秒后全松开。"""
        from gamesight.capture.remote import FeedError

        try:
            while not self._wake.wait(_HOLD_SECONDS) and self._held:
                if time.monotonic() - self._acted_at > _HOLD_LIMIT_SECONDS:
                    log_service.warn("INPUT", "按着键太久没有新动作，让对方那边松开。")
                    return
                try:
                    self._hold_client.hold(self._feed.assist_id)
                except FeedError as error:
                    log_service.debug("INPUT", f"没能告诉对方还按着：{error}")
                    if error.status:  # 接口说已经不在操作了，不是断网
                        return
        finally:
            self._hold_client.close()
