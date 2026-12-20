"""单游戏战斗架构、微区HUD感知、人物识别素材与Web接口单元测试。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import cv2
from fastapi.testclient import TestClient
import numpy as np
from PIL import Image

from gamesight.combat import (
    CombatCompletionSpec,
    CombatEngine,
    CombatPerception,
    CombatProfile,
    CombatProfileRegistry,
    CombatSquadSlot,
    CombatTriggerRule,
    HudIndicatorSpec,
    quantize_macro_to_rotation,
)
from gamesight.core.script_runner import ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry
from gamesight.storage import (
    AppPaths,
    asset_records,
    character_catalog,
    register_asset,
    resolve_asset_reference,
    update_asset_metadata,
)
from gamesight.vision.character_matcher import identify_characters_on_frame
from gamesight.web import app as web_app


def _png_bytes(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (width, height), rgb)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _textured_avatar_png(seed: int) -> tuple[np.ndarray, bytes]:
    rng = np.random.default_rng(seed)
    patch = rng.integers(20, 235, size=(48, 48, 3), dtype=np.uint8)
    ok, encoded = cv2.imencode(".png", patch)
    assert ok
    return patch, encoded.tobytes()


def test_asset_categorization_organize_and_character_identify(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    paths.game_dir("game_02").mkdir(parents=True, exist_ok=True)
    (paths.game_dir("game_02") / "game.json").write_text('{"id": "game_02", "name": "终末地"}', encoding="utf-8")

    patch_a, bytes_a = _textured_avatar_png(101)
    patch_b, bytes_b = _textured_avatar_png(202)

    rec_a = register_asset(paths, "game_02", "chen_old.png", bytes_a, category="ui")
    assert rec_a["category"] == "ui"
    assert rec_a["file"] == "files/chen_old.png"

    # 整理归类为人物头像后自动迁入 files/characters/，且保留 asset://id 不变
    moved = update_asset_metadata(
        paths,
        "game_02",
        f"asset://{rec_a['id']}",
        category="character",
        character_id="chenqianyu",
        character_name="陈千语",
        role="sub_dps",
        variant="avatar",
    )
    assert moved["id"] == rec_a["id"]
    assert moved["category"] == "character"
    assert moved["file"] == "files/characters/chen_old.png"
    assert resolve_asset_reference(paths, "game_02", f"asset://{rec_a['id']}") is not None

    rec_b = register_asset(
        paths,
        "game_02",
        "perlica_avatar.png",
        bytes_b,
        category="character",
        character_name="佩丽卡",
        role="main_dps",
        variant="avatar",
    )
    assert rec_b["category"] == "character"
    assert len(asset_records(paths, "game_02", category="character")) == 2

    catalog = character_catalog(paths, "game_02")
    assert {c["character_name"] for c in catalog} == {"陈千语", "佩丽卡"}

    # 在 640x360 画布的两个槽位放置两张纹理头像并测试识别
    canvas = np.zeros((360, 640, 3), dtype=np.uint8)
    canvas[40:88, 520:568] = patch_b
    canvas[110:158, 520:568] = patch_a

    res = identify_characters_on_frame(
        canvas,
        paths=paths,
        game_id="game_02",
        threshold=0.90,
        slot_regions=["0.78 0.08 0.16 0.22", "0.78 0.28 0.16 0.22"],
    )
    assert res["squad_ids"] == [rec_b["character_id"], "chenqianyu"]
    assert len(res["matched"]) == 2
    assert res["matched"][0]["slot"] == 1
    assert res["matched"][1]["slot"] == 2


def test_combat_perception_hsv_luma_and_ocr_throttling(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    # 构造右上角为亮金黄色块的 BGR 图像 (B=20, G=200, R=240 -> OpenCV HSV 偏金色高饱和高亮)
    frame = np.zeros((200, 400, 3), dtype=np.uint8)
    frame[10:90, 260:380] = (20, 200, 240)

    ocr_counter = {"calls": 0}

    def fake_ocr(_roi, pattern, _lang):
        ocr_counter["calls"] += 1
        return ("击败" in pattern, "mock_ok")

    perception = CombatPerception(paths=paths, game_id="game_02", ocr_provider=fake_ocr)
    specs = [
        HudIndicatorSpec(id="combo", kind="hsv_ratio", region="0.65 0.05 0.30 0.40", color_preset="gold", threshold=0.5),
        HudIndicatorSpec(id="bright", kind="luma_threshold", region="0.65 0.05 0.30 0.40", threshold=0.4),
        HudIndicatorSpec(id="target", kind="ocr_text", region="0.0 0.0 0.5 0.5", pattern="击败", check_interval_seconds=2.0),
    ]

    r1 = perception.evaluate_all(frame, specs, now=10.0)
    assert r1["combo"].active is True
    assert r1["bright"].active is True
    assert r1["target"].active is True
    assert ocr_counter["calls"] == 1

    # 节流期内再次评估不应重跑 OCR
    r2 = perception.evaluate_all(frame, specs, now=10.4)
    assert r2["target"].cached is True
    assert ocr_counter["calls"] == 1

    # 超出间隔后重新跑 OCR
    r3 = perception.evaluate_all(frame, specs, now=12.5)
    assert r3["target"].cached is False
    assert ocr_counter["calls"] == 2


def test_combat_engine_rotation_triggers_and_script_runner(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    reg = CombatProfileRegistry(paths=paths)
    profile = CombatProfile(
        id="endfield_test",
        game_id="game_02",
        name="终末地测试轴",
        adapter="endfield",
        tempo=1.0,
        squad=[
            CombatSquadSlot(slot=1, character_name="佩丽卡", role="main_dps", skill_key="1", ultimate_key="1", combo_key="E", skill_name="脉冲"),
            CombatSquadSlot(slot=2, character_name="陈千语", role="sub_dps", skill_key="2", ultimate_key="2", combo_key="E", skill_name="归羽斩"),
            CombatSquadSlot(slot=3, character_name="余烬", role="breaker", skill_key="3", ultimate_key="3", combo_key="E"),
        ],
        opener_steps=['cast_role("main_dps", "skill")', 'cast_char("陈千语", "skill")'],
        loop_steps=['cast_role("breaker", "ultimate")'],
        indicators=[
            HudIndicatorSpec(id="combo_ready", kind="hsv_ratio", region="0.5 0.5 0.4 0.4", color_preset="gold", threshold=0.4),
            HudIndicatorSpec(id="target_alive", kind="ocr_text", region="0.0 0.0 0.3 0.3", pattern="击败", check_interval_seconds=0.05),
        ],
        triggers=[
            CombatTriggerRule(
                id="trig_combo",
                name="连携触发",
                indicator_id="combo_ready",
                when="active",
                priority=100,
                cooldown_seconds=5.0,
                steps=["combo_link()"],
            )
        ],
        completion=CombatCompletionSpec(
            target_indicator_id="target_alive",
            absent_confirmations=2,
            min_loops=1,
            max_loops=6,
            max_duration_seconds=30.0,
        ),
    )
    reg.upsert(profile)

    frame_gold = np.zeros((100, 100, 3), dtype=np.uint8)
    frame_gold[50:95, 50:95] = (20, 200, 240)
    executed: list[str] = []
    ocr_calls = {"n": 0}

    def fake_ocr(_roi, _pat, _lang):
        ocr_calls["n"] += 1
        # 前两次判定怪物还在，之后怪消失触发连续 2 次确认结束
        return (ocr_calls["n"] <= 2, "alive" if ocr_calls["n"] <= 2 else "gone")

    engine = CombatEngine(
        paths=paths,
        frame_provider=lambda: frame_gold,
        step_executor=lambda expr: executed.append(expr) or True,
        ocr_provider=fake_ocr,
    )
    telemetry = engine.run(profile)
    assert telemetry.opener_executed is True
    assert telemetry.trigger_counts.get("trig_combo") == 1
    assert any('press_scan_codes(scan_code="1")' == e for e in executed)
    assert any('press_scan_codes(scan_code="2")' == e for e in executed)
    assert any('press_scan_codes(scan_code="E")' == e for e in executed)
    assert any('hold_key(scan_code="3"' in e for e in executed)
    assert "目标消失" in telemetry.stop_reason

    # 宏序列规整转换验证
    macro_steps = [
        'press_scan_codes(scan_code="1")',
        "sleep(seconds=0.02)",
        "input_mouse_down(button=\"left\")",
        "input_mouse_up(button=\"left\")",
        "sleep(seconds=0.31)",
        'press_scan_codes(scan_code="E")',
    ]
    quantized = quantize_macro_to_rotation(macro_steps, quantize_grid=0.05)
    assert quantized[0] == 'cast_slot(1, "skill")'
    assert "basic_attack(0.6)" in quantized
    assert "combo_link()" in quantized

    # ScriptRunner run_combat 步骤与默认终末地档案验证
    import pytest

    prof_reg = ProfileRegistry(paths=paths)
    paths.game_dir("game_02").mkdir(parents=True, exist_ok=True)
    (paths.game_dir("game_02") / "game.json").write_text('{"id": "game_02", "name": "终末地"}', encoding="utf-8")
    runner = ScriptRunner(overlay=None, profile_registry=prof_reg)
    fake_game = GameProfile("game_02", "终末地")
    with pytest.raises(FileNotFoundError):
        runner.execute_step('run_combat(profile="missing_id")', game=fake_game)

    fresh_paths = AppPaths.for_project(tmp_path / "fresh_repo")
    fresh_paths.game_dir("game_02").mkdir(parents=True, exist_ok=True)
    (fresh_paths.game_dir("game_02") / "game.json").write_text('{"id": "game_02", "name": "终末地"}', encoding="utf-8")
    default_profile = CombatProfileRegistry(paths=fresh_paths).ensure_endfield_default("game_02")
    assert default_profile is not None and default_profile.id == "endfield_default"


def test_combat_and_asset_web_endpoints(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    original_registry = web_app.profile_registry
    registry = ProfileRegistry(paths=paths)
    registry.upsert_game(GameProfile("game_02", "终末地", process_name="endfield.exe"))
    web_app.profile_registry = registry
    client = TestClient(web_app.app, base_url="http://127.0.0.1:8787")

    try:
        ad_res = client.get("/api/combat/adapters")
        assert ad_res.status_code == 200
        assert any(item["id"] == "endfield" for item in ad_res.json()["adapters"])

        # 自动生成终末地默认档案
        list_res = client.get("/api/games/game_02/combat-profiles")
        assert list_res.status_code == 200
        assert any(p["id"] == "endfield_default" for p in list_res.json()["profiles"])

        # 上传人物头像与分类整理
        upload_res = client.post(
            "/api/games/game_02/assets",
            files={"file": ("ember.png", _png_bytes(32, 32, (200, 100, 50)), "image/png")},
            data={"category": "character", "character_name": "余烬", "role": "breaker", "variant": "avatar"},
        )
        assert upload_res.status_code == 200
        uploaded = upload_res.json()["asset"]
        assert uploaded["category"] == "character"
        assert uploaded["relative_path"].startswith("files/characters/")

        patch_res = client.patch(
            f"/api/games/game_02/assets/{uploaded['id']}",
            json={"role": "support", "variant": "portrait"},
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["asset"]["role"] == "support"

        chars_res = client.get("/api/games/game_02/characters")
        assert chars_res.status_code == 200
        assert chars_res.json()["characters"][0]["character_name"] == "余烬"

        q_res = client.post(
            "/api/combat/quantize-macro",
            json={"steps": ['press_scan_codes(scan_code="2")', 'press_scan_codes(scan_code="E")']},
        )
        assert q_res.status_code == 200
        assert q_res.json()["combat_steps"] == ['cast_slot(2, "skill")', "combo_link()"]
    finally:
        web_app.profile_registry = original_registry


def test_bar_fill_state_gates_and_sijueluojie_sync_burst(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    paths.game_dir("game_02").mkdir(parents=True, exist_ok=True)
    (paths.game_dir("game_02") / "game.json").write_text('{"id": "game_02", "name": "终末地"}', encoding="utf-8")

    reg = CombatProfileRegistry(paths=paths)
    profile = reg.ensure_sijueluojie_preset("game_02")
    assert profile is not None and profile.id == "endfield_sijueluojie"

    # 1. 验证 bar_fill 横向技力条在填充 2/3 宽度时的得分精准性
    perception = CombatPerception(paths=paths, game_id="game_02", ocr_provider=lambda *_a: (True, "ok"))
    sp_spec = next(i for i in profile.indicators if i.id == "sp_bar")
    bar_frame = np.zeros((300, 600, 3), dtype=np.uint8)
    # 在 sp_bar 区域 (x: 0.39..0.61 -> 234..366, y: 0.885..0.907 -> 265..272) 左 2/3 涂金色
    x1, x2_two_thirds = 234, 234 + int((366 - 234) * 0.67)
    bar_frame[265:273, x1:x2_two_thirds] = (20, 200, 240)
    sp_reading = perception.evaluate_indicator(bar_frame, sp_spec)
    assert 0.62 <= sp_reading.score <= 0.72
    assert "3 格" in sp_reading.detail

    # 2. 验证「洁尔佩塔 + 洛茜双大协同等待」：
    #    第1帧：只有 1 格技力 + 仅洛茜大招亮(洁哥未亮) -> 不触发双大爆发，wait_until 继续攒技力
    #    第3帧后：技力 >= 2 格 + 洁哥和洛茜双大同时亮起 -> 释放洁哥大招(4) -> E -> 洛茜大招(3) -> E
    frame_idx = {"n": 0}

    def dynamic_frame() -> np.ndarray:
        frame_idx["n"] += 1
        canvas = np.zeros((400, 800, 3), dtype=np.uint8)
        if frame_idx["n"] < 3:
            # 仅填充 1.1 格技力 (约 36%) + 仅 洛茜(3号位) 亮起，洁哥(4号位) 暗
            canvas[354:363, 312 : 312 + int(176 * 0.36)] = (20, 200, 240)
            canvas[338:368, 692:728] = (230, 230, 230)
        else:
            # 技力充到 2.2 格 (73%) + 洁哥(4号位) 与 洛茜(3号位) 双双亮起
            canvas[354:363, 312 : 312 + int(176 * 0.73)] = (20, 200, 240)
            canvas[338:368, 692:728] = (230, 230, 230)
            canvas[338:368, 740:776] = (230, 230, 230)
        return canvas

    executed: list[str] = []
    # 只测试循环与触发协同效果（将 max_loops 设小、去掉起手长延时快速跑完）
    profile.opener_steps = []
    profile.loop_steps = [
        'wait_until(cond="sp_bar>=0.66", timeout=1.5, while_waiting="basic_attack(0.3)")',
        'if_state(cond="sp_bar>=0.34", then="cast_char(\\"诀\\", \\"skill\\"); combo_link()", else="basic_attack(0.4)")',
    ]
    profile.completion.min_loops = 1
    profile.completion.max_loops = 2

    engine = CombatEngine(
        paths=paths,
        frame_provider=dynamic_frame,
        step_executor=lambda expr: executed.append(expr) or True,
        ocr_provider=lambda _roi, pat, _lang: ("击败" in pat, "alive" if "击败" in pat else "none"),
    )
    telemetry = engine.run(profile, timeout_seconds=10.0)
    assert telemetry.trigger_counts.get("burst_gilberta_then_rossi", 0) >= 1
    # 确认释放顺序：4(洁尔佩塔长按大招) 必定早于 3(洛茜长按大招)！
    idx_gilberta = next(i for i, e in enumerate(executed) if 'hold_key(scan_code="4"' in e)
    idx_rossi = next(i for i, e in enumerate(executed) if 'hold_key(scan_code="3"' in e)
    assert idx_gilberta < idx_rossi
    # 且按条件放出诀(1号位)战技
    assert any('press_scan_codes(scan_code="1")' == e for e in executed)

