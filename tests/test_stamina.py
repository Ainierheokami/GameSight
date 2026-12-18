"""智能清体力、材料去向配置与体力回复定时调度的单元测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import time

from fastapi.testclient import TestClient
import numpy as np
import pytest

from gamesight.core.script_runner import ScriptRunner, SkipScriptException
from gamesight.profiles import ProfileRegistry, ScriptProfile
from gamesight.stamina import (
    GameStaminaConfig,
    StaminaManager,
    StaminaScheduler,
    StaminaTargetOption,
    build_stamina_clear_plan,
    in_quiet_hours,
    next_scheduled_timestamp,
    parse_stamina_from_lines,
    read_stamina_from_frame,
)
from gamesight.storage import AppPaths


def test_parse_stamina_prefers_pair_near_expected_max() -> None:
    lines = ["每日活跃 400/500", "开拓力", "218 / 300", "UID: 100234567"]
    assert parse_stamina_from_lines(lines, expected_max=300) == (218, 300)

    endfield_lines = ["162/200", "经验 12/80"]
    assert parse_stamina_from_lines(endfield_lines, expected_max=200) == (162, 200)


def test_read_stamina_from_frame_with_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    parsed = read_stamina_from_frame(
        frame,
        region="0.68 0.02 0.25 0.14",
        expected_max=300,
        ocr_lines_provider=lambda _f, _r, _l: ["186/300"],
    )
    assert parsed == (186, 300)

    import gamesight.vision.ocr as ocr_mod
    from gamesight.stamina import read_stamina_details_from_frame

    monkeypatch.setattr(
        ocr_mod.text_reader,
        "read",
        lambda _img, region=None, lang="": [SimpleNamespace(text="258/300"), SimpleNamespace(text="下一点回复 04:12")],
    )
    det = read_stamina_details_from_frame(frame, region="0.68 0.02 0.25 0.14", expected_max=300)
    assert det == (258, 300, 252.0)


def test_build_stamina_clear_plan_splits_batches_and_respects_reserve() -> None:
    cfg = GameStaminaConfig(
        game_id="starrail",
        stamina_name="开拓力",
        max_stamina=300,
        reserve_stamina=20,
    )
    target = StaminaTargetOption(
        id="calyx_gold_exp",
        label="漫游指南",
        cost_per_unit=10,
        max_batch=24,
    )

    plan = build_stamina_clear_plan(cfg, target, observed_stamina=295, observed_max=300)
    # 295 留存 20 后可用 275 -> 27 波 -> 拆分为 [24, 3] 两场，预计余 25
    assert plan.should_run is True
    assert plan.total_units == 27
    assert plan.batches == [24, 3]
    assert plan.remainder_stamina == 25

    low_plan = build_stamina_clear_plan(cfg, target, observed_stamina=28, observed_max=300)
    # 28 - 20 = 8 < 10，跳过清体力
    assert low_plan.should_run is False
    assert low_plan.batches == []


def test_stamina_manager_estimation_and_quiet_hours(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    mgr = StaminaManager(paths=paths)
    t0 = 1_700_000_000.0
    mgr.calibrate("starrail", 100, max_stamina=300, now=t0)

    # 6 分钟恢复 1 点，300 分钟后应增长 50 点 -> 150 点
    tel = mgr.telemetry("starrail", now=t0 + 300 * 60.0)
    assert tel["estimated_stamina"] == 150
    assert tel["seconds_to_full"] == 150 * 360

    lt_mid = time.mktime((2026, 12, 18, 2, 30, 0, 4, 352, -1))
    lt_day = time.mktime((2026, 12, 18, 12, 0, 0, 4, 352, -1))
    assert in_quiet_hours("01:00-07:30", now=lt_mid) is True
    assert in_quiet_hours("01:00-07:30", now=lt_day) is False


def test_scheduler_triggers_and_defers_when_busy(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    mgr = StaminaManager(paths=paths)
    t0 = time.mktime((2026, 12, 18, 14, 0, 0, 4, 352, -1))

    cfg = mgr.get("starrail")
    cfg.schedule_enabled = True
    cfg.schedule_mode = "stamina_threshold"
    cfg.trigger_stamina = 200
    cfg.quiet_hours = "01:00-07:30"
    mgr.upsert(cfg)
    mgr.calibrate("starrail", 210, now=t0)

    busy = {"flag": True}
    calls: list[str] = []
    scheduler = StaminaScheduler(
        manager=mgr,
        game_ids_provider=lambda: ["starrail"],
        is_busy_provider=lambda: busy["flag"],
        trigger_callback=lambda c: (calls.append(c.game_id) or True, "started"),
    )

    # 正忙时不拉起，也不记为 triggered
    assert scheduler.check_once(now=t0 + 5) == []
    assert calls == []

    # 过了 2 分钟重试延迟且空闲后应顺利触发
    busy["flag"] = False
    triggered = scheduler.check_once(now=t0 + 130)
    assert len(triggered) == 1
    assert calls == ["starrail"]

    # 刚运行完在冷却期内，不应在同一小时反复连发
    next_ts = next_scheduled_timestamp(mgr.get("starrail"), now=t0 + 140)
    assert next_ts is not None and next_ts > t0 + 140


def test_script_runner_smart_clear_stamina_executes_batches_and_calibrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    registry.ensure_defaults()

    mgr = StaminaManager(paths=paths)
    mgr.select_target("starrail", "calyx_gold_lc")

    runner = ScriptRunner(overlay=None, profile_registry=registry)
    executed_steps: list[str] = []

    monkeypatch.setattr(runner, "_latest_match_frame", lambda: (np.zeros((1080, 1920, 3), dtype=np.uint8), 1, None))
    import gamesight.stamina as stamina_pkg
    import gamesight.stamina.ocr_reader as ocr_reader_mod

    monkeypatch.setattr(
        ocr_reader_mod,
        "read_stamina_from_frame",
        lambda *_args, **_kwargs: (255, 300),
    )
    monkeypatch.setattr(
        stamina_pkg,
        "read_stamina_from_frame",
        lambda *_args, **_kwargs: (255, 300),
    )

    def _fake_exec(expr: str, **_kwargs) -> bool:
        executed_steps.append(expr)
        return True

    monkeypatch.setattr(runner, "execute_step", _fake_exec)

    game = SimpleNamespace(id="starrail", name="崩坏：星穹铁道", ocr_lang="zh")
    ok = runner._execute_smart_clear_stamina(
        {"on_failure": "skip_script"},
        game=game,
        stop_event=runner._stop_event,
        depth=0,
        max_depth=10,
    )
    assert ok is True
    assert any("拟造花萼（金）" in s for s in executed_steps)
    assert any("nth=2" in s for s in executed_steps)
    assert sum(1 for s in executed_steps if s == "click(x=1840, y=888)") == 23
    after = StaminaManager(paths=paths).get("starrail")
    assert after.last_known_stamina == 5
    assert after.last_run_status == "succeeded"

    monkeypatch.setattr(ocr_reader_mod, "read_stamina_from_frame", lambda *_args, **_kwargs: (5, 300))
    monkeypatch.setattr(stamina_pkg, "read_stamina_from_frame", lambda *_args, **_kwargs: (5, 300))
    with pytest.raises(SkipScriptException):
        runner._execute_smart_clear_stamina(
            {"on_failure": "skip_script"},
            game=game,
            stop_event=runner._stop_event,
            depth=0,
            max_depth=10,
        )


def test_web_api_stamina_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gamesight.web.app as web_app

    paths = AppPaths.for_project(tmp_path)
    test_mgr = StaminaManager(paths=paths)
    monkeypatch.setattr(web_app, "stamina_manager", test_mgr)

    client = TestClient(web_app.app)
    resp = client.get("/api/stamina/status")
    assert resp.status_code == 200
    data = resp.json()
    assert any(item["game_id"] == "starrail" for item in data["games"])

    upd = client.put(
        "/api/games/starrail/stamina",
        json={
            "selected_target_id": "cavern_relic",
            "schedule_enabled": True,
            "schedule_mode": "stamina_threshold",
            "trigger_stamina": 220,
        },
    )
    assert upd.status_code == 200
    assert upd.json()["stamina"]["selected_target_id"] == "cavern_relic"
    assert upd.json()["stamina"]["trigger_stamina"] == 220

    add_opt = client.post(
        "/api/games/starrail/stamina/target-options",
        json={
            "id": "custom_trace",
            "label": "自定义行迹材料",
            "category": "拟造花萼（赤）",
            "entry_text": "拟造花萼（赤）",
            "entry_nth": 2,
            "cost_per_unit": 10,
            "max_batch": 24,
            "select": True,
        },
    )
    assert add_opt.status_code == 200
    assert add_opt.json()["stamina"]["selected_target_id"] == "custom_trace"

    cal = client.post("/api/games/starrail/stamina/calibrate", json={"current_stamina": 188})
    assert cal.status_code == 200
    assert cal.json()["stamina"]["estimated_stamina"] == 188
    assert cal.json()["alignment"]["observed"] == 188


def test_offline_phase_lock_consumption_and_error_tracking(tmp_path: Path) -> None:
    from gamesight.stamina import parse_recovery_countdown_from_lines

    assert parse_recovery_countdown_from_lines(["距离下一点恢复 02:30"], recovery_seconds=360.0) == 150.0
    assert parse_recovery_countdown_from_lines(["下次恢复：04分钟21秒"], recovery_seconds=360.0) == 261.0
    assert parse_recovery_countdown_from_lines(["全部恢复 01:02:15"], recovery_seconds=360.0) == 135.0

    paths = AppPaths.for_project(tmp_path)
    mgr = StaminaManager(paths=paths)
    t0 = 1_700_000_000.0
    # T=t0 时读到 100/300 且还有 120s 恢复下一点 -> 说明周期已走了 240s，anchor = t0 - 240
    cfg = mgr.calibrate("starrail", 100, max_stamina=300, next_point_in_seconds=120.0, now=t0)
    assert cfg.phase_locked is True
    assert abs(cfg.cycle_anchor_at - (t0 - 240.0)) < 1e-3

    # 经过 120 秒应精确涨到 101 点
    assert mgr.get("starrail").estimate_stamina(now=t0 + 119.0) == 100
    assert mgr.get("starrail").estimate_stamina(now=t0 + 120.0) == 101

    # 离线 6 小时零 120 秒后（相当于 +60 点 + 再等 0s -> +61 点）重连
    t1 = t0 + 6 * 3600 + 120.0
    assert mgr.get("starrail").estimate_stamina(now=t1) == 161

    # 假设打了一把 40 体力副本（未满仓消耗），应扣减到 121 且相位保持零漂移
    after_clear = mgr.record_consumption("starrail", 40, now=t1 + 60.0)
    assert after_clear.last_known_stamina == 121
    # 再过 300s 恰好凑满下一个 360s（60s + 300s），应准确涨到 122
    assert after_clear.estimate_stamina(now=t1 + 359.0) == 121
    assert after_clear.estimate_stamina(now=t1 + 360.0) == 122

    # 重新实例化 StaminaManager 模拟服务进程重启，验证硬盘持久化与对齐误差追踪
    mgr_rebooted = StaminaManager(paths=paths)
    synced = mgr_rebooted.calibrate("starrail", 122, now=t1 + 360.0)
    assert synced.last_prediction_error == 0
    assert synced.sync_samples >= 1
    assert synced.avg_abs_error == 0.0

