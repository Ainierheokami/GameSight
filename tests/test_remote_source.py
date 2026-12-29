"""远程画面来源：取图、断线、停了不自己重新要，以及选着它时哪里都不能操作本机。"""

from __future__ import annotations

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from gamesight import mcp_server
from gamesight.capture import remote
from gamesight.capture.remote import RemoteCapture, RemoteSettings, RemoteSettingsStore, check_base_url, decode_frame, try_connection
from gamesight.capture.sources import CaptureManager, CaptureSource
from gamesight.core import run_support, script_runner as runner_module, view_only
from gamesight.core.contracts import Rect
from gamesight.core.script_runner import ScriptRunner
from gamesight.input.sendinput import SendInputController
from gamesight.web import app as web_app
from gamesight.web.web_user import COOKIE, web_key

TOKEN = "test-token-123"
SOURCE = "remote:a1"
LOCAL = CaptureSource("window:7", "window", "本机游戏", Rect(0, 0, 100, 100), 7, "game.exe")


def _jpeg(width: int = 320, height: int = 180, color=(10, 120, 240)) -> bytes:
    ok, data = cv2.imencode(".jpg", np.full((height, width, 3), color, np.uint8))
    assert ok
    return data.tobytes()


class Feed:
    """假的 Foxran 本机接口。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.ready = True  # 一 start 就有画面
        self.session: str | None = None
        self.image, self.number = _jpeg(), 1
        self.start_refusal = ""
        self.error = ""
        self.hang = threading.Event()  # 设上以后取图不回话
        self.drop = 0  # 接下来几次取图直接断开连接
        self.purpose = "watch"
        self.paused = ""
        self.act_problem: dict | None = None  # 动作这样答复
        self.acts: list[dict] = []
        self.redirect = False
        self.list_delay = 0.0
        self.server: ThreadingHTTPServer | None = None
        self.port = 0
        self.up()

    def up(self) -> None:
        feed = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if feed.server is None:  # 已经「关掉」了，旧连接也不能再回话
                    self.close_connection = True
                    return
                feed.handle(self, self.path.rsplit("/", 1)[-1], body)

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.handle_error = lambda *_args: None  # 那头断开连接是常事
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def down(self) -> None:
        server, self.server = self.server, None
        if server is not None:
            server.shutdown()
            server.socket.close()

    def count(self, name: str) -> int:
        return sum(called == name for called, _body in self.calls)

    def handle(self, http, name: str, body: dict) -> None:
        self.calls.append((name, body))

        def answer(status: int, content: bytes = b"", **headers: str) -> None:
            http.send_response(status)
            for key, value in headers.items():
                http.send_header(key.replace("_", "-"), value)
            http.send_header("Content-Length", str(len(content)))
            http.end_headers()
            http.wfile.write(content)

        def say(status: int, value: dict) -> None:
            answer(status, json.dumps(value).encode())

        if self.redirect:
            return answer(302, Location="http://127.0.0.1:1/elsewhere")
        if http.headers.get("X-Feed-Token") != TOKEN:
            return say(401, {"detail": "令牌不对"})
        if name == "list":
            time.sleep(self.list_delay)
            live = {"state": self.session, "purpose": self.purpose} if self.session else None
            item = {"id": "a1", "name": "测试电脑", "online": True, "screen": "ask", "live": live, "error": self.error}
            return say(200, {"sources": [item]})
        if name == "start":
            if self.start_refusal:
                return say(409, {"detail": self.start_refusal})
            self.session, self.purpose = "ready" if self.ready else "asking", "watch"
            return say(202, {"state": self.session})
        if name == "windows":
            return say(200, {"screens": [{"id": "s1", "primary": True}], "windows": [{"id": "w1", "title": "记事本", "app": "notepad.exe"}, {"id": "0x9", "title": "游戏", "app": "Demo.exe"}]})
        if name == "control":
            self.session, self.purpose = "asking", "program"
            return say(202, {"state": "asking"})
        if name in {"act", "hold"}:
            if name == "act":
                self.acts.append(body)
            if self.session is None or self.purpose != "program":
                return say(409, {"detail": "现在没有在操作", "step": None, "paused": "", "sent": False})
            if self.act_problem is not None and body.get("steps", [{}])[0].get("do") not in {"release", "up"}:
                return say(409, self.act_problem)
            return say(200, {"ok": True})
        if name == "stop":
            self.session = None
            return say(200, {})
        if self.drop > 0:
            self.drop -= 1
            http.connection.shutdown(socket.SHUT_RDWR)
            http.close_connection = True
            return None
        if self.hang.is_set():
            time.sleep(1.5)
        if self.session is None:
            return say(404, {"detail": "没有场次"})
        if self.session != "ready":
            return say(409, {"detail": "还没好", "state": self.session})
        paused = {"X_Paused": self.paused} if self.paused else {}
        if body["after"] >= self.number:
            time.sleep(0.03)
            return answer(204, **paused)
        return answer(200, self.image, Content_Type="image/jpeg", X_Frame=str(self.number), X_Size="320,180", **paused)


def _until(check, seconds: float = 8.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "等太久了"
        time.sleep(0.01)


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setattr(remote, "_RETRY_SECONDS", (0.05,))
    monkeypatch.setattr(remote, "_PENDING_SECONDS", 0.03)
    monkeypatch.setattr(remote, "_GONE_SECONDS", 0.2)
    fake = Feed()
    yield fake
    fake.down()


def _settings(feed: Feed, **changes) -> RemoteSettings:
    return RemoteSettings(**{"enabled": True, "base_url": f"http://127.0.0.1:{feed.port}", "token": TOKEN, **changes})


@pytest.fixture
def capture(feed):
    made: list[RemoteCapture] = []

    def make(**options) -> RemoteCapture:
        made.append(RemoteCapture(_settings(feed), "a1", **options))
        return made[-1]

    yield make
    for item in made:
        item.close()


@pytest.fixture
def manager(feed, tmp_path, monkeypatch):
    monkeypatch.setattr("gamesight.capture.sources.discover_sources", lambda: [LOCAL])
    store = RemoteSettingsStore(tmp_path / "remote_source.json")
    store.save(_settings(feed))
    made = CaptureManager(store)
    yield made
    made.clear()


# ---- 取图 ----


def test_frames_are_shared_read_only_bgr_and_carry_the_chosen_view(feed, capture) -> None:
    cap = capture(fps=20, view={"mode": "window", "window": "w1"})
    frame = cap.grab(3)
    assert frame.shape == (180, 320, 3) and not frame.flags.writeable
    assert abs(int(frame[5, 5, 0]) - 10) < 6 and abs(int(frame[5, 5, 2]) - 240) < 6
    assert cap.size == (320, 180) and cap.live
    _until(lambda: cap.status == "正在看")
    start = next(body for name, body in feed.calls if name == "start")
    assert start == {"id": "a1", "view": {"mode": "window", "window": "w1", "fps": 20, "max": 1920, "quality": 80}}


def test_unchanged_picture_is_not_stale(feed, capture, monkeypatch) -> None:
    monkeypatch.setattr(remote, "_STALE_SECONDS", 0.5)
    cap = capture()
    first = cap.grab(3)
    time.sleep(1.0)  # 这段时间全是 204
    assert cap.grab(0.3) is first
    feed.image, feed.number = _jpeg(color=(200, 0, 0)), 2
    _until(lambda: cap.grab(1) is not first)


def test_stale_picture_is_refused(feed, capture, monkeypatch) -> None:
    monkeypatch.setattr(remote, "_STALE_SECONDS", 0.2)
    cap = capture()
    cap.grab(3)
    feed.hang.set()
    _until(lambda: not cap.live)
    with pytest.raises(TimeoutError, match="过旧"):
        cap.grab(0.05)


def test_waits_for_consent_then_shows(feed, capture) -> None:
    feed.ready = False
    cap = capture()
    _until(lambda: cap.status == "等对方同意")
    with pytest.raises(TimeoutError, match="等对方同意"):
        cap.grab(0.05)
    feed.session = "ready"
    cap.grab(3)
    assert feed.count("start") == 1


def test_network_trouble_reconnects_without_asking_again(feed, capture) -> None:
    cap = capture()
    cap.grab(3)
    feed.drop, feed.number, feed.image = 3, 2, _jpeg(64, 64)
    _until(lambda: cap.size == (64, 64))
    feed.down()
    _until(lambda: "连不上" in cap.status)
    assert not cap.closed
    feed.number, feed.image = 3, _jpeg(80, 40)
    feed.up()
    _until(lambda: cap.size == (80, 40))
    assert feed.count("start") == 1


def test_start_that_did_not_get_through_is_not_resent(feed, capture) -> None:
    feed.down()
    cap = capture()
    _until(lambda: "连不上" in cap.status)
    feed.up()
    _until(lambda: cap.closed)  # 场次没开起来，等人重新选
    assert feed.count("start") == 0


@pytest.mark.parametrize("was_watching", [True, False])
def test_gone_session_stops_and_never_starts_again(feed, capture, was_watching) -> None:
    feed.ready = was_watching
    cap = capture()
    if was_watching:
        cap.grab(3)
    else:
        _until(lambda: cap.status == "等对方同意")
    feed.session, feed.error = None, "对方拒绝了"
    _until(lambda: cap.closed)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="对方拒绝了"):
            cap.grab(0.05)
    cap.change(fps=5)
    time.sleep(0.2)
    assert feed.count("start") == 1


def test_start_refused_stops_with_the_reason(feed, capture) -> None:
    feed.start_refusal = "对方没有给看屏幕的权限"
    cap = capture()
    _until(lambda: cap.closed)
    with pytest.raises(RuntimeError, match="对方没有给看屏幕的权限"):
        cap.grab(1)
    time.sleep(0.2)
    assert feed.count("start") == 1


def test_redirect_and_wrong_token_are_not_followed_or_retried(feed, capture) -> None:
    feed.redirect = True
    cap = capture()
    _until(lambda: cap.closed)
    assert "跳转" in cap.status and len(feed.calls) == 1
    feed.redirect = False
    result = try_connection(_settings(feed, token="other-token"))
    assert result["ok"] is False and "令牌不对" in result["message"] and "other-token" not in result["message"]


def test_close_tells_the_feed_and_ends_the_thread(feed, capture) -> None:
    cap = capture()
    cap.grab(3)
    cap.close()
    assert cap.closed
    _until(lambda: not cap._thread.is_alive())
    assert feed.calls[-1] == ("stop", {"id": "a1"})


def test_odd_pictures_are_not_decoded(monkeypatch) -> None:
    picture = _jpeg()
    monkeypatch.setattr(cv2, "imdecode", lambda *_args: pytest.fail("不该解"))
    monkeypatch.setattr(remote, "_MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(ValueError, match="太大"):
        decode_frame(picture)
    with pytest.raises(ValueError):
        decode_frame(b"not a picture")


# ---- 设置 ----


@pytest.mark.parametrize(
    "value", ["http://127.0.0.1:2323", "http://localhost:80", "https://192.168.1.5", "http://[::1]:2323", "http://10.0.0.2:1/"]
)
def test_local_addresses_are_allowed(value) -> None:
    assert check_base_url(value) == value.rstrip("/")


@pytest.mark.parametrize(
    "value",
    [
        "", "ftp://127.0.0.1", "http://8.8.8.8", "http://feed.example.com", "http://169.254.169.254", "http://0.0.0.0",
        "http://127.0.0.1/path", "http://a:b@127.0.0.1", "http://127.0.0.1?x=1", "http://127.0.0.1:99999", "http://[::ffff:8.8.8.8]",
    ],
)
def test_other_addresses_are_refused(value) -> None:
    with pytest.raises(ValueError):
        check_base_url(value)


BROWSER = {"User-Agent": "Mozilla/5.0", "Cookie": f"other=1; {COOKIE}={web_key.cookie}"}  # 用口令进来过的浏览器


def _web(manager, monkeypatch, headers=BROWSER) -> TestClient:
    monkeypatch.setattr(web_app, "capture_manager", manager)
    monkeypatch.setattr(web_app, "remote_settings", manager._remote_settings)
    if headers is AGENT:  # 用户关掉了「必须说明是谁在用」，老规矩还在；没关的见 test_web_user.py
        manager._remote_settings.save(replace(manager._remote_settings.load(), identify=False))
    return TestClient(web_app.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000), headers=headers)


def test_token_is_kept_out_of_replies_and_logs(manager, feed, monkeypatch, tmp_path) -> None:
    said: list[str] = []
    for level in ("info", "warn", "error", "debug"):
        monkeypatch.setattr(remote.log_service, level, lambda *args, **_kw: said.append(str(args)))
    client = _web(manager, monkeypatch)
    url = "/api/settings/remote-source"
    replies = [
        client.get(url),
        client.post(url + "/test", json={}),
        client.put(url, json={"token": "bad token " + TOKEN}),
        client.put(url, json={"enabled": True}),
    ]
    assert replies[0].json()["remote"]["token_set"] is True and replies[0].json()["remote"]["agent_access"] is False
    assert replies[1].json()["ok"] is True
    assert replies[2].status_code == 422 and replies[3].status_code == 200
    assert client.put(url, json={"base_url": "http://feed.example.com"}).status_code == 422
    assert client.put(url, json={"token": ""}).status_code == 422  # 启用着不能没有令牌
    feed.down()
    manager._remote_directory.forget()
    manager.remote_sources()
    assert not any(TOKEN in reply.text for reply in replies)
    assert said and TOKEN not in "".join(said) and TOKEN not in repr(manager._remote_settings.load())
    assert json.loads((tmp_path / "remote_source.json").read_text(encoding="utf-8"))["token"] == TOKEN


def test_settings_live_in_the_ignored_config_folder() -> None:
    assert RemoteSettingsStore().path.parts[-3:] == ("config", "local", "remote_source.json")


# ---- 来源列表 ----


def test_disabled_sends_nothing(manager, feed) -> None:
    manager.save_remote_settings(_settings(feed, enabled=False))
    assert manager.all_sources() == [LOCAL]
    with pytest.raises(KeyError):
        manager.select(SOURCE)
    assert feed.calls == []


def test_remote_is_listed_with_its_state(manager, feed) -> None:
    local, item = manager.all_sources()
    assert local is LOCAL
    assert (item.id, item.kind, item.label, item.view_only) == (SOURCE, "remote", "远程：测试电脑", True)
    assert item.status == "在线，选了以后要等对方同意"
    manager.all_sources()
    assert feed.count("list") == 1  # 短时间内用上次的
    assert feed.count("start") == 0  # 只看列表不向对方要画面


def test_unreachable_feed_keeps_the_local_list(manager, feed) -> None:
    feed.down()
    assert manager.all_sources() == [LOCAL]
    assert "连不上" in manager.remote_info()["error"]


def test_slow_feed_does_not_hold_the_local_list(manager, feed) -> None:
    feed.list_delay = 1.5
    began = time.monotonic()
    assert manager.all_sources() == [LOCAL]
    assert manager.all_sources() == [LOCAL]
    assert time.monotonic() - began < 1.2
    _until(lambda: len(manager.all_sources()) == 2)


def test_selecting_again_reuses_the_connection(manager, feed) -> None:
    manager.select(SOURCE)
    manager.grab(3)
    capture = manager._remote_capture
    manager.select(SOURCE)
    assert manager._remote_capture is capture and feed.count("start") == 1
    manager.configure(5)
    manager.select(SOURCE, {"mode": "window", "window": "w1"})
    _until(lambda: any(
        name == "start" and body["view"].get("window") == "w1" and body["view"]["fps"] == 5 for name, body in list(feed.calls)
    ))
    assert manager._remote_capture is capture
    manager.clear()
    assert capture.closed and manager.selected is None


def test_only_choosing_again_asks_again(manager, feed) -> None:
    manager.select(SOURCE)
    manager.grab(3)
    feed.session = None
    _until(lambda: manager._remote_capture.closed)
    for _ in range(3):
        assert manager.latest_frame(0.05) is None
    assert feed.count("start") == 1
    assert manager.selected_json()["stopped"] is True
    manager.select(SOURCE)
    manager.grab(3)
    assert feed.count("start") == 2


# ---- 只能看 ----


@pytest.fixture
def desktop(monkeypatch):
    """本机的键鼠和进程：碰到就记下来。"""
    touched: list[str] = []
    names = ("move_to", "move_relative", "mouse_down", "mouse_up", "key_down", "key_up", "scroll", "type_text")
    controller = SimpleNamespace(**{name: (lambda *_a, _name=name, **_k: touched.append(_name)) for name in names})
    monkeypatch.setattr(ScriptRunner, "_get_controller", lambda self: controller)
    monkeypatch.setattr(runner_module.subprocess, "Popen", lambda *_a, **_k: touched.append("Popen"))
    monkeypatch.setattr(runner_module.subprocess, "run", lambda *_a, **_k: touched.append("run"))
    return touched


@pytest.fixture
def watching(manager):
    manager.select(SOURCE)
    manager.grab(3)
    return manager


@pytest.mark.parametrize("kind", sorted(mcp_server._KNOWN_STEP_KINDS))
def test_every_known_step_is_sorted(kind) -> None:
    """新加的步骤没人分类就会被拒绝；这里列出现在放行的。"""
    allowed = {
        "sleep", "capture_and_verify", "report", "if_text", "if_not_text", "if_template", "if_not_template", "while_template",
        "while_not_template", "run_script", "loop", "if_stamina_batch", "ensure_screen", "wait_ocr",
    }
    if kind in allowed:
        view_only.check_step(kind, {})
    else:
        with pytest.raises(view_only.ViewOnlyError, match="远程画面只能看，还不能操作"):
            view_only.check_step(kind, {})
    if kind in {"find_text", "find_template", "find_any"}:
        view_only.check_step(kind, {"action": "none"})


@pytest.mark.parametrize(
    "step",
    [
        "click(x=1, y=2)", "press_scan_codes(scan_code=Esc)", "find_text(text=领取)", "foreground_window",
        "kill_process(process_name=game.exe)", "bind_capture(process_name=game.exe)", "attach_hud", "walk_to_glow", "made_up_step(a=1)",
    ],
)
def test_steps_that_act_are_refused(watching, desktop, step) -> None:
    with pytest.raises(PermissionError, match="远程画面只能看，还不能操作"):
        ScriptRunner(capture_manager=watching).run_single_step(step)
    assert desktop == [] and watching.selected.id == SOURCE


def test_watching_steps_work(watching, desktop) -> None:
    runner = ScriptRunner(capture_manager=watching)
    for step in ("sleep(seconds=0.01)", "capture_and_verify"):
        assert runner.run_single_step(step)
    frame, hwnd, _origin = runner._latest_match_frame()
    assert frame.shape == (180, 320, 3) and not hwnd
    assert desktop == []


def test_failure_policy_does_not_hide_the_refusal(watching, desktop) -> None:
    runner = ScriptRunner(capture_manager=watching)
    script = SimpleNamespace(id="s", name="s", game_id="", steps=("click(x=1, y=2, on_failure=skip)", "sleep(seconds=0.01)"), params=())
    assert runner.run_script(script) is False
    status = runner.get_status()
    assert status.failed_step_index == 1 and "远程画面只能看" in status.error_message
    assert desktop == [] and runner._watch_only_run is False


def test_lost_picture_fails_with_the_reason_and_stays_remote(watching, feed, desktop, monkeypatch) -> None:
    runner = ScriptRunner(capture_manager=watching)
    monkeypatch.setattr(watching, "select", lambda *_a: pytest.fail("不该改绑来源"))
    feed.session, feed.error = None, "对方点了停止"
    _until(lambda: watching._remote_capture.closed)
    with pytest.raises(RuntimeError, match="对方点了停止"):
        runner._latest_match_frame()
    assert feed.count("start") == 1


def test_low_level_doors_are_shut(watching, tmp_path) -> None:
    controller = object.__new__(SendInputController)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"")
    runner = ScriptRunner(capture_manager=watching)
    for act in (
        lambda: controller.key_down(1),
        lambda: controller.type_text("a"),
        lambda: controller.move_to(1, 1),
        lambda: controller.move_relative(3, 3),
        lambda: controller.mouse_down("left"),
        lambda: controller.scroll(0, 1),
        lambda: runner_module._bring_to_foreground(7),
        lambda: runner_module.launch_executable(exe),
        lambda: runner_module.terminate_process_by_name("game.exe"),
        lambda: runner._place_input_window(7),
        lambda: runner.close_game(SimpleNamespace(id="g", name="g", process_name="game.exe")),
        lambda: runner.input_session("tap", "点一下").__enter__(),
    ):
        with pytest.raises(view_only.ViewOnlyError):
            act()
    watching.clear()
    assert not view_only.is_remote(watching.selected)


def test_run_started_on_remote_cannot_turn_to_this_computer(watching, desktop) -> None:
    runner = ScriptRunner(capture_manager=watching)
    runner._watch_only_run = True
    watching.clear()
    with pytest.raises(view_only.ViewOnlyError):
        with runner.input_session("tap"):
            pass
    with pytest.raises(RuntimeError, match="不再是远程画面"):
        runner._latest_match_frame()


def test_assist_action_is_refused(watching, desktop, monkeypatch) -> None:
    runner = ScriptRunner(capture_manager=watching)
    monkeypatch.setattr(runner, "_look_for_assist", lambda *_a: None)
    monkeypatch.setattr(run_support, "_SETTLE_SECONDS", 0)
    session = SimpleNamespace(id="x", actions_left=1, seen_text=[], forbidden="")
    result = runner._perform_assist(session, SimpleNamespace(action="click", params={"x": 1, "y": 1}, note=""), None)
    assert result["ok"] is False and "远程画面只能看" in result["error"]
    assert not {"move_to", "mouse_down", "key_down"} & set(desktop)


def test_error_picture_is_not_kept(watching) -> None:
    assert runner_module._capture_error_snapshot(watching) is None


@pytest.fixture
def client(watching, monkeypatch):
    return _web(watching, monkeypatch)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/api/macro/play", {}),
        ("POST", "/api/games/g/launch", {}),
        ("POST", "/api/games/g/terminate", {}),
        ("POST", "/api/games/g/goto", {"screen": "world"}),
        ("POST", "/api/games/g/stamina/run-now", {}),
        ("POST", "/api/windows/move-to-monitor", {"hwnd": 7}),
        ("POST", "/api/vdd/displays", {}),
        ("DELETE", "/api/vdd/displays/0", None),
        ("POST", "/api/vdd/install", {}),
        ("POST", "/api/vdd/restart-driver", {}),
        ("POST", "/api/shelter/show", {}),
        ("POST", "/api/shelter/retry", {}),
        ("POST", "/api/overlay/attach/remote:a1", {}),
    ],
)
def test_web_doors_are_shut(client, method, path, body) -> None:
    reply = client.request(method, path, json=body)
    assert reply.status_code == 409, reply.text
    assert "远程画面只能看，还不能操作" in reply.json()["detail"]


def test_scheduled_stamina_is_refused(client) -> None:
    ok, problem = web_app._trigger_stamina_execution(web_app.stamina_manager.get("g"))[:2]
    assert ok is False and "远程画面只能看" in problem


def test_web_shows_the_remote_picture(client) -> None:
    listed = client.get("/api/capture/sources").json()
    assert [item["id"] for item in listed["sources"]] == ["window:7", SOURCE] and listed["remote"] == {"enabled": True, "error": ""}
    selected = client.get("/api/capture/status").json()["selected"]
    assert selected["view_only"] and selected["live"] and selected["bounds"]["width"] == 320 and "只能看" in selected["note"]
    for path in ("/api/capture/preview?width=320", "/api/capture/frame"):
        reply = client.get(path)
        assert reply.status_code == 200
        assert cv2.imdecode(np.frombuffer(reply.content, np.uint8), 1).shape == (180, 320, 3)
    assert client.get("/api/capture/remote/windows").json()["windows"][0]["title"] == "记事本"
    assert client.post(f"/api/capture/source/{SOURCE}", json={"view": {"mode": "window"}}).status_code == 422
    reply = client.post(f"/api/capture/source/{SOURCE}", json={"view": {"mode": "window", "window": "w1"}})
    assert reply.json()["selected"]["view"] == {"mode": "window", "window": "w1"}


def test_source_cannot_change_while_something_runs(client, watching, monkeypatch) -> None:
    monkeypatch.setattr(web_app.script_runner, "get_status", lambda: SimpleNamespace(is_running=True))
    for path in ("/api/capture/source/window:7", "/api/capture/stop"):
        assert client.post(path).status_code == 409
    assert watching.selected.id == SOURCE


# ---- agent：默认不给看 ----


@pytest.fixture
def agent(manager, monkeypatch):
    """WebUI 没开，画面在 MCP 自己的进程里。"""
    monkeypatch.setattr(mcp_server, "capture_manager", manager)
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "local")
    return manager


@pytest.fixture
def trusted(agent, feed):
    agent.save_remote_settings(_settings(feed, agent_access=True))
    return agent


def test_agent_is_not_told_about_remote_sources(agent, feed) -> None:
    assert not [item for item in mcp_server.list_capture_sources()["sources"] if item["kind"] == "remote"]
    with pytest.raises(PermissionError, match="没有允许 agent"):
        mcp_server.auto_bind_capture(source_id=SOURCE)
    assert feed.calls == []


def test_agent_loses_the_picture_when_access_is_turned_off(trusted, feed) -> None:
    mcp_server.auto_bind_capture(source_id=SOURCE)
    trusted.grab(3)
    RemoteSettingsStore(trusted._remote_settings.path).save(_settings(feed))  # 另一个进程里关掉的
    for act in (
        mcp_server.capture_snapshot,
        lambda: mcp_server.probe_step("wait_ocr(text=a)"),
        lambda: mcp_server.start_run("any"),
        lambda: mcp_server.assist_act("r", "a", "wait"),
        lambda: mcp_server.assist_finish("r", "a", "abort"),
    ):
        with pytest.raises(PermissionError, match="没有允许 agent"):
            act()


AGENT = {"User-Agent": "Python-urllib/3.12"}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/capture/frame"),
        ("GET", "/api/capture/preview"),
        ("GET", "/api/capture/remote/windows"),
        ("POST", "/api/vision/test-template"),
        ("POST", "/api/scripts/step/run"),
        ("POST", "/api/scripts/s/run"),
        ("POST", "/api/tasks/t/run"),
        ("POST", "/api/games/g/characters/identify"),
        ("POST", "/api/games/g/stamina/calibrate"),
        ("POST", "/api/execution/assist/a/act"),
        ("POST", "/api/execution/assist/a/finish"),
        ("GET", "/api/execution/assist/a/screenshot"),
        ("GET", "/api/logs"),
        ("GET", "/api/runs"),
        ("GET", "/api/runs/r1"),
        ("PUT", "/api/settings/remote-source"),
        ("POST", "/api/capture/source/remote%3Aa1"),
    ],
)
def test_web_service_refuses_the_agent_while_watching(watching, monkeypatch, method, path) -> None:
    client = _web(watching, monkeypatch, AGENT)
    reply = client.request(method, path, json={} if method != "GET" else None)
    assert reply.status_code == 403 and "没有允许 agent" in reply.json()["detail"], reply.text


def test_web_service_hides_the_remote_from_the_agent(watching, monkeypatch) -> None:
    client = _web(watching, monkeypatch, AGENT)
    assert [item["id"] for item in client.get("/api/capture/sources").json()["sources"]] == ["window:7"]
    status = client.get("/api/capture/status").json()
    assert status["selected"] is None and status["remote_hidden"] is True and "测试电脑" not in json.dumps(status, ensure_ascii=False)
    execution = client.get("/api/execution/status").json()["status"]
    assert "is_running" in execution and not {"assist", "stuck_at", "error_message", "error_screenshot"} & set(execution)
    assert client.post("/api/execution/stop").status_code == 200


def test_agent_cannot_ask_for_a_remote_or_change_the_setting(manager, feed, monkeypatch) -> None:
    client = _web(manager, monkeypatch, AGENT)  # 没选着远程来源时也一样
    assert client.post(f"/api/capture/source/{SOURCE}", json={}).status_code == 403
    assert client.put("/api/settings/remote-source", json={"agent_access": True}).status_code == 403
    assert manager.selected is None and feed.count("start") == 0
    assert client.get("/api/logs?limit=1").status_code == 200  # 平常不受影响


def test_allowed_agent_gets_through_the_web_service(watching, feed, monkeypatch) -> None:
    capture = watching._remote_capture
    watching.save_remote_settings(_settings(feed, agent_access=True))
    assert watching._remote_capture is capture  # 只改这一项不打断正在看的
    client = _web(watching, monkeypatch, AGENT)
    assert client.get("/api/capture/frame").status_code == 200
    assert client.get("/api/capture/status").json()["selected"]["id"] == SOURCE


def test_allowed_agent_can_find_and_watch(trusted) -> None:
    [listed] = [item for item in mcp_server.list_capture_sources()["sources"] if item["kind"] == "remote"]
    assert listed["view_only"] is True
    result = mcp_server.auto_bind_capture(source_id=SOURCE)
    assert result["view_only"] is True and "只能看" in result["note"]
    trusted.grab(3)
    assert mcp_server.get_capture_status()["selected"]["id"] == SOURCE
    with pytest.raises(ValueError):
        mcp_server.auto_bind_capture(source_id="window:7")


def test_agent_snapshot_stays_in_memory(trusted, monkeypatch) -> None:
    mcp_server.auto_bind_capture(source_id=SOURCE)
    trusted.grab(3)
    monkeypatch.setattr(mcp_server.mcp_artifacts, "save_run_artifacts", lambda *_a, **_k: pytest.fail("不该存盘"))
    shot = mcp_server.capture_snapshot()
    assert shot["view_jpeg"] and "screenshot_url" not in shot
    with pytest.raises(RuntimeError, match="不能从上面裁模板"):
        mcp_server.capture_crop_asset("g", 0, 0, 20, 20, "x")


def test_agent_cannot_click_here_with_numbers_from_the_remote_picture(agent, monkeypatch) -> None:
    item = SimpleNamespace(object_id=1, x=1, y=1, width=5, height=5, center_x=3, center_y=3, text="", kind="icon", json=dict)
    session = {"frame": np.zeros((20, 20, 3), np.uint8), "objects": {1: item}, "selected": {"kind": "remote"}}
    monkeypatch.setattr(mcp_server, "_PICKER_SESSIONS", {"latest": session})
    monkeypatch.setattr(mcp_server, "probe_step", lambda *_a, **_k: pytest.fail("不该点"))
    with pytest.raises(view_only.ViewOnlyError):
        mcp_server.pick_ui_object(object_id=1, action="click")
