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


def test_validate_script_checks_enums_warns_raw_click_and_accepts_closed_loop_steps(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)

    bad = mcp_server.validate_script(
        steps=['find_text(text="领取", on_failure="fail", action="tap", scale="huge")'],
        game_id="demo",
    )
    assert bad["valid"] is False
    messages = [item["message"] for item in bad["errors"]]
    assert any("Unsupported on_failure" in msg for msg in messages)
    assert any("Unsupported action" in msg for msg in messages)
    assert any("Unsupported scale" in msg for msg in messages)

    good = mcp_server.validate_script(
        steps=[
            'retry_until(scan_code=F1, until_text="星际和平指南", max_attempts=3)',
            'find_any(text="领取", region="0.5 0.7 0.5 0.3", on_failure="skip_script")',
            "input_move_rel(dx=120, dy=0, steps=4)",
            "hold_key(scan_code=W, seconds=1.0)",
            "click(x=100, y=200)",
        ],
        game_id="demo",
    )
    assert good["valid"] is True
    assert any("裸像素坐标点击" in item["message"] for item in good["warnings"])

    missing_hold = mcp_server.validate_script(steps=["hold_key(seconds=1.0)"], game_id="demo")
    assert missing_hold["valid"] is False
    assert "hold_key requires scan_code" in missing_hold["errors"][0]["message"]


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


def test_capture_crop_asset_returns_previews_detects_clipping_and_tightens(monkeypatch, tmp_path) -> None:
    import asyncio
    import numpy as np

    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    frame = np.full((240, 320, 3), 24, dtype=np.uint8)
    # 在 (100, 70) 放一个清晰的 44x44 亮色图标框
    frame[70:114, 100:144] = (240, 240, 240)
    frame[82:102, 112:132] = (40, 120, 245)
    monkeypatch.setattr(mcp_server, "_current_frame", lambda: ({"selected": {"id": "w"}}, frame))

    # 第一刀故意把左半边切掉：框的右边缘刚好劈在图标中间
    off_cut = mcp_server.capture_crop_asset("demo", 75, 65, 44, 54, "mail_icon")
    assert off_cut["preview_jpeg"][:2] == b"\xff\xd8"
    assert off_cut["context_jpeg"][:2] == b"\xff\xd8"
    assert "right" in off_cut.get("clipped_sides", [])
    assert "edge_clipping_warning" in off_cut
    assert off_cut.get("suggested_rect") is not None

    # 通过 MCP tool 接口调用，验证返回正文 + 裁出预览图 + 上下文红框图
    mcp_res = asyncio.run(mcp_server._mcp_capture_crop_asset("demo", 90, 60, 70, 65, "mail_icon", auto_tighten=True, overwrite=True))
    assert len(mcp_res.content) == 3
    payload = json.loads(mcp_res.content[0].text)
    assert payload["auto_tightened"] is True
    assert payload["asset"]["id"] == "mail_icon"
    rect = payload["final_rect"]
    assert 94 <= rect["x"] <= 104
    assert 64 <= rect["y"] <= 74
    assert 40 <= rect["width"] <= 56
    assert 40 <= rect["height"] <= 56


def test_detect_ui_objects_and_ps_point_pick(monkeypatch, tmp_path) -> None:
    import asyncio
    import numpy as np

    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    frame = np.full((300, 500, 3), 26, dtype=np.uint8)
    # 在顶部摆放 3 个间距 16px 的独立图标 (40x40)，避免粘连
    frame[30:70, 260:300] = (230, 230, 230)
    frame[38:62, 268:292] = (50, 140, 230)

    frame[30:70, 316:356] = (240, 240, 240)
    frame[40:60, 326:346] = (60, 210, 90)

    frame[30:70, 372:412] = (235, 235, 235)
    frame[42:58, 384:400] = (235, 80, 120)

    # 下方摆放一颗独立按钮
    frame[180:224, 150:280] = (220, 185, 70)
    monkeypatch.setattr(mcp_server, "_current_frame", lambda: ({"selected": {"id": "w"}}, frame))

    detected = asyncio.run(mcp_server._mcp_detect_ui_objects(region="0.4 0.0 0.6 0.4"))
    assert len(detected.content) == 2
    payload = json.loads(detected.content[0].text)
    assert payload["count"] == 3
    elements = payload["elements"]
    # 验证从左到右顺次编排 1, 2, 3 且精确对齐第 2 个图标 (x=316, y=30, 40x40)
    assert [el["id"] for el in elements] == [1, 2, 3]
    middle = elements[1]["rect"]
    assert 312 <= middle["x"] <= 320
    assert 26 <= middle["y"] <= 34
    assert 36 <= middle["width"] <= 46
    assert 36 <= middle["height"] <= 46

    picked_res = asyncio.run(
        mcp_server._mcp_pick_ui_object(object_id=2, action="crop", game_id="demo", output_name="mail_top_icon")
    )
    assert len(picked_res.content) == 3
    picked_payload = json.loads(picked_res.content[0].text)
    assert picked_payload["asset"]["path"] == "asset://mail_top_icon"
    assert picked_payload["picked_object"]["id"] == 2

    inspected = mcp_server.pick_ui_object(object_id=2, action="inspect")
    assert 330 <= inspected["object"]["center"]["x"] <= 342
    assert 44 <= inspected["object"]["center"]["y"] <= 56

    # PS 点选吸附模式：故意不瞄准正中心，直接点按钮左上角偏内侧 (165, 192)
    point_picked = mcp_server.pick_ui_object(x=165, y=192, action="crop", game_id="demo", output_name="btn_ps_picked")
    assert point_picked["asset"]["path"] == "asset://btn_ps_picked"
    final_btn = point_picked["final_rect"]
    assert 144 <= final_btn["x"] <= 156
    assert 174 <= final_btn["y"] <= 186
    assert 122 <= final_btn["width"] <= 140
    assert 38 <= final_btn["height"] <= 54
