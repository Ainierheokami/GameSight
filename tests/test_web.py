from fastapi.testclient import TestClient
import cv2
import numpy as np

from gamesight.osd import OsdRegistry
from gamesight.input.macro_runtime import MacroRuntime
from gamesight.profiles import ProfileRegistry
from gamesight.storage import AppPaths
from gamesight.web import app as web_app
from gamesight.web.app import app

client = TestClient(app)


def test_health_endpoint_reports_current_version() -> None:
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "version": "0.1.0"}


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


def test_run_script_and_run_task_endpoints(tmp_path) -> None:
    original = web_app.profile_registry
    registry = ProfileRegistry(tmp_path / "local.games.json", tmp_path / "local.tasks.json", tmp_path / "local.scripts.json")
    registry.ensure_defaults()
    web_app.profile_registry = registry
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
def test_delete_profiles_endpoints(tmp_path) -> None:
    original = web_app.profile_registry
    registry = ProfileRegistry(tmp_path / "local.games.json", tmp_path / "local.tasks.json", tmp_path / "local.scripts.json")
    registry.ensure_defaults()
    web_app.profile_registry = registry
    try:
        assert client.delete("/api/tasks/browser-baidu").status_code == 200
        assert len(registry.tasks()) == 0

        assert client.delete("/api/scripts/browser-baidu-script").status_code == 200
        assert len(registry.scripts()) == 0

        assert client.delete("/api/games/test").status_code == 200
        assert len(registry.games()) == 0
    finally:
        web_app.profile_registry = original

