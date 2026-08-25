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


def test_skip_script_failure_strategy(tmp_path: Path) -> None:
    from gamesight.profiles import TaskProfile
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    # 脚本 1：第一步找不存在的素材并设置 on_failure="skip_script"，第二步为报错（若未跳过则会执行并失败）
    script1 = registry.upsert_script(
        ScriptProfile(
            "s1",
            game.id,
            "第一步脚本",
            steps=(
                'find_template(path="non_existent_fake.png", on_failure="skip_script")',
                'custom(expression="invalid_call()")',
            ),
        )
    )

    # 脚本 2：正常休眠
    script2 = registry.upsert_script(
        ScriptProfile("s2", game.id, "第二步脚本", steps=('sleep(seconds="0.01")',))
    )

    # 任务流水线：按序执行 s1 -> s2
    task = registry.upsert_task(
        TaskProfile(
            "pipeline_task",
            game.id,
            "流水线任务",
            scripts=(
                {"script_id": "s1", "enabled": True},
                {"script_id": "s2", "enabled": True},
            ),
        )
    )

    runner = ScriptRunner(profile_registry=registry)
    scripts_map = {s.id: s for s in registry.scripts()}
    # 期望：s1 中第一步触发 skip_script 正常提前结束（跳过 s1 的第二步），随后流水线继续执行 s2 并整体成功完成
    success = runner.run_task(task, scripts_map=scripts_map)
    assert success is True

