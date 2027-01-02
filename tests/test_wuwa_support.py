"""鸣潮：按名字认出来、结晶单质的推算、切人连招。"""

import json
import re
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight.combat import CombatEngine, CombatProfileRegistry
from gamesight.combat.adapters import adapter_for_game, get_combat_adapter
from gamesight.input import combo
from gamesight.stamina import StaminaManager
from gamesight.storage import AppPaths

HOUR = 3600.0
T0 = 1_000_000.0


@pytest.fixture
def paths(tmp_path):
    made = AppPaths.for_project(tmp_path)
    for game_id, name in (("game_07", "鸣潮"), ("game_08", "别的游戏")):
        made.game_dir(game_id).mkdir(parents=True, exist_ok=True)
        (made.game_dir(game_id) / "game.json").write_text(json.dumps({"id": game_id, "name": name}), encoding="utf-8")
    return made


def test_stamina_preset_follows_the_name(paths) -> None:
    manager = StaminaManager(paths=paths)
    assert (manager.get("game_07").max_stamina, manager.get("game_07").overflow_max) == (240, 480)
    assert manager.get("game_08").overflow_max == 0 and not manager.get("game_08").target_options


def test_overflow_grows_only_after_full(paths) -> None:
    manager = StaminaManager(paths=paths)
    manager.calibrate("game_07", 230, overflow=58, now=T0)  # 一小时后回满
    at = lambda hours: manager.get("game_07").estimate_overflow(now=T0 + hours * HOUR)
    assert [at(0.9), at(1.0), at(2.0), at(3.0), at(500)] == [58, 58, 63, 68, 480]
    told = manager.telemetry("game_07", now=T0 + 2 * HOUR)
    assert told["estimated_overflow"] == 63 and told["seconds_to_overflow_full"] == round((480 - 58) * 720 - HOUR)
    manager.record_consumption("game_07", 120, now=T0 + 2 * HOUR)  # 花掉以后不再涨，攒下的留着
    assert at(3.0) == 63 and manager.get("game_07").estimate_stamina(now=T0 + 3 * HOUR) == 130


def test_settings_save_keeps_what_was_read(paths) -> None:
    manager = StaminaManager(paths=paths)
    manager.calibrate("game_07", 23, overflow=178, now=T0)
    cfg = manager.get("game_07")
    cfg.overflow_at, cfg.last_known_overflow, cfg.trigger_stamina = 0.0, 0, 200
    assert manager.upsert(cfg).last_known_overflow == 178


def test_not_read_yet_is_not_zero(paths) -> None:
    told = StaminaManager(paths=paths).telemetry("game_07", now=T0)
    assert told["overflow_known"] is False and told["estimated_overflow"] == 0


def test_every_wuwa_action_is_a_playable_combo(paths) -> None:
    registry = CombatProfileRegistry(paths=paths)
    registry.ensure_default("game_07", "鸣潮")
    registry.ensure_default("game_08", "别的游戏")
    assert registry.list_profiles("game_08") == []
    profile = registry.get("game_07", "wuwa_default")
    adapter = adapter_for_game("game_07", "鸣潮")
    steps = [*profile.opener_steps, *profile.loop_steps, *profile.triggers[0].steps, "combo_link()", "switch_slot(2)", 'combo(keys="1 0.2 中键 R 1.5")']
    for step in steps:
        for made in adapter.resolve_step(step, profile, tempo=1.3):
            combo.parse(re.fullmatch(r'combo\(keys="(.+)"\)', made)[1], lambda key: 1)
    assert adapter.resolve_step('cast_slot(3, "ultimate")', profile) == ['combo(keys="3 0.60 R 2.50")']
    assert get_combat_adapter("wuwa") is adapter and adapter_for_game("game_02").info.id == "endfield"


def test_fight_heals_when_red_and_stops_when_cleared(paths) -> None:
    registry = CombatProfileRegistry(paths=paths)
    registry.ensure_default("game_07", "鸣潮")
    profile = registry.get("game_07", "wuwa_default")
    calm = np.zeros((1080, 1920, 3), np.uint8)
    hurt = calm.copy()
    hurt[1030:1040, 800:840] = (30, 30, 200)
    now, done = [0.0], []
    alive = lambda roi, pattern, lang: (len(done) < 12, "")
    engine = CombatEngine(
        paths=paths, frame_provider=lambda: hurt if len(done) < 4 else calm, step_executor=lambda step: done.append(step) or True,
        ocr_provider=alive, clock=lambda: now.__setitem__(0, now[0] + 0.5) or now[0],
    )
    result = engine.run(profile)
    assert result.trigger_counts == {"heal_low_hp": 1} and "目标消失" in result.stop_reason and result.loops_completed < 5


def test_a_cutscene_hiding_the_text_is_not_the_end(paths) -> None:
    """放大招的过场把文字藏起来几秒，不能当成打完了；真清完了才停。"""
    registry = CombatProfileRegistry(paths=paths)
    registry.ensure_default("game_07", "鸣潮")
    profile = registry.get("game_07", "wuwa_default")
    now, done = [0.0], []

    def act(step: str) -> bool:
        done.append(step)
        now[0] += 1.5
        return True

    seen = lambda _roi, _pattern, _lang: (now[0] < 40 and not 15 <= now[0] < 21, "")
    engine = CombatEngine(paths=paths, frame_provider=lambda: np.zeros((1080, 1920, 3), np.uint8), step_executor=act, ocr_provider=seen, clock=lambda: now[0])
    result = engine.run(profile)
    assert "目标消失" in result.stop_reason and 47 <= result.duration_seconds < 53
    profile.completion.absent_seconds = 0.0
    now[0] = 0.0
    assert engine.run(profile).duration_seconds < 22, "不设时长就会被过场骗到"


def test_text_indicators_really_ask_the_reader(tmp_path, monkeypatch) -> None:
    """认字的战斗指标走真的读字接口，不是只在测试里换掉才能跑。"""
    from gamesight.combat.perception import CombatPerception
    from gamesight.vision import ocr
    from gamesight.core.contracts import Rect

    line = ocr.TextLine("清理无音区 0/4", 0.97, Rect(5, 5, 90, 20), ())
    monkeypatch.setattr(ocr.text_reader, "read", lambda *_args, **_options: [line])
    look = CombatPerception(paths=SimpleNamespace(), game_id="wuwa")._default_ocr_check
    picture = np.zeros((40, 120, 3), np.uint8)
    assert look(picture, "清理无音区", "")[0] is True
    assert look(picture, "挑战成功", "")[0] is False
