"""对方同意后操作他的一个游戏窗口：发什么、什么时候停手、本机照旧碰不到。"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from gamesight.core import script_runner as runner_module, view_only
from gamesight.core.script_runner import ScriptRunner
from gamesight.input import remote as remote_input
from gamesight.input.quiet import InputInterrupted
from gamesight.stamina import StaminaManager
from gamesight.web import app as web_app
from test_remote_source import AGENT, SOURCE, _settings, _until, _web, feed, manager  # noqa: F401

GAME = SimpleNamespace(id="demo", name="演示游戏", process_name="demo.exe", launch_path="", launcher_process="", ocr_lang="")


@pytest.fixture
def operating(manager, feed):  # noqa: F811
    """对方已经同意操作 0x9 这个窗口。"""
    manager.select(SOURCE)
    manager.grab(3)
    manager.operate_remote("0x9", "演示", "demo")
    feed.session = "ready"
    _until(lambda: manager.remote_input is not None)
    manager.grab(3)
    return manager


@pytest.fixture
def runner(operating, monkeypatch):
    """本机的键鼠和进程一碰就算失败。"""
    monkeypatch.setattr(runner_module, "SendInputController", lambda: pytest.fail("不该用本机的键鼠"))
    monkeypatch.setattr(runner_module.subprocess, "Popen", lambda *_a, **_k: pytest.fail("不该启动本机程序"))
    return ScriptRunner(capture_manager=operating)


def _steps(feed) -> list[dict]:  # noqa: F811
    return [step for act in feed.acts for step in act["steps"]]


def test_nothing_is_sent_before_consent(manager, feed) -> None:  # noqa: F811
    manager.select(SOURCE)
    manager.grab(3)
    manager.operate_remote("0x9", "演示", "demo")
    time.sleep(0.2)
    assert manager.remote_control["state"] == "asking" and manager.remote_input is None
    with pytest.raises(view_only.ViewOnlyError):
        ScriptRunner(capture_manager=manager).run_single_step("click(x=1, y=2)", game=GAME)
    assert feed.acts == [] and feed.count("control") == 1


def test_a_step_without_a_game_is_for_the_agreed_one(operating, runner, feed, monkeypatch) -> None:  # noqa: F811
    """单步试的时候常常不写是哪个游戏，对方同意操作的就那一个。"""
    monkeypatch.setattr(runner, "_game_by_id", lambda game_id: GAME if game_id == "demo" else None)
    assert runner.run_single_step("press_scan_codes(scan_code=17)")
    assert _steps(feed)


def test_asking_how_it_goes_waits_for_a_change(monkeypatch) -> None:
    from gamesight import mcp_server

    def seen(**control):
        return {"id": "remote:a", "kind": "remote", "status": "正在看", "control": {"state": "ready", **control}}

    monkeypatch.setattr(mcp_server, "_require_web_for_remote", lambda: None)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _s: None)
    turns = [seen(paused="user"), seen(paused="user"), seen(paused="")]
    monkeypatch.setattr(mcp_server, "_remote_status", lambda: turns.pop(0))
    assert mcp_server.remote_control_status()["state"] == "ready" and not turns
    turns = [seen(paused="button")]
    state = mcp_server.remote_control_status(wait_seconds=0)
    assert state["state"] == "paused" and "点继续" in state["next"]


def test_click_and_keys_go_to_the_remote_window(runner, feed) -> None:  # noqa: F811
    assert runner.run_single_step("click(x=30, y=40)", game=GAME)
    assert runner.run_single_step("press_scan_codes(scan_code=57416)", game=GAME)
    assert runner.run_single_step("press_scan_codes(scan_code=17)", game=GAME)
    assert _steps(feed) == [
        {"do": "move", "x": 30, "y": 40, "ms": 0}, {"do": "wait", "ms": 60}, {"do": "down", "button": "left"}, {"do": "wait", "ms": 80}, {"do": "up", "button": "left"},
        {"do": "press", "scan": 0xE048}, {"do": "wait", "ms": 50}, {"do": "release", "scan": 0xE048},
        {"do": "press", "scan": 17}, {"do": "wait", "ms": 50}, {"do": "release", "scan": 17},
    ]
    assert len(feed.acts) == 4, "按下和松开一起发"
    assert feed.acts[0]["on"] == 1 and feed.acts[1]["on"] == 0


def test_a_combo_goes_over_in_one_piece(runner, feed) -> None:  # noqa: F811
    """2027-01-01：一下一下发，11 秒的连招打了 70 秒，普攻全成了重击。"""
    assert runner.run_single_step('combo(keys="1 左键*2@0.3 0.4 右键:1.5")', game=GAME)
    assert len(feed.acts) == 1
    assert _steps(feed) == [
        {"do": "press", "scan": 2}, {"do": "wait", "ms": 50}, {"do": "release", "scan": 2},
        *[{"do": "down", "button": "left"}, {"do": "wait", "ms": 50}, {"do": "up", "button": "left"}, {"do": "wait", "ms": 250}] * 2,
        {"do": "wait", "ms": 400}, {"do": "down", "button": "right"}, {"do": "wait", "ms": 1500}, {"do": "up", "button": "right"},
    ]


def test_a_long_combo_is_cut_between_keys(runner, feed) -> None:  # noqa: F811
    assert runner.run_single_step('combo(keys="左键*40@0.3 9.5")', game=GAME)
    for act in feed.acts:
        steps = act["steps"]
        assert sum(step.get("ms", 0) for step in steps) <= 4500
        assert [step["do"] for step in steps].count("down") == [step["do"] for step in steps].count("up")
    assert len(feed.acts) >= 4 and sum(step["do"] == "down" for step in _steps(feed)) == 40


@pytest.mark.parametrize("keys", ["", "左键*", "没有这个键", "E:9", "E:0"])
def test_a_bad_combo_says_so(runner, feed, keys) -> None:  # noqa: F811
    with pytest.raises(ValueError):
        runner.run_single_step(f'combo(keys="{keys}")', game=GAME)
    assert feed.acts == []


def test_scroll_and_turn(runner, feed) -> None:  # noqa: F811
    assert runner.run_single_step("input_scroll(dx=0, dy=-3)", game=GAME)
    assert runner.run_single_step("input_move_rel(dx=300, dy=-20, steps=251, interval_seconds=0.01)", game=GAME)
    scroll, *turns = _steps(feed)
    assert scroll == {"do": "scroll", "x": 160, "y": 90, "dx": 0, "dy": -3}
    assert len(turns) == 3 and sum(step["dx"] for step in turns) == 300 and sum(step["dy"] for step in turns) == -20
    assert all(step["do"] == "turn" and step["ms"] <= 1000 for step in turns)


@pytest.mark.parametrize(
    "step",
    ["type_text(text=hi)", "launch_process(path=C:/a.exe)", "launch_process(executable=C:/a.exe)", "launch_process(then_script=x)", "kill_process(process_name=demo.exe)", "close_window", "move_to_monitor",
     "attach_hud", "made_up_step"],
)
def test_local_actions_and_typing_stay_refused(runner, feed, step) -> None:  # noqa: F811
    with pytest.raises(PermissionError):
        runner.run_single_step(step, game=GAME)
    assert feed.acts == []


def test_window_steps_only_check_the_picture(runner, feed) -> None:  # noqa: F811
    for step in ("foreground_window", "wait_window(process_name=demo.exe)", "bind_capture", "launch_process()"):
        assert runner.run_single_step(step, game=GAME)
    assert feed.acts == []
    with pytest.raises(PermissionError, match="other.exe"):
        runner.run_single_step("foreground_window(process_name=other.exe)", game=GAME)


@pytest.mark.parametrize("game", [None, SimpleNamespace(id="other", name="别的", process_name="other.exe")])
def test_only_the_chosen_games_scripts_may_act(runner, feed, game) -> None:  # noqa: F811
    with pytest.raises(PermissionError, match="demo"):
        runner.run_single_step("click(x=1, y=2)", game=game)
    assert feed.acts == []


def test_local_doors_stay_shut_while_operating(runner) -> None:
    for act in (
        lambda: view_only.require_local(),
        lambda: runner._place_input_window(7),
        lambda: runner.close_game(GAME),
        lambda: runner_module.terminate_process_by_name("demo.exe"),
    ):
        with pytest.raises(view_only.ViewOnlyError):
            act()


def test_waits_while_the_person_uses_the_computer(runner, operating, feed) -> None:  # noqa: F811
    feed.paused = "user"
    _until(lambda: operating.remote_control["paused"] == "user")
    done: list[bool] = []
    worker = threading.Thread(target=lambda: done.append(runner.run_single_step("press_scan_codes(scan_code=17)", game=GAME)))
    worker.start()
    time.sleep(0.3)
    assert feed.acts == [] and not done
    feed.paused = ""
    worker.join(5)
    assert done == [True] and [step["do"] for step in _steps(feed)] == ["press", "wait", "release"]


def test_a_lost_connection_is_waited_for(runner, operating, feed) -> None:  # noqa: F811
    """断线几秒就连回来的，脚本接着做，不算失败；动作也只做一遍。"""
    feed.act_problem = {"detail": "对方的电脑断线了，正在等它连回来", "step": None, "paused": "", "sent": False, "state": "lost"}
    feed.session = "lost"

    def back() -> None:
        feed.act_problem, feed.session, feed.number = None, "ready", feed.number + 1

    timer = threading.Timer(0.6, back)
    timer.start()
    assert runner.run_single_step("click(x=100, y=50)", game=GAME)
    timer.join()
    assert sum(step["do"] == "down" for step in _steps(feed)) <= 2, "没发出去的那次不算，发出去的只有一次"
    assert operating.remote_control["state"] == "ready"
    feed.session = "lost"
    _until(lambda: operating.remote_reconnecting)
    threading.Timer(0.4, back).start()
    assert runner._latest_match_frame()[0] is not None


def test_a_click_cut_off_midway_is_not_repeated(runner, feed) -> None:  # noqa: F811
    feed.act_problem = {"detail": "没有做完：断线了", "step": None, "paused": "", "sent": True, "state": "lost"}
    before = sum(body["steps"][0]["do"] == "move" for body in feed.acts)
    with pytest.raises(RuntimeError, match="断线"):
        runner.run_single_step("click(x=100, y=50)", game=GAME)
    assert sum(body["steps"][0]["do"] == "move" for body in feed.acts) == before + 1


def test_pause_during_a_press_is_not_blindly_repeated(operating, feed) -> None:  # noqa: F811
    controller = operating.remote_input
    feed.act_problem = {"detail": "对方在用", "step": 0, "paused": "user", "sent": True}
    with pytest.raises(InputInterrupted):
        controller.key_down(17)
    assert len(feed.acts) == 1 and controller._held == set()


def test_long_press_goes_on_after_the_person_stops(runner, feed) -> None:  # noqa: F811
    done: list[bool] = []
    worker = threading.Thread(target=lambda: done.append(runner.run_single_step("hold_key(scan_code=17, seconds=0.8)", game=GAME)))
    worker.start()
    _until(lambda: feed.acts)
    feed.paused = "user"
    _until(lambda: len(feed.acts) >= 2)  # 一停就松开
    time.sleep(0.3)
    assert [step["do"] for step in _steps(feed)] == ["press", "release"]
    feed.paused = ""
    worker.join(8)
    assert done == [True] and [step["do"] for step in _steps(feed)] == ["press", "release", "press", "release"]


def test_failed_press_is_let_go_and_reported(operating, feed) -> None:  # noqa: F811
    controller = operating.remote_input
    feed.act_problem = {"detail": "窗口不在最前面", "step": 0, "paused": "", "sent": True}
    with pytest.raises(RuntimeError, match="窗口不在最前面"):
        controller.key_down(17)
    assert [step["do"] for step in _steps(feed)] == ["press", "release"]
    assert operating.remote_input is controller  # 还在操作，只是这一下没成


def test_acts_are_never_sent_twice(operating, feed, monkeypatch) -> None:  # noqa: F811
    real = feed.handle

    def handle(http, name, body):
        if name == "act" and body["steps"][0]["do"] == "press":
            feed.acts.append(body)
            http.close_connection = True
            http.connection.close()
            return
        real(http, name, body)

    controller = operating.remote_input
    controller.move_to(1, 1)  # 先让连接是用过的
    monkeypatch.setattr(feed, "handle", handle)
    with pytest.raises(RuntimeError):
        controller.key_down(17)
    assert sum(step["do"] == "press" for step in _steps(feed)) == 1


def test_holding_keeps_telling_and_stop_lets_go(runner, operating, feed, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(remote_input, "_HOLD_SECONDS", 0.05)
    operating.remote_input.key_down(17)
    _until(lambda: feed.count("hold") >= 3)
    runner._release_held_inputs()
    assert _steps(feed)[-1] == {"do": "release", "scan": 17}
    time.sleep(0.15)
    held = feed.count("hold")
    time.sleep(0.2)
    assert feed.count("hold") == held


def test_person_stops_it_and_nothing_starts_again(runner, operating, feed) -> None:  # noqa: F811
    feed.session, feed.error = None, "对方停止了操控"
    _until(lambda: operating._remote_capture.closed)
    with pytest.raises(PermissionError, match="对方停止了操控"):
        operating._remote_capture.require_operating()
    with pytest.raises(PermissionError):
        runner.run_single_step("click(x=1, y=2)", game=GAME)
    time.sleep(0.2)
    assert feed.count("control") == 1 and feed.count("start") == 1 and feed.acts == []


def test_another_session_taking_over_ends_our_control(operating, feed) -> None:  # noqa: F811
    feed.purpose = "watch"
    with pytest.raises(RuntimeError):
        operating.remote_input.key_down(17)
    _until(lambda: operating.remote_input is None)
    assert operating.remote_control["state"] == "" and operating.remote_control["problem"]


def test_remote_stamina_is_not_written_here(tmp_path) -> None:
    path = tmp_path / "stamina.json"
    StaminaManager(path)
    before = path.read_text(encoding="utf-8")
    borrowed = StaminaManager(path, read_only=True)
    borrowed.calibrate("starrail", 7)
    borrowed.record_run_result("starrail", status="succeeded", summary="x")
    assert path.read_text(encoding="utf-8") == before


# ---- 网页接口 ----


@pytest.fixture
def games(monkeypatch):
    monkeypatch.setattr(web_app.profile_registry, "games", lambda: [GAME])


def test_web_asks_only_for_games_added_here(manager, feed, games, monkeypatch) -> None:  # noqa: F811
    client = _web(manager, monkeypatch)
    manager.select(SOURCE)
    manager.grab(3)
    refused = client.post("/api/capture/remote/control", json={"window": "w1"})
    assert refused.status_code == 409 and "notepad.exe" in refused.json()["detail"] and feed.count("control") == 0
    asked = client.post("/api/capture/remote/control", json={"window": "0x9"}).json()["selected"]
    assert asked["control"]["state"] == "asking" and asked["control"]["game_id"] == "demo" and asked["view_only"] is True
    sent = next(body for name, body in feed.calls if name == "control")
    assert sent["window"] == "0x9" and "演示游戏" in sent["title"]
    feed.session = "ready"
    _until(lambda: client.get("/api/capture/status").json()["selected"]["control"]["state"] == "ready")
    assert client.post(f"/api/capture/source/{SOURCE}", json={"view": {"mode": "screen"}}).status_code == 409
    assert client.post("/api/macro/play", json={}).status_code == 409  # 录的是本机坐标，照旧不行
    stopped = client.post("/api/capture/remote/control/stop", json={}).json()["selected"]
    assert stopped["stopped"] is True and stopped["status"] == "已停止操作"
    _until(lambda: feed.count("stop") == 1)


def test_control_waits_for_the_running_script(operating, games, monkeypatch) -> None:
    client = _web(operating, monkeypatch)
    monkeypatch.setattr(web_app.script_runner, "get_status", lambda: SimpleNamespace(is_running=True))
    assert client.post("/api/capture/remote/control", json={"window": "0x9"}).status_code == 409


def test_agent_may_look_but_never_operate(operating, feed, games, monkeypatch) -> None:  # noqa: F811
    operating.save_remote_settings(_settings(feed, agent_access=True))
    client = _web(operating, monkeypatch, AGENT)
    for path in (
        "/api/capture/remote/control", "/api/capture/remote/control/stop", "/api/scripts/step/run", "/api/steps/run", "/api/scripts/s/run",
        "/api/tasks/t/run", "/api/execution/assist/a/act", "/api/execution/assist/a/finish", "/api/execution/resume",
    ):
        reply = client.post(path, json={})
        assert reply.status_code == 403 and "只能由用户" in reply.json()["detail"], path
    assert client.get("/api/capture/frame").status_code == 200
