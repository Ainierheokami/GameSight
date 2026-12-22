"""启动阶段游戏卡死：自动关掉重开一次；进了游戏以后卡死只报告，并说清楚怎么接着跑。"""

from types import SimpleNamespace

import pytest

from gamesight import mcp_server
from gamesight.core import script_runner
from gamesight.core.run_params import launch_phase
from gamesight.core.script_runner import ExecutionStatus, GameHungError, ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import AppPaths


@pytest.fixture
def play(tmp_path, monkeypatch):
    registry = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    registry.upsert_game(GameProfile("g", "游戏", process_name="g.exe", launch_script="start"))
    for name in ("open", "login", "daily"):
        registry.upsert_script(ScriptProfile(name, "g", name, steps=(f'sleep(seconds="{name}")',)))
    registry.upsert_script(
        ScriptProfile("start", "g", "启动", steps=('run_script(script_id="open")', 'run_script(script_id="login")'))
    )
    registry.upsert_task(TaskProfile("t", "g", "每日", scripts=("open", "login", "daily")))
    runner = ScriptRunner(profile_registry=registry)
    run = SimpleNamespace(runner=runner, registry=registry, steps=[], closed=[], hang=[], alive=False)
    original = ScriptRunner.execute_step

    def step(self, expr, *args, **kwargs):
        if expr.startswith("run_script"):
            return original(self, expr, *args, **kwargs)
        name = expr.split('"')[1]
        run.steps.append(name)
        if name in run.hang:
            run.hang.remove(name)
            raise GameHungError("窗口没有响应")
        return True

    monkeypatch.setattr(ScriptRunner, "execute_step", step)
    monkeypatch.setattr(ScriptRunner, "close_game", lambda self, game, **_: run.closed.append(game.id))
    monkeypatch.setattr(script_runner, "_process_is_running", lambda _name: run.alive)
    monkeypatch.setattr(script_runner, "_CLOSE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(script_runner, "_capture_error_snapshot", lambda *_: None)
    run.task = lambda **kw: runner.run_task(registry.tasks()[0], {s.id: s for s in registry.scripts()}, **kw)
    run.script = lambda name: runner.run_script(next(s for s in registry.scripts() if s.id == name))
    return run


def test_launch_phase_is_the_launch_script_and_what_it_calls(play) -> None:
    game = play.registry.games()[0]
    assert launch_phase(play.registry, game) == ["start", "open", "login"]
    assert launch_phase(play.registry, SimpleNamespace(launch_script="")) == []


def test_hang_while_logging_in_reopens_the_game_and_finishes(play) -> None:
    play.hang = ["login"]
    assert play.task()
    assert play.steps == ["open", "login", "open", "login", "daily"]
    status = play.runner.get_status()
    assert play.closed == ["g"] and status.status == "completed" and status.relaunches == 1
    assert [item["outcome"] for item in status.script_outcomes] == ["completed"] * 3
    assert (status.total_steps, status.current_step_index) == (3, 3)


def test_second_hang_is_reported(play) -> None:
    play.hang = ["login", "login"]
    assert not play.task()
    status = play.runner.get_status()
    assert play.closed == ["g"] and status.status == "failed" and status.game_hung


def test_resuming_at_login_still_goes_back_to_opening_the_game(play) -> None:
    play.hang = ["login"]
    assert play.task(from_script="login")
    assert play.steps == ["login", "open", "login", "daily"]


def test_hang_after_entering_the_game_is_not_restarted(play) -> None:
    play.hang = ["daily"]
    assert not play.task()
    assert play.closed == [] and play.runner.get_status().game_hung


def test_launch_script_on_its_own_also_reopens(play) -> None:
    play.hang = ["login"]
    assert play.script("start")
    assert play.steps == ["open", "login", "open", "login"] and play.runner.get_status().status == "completed"


def test_game_that_will_not_close_fails_instead_of_looping(play) -> None:
    for run in (play.task, lambda: play.script("start")):
        play.hang, play.alive = ["login"], True
        assert not run()
        status = play.runner.get_status()
        assert status.status == "failed" and not status.is_running and "进程还在" in status.error_message


@pytest.mark.parametrize(("failed", "tools", "from_script"), [("login", ["close_game"], None), ("daily", ["close_game", "launch_game"], "daily")])
def test_hung_result_says_how_to_continue(play, monkeypatch, failed, tools, from_script) -> None:
    monkeypatch.setattr(mcp_server, "profile_registry", play.registry)
    status = ExecutionStatus(status="failed", game_hung=True)
    hint = mcp_server._rescue_hint({"target_id": "t", "kind": "task"}, status, [{"script_id": failed, "outcome": "failed"}])
    assert [name for name in ("close_game", "launch_game") if name in hint["next"]] == tools
    assert hint["resume"]["args"].get("from_script") == from_script
