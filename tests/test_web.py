import json
import os
from types import SimpleNamespace

from fastapi.testclient import TestClient
import cv2
import numpy as np

from gamesight.mcp_follow import RUNNING_BUILD
from gamesight.osd import OsdRegistry
from gamesight.input.macro_runtime import MacroRuntime
from gamesight.profiles import GameProfile, ProfileRegistry
from gamesight.storage import AppPaths
from gamesight.web import app as web_app
from gamesight.web.app import app
from gamesight.web.web_user import web_key

client = TestClient(app, base_url="http://127.0.0.1:8787")


def test_health_endpoint_reports_current_version() -> None:
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "version": "0.1.0", "build": RUNNING_BUILD}


def test_favicon_is_served_for_the_built_webui() -> None:
    response = client.get("/favicon.svg")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")


def test_dashboard_and_profile_endpoints_seed_the_acceptance_task(tmp_path) -> None:
    original = web_app.profile_registry
    web_app.profile_registry = ProfileRegistry(tmp_path / "local.games.json", tmp_path / "local.tasks.json", tmp_path / "local.scripts.json")
    try:
        assert client.get("/").status_code == 200
        assert "root" in client.get("/").text
        assert client.get("/api/games").json()["games"][0]["id"] == "test"
        assert client.get("/api/scripts").json()["scripts"][0]["id"] == "browser-baidu-script"
        assert client.get("/api/tasks").json()["tasks"][0]["id"] == "browser-baidu"
        assert client.get("/api/tasks").json()["tasks"][0]["scripts"] == ["browser-baidu-script"]
    finally:
        web_app.profile_registry = original


def test_profile_endpoints_save_user_configuration(tmp_path) -> None:
    original = web_app.profile_registry
    web_app.profile_registry = ProfileRegistry(tmp_path / "local.games.json", tmp_path / "local.tasks.json", tmp_path / "local.scripts.json")
    try:
        client.get("/api/games")
        game = client.put("/api/games", json={"id": "demo", "name": "Demo Game", "process_name": "demo.exe", "assets_dir": "games/demo/assets"})
        script = client.put("/api/scripts", json={"id": "login-flow", "game_id": "demo", "name": "Login Flow", "description": "demo script", "enabled": True, "steps": ["launch_process", "click"]})
        task = client.put("/api/tasks", json={"id": "daily", "game_id": "demo", "name": "Daily run", "description": "demo", "enabled": True, "scripts": ["login-flow"]})
        assert game.status_code == 200
        assert script.status_code == 200
        assert script.json()["script"]["id"] == "login-flow"
        assert task.status_code == 200
        assert task.json()["task"]["game_id"] == "demo"
        assert task.json()["task"]["scripts"] == ["login-flow"]

        assert client.delete("/api/scripts/login-flow").status_code == 200
        assert client.delete("/api/tasks/daily").status_code == 200
    finally:
        web_app.profile_registry = original


def test_asset_library_lists_serves_uploads_and_deletes_game_images(tmp_path) -> None:
    original = web_app.profile_registry
    paths = AppPaths.for_project(tmp_path)
    assets_dir = paths.assets_dir("demo") / "files"
    web_app.profile_registry = ProfileRegistry(paths=paths)
    try:
        game = client.put(
            "/api/games",
            json={"id": "demo", "name": "Demo Game"},
        )
        assert game.status_code == 200

        assets_dir.mkdir(parents=True)
        (assets_dir / "button.PNG").write_bytes(b"first-image")
        (assets_dir / "notes.txt").write_text("not an image", encoding="utf-8")

        listed = client.get("/api/games/demo/assets")
        assert listed.status_code == 200
        assert listed.json()["assets"] == [
            {
                "id": "button",
                "name": "button",
                "path": "asset://button",
                "relative_path": "files/button.PNG",
                "url": "/api/games/demo/assets/files/button.PNG",
                "category": "ui",
            }
        ]
        assert client.get("/api/games/demo/assets/files/button.PNG").content == b"first-image"

        uploaded = client.post(
            "/api/games/demo/assets",
            files={"file": ("target.webp", b"second-image", "image/webp")},
        )
        assert uploaded.status_code == 200
        assert uploaded.json()["asset"]["path"] == "asset://target"
        assert uploaded.json()["asset"]["relative_path"] == "files/target.webp"

        assert client.delete("/api/games/demo/assets/files/button.PNG").status_code == 200
        assert not (assets_dir / "button.PNG").exists()
        assert client.get("/api/games/demo/assets/../local.games.json").status_code == 404
    finally:
        web_app.profile_registry = original


def test_osd_targets_are_explicitly_saved_to_local_registry(tmp_path) -> None:
    original = web_app.osd_registry
    web_app.osd_registry = OsdRegistry(tmp_path / "local.osd.json")
    try:
        response = client.put("/api/osd/targets", json={"process_name": "msedge.exe", "backend": "d3d11", "enabled": False, "label": "Browser"})
        assert response.status_code == 200
        assert client.get("/api/osd/targets").json()["targets"][0]["process_name"] == "msedge.exe"
    finally:
        web_app.osd_registry = original


def test_stop_capture_releases_the_selected_capture_session() -> None:
    class CaptureManagerStub:
        cleared = False

        def clear(self) -> None:
            self.cleared = True

    original = web_app.capture_manager
    capture_manager = CaptureManagerStub()
    web_app.capture_manager = capture_manager
    try:
        response = client.post("/api/capture/stop")

        assert response.status_code == 200
        assert response.json() == {"stopped": True}
        assert capture_manager.cleared
    finally:
        web_app.capture_manager = original


def test_preview_encoder_downscales_bgr_frames_without_changing_aspect_ratio() -> None:
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame[:, :, 2] = 255

    encoded = web_app._encode_preview_jpeg(frame)
    decoded = cv2.imdecode(np.frombuffer(encoded, dtype=np.uint8), cv2.IMREAD_COLOR)

    assert decoded.shape == (360, 640, 3)
    assert decoded[0, 0, 2] > 240


def test_macro_status_endpoint_exposes_hotkeys() -> None:
    response = client.get("/api/macro/status")

    assert response.status_code == 200
    assert response.json()["hotkeys"] == {"record": "F8", "play": "F9", "stop": "F10"}


def test_macro_steps_endpoint_exports_the_latest_recording() -> None:
    original = web_app.macro_runtime
    runtime = MacroRuntime(controller_factory=lambda: None, install_input_hooks=False)
    web_app.macro_runtime = runtime
    try:
        runtime.start_recording()
        runtime.record_event("move", (320, 240), force=True)
        runtime.record_event("scroll", (0, -1))
        runtime.stop_recording()

        response = client.get("/api/macro/steps")

        assert response.status_code == 200
        assert response.json() == {
            "revision": 1,
            "steps": [
                "input_move(x=320, y=240)",
                "input_scroll(dx=0, dy=-1)",
            ],
        }
    finally:
        web_app.macro_runtime = original


def test_run_script_and_run_task_endpoints(monkeypatch, tmp_path) -> None:
    original = web_app.profile_registry
    registry = ProfileRegistry(tmp_path / "local.games.json", tmp_path / "local.tasks.json", tmp_path / "local.scripts.json")
    registry.ensure_defaults()
    web_app.profile_registry = registry

    dispatched: list[tuple[str, str]] = []
    monkeypatch.setattr(web_app.script_runner, "run_script", lambda script, **_k: dispatched.append(("script", script.id)) or True)
    monkeypatch.setattr(web_app.script_runner, "run_task", lambda task, *_a, **_k: dispatched.append(("task", task.id)) or True)

    try:
        script_res = client.post("/api/scripts/browser-baidu-script/run")
        assert script_res.status_code == 200
        assert script_res.json()["success"] is True
        assert script_res.json()["step_count"] == 5

        task_res = client.post("/api/tasks/browser-baidu/run")
        assert task_res.status_code == 200
        assert task_res.json()["success"] is True
        assert task_res.json()["script_count"] == 1

        assert client.post("/api/scripts/nonexistent/run").status_code == 404
        assert client.post("/api/tasks/nonexistent/run").status_code == 404
    finally:
        web_app.profile_registry = original


def test_logs_endpoints() -> None:
    clear_res = client.post("/api/logs/clear")
    assert clear_res.status_code == 200
    assert clear_res.json() == {"cleared": True}

    logs_res = client.get("/api/logs")
    assert logs_res.status_code == 200
    assert len(logs_res.json()["logs"]) >= 1
def test_single_step_endpoint() -> None:
    res = client.post("/api/scripts/step/run", json={"step_expr": "sleep(seconds=0.01)", "snap_back": True})
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert "sleep" in data["step_expr"]


def test_snap_back_and_monitors_endpoints() -> None:
    on_res = client.post("/api/execution/snap-back", json={"enabled": True})
    assert on_res.status_code == 200
    assert on_res.json()["snap_back"] is True
    assert on_res.json()["status"]["snap_back"] is True

    off_res = client.post("/api/execution/snap-back", json={"enabled": False})
    assert off_res.status_code == 200
    assert off_res.json()["snap_back"] is False

    vd_res = client.post("/api/execution/virtual-display", json={"enabled": True})
    assert vd_res.status_code == 200
    assert vd_res.json()["virtual_display"] is True
    assert vd_res.json()["status"]["virtual_display"] is True
    client.post("/api/execution/virtual-display", json={"enabled": False})

    mon_res = client.get("/api/monitors")
    assert mon_res.status_code == 200
    assert "monitors" in mon_res.json()


def test_vdd_status_and_install_endpoints(monkeypatch) -> None:
    from gamesight import vdd

    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: [])
    res = client.get("/api/vdd/status")
    assert res.status_code == 200
    assert res.json()["installed"] is False

    monkeypatch.setattr(vdd.parsec_vdd_manager, "install", lambda: {"installed": True, "already_installed": False})
    install_res = client.post("/api/vdd/install")
    assert install_res.status_code == 200
    assert install_res.json()["installed"] is True


def test_open_browser_when_ready_waits_for_health_check(monkeypatch) -> None:
    import time
    import urllib.request
    import webbrowser

    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)

    # 未设置 GAMESIGHT_OPEN_BROWSER 时不弹浏览器
    monkeypatch.delenv("GAMESIGHT_OPEN_BROWSER", raising=False)
    web_app._open_browser_when_ready("http://127.0.0.1:8787", timeout_seconds=1.0)
    time.sleep(0.05)
    assert opened == []

    # 设置后轮询 /api/health，前两次失败，第三次返回 200 才打开浏览器
    attempts = {"count": 0}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeOpener:
        def open(self, _req, timeout=None):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise OSError("not ready")
            return FakeResponse()

    monkeypatch.setenv("GAMESIGHT_OPEN_BROWSER", "1")
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: FakeOpener())
    web_app._open_browser_when_ready("http://127.0.0.1:8787", timeout_seconds=2.0)

    deadline = time.monotonic() + 2.0
    while not opened and time.monotonic() < deadline:
        time.sleep(0.05)
    entry, _, code = opened[0].partition("?key=")
    assert entry == "http://127.0.0.1:8787/api/enter" and code != web_key.key
    assert web_key.opens(code) and not web_key.opens(code)  # 只能用一次
    assert attempts["count"] == 3


def test_move_to_monitor_registers_and_tears_down_stale_capture(monkeypatch) -> None:
    from gamesight import vdd, windowing
    from gamesight.capture.sources import CaptureSource
    from gamesight.core.contracts import Rect

    manager = vdd.parsec_vdd_manager
    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: [r"\\?\fake-vdd"])
    monkeypatch.setattr(vdd, "_open_vdd_handle", lambda _path: 999)
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _handle: None)
    monkeypatch.setattr(vdd, "_vdd_ioctl", lambda *_args: 0)
    monkeypatch.setattr(manager, "_ensure_heartbeat", lambda: None)
    monkeypatch.setattr(manager, "_ensure_watchdog", lambda: None)
    monkeypatch.setattr(vdd, "_release_cursor_on_teardown", lambda: None)
    monkeypatch.setattr(vdd, "set_display_mode", lambda *_args: True)

    monitor_seq = iter([
        [windowing.MonitorInfo(0, 0, 0, 1920, 1080, True, r"\\.\DISPLAY1", "Primary")],
        [
            windowing.MonitorInfo(0, 0, 0, 1920, 1080, True, r"\\.\DISPLAY1", "Primary"),
            windowing.MonitorInfo(1, 1920, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
        ],
        [windowing.MonitorInfo(0, 0, 0, 1920, 1080, True, r"\\.\DISPLAY1", "Primary")],
    ])
    monkeypatch.setattr(vdd, "list_monitors", lambda: next(monitor_seq, []))

    alive = {"hwnd": True, "pid": True}
    monkeypatch.setattr(vdd, "_get_window_pid", lambda _hwnd: 8888)
    monkeypatch.setattr(vdd, "_is_window_alive", lambda _hwnd: alive["hwnd"])
    monkeypatch.setattr(vdd, "_is_process_alive", lambda _pid: alive["pid"])

    monkeypatch.setattr(
        windowing,
        "move_window_to_monitor",
        lambda hwnd, **_kwargs: {
            "moved": True,
            "hwnd": hwnd,
            "monitor": {
                "index": 1,
                "device_name": r"\\.\DISPLAY16",
                "adapter_name": "Parsec Virtual Display Adapter",
            },
        },
    )

    monkeypatch.setattr(
        web_app.capture_manager,
        "_selected",
        CaptureSource("window:5555", "window", "Chrome", Rect(0, 0, 1280, 720), hwnd=5555, process_name="chrome.exe"),
    )
    with web_app.script_runner._lock:
        web_app.script_runner._current_status.captured_hwnd = 5555
        web_app.script_runner._current_status.captured_process = "chrome.exe"

    try:
        manager.add_display("1920x1080", settle_seconds=0.0, auto_install=False)
        assert client.post("/api/windows/move-to-monitor", json={"hwnd": 5555}).status_code == 403
        monkeypatch.setattr(web_app, "programs", SimpleNamespace(owns_hwnd=lambda hwnd: hwnd == 5555))
        move_res = client.post("/api/windows/move-to-monitor", json={"hwnd": 5555})
        assert move_res.status_code == 200
        assert len(manager.status()["managed_windows"]) == 1

        alive["pid"] = False
        reconciled = manager.reconcile_managed_windows()
        assert reconciled["auto_removed"] is True
        assert web_app.capture_manager.selected is None
        with web_app.script_runner._lock:
            assert web_app.script_runner._current_status.captured_hwnd is None
            assert web_app.script_runner._current_status.captured_process == ""
    finally:
        manager.close()
        web_app.capture_manager.clear()


def test_capture_status_auto_clears_dead_window_and_clear_resets_selected_first(monkeypatch) -> None:
    import ctypes
    from types import SimpleNamespace
    from gamesight.capture.sources import CaptureSource
    from gamesight.core.contracts import Rect

    monkeypatch.setattr(web_app.capture_manager, "_selected", CaptureSource("window:1234", "window", "Dead", Rect(0, 0, 100, 100), hwnd=1234))

    class DeadUser32:
        def IsWindow(self, _hwnd):
            return 0

    monkeypatch.setattr(web_app.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=DeadUser32()))

    # 即使 close() 抛出异常，selected 也已被提前清空
    monkeypatch.setattr(web_app.capture_manager, "close", lambda: None)
    res = client.get("/api/capture/status")
    assert res.status_code == 200
    assert res.json()["selected"] is None
    assert web_app.capture_manager.selected is None


def test_upsert_game_persists_virtual_display(tmp_path) -> None:
    from gamesight.storage import app_paths as real_paths

    del real_paths
    original = web_app.profile_registry
    registry = ProfileRegistry(tmp_path / "games.json", tmp_path / "tasks.json", tmp_path / "scripts.json")
    registry.ensure_defaults()
    web_app.profile_registry = registry
    try:
        save_res = client.put(
            "/api/games",
            json={"id": "starrail", "name": "星铁", "process_name": "starrail.exe", "virtual_display": True},
        )
        assert save_res.status_code == 200
        assert save_res.json()["game"]["virtual_display"] is True
        fetched = next(g for g in client.get("/api/games").json()["games"] if g["id"] == "starrail")
        assert fetched["virtual_display"] is True
    finally:
        web_app.profile_registry = original


def test_list_game_processes_and_terminate(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    import psutil
    from gamesight.capture.sources import CaptureSource
    from gamesight.core.contracts import Rect
    from gamesight.profiles import GameProfile
    from gamesight.core import script_runner as sr_mod
    from gamesight import vdd as vdd_mod

    original = web_app.profile_registry
    registry = ProfileRegistry(tmp_path / "games.json", tmp_path / "tasks.json", tmp_path / "scripts.json")
    registry.ensure_defaults()
    registry.upsert_game(GameProfile("starrail", "星铁", process_name="starrail.exe", virtual_display=True, launcher_process="Launcher.exe"))
    web_app.profile_registry = registry

    fake_source = CaptureSource("window:555", "window", "崩坏：星穹铁道", Rect(1920, 0, 1920, 1080), hwnd=555, process_name="starrail.exe")
    fake_proc = SimpleNamespace(info={"pid": 52720, "name": "StarRail.exe", "memory_info": SimpleNamespace(rss=512 * 1024 * 1024)})
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [fake_proc])
    monkeypatch.setattr(web_app.capture_manager, "sources", lambda: [fake_source])
    monkeypatch.setattr(web_app.capture_manager, "_selected", fake_source)
    monkeypatch.setattr(
        vdd_mod.parsec_vdd_manager,
        "status",
        lambda: {"managed_windows": [{"hwnd": 555, "pid": 52720, "process_name": "starrail.exe", "device_name": "\\\\.\\DISPLAY16"}]},
    )

    reconcile_calls: list[bool] = []
    monkeypatch.setattr(vdd_mod.parsec_vdd_manager, "reconcile_managed_windows", lambda: reconcile_calls.append(True) or {"removed": []})
    terminated_names: list[str] = []
    monkeypatch.setattr(sr_mod, "terminate_process_by_name", lambda name, force=True, tree=True: terminated_names.append(name) or True)

    try:
        res = client.get("/api/games/processes")
        assert res.status_code == 200
        items = res.json()["processes"]
        starrail_item = next(item for item in items if item["game_id"] == "starrail")
        assert starrail_item["running"] is True
        assert starrail_item["pids"] == [52720]
        assert starrail_item["memory_mb"] == 512.0
        assert starrail_item["captured"] is True
        assert starrail_item["on_virtual_display"] is True
        assert starrail_item["virtual_device"] == "\\\\.\\DISPLAY16"
        assert starrail_item["installed"] is None

        exe = tmp_path / "StarRail.exe"
        registry.upsert_game(GameProfile("starrail", "星铁", process_name="starrail.exe", launch_path=str(exe), launcher_process="Launcher.exe"))
        installed = lambda: next(i for i in client.get("/api/games/processes").json()["processes"] if i["game_id"] == "starrail")["installed"]
        assert installed() is False
        exe.write_bytes(b"")
        assert installed() is True

        term_res = client.post("/api/games/starrail/terminate", json={"force": True, "tree": True})
        assert term_res.status_code == 200
        body = term_res.json()
        assert body["terminated"] is True
        assert terminated_names == ["starrail.exe", "launcher.exe"] and body["launcher_closed"] is True
        assert web_app.capture_manager.selected is None
        assert len(reconcile_calls) == 1
    finally:
        web_app.profile_registry = original
        web_app.capture_manager.clear()


def test_system_info_and_update_check(tmp_path, monkeypatch) -> None:
    import os
    from gamesight.web import system_ops

    project_dir = tmp_path / "repo"
    (project_dir / "src" / "gamesight").mkdir(parents=True)
    (project_dir / "webui" / "src").mkdir(parents=True)
    (project_dir / "webui" / "dist").mkdir(parents=True)
    (project_dir / "pyproject.toml").write_text("[project]\nname='gamesight'\n", encoding="utf-8")
    backend_file = project_dir / "src" / "gamesight" / "mod.py"
    backend_file.write_text("VALUE = 1\n", encoding="utf-8")
    front_src = project_dir / "webui" / "src" / "App.tsx"
    front_src.write_text("export {};\n", encoding="utf-8")
    dist_idx = project_dir / "webui" / "dist" / "index.html"
    dist_idx.write_text("<html></html>", encoding="utf-8")

    future_ts = system_ops.SERVER_STARTED_AT + 120.0
    os.utime(backend_file, (future_ts, future_ts))
    os.utime(dist_idx, (system_ops.SERVER_STARTED_AT - 20.0, system_ops.SERVER_STARTED_AT - 20.0))
    os.utime(front_src, (future_ts, future_ts))

    monkeypatch.setattr(system_ops, "_project_dir", lambda: project_dir)
    monkeypatch.setattr(system_ops, "_DIST_MTIME_AT_BOOT", system_ops.SERVER_STARTED_AT - 20.0)

    info_res = client.get("/api/system/info")
    assert info_res.status_code == 200
    info = info_res.json()
    assert info["boot_id"] == system_ops.BOOT_ID
    assert info["version"] == "0.1.0"

    upd_res = client.post("/api/system/updates/check")
    assert upd_res.status_code == 200
    upd = upd_res.json()
    assert upd["backend_needs_restart"] is True
    assert "src/gamesight/mod.py" in upd["backend_changed_files"]
    assert upd["frontend_needs_rebuild"] is True
    assert upd["has_any_update"] is True


def test_pulling_code_after_a_build_is_not_a_stale_frontend(tmp_path) -> None:
    """12-29：先放好构建产物再拉代码，源码时间更新，页面一直提示前端待构建，其实内容一样。"""
    from gamesight.web import system_ops

    webui = tmp_path / "webui"
    (webui / "src").mkdir(parents=True)
    (webui / "dist").mkdir()
    source, index = webui / "src" / "App.tsx", webui / "dist" / "index.html"
    source.write_bytes(b"export {};\n")
    index.write_text("<html></html>", encoding="utf-8")
    os.utime(index, (1000, 1000))
    assert system_ops._frontend_is_stale(webui, index), "no fingerprint: falls back to file times"

    info = index.parent / "build-info.json"
    info.write_text(json.dumps({"source": system_ops.webui_fingerprint(webui)}), encoding="utf-8")
    source.write_bytes(b"export {};\r\n")
    assert not system_ops._frontend_is_stale(webui, index), "same content, newer file"
    source.write_bytes(b"export { a };\n")
    assert system_ops._frontend_is_stale(webui, index)


def test_system_restart_blocks_while_running_and_applies_update(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from gamesight.web import system_ops

    project_dir = tmp_path / "repo"
    (project_dir / "src" / "gamesight").mkdir(parents=True)
    (project_dir / "webui" / "src").mkdir(parents=True)
    (project_dir / "webui" / "dist").mkdir(parents=True)
    dist_idx = project_dir / "webui" / "dist" / "index.html"
    dist_idx.write_text("<html></html>", encoding="utf-8")

    monkeypatch.setattr(system_ops, "_project_dir", lambda: project_dir)
    monkeypatch.setattr(system_ops.shutil, "which", lambda name: "C:/nodejs/npm.cmd" if "npm" in name else None)
    calls: list[list[str]] = []

    def fake_run(args, *, cwd, timeout=15.0):
        calls.append(list(args))
        dist_idx.write_text("<html>built</html>", encoding="utf-8")
        return 0, "built ok", ""

    monkeypatch.setattr(system_ops, "_run_cmd", fake_run)
    monkeypatch.setattr(web_app.script_runner, "get_status", lambda: SimpleNamespace(is_running=True))

    blocked_res = client.post("/api/system/restart", json={"force": False})
    assert blocked_res.status_code == 409

    apply_res = client.post(
        "/api/system/updates/apply",
        json={"pull_git": False, "rebuild_frontend": True, "restart_after": True},
    )
    assert apply_res.status_code == 200
    body = apply_res.json()
    assert body["updated"] is True
    assert body["steps"][0]["step"] == "npm_build"
    assert body["restart"]["restarting"] is False
    assert body["restart"]["blocked"] is True

    scheduled: list[bool] = []
    monkeypatch.setattr(
        system_ops,
        "schedule_service_restart",
        lambda delay_seconds=0.45: scheduled.append(True) or {"restarting": True, "previous_boot_id": system_ops.BOOT_ID},
    )
    force_res = client.post("/api/system/restart", json={"force": True})
    assert force_res.status_code == 200
    assert force_res.json()["restarting"] is True
    assert scheduled == [True]


def test_restart_watchdog_breaks_uvicorn_hang_and_exits_with_75(monkeypatch) -> None:
    from types import SimpleNamespace
    import time as _time
    import gamesight.web.system_ops as system_ops
    from gamesight.core.user_prompts import UserPromptBroker

    system_ops.reset_restart_state_for_tests()
    try:
        fake_server = SimpleNamespace(should_exit=False, force_exit=False)
        exit_codes: list[int] = []
        hooks_called: list[bool] = []
        broker = UserPromptBroker()
        broker.create_prompt(question="测试卡住阻塞的长轮询?")

        system_ops.register_uvicorn_server(fake_server)
        system_ops.register_shutdown_hook(broker.shutdown_waiters)
        system_ops.register_shutdown_hook(lambda: hooks_called.append(True))
        monkeypatch.setenv("GAMESIGHT_MANAGED_BY_BAT", "1")
        monkeypatch.setattr(system_ops, "_FORCE_EXIT_FN", lambda code: exit_codes.append(code))

        # 若 server.should_exit 没能在时限内让进程结束，看门狗必须设 force_exit 并按 75 退出
        system_ops.schedule_service_restart(delay_seconds=0.1, force_exit_timeout_seconds=0.25)

        deadline = _time.monotonic() + 2.5
        while _time.monotonic() < deadline and not exit_codes:
            _time.sleep(0.05)

        assert fake_server.should_exit is True
        assert fake_server.force_exit is True
        assert hooks_called
        assert exit_codes == [system_ops.RESTART_EXIT_CODE]
        # 验证 get_prompt 也被立即唤醒不会死锁
        res = broker.get_prompt(wait_seconds=10.0)
        assert res["state"] == "pending"
    finally:
        system_ops.reset_restart_state_for_tests()


def test_launch_button_runs_the_launch_script_and_old_pages_do_not_clear_it(tmp_path, monkeypatch) -> None:
    from gamesight.profiles import GameProfile, ScriptProfile

    original = web_app.profile_registry
    registry = ProfileRegistry(tmp_path / "games.json", tmp_path / "tasks.json", tmp_path / "scripts.json")
    registry.ensure_defaults()
    registry.upsert_game(GameProfile("demo", "Demo", process_name="demo.exe", launch_path="C:/L/Launcher.exe", launch_script="open_demo"))
    web_app.profile_registry = registry
    ran: list[str] = []
    monkeypatch.setattr(web_app.script_runner, "run_script", lambda script, params=None, options=None: ran.append(script.id))
    try:
        assert client.post("/api/games/demo/launch").status_code == 422  # 脚本还不存在
        registry.upsert_script(ScriptProfile("open_demo", "demo", "打开 Demo", steps=("sleep(seconds=0)",)))
        body = client.post("/api/games/demo/launch").json()
        assert body["launch_script"] == "open_demo" and body["capture_bound"] is False
        assert ran == ["open_demo"]

        saved = client.put("/api/games", json={"id": "demo", "name": "Demo 2", "process_name": "demo.exe"})
        assert saved.json()["game"]["launch_script"] == "open_demo"
        cleared = client.put("/api/games", json={"id": "demo", "name": "Demo 2", "process_name": "demo.exe", "launch_script": ""})
        assert cleared.json()["game"]["launch_script"] == ""
    finally:
        web_app.profile_registry = original


def test_game_screens_lists_rules_and_reports_a_broken_file(tmp_path) -> None:
    original = web_app.profile_registry
    registry = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    web_app.profile_registry = registry
    try:
        registry.upsert_game(GameProfile("demo", "Demo"))
        url = "/api/games/demo/screens"
        assert client.get(url).json() == {"screens": []}

        path = registry.paths.workspace_dir / "games" / "demo" / "screens.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"screens": [{"id": "menu", "name": "主菜单", "all": [["通行证", "0 0 1 1"], "寻访"], "leave": ["sleep"]}]}', encoding="utf-8")
        rule = client.get(url).json()["screens"][0]
        assert (rule["name"], rule["kind"], rule["texts"], rule["leave"]) == ("主菜单", "page", ["通行证", "寻访"], ["sleep"])

        path.write_text('{"screens": [{"id": "menu"}]}', encoding="utf-8")
        assert client.get(url).status_code == 422
        assert client.get("/api/games/nope/screens").status_code == 404
    finally:
        web_app.profile_registry = original
