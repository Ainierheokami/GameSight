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


def test_kill_process_exact_name_avoids_prefix_collision(monkeypatch):
    import os
    import subprocess
    import psutil

    killed: list[int] = []

    class FakeProc:
        def __init__(self, pid: int, name: str) -> None:
            self.info = {"pid": pid, "name": name}
            self._pid = pid

        def kill(self) -> None:
            killed.append(self._pid)

        def terminate(self) -> None:
            killed.append(self._pid)

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1))
    monkeypatch.setattr(
        psutil,
        "process_iter",
        lambda attrs=None: [
            FakeProc(os.getpid(), "games.exe"),
            FakeProc(9001, "gamesight-web.exe"),
            FakeProc(9002, "gamesight-mcp.exe"),
            FakeProc(9003, "Games.exe"),
        ],
    )

    runner = ScriptRunner()
    assert runner.execute_step('kill_process(process_name="games.exe", wait_seconds=0.01)') is True
    assert killed == [9003]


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


def test_while_template_with_initial_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from PIL import Image
    from gamesight.vision.template import TemplateMatcher

    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    img_path = tmp_path / "btn.png"
    Image.new("RGB", (10, 10), "white").save(img_path)

    # Mock capture_screen 返回虚拟图像帧
    monkeypatch.setattr("gamesight.core.capture.capture_screen", lambda: np.zeros((50, 50, 3), dtype=np.uint8))

    executed_counts = []
    registry.upsert_script(
        ScriptProfile("sub_work", game.id, "子动作", steps=('sleep(seconds="0.01")',))
    )

    # 模拟匹配行为：前两次判定未命中，第三次命中；下一次判定（循环判定）未命中以退出
    call_state = {"count": 0}
    def mock_locate_detailed(self, frame, template_path, threshold=0.85, **_kwargs):
        call_state["count"] += 1
        if call_state["count"] < 3:
            return False, 0.3, None, None
        elif call_state["count"] == 3:
            return True, 0.95, None, (5, 5)
        else:
            return False, 0.3, None, None

    monkeypatch.setattr(TemplateMatcher, "locate_detailed", mock_locate_detailed)

    runner = ScriptRunner(profile_registry=registry)
    orig_exec = runner.execute_step
    def hooked_execute_step(step_expr, **kwargs):
        if "sleep" in step_expr:
            executed_counts.append(1)
        return orig_exec(step_expr, **kwargs)
    monkeypatch.setattr(runner, "execute_step", hooked_execute_step)

    # 配置 initial_wait=1.0，在首轮等待中会从未命中变为命中，执行一次后退出
    raw_p = img_path.as_posix()
    while_script = registry.upsert_script(
        ScriptProfile(
            "while_flow",
            game.id,
            "条件循环流",
            steps=(
                f'while_template(path="{raw_p}", initial_wait=1.0, script_id="sub_work", max_iterations=5, interval_seconds=0.01)',
            ),
        )
    )

    assert runner.run_script(while_script, game=game) is True
    assert len(executed_counts) == 1


def test_while_template_initial_wait_timeout_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from PIL import Image
    from gamesight.vision.template import TemplateMatcher

    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    img_path = tmp_path / "btn.png"
    Image.new("RGB", (10, 10), "white").save(img_path)

    monkeypatch.setattr("gamesight.core.capture.capture_screen", lambda: np.zeros((50, 50, 3), dtype=np.uint8))

    registry.upsert_script(
        ScriptProfile("sub_work", game.id, "子动作", steps=('sleep(seconds="0.01")',))
    )

    # 模拟始终未命中
    def mock_locate_detailed(self, frame, template_path, threshold=0.85, **_kwargs):
        return False, 0.3, None, None

    monkeypatch.setattr(TemplateMatcher, "locate_detailed", mock_locate_detailed)
    runner = ScriptRunner(profile_registry=registry)

    # initial_wait 耗尽后，按 continue 策略安全退出
    raw_p = img_path.as_posix()
    while_script = registry.upsert_script(
        ScriptProfile(
            "while_flow_timeout",
            game.id,
            "条件循环流超时",
            steps=(
                f'while_template(path="{raw_p}", initial_wait=0.1, on_failure="continue", script_id="sub_work")',
            ),
        )
    )
    assert runner.run_script(while_script, game=game) is True


def test_while_template_immediate_exit_no_penalty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    import time
    from PIL import Image
    from gamesight.vision.template import TemplateMatcher

    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    img_path = tmp_path / "btn.png"
    Image.new("RGB", (10, 10), "white").save(img_path)

    monkeypatch.setattr("gamesight.core.capture.capture_screen", lambda: np.zeros((50, 50, 3), dtype=np.uint8))

    registry.upsert_script(
        ScriptProfile("sub_work", game.id, "子动作", steps=('sleep(seconds="0.01")',))
    )

    # 模拟：第 1 次匹配成功，第 2 次（循环体内）立即未匹配
    match_seq = [True, False]
    def mock_locate_detailed(self, frame, template_path, threshold=0.85, **_kwargs):
        is_hit = match_seq.pop(0) if match_seq else False
        return (True, 0.95, None, (5, 5)) if is_hit else (False, 0.2, None, None)

    monkeypatch.setattr(TemplateMatcher, "locate_detailed", mock_locate_detailed)
    runner = ScriptRunner(profile_registry=registry)

    # 设置很大的 initial_wait=5.0 和 max_duration=60.0，验证第 2 次判断不会傻等 5 秒，而是即时退出
    raw_p = img_path.as_posix()
    while_script = registry.upsert_script(
        ScriptProfile(
            "while_immediate_exit",
            game.id,
            "即时退出测试",
            steps=(
                f'while_template(path="{raw_p}", initial_wait=5.0, max_duration=60.0, script_id="sub_work", max_iterations=10, interval_seconds=0.01)',
            ),
        )
    )

    t0 = time.monotonic()
    assert runner.run_script(while_script, game=game) is True
    elapsed = time.monotonic() - t0
    # 执行 1 次子动作耗时应远小于 1 秒，绝不应等待 5 秒的 initial_wait
    assert elapsed < 1.0


def test_while_template_legacy_timeout_compatibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    from PIL import Image
    from gamesight.vision.template import TemplateMatcher

    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    img_path = tmp_path / "btn.png"
    Image.new("RGB", (10, 10), "white").save(img_path)

    monkeypatch.setattr("gamesight.core.capture.capture_screen", lambda: np.zeros((50, 50, 3), dtype=np.uint8))

    registry.upsert_script(
        ScriptProfile("sub_work", game.id, "子动作", steps=('sleep(seconds="0.01")',))
    )

    # 模拟匹配成功
    def mock_locate_detailed(self, frame, template_path, threshold=0.85, **_kwargs):
        return True, 0.95, None, (5, 5)

    monkeypatch.setattr(TemplateMatcher, "locate_detailed", mock_locate_detailed)
    runner = ScriptRunner(profile_registry=registry)

    # 使用老参数 timeout="0.1"，验证在达到超时上限后安全退出
    raw_p = img_path.as_posix()
    while_script = registry.upsert_script(
        ScriptProfile(
            "while_legacy",
            game.id,
            "老参数兼容测试",
            steps=(
                f'while_template(path="{raw_p}", timeout="0.1", script_id="sub_work", max_iterations=50, interval_seconds=0.05)',
            ),
        )
    )
    assert runner.run_script(while_script, game=game) is True


