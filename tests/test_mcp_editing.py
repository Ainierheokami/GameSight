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
    import numpy as np

    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    frame = np.full((20, 30, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(mcp_server, "_current_frame", lambda: ({"selected": {"id": "w"}}, frame))

    result = mcp_server.capture_crop_asset("demo", 4, 5, 8, 6, "from-frame")

    assert result["asset"]["path"] == "asset://from-frame"
    assert result["frame_size"] == {"width": 30, "height": 20}
    with Image.open(registry.paths.assets_dir("demo") / "files" / "from-frame.png") as image:
        assert image.size == (8, 6)


def test_snapshot_view_keeps_frame_coordinates(monkeypatch, tmp_path) -> None:
    import numpy as np

    frame = np.zeros((1080, 2296, 3), dtype=np.uint8)
    view, info = mcp_server._view_image(frame, x=100, y=200, width=250, height=100)

    assert info["frame_size"] == {"width": 2296, "height": 1080}
    assert info["region"] == {"x": 100, "y": 200, "width": 250, "height": 100}
    assert info["display_scale"] == 4.0
    assert view[:2] == b"\xff\xd8"
    _whole, whole_info = mcp_server._view_image(frame)
    assert whole_info["display_scale"] < 1.0


def test_check_template_reports_score_without_clicking(monkeypatch, tmp_path) -> None:
    import numpy as np

    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    rng = np.random.default_rng(0)
    frame = rng.integers(0, 255, (200, 300, 3), dtype=np.uint8)
    monkeypatch.setattr(mcp_server, "_current_frame", lambda: ({"selected": {"id": "w"}}, frame))
    created = mcp_server.capture_crop_asset("demo", 40, 50, 30, 20, "button")

    result = mcp_server.check_template("demo", created["asset"]["path"], confidence=0.9)

    assert result["matched"] is True
    assert result["score"] > 0.99
    assert result["best_rect"] == {"x": 40, "y": 50, "width": 30, "height": 20}
    assert result["view_jpeg"][:2] == b"\xff\xd8"


def test_create_script_and_update_task(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    monkeypatch.setattr(mcp_server, "_audit", lambda *args, **kwargs: None)
    from gamesight.profiles import TaskProfile

    registry.upsert_task(TaskProfile("demo_task", "demo", "Daily", "", True, ({"script_id": "demo_script", "enabled": True},)))
    created = mcp_server.create_script("demo", "领邮件", ["sleep(seconds=1)"], description="新写的")
    new_id = created["script"]["id"]

    updated = mcp_server.update_task("demo_task", ["demo_script", new_id], disabled_ids=["demo_script"])

    assert created["created"] is True
    assert updated["task"]["scripts"] == [
        {"script_id": "demo_script", "enabled": False},
        {"script_id": new_id, "enabled": True},
    ]
    assert mcp_server.step_reference()["known_kinds"]


def test_get_logs_drops_inline_screenshots(monkeypatch) -> None:
    class FakeLogs:
        def list(self, **_kwargs):
            return [LogEntry(1, "09:10:00.000", "WARN", "SCRIPT", "未匹配", {"error_screenshot": "data:image/jpeg;base64," + "A" * 50000})]

    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "local")
    monkeypatch.setattr(mcp_server, "log_service", FakeLogs())

    result = mcp_server.get_logs()

    assert len(json.dumps(result, ensure_ascii=False)) < 2000
