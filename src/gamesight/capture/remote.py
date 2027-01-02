"""把 Foxran 远程协助里对方电脑的画面当成画面来源，对方同意后还能操作其中一个窗口。

向 Foxran 的本机接口取图，后台线程只留最新一张。要画面（``start``）可能让对方弹窗，
所以只在有人选来源、换范围时调用一次；场次没了就停下说明原因，不自己再要。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import http.client
import io
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
from collections import deque
import time
from typing import Any
from urllib.parse import urlsplit

import numpy as np

from gamesight.core import view_only
from gamesight.core.logging_service import log_service
from gamesight.input.remote import RemoteInputController
from gamesight.storage import AppPaths, app_paths, write_json

DEFAULT_BASE_URL = "http://127.0.0.1:2323"
SOURCE_PREFIX = "remote:"
DEFAULT_FPS = 15
_MAX_FPS = 30
_MAX_SIDE = 1920
_QUALITY = 80
_PATH = "/remote-assist/feed/"
_LAN = [ipaddress.ip_network(item) for item in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]

_CONNECT_SECONDS = 2.0
_FRAME_WAIT_SECONDS = 2.0
# 这么久没和接口确认过，手上的图就不算现在的画面。画面没变时接口也会回话，静止的画面不会被当成过旧
_STALE_SECONDS = 5.0
_RETRY_SECONDS = (0.5, 1.0, 2.0, 5.0)
_PENDING_SECONDS = 0.5
# 换成 agent 那场时中间会空一下，看着的时候连着这么久都没有场次才算停了
_GONE_SECONDS = 2.0
_STOP_JOIN_SECONDS = 1.5
# 放久了的连接可能已经被对面关掉。动作不能重发，所以宁可先换一条
_IDLE_CONNECTION_SECONDS = 2.0

_LIST_FRESH_SECONDS = 3.0
_LIST_FAILED_SECONDS = 10.0
_LIST_WAIT_SECONDS = 0.6

_MAX_JSON_BYTES = 1_000_000
_MAX_IMAGE_BYTES = 16_000_000
_MAX_IMAGE_SIDE = 8192
_MAX_IMAGE_PIXELS = 34_000_000

_STATE_TEXT = {
    "calling": "正在连接对方的电脑",
    "asking": "等对方同意",
    "ready": "正在看",
    "lost": "对方断线了，等它连回来",
}


class FeedError(RuntimeError):
    """接口没给画面的原因。``status`` 为 0 是没连上接口。"""

    def __init__(self, message: str, status: int = 0, state: str = "", paused: str = "", sent: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.state = state
        self.paused = paused  # 动作没做成是因为对方在用或点了暂停
        self.sent = sent  # 动作已经发给对方了，做没做不一定


def check_base_url(value: str) -> str:
    """只许 http/https，只连这台机器或局域网，免得把令牌带到别处。"""

    text = value.strip().rstrip("/")
    try:
        parts = urlsplit(text)
        host, _port = parts.hostname or "", parts.port
    except ValueError:
        raise ValueError("地址写得不对，例子：" + DEFAULT_BASE_URL) from None
    if parts.scheme not in {"http", "https"} or not host:
        raise ValueError("地址要以 http:// 或 https:// 开头，例子：" + DEFAULT_BASE_URL)
    if parts.path or parts.query or parts.fragment or parts.username is not None or parts.password is not None:
        raise ValueError("地址只写到端口为止，例子：" + DEFAULT_BASE_URL)
    if host != "localhost":
        try:
            address = ipaddress.ip_address(host)
        except ValueError:  # 域名指到哪里会变，核对了也不作数
            raise ValueError("地址要写 IP 或 localhost，不能写域名") from None
        address = getattr(address, "ipv4_mapped", None) or address
        if not address.is_loopback and not any(address in net for net in _LAN):
            raise ValueError("只能连这台电脑或局域网里的地址")
    return text


def check_token(value: str) -> str:
    text = value.strip()
    if text and not re.fullmatch(r"[\x21-\x7e]{1,512}", text):
        raise ValueError("令牌里有空格、中文或控制字符，请重新复制")
    return text


@dataclass(frozen=True, slots=True)
class RemoteSettings:
    enabled: bool = False
    base_url: str = DEFAULT_BASE_URL
    token: str = ""
    # 允许不说明身份的 agent（MCP）看远程画面。Foxran 会说明是谁在用，按那个人的权限来，不看这一项
    agent_access: bool = False
    # 填了令牌以后，没说明是谁在用的一律不给用这台电脑。关掉是给直接接 GameSight 的其他 MCP 客户端用的
    identify: bool = True
    # 文件在，但读不出来：不知道原来填没填令牌，按填过算
    broken: bool = field(default=False, compare=False)

    @property
    def must_identify(self) -> bool:
        return self.identify and (bool(self.token) or self.broken)

    def __repr__(self) -> str:  # 不让令牌跟着报错和日志出去
        return f"RemoteSettings(enabled={self.enabled}, base_url={self.base_url!r}, token={'已设置' if self.token else '未设置'})"

    def json(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "base_url": self.base_url, "token_set": bool(self.token), "agent_access": self.agent_access, "identify": self.identify}


class RemoteSettingsStore:
    """本机设置 config/local/remote_source.json，不进 git。"""

    def __init__(self, path: Path | None = None, *, paths: AppPaths | None = None) -> None:
        self.path = path or (paths or app_paths).config_dir / "remote_source.json"

    def load(self) -> RemoteSettings:
        """每次都读文件：WebUI 和 MCP 是两个进程，一边改了另一边要马上照办。"""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return RemoteSettings()
        except (OSError, ValueError):
            return RemoteSettings(broken=True)
        if not isinstance(raw, dict):
            return RemoteSettings(broken=True)
        try:
            return RemoteSettings(
                raw.get("enabled") is True,
                check_base_url(str(raw.get("base_url") or DEFAULT_BASE_URL)),
                check_token(str(raw.get("token") or "")),
                raw.get("agent_access") is True,
                raw.get("identify") is not False,
            )
        except ValueError:
            return RemoteSettings(broken=True)  # 文件被改坏了，当没启用

    def save(self, settings: RemoteSettings) -> RemoteSettings:
        checked = replace(settings, base_url=check_base_url(settings.base_url), token=check_token(settings.token), broken=False)
        write_json(self.path, {name: value for name, value in asdict(checked).items() if name != "broken"})
        return checked


class FeedClient:
    """本机接口的一条长连接。同一时间只能一个线程用，``abort`` 除外。"""

    def __init__(self, settings: RemoteSettings) -> None:
        parts = urlsplit(check_base_url(settings.base_url))
        self._https = parts.scheme == "https"
        self._host = "127.0.0.1" if parts.hostname == "localhost" else str(parts.hostname)
        self._port = parts.port or (443 if self._https else 80)
        self._token = settings.token
        self._connection: http.client.HTTPConnection | None = None
        self._aborted = False
        self._used_at = 0.0

    def _open(self, timeout: float) -> http.client.HTTPConnection:
        # http.client 不看系统代理，也不跟随跳转
        if self._connection is not None and time.monotonic() - self._used_at > _IDLE_CONNECTION_SECONDS:
            self.close()
        if self._connection is None:
            kind = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
            self._connection = kind(self._host, self._port, timeout=min(timeout, _CONNECT_SECONDS))
            self._connection.connect()
        if self._aborted:
            raise OSError("aborted")
        if self._connection.sock is not None:
            self._connection.sock.settimeout(timeout)
        return self._connection

    def post(self, name: str, body: dict[str, Any], *, timeout: float = 3.0) -> tuple[int, http.client.HTTPMessage, bytes]:
        """返回（状态码, 响应头, 内容）；不是 2xx 就抛 FeedError。"""

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "X-Feed-Token": self._token}
        for attempt in range(2):
            reused = self._connection is not None
            try:
                connection = self._open(timeout)
                connection.request("POST", _PATH + name, body=payload, headers=headers)
                response = connection.getresponse()
                limit = _MAX_IMAGE_BYTES if response.status == 200 and name == "frame" else _MAX_JSON_BYTES
                content = response.read(limit + 1)
            except (OSError, http.client.HTTPException) as error:
                self.close()
                # 放久了的连接会被对面关掉，换一条再试；向对方要画面、要操作和动作不重发，免得做两遍
                stale = isinstance(error, (ConnectionError, http.client.RemoteDisconnected))
                if reused and stale and attempt == 0 and name not in {"start", "control", "act"} and not self._aborted:
                    continue
                why = "没有回应" if isinstance(error, TimeoutError) else "连不上"
                raise FeedError(f"Foxran 的画面接口{why}，看看 Foxran 开着没有、地址对不对") from None
            self._used_at = time.monotonic()
            if len(content) > limit:
                self.close()
                raise FeedError("画面接口发来的内容太大，没有收", response.status)
            if response.will_close:
                self.close()
            if 200 <= response.status < 300:
                return response.status, response.headers, content
            raise self._refusal(response.status, content)
        raise AssertionError("unreachable")

    @staticmethod
    def _refusal(status: int, content: bytes) -> FeedError:
        try:
            answer = json.loads(content)
        except ValueError:
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        detail = " ".join(answer["detail"].split())[:200] if isinstance(answer.get("detail"), str) else ""
        state = answer["state"] if isinstance(answer.get("state"), str) else ""
        if 300 <= status < 400:
            return FeedError("这个地址要跳转到别处，没有跟过去；请填 Foxran 自己的地址", status)
        if status == 401:
            return FeedError("令牌不对，到 Foxran 的远程协助设置里重新复制", status)
        if status == 403:
            return FeedError(f"Foxran 不收这个请求：{detail or '只收本机直接来的'}", status)
        paused = answer["paused"] if isinstance(answer.get("paused"), str) else ""
        return FeedError(detail or f"画面接口返回错误 {status}", status, state, paused, answer.get("sent") is True)

    def _json(self, name: str, body: dict[str, Any], **options: Any) -> dict[str, Any]:
        _status, _headers, content = self.post(name, body, **options)
        try:
            answer = json.loads(content)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise FeedError("画面接口返回的内容看不懂，地址可能不是 Foxran", 200)
        return answer

    def sources(self) -> list[dict[str, Any]]:
        items = self._json("list", {}, timeout=_CONNECT_SECONDS).get("sources")
        if not isinstance(items, list):
            raise FeedError("画面接口返回的内容看不懂，地址可能不是 Foxran", 200)
        return [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]]

    def caller(self, ticket: str) -> dict[str, Any]:
        """拿身份票据换是谁、能用哪些设备。"""
        return self._json("caller", {"ticket": ticket}, timeout=_CONNECT_SECONDS)

    def start(self, assist_id: str, view: dict[str, Any], ticket: str = "") -> str:
        body = {"id": assist_id, "view": view, **({"ticket": ticket} if ticket else {})}
        return str(self._json("start", body).get("state") or "calling")

    def windows(self, assist_id: str) -> dict[str, Any]:
        answer = self._json("windows", {"id": assist_id}, timeout=12.0)
        return {key: [item for item in answer.get(key) or [] if isinstance(item, dict)] for key in ("screens", "windows")}

    def control(self, assist_id: str, window: str, title: str, ticket: str = "") -> None:
        self.post("control", {"id": assist_id, "window": window, "title": title, **({"ticket": ticket} if ticket else {})})

    def act(self, assist_id: str, on: int, steps: list[dict[str, Any]]) -> None:
        self.post("act", {"id": assist_id, "on": on, "steps": steps, "wait": True}, timeout=12.0)

    def hold(self, assist_id: str) -> None:
        self.post("hold", {"id": assist_id})

    def frame(self, assist_id: str, after: int) -> tuple[int, bytes, str] | tuple[None, None, str]:
        """（编号, JPEG, 暂停原因）；画面没变时编号和图是 None。"""
        status, headers, content = self.post(
            "frame",
            {"id": assist_id, "after": after, "wait": _FRAME_WAIT_SECONDS},
            timeout=_FRAME_WAIT_SECONDS + 3.0,
        )
        paused = headers.get("X-Paused", "")
        if status == 204:
            return None, None, paused
        try:
            number = int(headers.get("X-Frame", ""))
        except ValueError:
            raise FeedError("画面接口返回的内容看不懂，地址可能不是 Foxran", 200) from None
        return number, content, paused

    def stop(self, assist_id: str) -> None:
        self.post("stop", {"id": assist_id}, timeout=1.0)

    def abort(self) -> None:
        """别的线程调用：打断正在等的请求，之后不再发。"""
        self._aborted = True
        connection = self._connection
        sock = connection.sock if connection is not None else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()


def decode_frame(content: bytes) -> np.ndarray:
    """JPEG 解成 BGR。先只读文件头看尺寸，太大的不解，免得撑爆内存。"""

    import cv2
    from PIL import Image

    try:
        with Image.open(io.BytesIO(content), formats=("JPEG",)) as picture:
            width, height = picture.size
    except Exception:
        raise ValueError("收到的画面不是能认的图片") from None
    if not (0 < width <= _MAX_IMAGE_SIDE and 0 < height <= _MAX_IMAGE_SIDE) or width * height > _MAX_IMAGE_PIXELS:
        raise ValueError(f"收到的画面太大（{width}x{height}），没有用")
    frame = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    if frame is None or frame.shape != (height, width, 3):
        raise ValueError("收到的画面坏了")
    # 几处共用同一张，不能改
    frame.setflags(write=False)
    return frame


class RemoteCapture:
    """和 WindowGraphicsCapture 一样用：``grab`` 给最新一张，``closed`` 为真是场次没了。"""

    def __init__(self, settings: RemoteSettings, assist_id: str, fps: int = DEFAULT_FPS, view: dict[str, str] | None = None, ticket: str = "") -> None:
        """``ticket``：替谁要的画面，Foxran 按他的权限给；用户自己在网页上选的不带。"""
        self.assist_id = assist_id
        self._ticket = ticket
        self._settings = settings
        self._view = dict(view or {"mode": "screen"})
        self._fps = max(1, min(_MAX_FPS, int(fps)))
        self._client = FeedClient(settings)
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._stopping = threading.Event()
        self._ask = True  # 只有选来源、换范围和帧率时才为真，用一次就清
        self._frame: np.ndarray | None = None
        self._number = 0
        self._confirmed_at = 0.0
        self._arrived: deque[tuple[float, int]] = deque(maxlen=_MAX_FPS * 3)  # 什么时候收到、多少字节
        self._status = _STATE_TEXT["calling"]
        # 操作对方的一个窗口："" 没有，asking 等对方同意，ready 能操作
        self._control = ""
        self._target: dict[str, str] = {}
        self._control_problem = ""
        self._paused = ""
        self._recheck = False
        self._input: RemoteInputController | None = None
        self._thread = threading.Thread(target=self._run, name="capture-remote", daemon=True)
        self._thread.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def size(self) -> tuple[int, int] | None:
        with self._lock:
            return (self._frame.shape[1], self._frame.shape[0]) if self._frame is not None else None

    @property
    def received_fps(self) -> float:
        """最近两秒实际收到几张新画面。画面没变时对方不发，所以静止时会很低。"""
        with self._lock:
            since = time.monotonic() - 2.0
            return round(sum(at >= since for at, _size in self._arrived) / 2.0, 1)

    @property
    def received_kbps(self) -> int:
        """最近两秒平均每秒收到多少 KB 画面。帧率上不去时，用来分清是网络不够还是对方电脑慢。"""
        with self._lock:
            since = time.monotonic() - 2.0
            return round(sum(size for at, size in self._arrived if at >= since) / 2048)

    @property
    def view(self) -> dict[str, str]:
        with self._lock:
            return dict(self._view)

    @property
    def live(self) -> bool:
        with self._lock:
            return self._fresh()

    def _fresh(self) -> bool:
        return not self.closed and self._frame is not None and time.monotonic() - self._confirmed_at <= _STALE_SECONDS

    def change(self, *, fps: int | None = None, view: dict[str, str] | None = None, ticket: str = "") -> None:
        """换帧率或范围。场次已经没了就只记下，不重新要画面。"""
        with self._lock:
            fps = self._fps if fps is None else max(1, min(_MAX_FPS, int(fps)))
            view = self._view if view is None else dict(view)
            if (fps, view) == (self._fps, self._view):
                return
            if view != self._view:
                self._frame = None  # 换了范围，旧范围的图不能再给
            if view == self._view and self._ticket:
                self._fps = fps  # 替别人要的画面，票据这时可能过期了：只改自己取图的快慢
                return
            self._fps, self._view, self._ask = fps, view, not self.closed and not self._control
            self._ticket = ticket

    def grab(self, timeout: float = 1.0) -> np.ndarray:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._closed.is_set():
                    raise RuntimeError(f"远程画面停了：{self._status}")
                if self._fresh():
                    return self._frame
                had, status = self._frame is not None, self._status
            if time.monotonic() >= deadline:
                raise TimeoutError(f"远程画面{'过旧，没有用' if had else '还没来'}：{status}")
            time.sleep(0.005)

    # ---- 操作对方的窗口 ----

    def operate(self, window: str, title: str, game_id: str, ticket: str = "") -> None:
        """问对方同不同意操作这个窗口。马上返回；开不了就抛 FeedError。只在用户点了以后调用一次。"""
        client = FeedClient(self._settings)
        try:
            client.control(self.assist_id, window, title, ticket)
        finally:
            client.close()
        with self._lock:
            self._control, self._target = "asking", {"window": window, "game_id": game_id}
            self._control_problem, self._recheck = "", True
            self._view, self._ask, self._frame = {"mode": "window", "window": window}, False, None

    @property
    def control(self) -> dict[str, str]:
        with self._lock:
            state = "" if self._closed.is_set() else self._control
            return {**self._target, "state": state, "paused": self._paused if state else "", "problem": self._control_problem}

    @property
    def input(self) -> RemoteInputController | None:
        """对方同意以后才有。"""
        with self._lock:
            if self._control != "ready" or self._closed.is_set():
                return None
            if self._input is None:
                self._input = RemoteInputController(self, FeedClient(self._settings), FeedClient(self._settings))
            return self._input

    @property
    def paused(self) -> str:
        with self._lock:
            return self._paused

    def note_paused(self, why: str) -> None:
        with self._lock:
            self._paused = why

    @property
    def reconnecting(self) -> bool:
        """对方断线了，正等它连回来。能操作的状态还留着，连回来就能接着做。"""
        with self._lock:
            return self._control == "ready" and not self._closed.is_set() and self._frame is None

    def note_lost(self) -> None:
        """发动作时先知道了断线：手上的图不能再用。"""
        with self._lock:
            self._frame, self._recheck = None, bool(self._control)

    def recheck(self) -> None:
        """动作没做成，看看是不是已经不能操作了。"""
        with self._lock:
            self._recheck = bool(self._control)

    def require_operating(self) -> None:
        with self._lock:
            if self._control == "ready" and not self._closed.is_set():
                return
            why = self._status if self._closed.is_set() else self._control_problem or "对方还没同意操作"
        raise view_only.ViewOnlyError(why)

    def shown(self) -> tuple[int, tuple[int, int]]:
        """最近一张图的编号和（宽, 高），点的位置按它算。"""
        with self._lock:
            if not self._fresh():
                raise RuntimeError(f"看不到对方现在的画面，没有操作：{self._status}")
            return self._number, (self._frame.shape[1], self._frame.shape[0])

    def close(self, reason: str = "已经不看了") -> None:
        if self._input is not None:
            self._input.close()
        self._stopping.set()
        self._client.abort()
        self._end(reason, quiet=True)
        if self._thread is not threading.current_thread():
            self._thread.join(_STOP_JOIN_SECONDS)

    # ---- 后台线程 ----

    def _say(self, status: str) -> None:
        with self._lock:
            if not self._closed.is_set():
                self._status = status

    def _end(self, reason: str, *, quiet: bool = False) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._status, self._frame = reason, None
            self._closed.set()
        if not quiet:
            log_service.warn("CAPTURE", f"远程画面停了：{reason}。要接着看，重新选这个来源。")

    def _run(self) -> None:
        try:
            self._watch()
        except Exception as error:
            log_service.error("CAPTURE", f"取远程画面出错：{type(error).__name__}")
            self._end("取画面时出错了，看日志")
        finally:
            self._client.close()
        if self._stopping.is_set():
            client = FeedClient(self._settings)
            try:
                client.stop(self.assist_id)
            except FeedError:
                pass  # 没通知到也没关系，没人取画面它自己会停
            finally:
                client.close()

    def _watch(self) -> None:
        after = failures = 0
        gone_at: float | None = None
        seen_any = False
        while not self._stopping.is_set():
            began = time.monotonic()
            with self._lock:
                asking, self._ask = self._ask, False
                view, fps = {**self._view, "fps": self._fps, "max": _MAX_SIDE, "quality": _QUALITY}, self._fps
                ticket = self._ticket
            if asking:
                try:
                    self._say(_STATE_TEXT.get(self._client.start(self.assist_id, view, ticket), _STATE_TEXT["calling"]))
                except FeedError as error:
                    if self._stopping.is_set():
                        return
                    if 0 < error.status < 500:
                        self._end(str(error))
                        return
                    self._say(str(error))  # 不知道送到没有：不重发，接着取图，没开起来接口会说没有场次
            try:
                answer = self._client.frame(self.assist_id, after)
            except FeedError as error:
                if self._stopping.is_set():
                    return
                if error.status == 0 or error.status >= 500:
                    # 断网、接口没起来：接着取图，不重新要画面
                    self._say(str(error))
                    self._stopping.wait(_RETRY_SECONDS[min(failures, len(_RETRY_SECONDS) - 1)])
                    failures += 1
                    continue
                if error.status == 409 and error.state:
                    failures, gone_at = 0, None
                    with self._lock:
                        self._frame = None  # 对方断线或还没好，手上的图不是现在的
                        self._recheck = bool(self._control)
                    self._say(_STATE_TEXT.get(error.state, "") or str(error))
                    self._stopping.wait(_PENDING_SECONDS)
                    continue
                if error.status == 404 and seen_any:
                    gone_at = gone_at or time.monotonic()
                    with self._lock:
                        self._recheck = bool(self._control)  # 接上来的可能是另一场
                    if time.monotonic() - gone_at < _GONE_SECONDS:
                        self._stopping.wait(0.2)
                        continue
                self._end(self._why_gone(error))
                return
            failures, gone_at = 0, None
            if self._recheck and not self._still_operating():
                self._stopping.wait(_PENDING_SECONDS)
                continue
            number, content, paused = answer
            if number is not None:
                try:
                    frame = decode_frame(content)
                except ValueError as error:
                    after = number
                    self._say(str(error))
                    self._stopping.wait(_PENDING_SECONDS)
                    continue
                seen_any = True
                with self._lock:
                    if self._ask or self._recheck:  # 刚换了范围，这张可能还是旧范围的，重新拿
                        after = 0
                    else:
                        self._frame, self._number, after = frame, number, number
                        self._arrived.append((time.monotonic(), len(content)))
            elif self._frame is None:
                after = 0  # 手上的图已经不要了，画面没变也要重新拿一张
            with self._lock:
                self._confirmed_at = time.monotonic()
                self._paused = paused
                if not self._closed.is_set() and self._frame is not None:
                    self._status = _STATE_TEXT["ready"]
            self._stopping.wait(max(0.0, 1.0 / fps - (time.monotonic() - began)))

    def _still_operating(self) -> bool:
        """现在这场是不是我们要来操作的那场。返回假是还没准备好，这张图先不用。"""
        try:
            item = next((item for item in self._client.sources() if item["id"] == self.assist_id), {})
        except FeedError:
            return False
        live = item.get("live") if isinstance(item.get("live"), dict) else {}
        ours = live.get("purpose") == "program"
        with self._lock:
            if ours and live.get("state") != "ready":
                return False
            self._recheck = False
            if ours:
                began, self._control = self._control != "ready", "ready"
            else:
                began, self._control = False, ""
                self._control_problem = _line(item.get("error")) or "对方没有同意，或者已经停止了操作"
        if began:
            log_service.info("INPUT", "对方同意了，可以操作选好的窗口。")
        elif not ours:
            log_service.warn("INPUT", f"不能再操作对方的窗口：{self._control_problem}")
        return True

    def _why_gone(self, error: FeedError) -> str:
        """场次没了：问一下原因。只查列表，不重新要画面。"""
        if error.status != 404:
            return str(error)
        try:
            found = next((item for item in self._client.sources() if item["id"] == self.assist_id), None)
        except FeedError as failure:
            return str(failure)
        if found is None:
            return "这次协助已经结束，或者对方没连着"
        return _line(found.get("error")) or "对方没有同意，或者已经停止了"


def _line(value: Any, most: int = 200) -> str:
    return " ".join(value.split())[:most] if isinstance(value, str) else ""


def describe(item: dict[str, Any]) -> str:
    """列表里一项的现状，给人看。"""
    if item.get("online") is not True:
        return "对方不在线"
    live = item.get("live")
    state = live.get("state") if isinstance(live, dict) else ""
    if state == "ready":
        return "在线，正在传画面"
    if state in _STATE_TEXT:
        return _STATE_TEXT[state]
    if item.get("screen") == "never":
        return "在线，但对方不让看屏幕"
    if error := _line(item.get("error")):
        return f"在线，上次没看成：{error}"
    return "在线" if item.get("screen") == "always" else "在线，选了以后要等对方同意"


class RemoteDirectory:
    """现在有哪些远程来源。查得慢或连不上都不耽误本机的列表。"""

    def __init__(self, store: RemoteSettingsStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._error = ""
        self._good_until = 0.0
        self._round = 0
        self._pending: threading.Event | None = None
        self._wait_until = 0.0

    @property
    def error(self) -> str:
        with self._lock:
            return self._error

    def forget(self) -> None:
        """设置变了，之前查到的不算数。"""
        with self._lock:
            self._round += 1
            self._items, self._error, self._good_until, self._pending = [], "", 0.0, None

    def items(self, wait: float = _LIST_WAIT_SECONDS) -> list[dict[str, Any]]:
        settings = self.store.load()
        if not settings.enabled:
            return []
        with self._lock:
            if time.monotonic() < self._good_until:
                return list(self._items)
            pending = self._pending
            if pending is None:
                pending = self._pending = threading.Event()
                self._wait_until = time.monotonic() + wait
                args = (settings, self._round, pending)
                threading.Thread(target=self._refresh, args=args, name="remote-sources", daemon=True).start()
            left = self._wait_until - time.monotonic()
        pending.wait(max(0.0, left))
        with self._lock:
            return list(self._items)

    def _refresh(self, settings: RemoteSettings, asked: int, done: threading.Event) -> None:
        items: list[dict[str, Any]] = []
        error = ""
        client = FeedClient(settings)
        try:
            items = client.sources()
        except FeedError as failure:
            error = str(failure)
        except Exception as failure:
            error = f"查远程来源时出错：{type(failure).__name__}"
        finally:
            client.close()
        with self._lock:
            if asked == self._round:
                if error and error != self._error:
                    log_service.warn("CAPTURE", f"没查到远程来源：{error}")
                self._items, self._error, self._pending = items, error, None
                self._good_until = time.monotonic() + (_LIST_FAILED_SECONDS if error else _LIST_FRESH_SECONDS)
        done.set()


def try_connection(settings: RemoteSettings) -> dict[str, Any]:
    """「测试连接」：只查列表，不要画面。"""
    if not settings.token:
        return {"ok": False, "message": "还没填令牌"}
    client = FeedClient(settings)
    try:
        count = len(client.sources())
    except FeedError as error:
        return {"ok": False, "message": str(error)}
    finally:
        client.close()
    return {"ok": True, "message": f"连上了，现在有 {count} 个协助连着。" if count else "连上了，现在没有连着的协助。"}
