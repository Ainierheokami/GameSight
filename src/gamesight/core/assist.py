"""脚本卡住时的「求助」：脚本停在原地，等 agent 或用户处理完再接着跑。

:class:`AssistDesk` 只管一次求助的状态和两边线程的配合：脚本线程在 :meth:`AssistDesk.serve` 里等，
接口线程用 :meth:`act` 递交动作、用 :meth:`finish` 给出处理结果。动作由脚本线程执行，
所以同一时间只有它一个在发键鼠，停止运行后也不会再有动作冒出来。
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

ACTIONS = ("click", "click_text", "key", "drag", "scroll", "wait")
RESOLUTIONS = ("retry", "continue", "skip_script", "abort")
MAX_ACTIONS = 20
MIN_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 1800.0
# 每做一个动作，至少再留这么久看结果、想下一步；动作数有上限，所以总时长也有上限
_EXTEND_SECONDS = 240.0  # 本地模型和游戏抢显卡时，看一张图能想两分钟
_MAX_OPEN_SECONDS = 1200.0
# 接口最多等多久动作开始执行；等不到就撤回，免得调用方走了以后才点下去
_START_WAIT_SECONDS = 35.0
_FINISH_WAIT_SECONDS = 12.0
_MAX_CLOSED = 50

_RESOLUTION_TEXT = {
    "retry": "重试这一步",
    "continue": "当作已完成，继续下一步",
    "skip_script": "跳过这个脚本",
    "abort": "中断运行",
    "timeout": "没等到处理，已超时",
    "stopped": "运行已停止",
}
_HOW_TO_PICK = "用 assist_finish，resolution 写 continue，choice 写选项编号（从 1 开始），note 写一句理由。"


def _picked_option(choice: int, note: str, count: int) -> int:
    """选了第几个（从 1 开始）。note 开头写了编号也认，和 choice 对不上时不猜，让对方重说。"""

    found = re.match(r"\s*(?:我?选择?|选项|第)*\s*(\d{1,2})(?=$|[\s,，.。、:：;；）)】]|号|项|个)", note)
    written = int(found.group(1)) if found else 0
    if choice and written > count:
        written = 0  # 「78 血是本钱」说的是数值，没有这个编号
    if choice and written and choice != written:
        raise AssistError(422, f"choice 是 {choice}，note 开头写的却是 {written}，不知道听哪个。{_HOW_TO_PICK}")
    number = choice or written
    if not 1 <= number <= count:
        problem = f"编号 {number} 超出范围，只有 1 到 {count}。" if number else "没看到选项编号。"
        raise AssistError(422, problem + _HOW_TO_PICK)
    return number


class AssistError(RuntimeError):
    """协助请求不成立；code 对应 HTTP 状态码。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class AssistRequest:
    """接口线程递给脚本线程的一个动作。"""

    action: str
    params: dict[str, Any]
    note: str = ""
    state: str = "queued"  # queued | running | committed | done | cancelled
    result: dict[str, Any] | None = None


@dataclass
class AssistSession:
    run_id: str
    reason: str
    step: str
    deadline: float
    script_id: str = ""
    script_name: str = ""
    goal: str = ""  # 这个脚本是做什么的
    seen_text: list[str] = field(default_factory=list)
    screenshot: bytes = b""
    screenshot_version: int = 0
    # 没有字的图标编了号，按编号点；frame 是编号时的那一帧，点之前对一下图标还在不在
    marks: list[Any] = field(default_factory=list)
    frame: Any = None
    # 停在不许操作的画面（付费、抽卡、账号设置）时是那个画面的名字
    forbidden: str = ""
    id: str = field(default_factory=lambda: f"assist-{uuid.uuid4().hex[:10]}")
    opened_at: float = field(default_factory=lambda: round(time.time(), 3))
    actions_left: int = MAX_ACTIONS
    request: AssistRequest | None = None
    # 不是卡住，是请对方几选一：只收编号，不许动画面
    options: list[str] = field(default_factory=list)
    choice: int = 0  # 选了第几个，从 1 开始
    resolution: str = ""
    by: str = ""
    note: str = ""

    def look(self, screenshot: bytes, seen_text: list[str], forbidden: str, marks: list[Any] | None = None, frame: Any = None) -> None:
        self.screenshot, self.seen_text, self.forbidden = screenshot, seen_text, forbidden
        self.marks, self.frame = marks or [], frame
        self.screenshot_version += 1


class AssistDesk:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._session: AssistSession | None = None
        self._closed: OrderedDict[str, str] = OrderedDict()
        self._clock: Callable[[], float] = time.monotonic
        self._paused: Callable[[], bool] = lambda: False

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def snapshot(self) -> dict[str, Any] | None:
        with self._cond:
            session = self._session
            if session is None or session.resolution:
                return None
            return {
                "id": session.id,
                "run_id": session.run_id,
                "reason": session.reason,
                "step": session.step,
                "script_id": session.script_id,
                "script_name": session.script_name,
                "goal": session.goal,
                "seen_text": list(session.seen_text),
                "opened_at": session.opened_at,
                "expires_at": round(time.time() + max(0.0, session.deadline - self._clock()), 1),
                "actions_left": session.actions_left,
                "forbidden": session.forbidden,
                **({"frame_size": [session.frame.shape[1], session.frame.shape[0]]} if session.frame is not None else {}),
                **({"options": list(session.options)} if session.options else {}),
                "screenshot_url": (
                    f"/api/execution/assist/{session.id}/screenshot?v={session.screenshot_version}" if session.screenshot else None
                ),
            }

    def screenshot(self, assist_id: str, *, marked: bool = False) -> bytes:
        """``marked``：给图标标上编号的那张，给看图操作的 agent 用。"""
        with self._cond:
            session = self._require_locked(assist_id, "")
            plain, marks, frame = session.screenshot, session.marks, session.frame
        if not marked or frame is None:
            return plain
        import cv2

        from gamesight.vision.icon_marks import draw_marks

        ok, encoded = cv2.imencode(".jpg", draw_marks(frame, marks), [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        return encoded.tobytes() if ok else plain

    def _require_locked(self, assist_id: str, run_id: str) -> AssistSession:
        session = self._session
        if session is None or session.id != assist_id or session.resolution:
            how = session.resolution if session is not None and session.id == assist_id else self._closed.get(assist_id)
            if how:
                raise AssistError(409, f"这次求助已经结束（{_RESOLUTION_TEXT.get(how, how)}），不能再操作。")
            if session is not None:
                raise AssistError(409, f"assist_id 对不上：现在等着处理的是 {session.id}。")
            raise AssistError(404, "没有这次求助：只有运行停在 needs_help 时才能协助操作。")
        if run_id and session.run_id != run_id:
            raise AssistError(409, f"run_id 对不上：这次求助属于运行 {session.run_id}。")
        return session

    def serve(
        self,
        session: AssistSession,
        *,
        stopped: Callable[[], bool],
        paused: Callable[[], bool],
        clock: Callable[[], float],
        perform: Callable[[AssistSession, AssistRequest], dict[str, Any]],
    ) -> tuple[str, str, str]:
        """脚本线程在这里等，返回（处理结果, 谁处理的, 备注）。clock 暂停时不走。"""
        with self._cond:
            self._session, self._clock, self._paused = session, clock, paused
        latest = clock() + _MAX_OPEN_SECONDS
        try:
            while True:
                with self._cond:
                    if stopped():
                        session.resolution, session.by = "stopped", "user"
                    if session.resolution:
                        return session.resolution, session.by, session.note
                    request = session.request
                    if request is None:
                        if not paused() and clock() >= session.deadline:
                            session.resolution, session.by = "timeout", "timeout"
                            continue
                        self._cond.wait(0.2)
                        continue
                    request.state = "running"
                try:
                    result = perform(session, request)
                except Exception as error:  # 协助动作出错只告诉调用方，不能把脚本带崩
                    result = {"ok": False, "error": str(error) or type(error).__name__}
                with self._cond:
                    request.result = result
                    request.state = "done"
                    session.request = None
                    session.deadline = max(session.deadline, min(clock() + _EXTEND_SECONDS, latest))
                    self._cond.notify_all()
        finally:
            with self._cond:
                if not session.resolution:
                    session.resolution = "abort"
                self._closed[session.id] = session.resolution
                while len(self._closed) > _MAX_CLOSED:
                    self._closed.popitem(last=False)
                if session.request is not None:
                    session.request.state = "cancelled"
                    session.request = None
                self._session = None
                self._cond.notify_all()

    def commit(self, request: AssistRequest) -> bool:
        """真正发键鼠之前确认调用方还在等；已经撤回就不做了。"""
        with self._cond:
            if request.state != "running":
                return False
            request.state = "committed"
            return True

    def act(self, run_id: str, assist_id: str, action: str, note: str, params: dict[str, Any]) -> dict[str, Any]:
        if action not in ACTIONS:
            raise AssistError(422, f"action 只能是 {' / '.join(ACTIONS)}")
        with self._cond:
            session = self._require_locked(assist_id, run_id)
            if session.options:
                raise AssistError(409, f"这次只是请你选一个，不用动画面。{_HOW_TO_PICK}")
            if self._paused():
                raise AssistError(409, "运行已被用户暂停，恢复后才能操作。")
            if session.request is not None:
                raise AssistError(409, "上一个动作还没做完，等它返回再发下一个。")
            if session.actions_left <= 0:
                raise AssistError(409, f"这次求助的 {MAX_ACTIONS} 个动作已经用完，请用 assist_finish 给出处理结果。")
            session.actions_left -= 1
            request = session.request = AssistRequest(action, params, note)
            self._cond.notify_all()
            start_by = time.monotonic() + _START_WAIT_SECONDS
            while request.state in {"queued", "running"} and time.monotonic() < start_by:
                self._cond.wait(min(0.5, max(0.01, start_by - time.monotonic())))
            finish_by = time.monotonic() + _FINISH_WAIT_SECONDS
            while request.state == "committed" and time.monotonic() < finish_by:
                self._cond.wait(min(0.5, max(0.01, finish_by - time.monotonic())))
            if request.state == "done" and request.result is not None:
                return request.result
            if request.state == "committed":
                raise AssistError(504, "动作已经发出，但还没拿到新画面；用 get_run_result 看现在的情况，不要重复点。")
            if request.state in {"queued", "running"}:
                request.state = "cancelled"
                raise AssistError(504, "这个动作一直没能开始（可能在等用户空出键鼠），已经撤回，没有执行。稍后可以重试。")
            raise AssistError(409, f"求助已经结束（{_RESOLUTION_TEXT.get(session.resolution, session.resolution)}），这个动作没有执行。")

    def finish(
        self, assist_id: str, resolution: str, *, note: str = "", by: str = "agent", run_id: str = "", choice: int = 0
    ) -> dict[str, Any]:
        with self._cond:
            session = self._require_locked(assist_id, run_id)
            if session.options and choice and resolution not in {"abort", "skip_script"}:
                resolution = "continue"  # 编号都给了，别的写错了不用退回去重来
            if resolution not in RESOLUTIONS:
                raise AssistError(422, f"resolution 只能是 {' / '.join(RESOLUTIONS)}")
            if session.options and resolution in {"retry", "continue"}:
                session.choice = _picked_option(choice, note, len(session.options))
            session.resolution, session.by, session.note = resolution, by, note
            # 还没真正发出的动作不再执行
            if session.request is not None and session.request.state in {"queued", "running"}:
                session.request.state = "cancelled"
            self._cond.notify_all()
            return {"ok": True, "id": session.id, "run_id": session.run_id, "resolution": resolution, "message": _RESOLUTION_TEXT[resolution]}
