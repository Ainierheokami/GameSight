import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gamesight import mcp_artifacts, mcp_server
from gamesight.core.script_runner import ExecutionStatus, ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import AppPaths


def test_task_execution_retains_parent_task_identity_on_success(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    s1 = registry.upsert_script(ScriptProfile("sub_1", game.id, "子脚本1", steps=('sleep(seconds="0.01")',)))
    s2 = registry.upsert_script(ScriptProfile("sub_2", game.id, "子脚本2", steps=('sleep(seconds="0.01")',)))
    task = registry.upsert_task(TaskProfile("main_task", game.id, "流水线任务", scripts=("sub_1", "sub_2")))

    runner = ScriptRunner(profile_registry=registry)
    scripts_map = {s.id: s for s in registry.scripts()}
    success = runner.run_task(task, scripts_map=scripts_map)

    assert success is True
    status = runner.get_status()
    assert status.runner_type == "task"
    assert status.target_id == "main_task"
    assert status.target_name == "流水线任务"
    assert status.status == "completed"
    assert status.is_running is False


def test_task_execution_fails_with_child_script_error(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    s1 = registry.upsert_script(ScriptProfile("sub_1", game.id, "子脚本1", steps=('sleep(seconds="0.01")',)))
    s2 = registry.upsert_script(
        ScriptProfile("sub_2", game.id, "子脚本2", steps=('run_script(script_id="nonexistent_missing_script")',))
    )
    task = registry.upsert_task(TaskProfile("starrail_task_01", game.id, "星铁日常", scripts=("sub_1", "sub_2")))

    runner = ScriptRunner(profile_registry=registry)
    scripts_map = {s.id: s for s in registry.scripts()}
    success = runner.run_task(task, scripts_map=scripts_map)

    assert success is False
    status = runner.get_status()
    assert status.runner_type == "task"
    assert status.target_id == "starrail_task_01"
    assert status.target_name == "星铁日常"
    assert status.status == "failed"
    assert status.is_running is False
    assert status.failed_step_index == 2
    assert "sub_2" in (status.failed_step_expr or "")
    assert status.error_message is not None


def test_standalone_script_execution_semantics(tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    s1 = registry.upsert_script(ScriptProfile("single_script", game.id, "单脚本", steps=('sleep(seconds="0.01")',)))
    runner = ScriptRunner(profile_registry=registry)
    success = runner.run_script(s1, game=game)

    assert success is True
    status = runner.get_status()
    assert status.runner_type == "script"
    assert status.target_id == "single_script"
    assert status.target_name == "单脚本"
    assert status.status == "completed"
    assert status.is_running is False


def test_mcp_observe_task_failure_not_stale(monkeypatch, tmp_path: Path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("test_game", "测试游戏"))

    s1 = registry.upsert_script(ScriptProfile("sub_1", game.id, "子脚本1", steps=('sleep(seconds="0.01")',)))
    s2 = registry.upsert_script(
        ScriptProfile("sub_2", game.id, "子脚本2", steps=('run_script(script_id="nonexistent_missing_script")',))
    )
    task = registry.upsert_task(TaskProfile("starrail_task_01", game.id, "星铁日常", scripts=("sub_1", "sub_2")))

    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    fake_artifacts = SimpleNamespace(
        save_run_artifacts=lambda run_id, **kwargs: {
            "directory": str(tmp_path / run_id),
            "files": {"result": "result.json", "report": "report.log"},
        },
        artifact_base_url=lambda: "http://127.0.0.1:8888",
        artifact_path=mcp_artifacts.artifact_path,
    )
    monkeypatch.setattr(mcp_server, "mcp_artifacts", fake_artifacts)

    runner = ScriptRunner(profile_registry=registry)
    monkeypatch.setattr(mcp_server, "script_runner", runner)

    started = mcp_server.start_run("starrail_task_01")
    run_id = started["run_id"]

    deadline = time.time() + 5.0
    result = None
    while time.time() < deadline:
        res = mcp_server.get_run_result(run_id, wait_seconds=0)
        if res.get("state") != "running":
            result = res
            break
        time.sleep(0.1)

    assert result is not None
    assert result["state"] == "failed"
    assert result["success"] is False
    assert result["target_id"] == "starrail_task_01"
    assert "sub_2" in str(result.get("failed_step_expr") or "") or "子脚本2" in str(result.get("failed_step_expr") or "")
    continuation = result.get("async_continuation", {})
    assert continuation.get("terminal") is True
    assert continuation.get("state") == "failed"
