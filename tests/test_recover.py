"""任务跑到一半游戏断了：说得清是闪退、掉线才重新登录接着跑，其他情况都停下说明。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from gamesight.core import recover_run, script_runner
from gamesight.core.recover_run import is_crash_code
from gamesight.core.recovery import GameInterrupted, normalize_recover
from gamesight.core.run_reports import compose_summary
from gamesight.core.script_runner import ScriptRunner, SkipScriptException
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import AppPaths

CRASH = 0xC0000005


@pytest.fixture
def play(tmp_path, monkeypatch):
    """events：某个脚本第几次跑到时发生什么；游戏的进程、窗口、画面都是假的。"""
    registry = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    registry.upsert_game(GameProfile("g", "游戏", process_name="g.exe", launch_script="start"))
    for name in ("open", "login", "enter", "fight", "claim"):
        registry.upsert_script(ScriptProfile(name, "g", name, steps=(f'sleep(seconds="{name}")',)))
    registry.upsert_script(
        ScriptProfile("start", "g", "启动", steps=('run_script(script_id="open")', 'run_script(script_id="login")'))
    )
    runner = ScriptRunner(profile_registry=registry)
    run = SimpleNamespace(
        runner=runner, registry=registry, steps=[], events={}, process=False, window=False, code=None, pid=0, screen="world", clock=0.0
    )

    class Watch:
        def __init__(self):
            self.pid = 0

        def refresh(self, _name):
            if run.process and self.pid != run.pid:
                self.pid = run.pid

        def exited(self):
            return bool(self.pid) and (not run.process or self.pid != run.pid)

        def exit_code(self):
            return run.code

        def close(self):
            pass

    def start_game():
        run.process = run.window = True
        run.pid += 1
        run.screen = "world"

    def die(code=CRASH):
        run.process = run.window = False
        run.code = code
        raise script_runner.GameNotRunningError("「游戏」没开着，拍不到画面")

    run.start_game, run.die = start_game, die
    original = ScriptRunner.execute_step

    def step(self, expr, *args, **kwargs):
        if expr.startswith("run_script"):
            return original(self, expr, *args, **kwargs)
        name = expr.split('"')[1]
        run.steps.append(name)
        if name == "open":
            self._allow_launch(registry.games()[0])
            if not run.process:
                start_game()
        if name == "login":
            run.screen = "world"
        happen = run.events.get(name)
        if happen:
            happen.pop(0)()
        return True

    def sleep(seconds):
        run.clock += max(seconds, 0.01)

    monkeypatch.setattr(ScriptRunner, "execute_step", step)
    monkeypatch.setattr(ScriptRunner, "_screen_rules", lambda *_: [])
    monkeypatch.setattr(ScriptRunner, "_recognize_screen", lambda *_: (SimpleNamespace(id=run.screen, name=run.screen), []))
    monkeypatch.setattr(script_runner, "_process_is_running", lambda _name: run.process)
    monkeypatch.setattr(script_runner, "_find_window_by_process", lambda *_: 1 if run.window else None)
    monkeypatch.setattr(script_runner, "_capture_error_snapshot", lambda *_: None)
    monkeypatch.setattr(recover_run, "time", SimpleNamespace(monotonic=lambda: run.clock, sleep=sleep, time=lambda: 1.0))
    real_plan = recover_run.RecoverPlan
    monkeypatch.setattr(recover_run, "RecoverPlan", lambda limit, enter: real_plan(limit, enter, watch=Watch()))

    def task(recover=None, scripts=("open", "enter", "fight", "claim"), **kwargs):
        recover = {"enabled": True, "enter": "enter"} if recover is None else recover
        saved = registry.upsert_task(TaskProfile("t", "g", "任务", scripts=scripts, recover=recover))
        return runner.run_task(saved, {item.id: item for item in registry.scripts()}, **kwargs)

    run.task = task
    run.status = runner.get_status
    return run


def test_crash_logs_in_again_and_carries_on_from_the_broken_script(play) -> None:
    play.events["fight"] = [play.die, lambda: None]
    assert play.task()
    assert play.steps == ["open", "enter", "fight", "open", "login", "enter", "fight", "claim"]
    status = play.status()
    assert status.status == "completed" and (status.current_step_index, status.total_steps) == (4, 4)
    assert [item["script_id"] for item in status.recoveries] == ["fight"] and "0xC0000005" in status.recoveries[0]["reason"]


def test_off_by_default(play) -> None:
    play.events["fight"] = [play.die]
    assert not play.task(recover={})
    assert play.steps == ["open", "enter", "fight"] and play.status().recoveries == []


@pytest.mark.parametrize(
    ("code", "says"), [(0, "正常退出"), (1, "分不清"), (0xC000013A, "分不清"), (None, "查不到")]
)
def test_unclear_or_closed_by_hand_is_left_closed(play, code, says) -> None:
    play.events["fight"] = [lambda: play.die(code)]
    assert not play.task()
    assert play.steps[-1] == "fight" and says in play.status().error_message and not play.process


def test_closing_from_gamesight_is_not_undone(play) -> None:
    def closed():
        play.runner._note_closed(play.registry.games()[0], "user")
        play.die()

    play.events["fight"] = [closed]
    assert not play.task()
    assert play.steps[-1] == "fight" and "手动关掉" in play.status().error_message


def test_closing_it_again_while_recovering_stops_there(play) -> None:
    def closed():
        play.runner._note_closed(play.registry.games()[0], "user")

    def die_then_close():
        try:
            play.die()
        finally:
            closed()

    play.events["fight"] = [play.die]
    play.events["login"] = [die_then_close]
    assert not play.task()
    assert play.steps == ["open", "enter", "fight", "open", "login"]


def test_stop_wins_over_recovery(play) -> None:
    def stopped():
        play.runner.stop()
        play.die()

    play.events["fight"] = [stopped]
    assert not play.task()
    assert play.steps[-1] == "fight" and play.status().status == "stopped" and play.status().recoveries == []


def test_a_script_that_never_notices_the_crash_is_reported_and_failed(play, monkeypatch) -> None:
    """闪退后线程卡在系统调用里：记下停在哪、判失败，不一直显示在跑。"""
    monkeypatch.setattr(recover_run, "_REACTION_POLL_SECONDS", 0.01)
    logs, seen = [], []
    monkeypatch.setattr(recover_run.log_service, "error", lambda _kind, text, *_: logs.append(text))

    def wedged_in_a_system_call():
        play.process = play.window = False
        play.code = CRASH
        for _ in range(400):
            play.clock += 1.0
            threading.Event().wait(0.01)
            if not play.status().is_running:
                break
        seen.append(play.status())

    play.events["fight"] = [wedged_in_a_system_call]
    assert not play.task()
    assert seen[0].status == "failed" and "卡住" in seen[0].error_message
    assert any("wedged_in_a_system_call" in text for text in logs)


def test_gives_up_after_the_limit(play) -> None:
    play.events["fight"] = [play.die] * 5
    assert not play.task(recover={"enabled": True, "limit": 2})
    assert play.steps.count("fight") == 3 and len(play.status().recoveries) == 2 and "到上限" in play.status().error_message


def test_left_the_match_goes_back_in_without_logging_in(play) -> None:
    def left():
        raise GameInterrupted("对局中断：现在在大世界", kind="left")

    play.events["fight"] = [left, lambda: None]
    assert play.task()
    assert play.steps == ["open", "enter", "fight", "enter", "fight", "claim"]


def test_back_at_title_logs_in_once_but_never_fights_over_the_account(play) -> None:
    def title():
        play.screen = "title"
        raise RuntimeError("找不到按钮")

    play.events["fight"] = [title, title]
    assert not play.task()
    assert play.steps == ["open", "enter", "fight", "open", "login", "enter", "fight"]
    assert "别的设备" in play.status().error_message


def test_expected_failure_is_not_taken_for_a_disconnect(play) -> None:
    def expected():
        play.screen = "title"
        error = RuntimeError("账号在别处登录")
        error.expected = True
        raise error

    play.events["fight"] = [expected]
    assert not play.task()
    assert play.steps[-1] == "fight" and play.status().error_message == "账号在别处登录"


def test_ordinary_failure_stays_ordinary(play) -> None:
    def fails():
        raise RuntimeError("找不到按钮")

    play.events["fight"] = [fails]
    assert not play.task()
    assert play.status().error_message == "找不到按钮"


def test_window_that_comes_back_is_picked_up_and_one_that_does_not_is_reported(play) -> None:
    def blink():
        play.window = False
        raise RuntimeError("截不到")

    def comes_back(seconds):
        play.clock += seconds
        if play.clock > 3:
            play.window = True

    recover_run.time.sleep = comes_back
    play.events["fight"] = [blink, lambda: None]
    assert play.task() and play.status().recoveries[0]["kind"] == "window"

    recover_run.time.sleep = lambda seconds: setattr(play, "clock", play.clock + seconds)
    play.window, play.events["fight"] = True, [blink]
    assert not play.task()
    assert "进程还在" in play.status().error_message


def test_skipping_script_does_not_hide_a_crash(play) -> None:
    def skipped():
        try:
            play.die()
        except RuntimeError:
            raise SkipScriptException("没找到领取") from None

    play.events["claim"] = [skipped, lambda: None]
    assert play.task()
    assert play.steps[-4:] == ["open", "login", "enter", "claim"]


def test_crash_while_logging_in_starts_over_from_opening_the_game(play) -> None:
    play.events["login"] = [play.die, lambda: None]
    assert play.task(scripts=("open", "login", "fight"))
    assert play.steps == ["open", "login", "open", "login", "fight"]


def test_game_that_never_started_is_not_a_disconnect(play) -> None:
    def broken():
        play.process = play.window = False
        raise RuntimeError("启动失败")

    play.events["open"] = [broken]
    assert not play.task()
    assert play.steps == ["open"] and play.status().error_message.endswith("启动失败")


def test_what_counts_as_a_crash() -> None:
    assert is_crash_code(0xC0000005) and is_crash_code(-1073741819) and is_crash_code(0x80000003)
    assert not any(is_crash_code(code) for code in (0, 1, 15, 0xC000013A, 0x40010004))


def test_declaration_is_checked(play) -> None:
    assert normalize_recover(None) == {} and normalize_recover({"enabled": True})["limit"] == 3
    for bad in ({"limit": 0}, {"limit": 99}, {"limit": "3"}, {"limit": True}, "on"):
        with pytest.raises(ValueError):
            normalize_recover(bad)
    with pytest.raises(ValueError, match="不存在的脚本"):
        play.registry.upsert_task(TaskProfile("t", "g", "任务", scripts=("open",), recover={"enabled": True, "enter": "nope"}))
    plain = play.registry.upsert_task(TaskProfile("t", "g", "任务", scripts=("open",)))
    assert "recover" not in plain.json()


def test_report_says_how_often_and_why() -> None:
    text = compose_summary(
        {"target_name": "任务", "outcome": "succeeded", "recoveries": [{"reason": "游戏闪退了"}, {"reason": "游戏闪退了"}]}
    )
    assert "自动恢复 2 次（游戏闪退了）" in text


def test_only_currency_wars_has_it_on() -> None:
    from pathlib import Path

    registry = ProfileRegistry(paths=AppPaths.for_project(Path(__file__).parents[1]))
    on = {item.id: item.recover for item in registry.tasks() if item.recover.get("enabled")}
    assert on == {"starrail_task_currency_wars": {"enabled": True, "limit": 3, "enter": "starrail_script_cw_enter"}}
