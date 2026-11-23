import json

from PIL import Image

from gamesight import mcp_server
from gamesight.core.logging_service import LogEntry
from gamesight.profiles import ProfileRegistry
from gamesight.storage import AppPaths, write_json


def _registry(tmp_path):
    workspace = tmp_path / "workspace"
    script_dir = workspace / "games" / "demo" / "scripts"
    script_dir.mkdir(parents=True)
    (workspace / "games" / "demo" / "game.json").write_text(
        json.dumps({"schema_version": 2, "id": "demo", "name": "Demo", "process_name": "demo.exe"}),
        encoding="utf-8",
    )
    write_json(
        script_dir / "demo_script.json",
        {
            "schema_version": 2,
            "id": "demo_script",
            "game_id": "demo",
            "name": "Demo Script",
            "description": "",
            "enabled": True,
            "steps": ["sleep(seconds=0.1)"],
            "scope": "game",
        },
    )
    return ProfileRegistry(paths=AppPaths.for_project(tmp_path, workspace))


def test_update_script_creates_revision_and_rollback_point(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)

    before = mcp_server.inspect_script("demo_script")
    updated = mcp_server.update_script(
        "demo_script",
        ["sleep(seconds=0.2)"],
        expected_revision=before["revision"],
    )

    assert updated["updated"] is True
    assert updated["script"]["steps"] == ["sleep(seconds=0.2)"]
    restored = mcp_server.rollback_script("demo_script", updated["backup_id"])
    assert restored["restored"] is True
    assert restored["script"]["steps"] == ["sleep(seconds=0.1)"]


def test_validate_script_rejects_unknown_step(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)

    result = mcp_server.validate_script(steps=["unknown_step()"], game_id="demo")

    assert result["valid"] is False
    assert "Unsupported step kind" in result["errors"][0]["message"]


def test_asset_tools_list_view_and_crop_templates(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    asset_dir = registry.paths.assets_dir("demo") / "files"
    asset_dir.mkdir(parents=True)
    source = asset_dir / "button.png"
    Image.new("RGB", (20, 12), "white").save(source)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)

    listed = mcp_server.list_assets("demo")
    assert listed["count"] == 1
    metadata, image_path = mcp_server.get_asset_image("demo", "asset://button")
    assert metadata["width"] == 20 and metadata["height"] == 12
    assert image_path == source

    cropped = mcp_server.crop_asset("demo", "asset://button", 2, 3, 5, 4, "button-crop")
    assert cropped["asset"]["path"] == "asset://button-crop"
    with Image.open(asset_dir / "button-crop.png") as image:
        assert image.size == (5, 4)


def test_get_logs_filters_structured_entries(monkeypatch) -> None:
    class FakeLogs:
        def list(self, **_kwargs):
            return [
                LogEntry(1, "09:10:00.000", "INFO", "SCRIPT", "点击开始", date="2026-11-23"),
                LogEntry(2, "09:10:01.000", "ERROR", "CAPTURE", "模板匹配失败", date="2026-11-23"),
            ]

    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "local")
    monkeypatch.setattr(mcp_server, "log_service", FakeLogs())

    result = mcp_server.get_logs(level="ERROR", keyword="模板")

    assert result["count"] == 1
    assert result["logs"][0]["level"] == "ERROR"
    assert result["logs"][0]["date"] == "2026-11-23"


def test_capture_crop_asset_registers_template(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    frame_path = tmp_path / "frame.jpg"
    Image.new("RGB", (30, 20), "white").save(frame_path)
    monkeypatch.setattr(
        mcp_server,
        "capture_snapshot",
        lambda: {"image_path": str(frame_path), "screenshot_url": "http://127.0.0.1/frame.jpg"},
    )

    result = mcp_server.capture_crop_asset("demo", 4, 5, 8, 6, "from-frame")

    assert result["asset"]["path"] == "asset://from-frame"
    with Image.open(registry.paths.assets_dir("demo") / "files" / "from-frame.png") as image:
        assert image.size == (8, 6)
