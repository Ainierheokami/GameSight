import pytest
from pathlib import Path
from gamesight.core.script_runner import ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile
from gamesight.storage import AppPaths


def test_run_nested_script(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    registry.upsert_script(ScriptProfile("sub_script", game.id, "子动作", steps=('sleep(seconds="0.01")',)))
    parent_script = registry.upsert_script(ScriptProfile("parent_script", game.id, "主流程", steps=('run_script(script_id="sub_script")',)))

    runner = ScriptRunner(profile_registry=registry)
    success = runner.run_script(parent_script, game=game)
    assert success is True


def test_kill_process_and_close_window():
    runner = ScriptRunner()
    # 测试空进程名或不存在的假进程关闭容错性
    assert runner.execute_step('kill_process: process_name="non_existent_fake_app.exe", wait_seconds=0.01') is True
    assert runner.execute_step('close_window: process_name="non_existent_fake_app.exe"') is True


def test_recursion_protection(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    registry.upsert_script(ScriptProfile("cycle_a", game.id, "循环A", steps=('run_script(script_id="cycle_b")',)))
    registry.upsert_script(ScriptProfile("cycle_b", game.id, "循环B", steps=('run_script(script_id="cycle_a")',)))

    runner = ScriptRunner(profile_registry=registry)
    parent = registry.scripts()[0]
    success = runner.run_script(parent, game=game)
    assert success is False
    status = runner.get_status()
    assert status.status == "failed"
    assert "超过最大深度限制" in (status.error_message or "")


def test_loop_action(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    registry.upsert_script(ScriptProfile("worker", game.id, "工作步骤", steps=('sleep(seconds="0.01")',)))
    loop_script = registry.upsert_script(
        ScriptProfile("main_loop", game.id, "主循环", steps=('loop(script_id="worker", count=3, interval_seconds=0.01)',))
    )

    runner = ScriptRunner(profile_registry=registry)
    assert runner.run_script(loop_script, game=game) is True


def test_single_step_run(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    runner = ScriptRunner(profile_registry=registry)
    assert runner.run_single_step('sleep(seconds="0.01")', game=game) is True
