"""主屏极简防窥状态提示条（Stealth Status Bar）与接口单元测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from gamesight.core.stealth_bar import (
    CAPSULE_HEIGHT,
    CAPSULE_WIDTH,
    StealthBarConfig,
    StealthBarRegistry,
    compute_primary_anchor,
    compute_stealth_snapshot,
    render_stealth_capsule_rgba,
)
from gamesight.web import app as web_app


def test_stealth_snapshot_lifecycle_and_input_states() -> None:
    auto_cfg = StealthBarConfig(mode="auto", position="top_right", opacity=88)

    # 1. 无虚拟屏且无隔离运行 -> auto 模式下自动隐藏
    idle_snap = compute_stealth_snapshot(
        config=auto_cfg,
        vdd_active=False,
        virtual_display_enabled=False,
        script_running=False,
        script_paused=False,
        snap_back=True,
        input_borrowing=False,
        cursor_clipped=False,
        foreground_on_managed=False,
        waiting_user_prompt=False,
        agent_heartbeat_active=False,
    )
    assert idle_snap.visible is False
    assert idle_snap.input_controllable is True
    assert idle_snap.input_status == "free"
    assert idle_snap.agent_state == "idle"

    # 2. 虚拟屏活跃 + MCP Agent 在工作 + 键鼠自由 -> 显示，绿标可用 + working 脉冲
    working_snap = compute_stealth_snapshot(
        config=auto_cfg,
        vdd_active=True,
        virtual_display_enabled=True,
        script_running=False,
        script_paused=False,
        snap_back=True,
        input_borrowing=False,
        cursor_clipped=False,
        foreground_on_managed=False,
        waiting_user_prompt=False,
        agent_heartbeat_active=True,
    )
    assert working_snap.visible is True
    assert working_snap.input_controllable is True
    assert working_snap.input_status == "free"
    assert working_snap.agent_state == "working"

    # 3. 瞬时借用输入 -> borrowing
    borrow_snap = compute_stealth_snapshot(
        config=auto_cfg,
        vdd_active=True,
        virtual_display_enabled=True,
        script_running=True,
        script_paused=False,
        snap_back=True,
        input_borrowing=True,
        cursor_clipped=False,
        foreground_on_managed=False,
        waiting_user_prompt=False,
        agent_heartbeat_active=False,
    )
    assert borrow_snap.input_controllable is False
    assert borrow_snap.input_status == "borrowing"

    # 4. 游戏锁鼠 / 焦点落在游戏上 -> locked
    locked_snap = compute_stealth_snapshot(
        config=auto_cfg,
        vdd_active=True,
        virtual_display_enabled=True,
        script_running=True,
        script_paused=False,
        snap_back=False,
        input_borrowing=False,
        cursor_clipped=True,
        foreground_on_managed=False,
        waiting_user_prompt=False,
        agent_heartbeat_active=False,
    )
    assert locked_snap.input_controllable is False
    assert locked_snap.input_status == "locked"

    # 5. off 模式下始终隐藏
    off_snap = compute_stealth_snapshot(
        config=StealthBarConfig(mode="off"),
        vdd_active=True,
        virtual_display_enabled=True,
        script_running=True,
        script_paused=False,
        snap_back=True,
        input_borrowing=False,
        cursor_clipped=False,
        foreground_on_managed=False,
        waiting_user_prompt=False,
        agent_heartbeat_active=True,
    )
    assert off_snap.visible is False


def test_stealth_capsule_render_and_anchor_geometry() -> None:
    snap = compute_stealth_snapshot(
        config=StealthBarConfig(mode="always"),
        vdd_active=True,
        virtual_display_enabled=True,
        script_running=True,
        script_paused=False,
        snap_back=True,
        input_borrowing=False,
        cursor_clipped=False,
        foreground_on_managed=False,
        waiting_user_prompt=False,
        agent_heartbeat_active=False,
    )
    img = render_stealth_capsule_rgba(snap, opacity_pct=88, phase=1)
    assert img.mode == "RGBA"
    assert img.size == (CAPSULE_WIDTH, CAPSULE_HEIGHT)

    # 确认四角完全透明（圆角胶囊），中心有明显着色的像素
    assert img.getpixel((0, 0))[3] == 0
    assert img.getpixel((CAPSULE_WIDTH // 2, CAPSULE_HEIGHT // 2))[3] > 80

    x_tr, y_tr = compute_primary_anchor((0, 0, 1920, 1080), position="top_right")
    assert 0 < x_tr < 1920 and y_tr == 8
    x_tc, y_tc = compute_primary_anchor((100, 50, 2560, 1440), position="top_center")
    assert x_tc == 100 + (2560 - CAPSULE_WIDTH) // 2 and y_tc == 58


def test_stealth_bar_web_endpoints(tmp_path: Path, monkeypatch) -> None:
    original_reg = web_app.stealth_status_bar.registry
    original_cfg = web_app.stealth_status_bar.config
    temp_reg = StealthBarRegistry(tmp_path / "stealth_bar.json")
    web_app.stealth_status_bar.registry = temp_reg
    web_app.stealth_status_bar.configure(StealthBarConfig(mode="auto", position="top_right", opacity=88))
    client = TestClient(web_app.app, base_url="http://127.0.0.1:8787")

    try:
        save_res = client.put(
            "/api/settings/stealth-bar",
            json={"mode": "always", "position": "top_center", "opacity": 76},
        )
        assert save_res.status_code == 200
        assert save_res.json()["settings"] == {"mode": "always", "position": "top_center", "opacity": 76}
        assert save_res.json()["snapshot"]["visible"] is True

        act_res = client.post("/api/stealth-bar/activity", json={"source": "mcp:probe_step", "ttl_seconds": 8.0})
        assert act_res.status_code == 200
        assert act_res.json()["snapshot"]["agent_state"] == "working"

        st_res = client.get("/api/stealth-bar/status")
        assert st_res.status_code == 200
        assert st_res.json()["config"]["mode"] == "always"
    finally:
        web_app.stealth_status_bar.registry = original_reg
        web_app.stealth_status_bar.configure(original_cfg)
