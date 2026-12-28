"""求助：什么时候求、retry / continue 的含义、停止和超时，以及不能做的事。"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gamesight import mcp_server
from gamesight.core import assist as assist_module
from gamesight.core import run_support, script_runner
from gamesight.core.assist import AssistError
from gamesight.core.contracts import Rect
from gamesight.core.run_reports import RunOptions, run_reports
from gamesight.core.script_runner import GameHungError, ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import AppPaths
from gamesight.vision import ocr
from gamesight.web import app as web_app


class Pad:
    """记下发出的键鼠。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __getattr__(self, name: str):
        return lambda *args, **_kwargs: self.calls.append((name, *args))


@pytest.fixture
def play(tmp_path, monkeypatch):
    registry = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    registry.upsert_game(GameProfile("g", "游戏"))
    runner = ScriptRunner(profile_registry=registry)
    runner._programs = None
    pad = runner._controller = Pad()
    state = SimpleNamespace(
        runner=runner, registry=registry, pad=pad, texts=["大厅", "领取"], fail={}, done=[], thread=None, result=None, tmp=tmp_path
    )
    monkeypatch.setattr(assist_module, "MIN_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(run_support, "MIN_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(run_support, "_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(runner, "_capture_error_snapshot", lambda: None)
    monkeypatch.setattr(runner, "_latest_match_frame", lambda: (np.zeros((1080, 1920, 3), np.uint8), None, (0, 0)))
    monkeypatch.setattr(
        ocr.TextReader,
        "read",
        lambda self, *_a, **_k: [ocr.TextLine(t, 0.99, Rect(100, 100 + 50 * i, 100, 20)) for i, t in enumerate(state.texts)],
    )
    original = runner._perform_step

    def perform(expr, *args, **kwargs):
        # do(x)：记一笔；fail[x] 是还要失败几次，值为 (次数, 异常)
        if not expr.startswith("do("):
            return original(expr, *args, **kwargs)
        name = expr[3:-1].split(",")[0]
        left, error = state.fail.get(name, (0, None))
        if left:
            state.fail[name] = (left - 1, error)
            raise error or RuntimeError(f"{name} 没成")
        state.done.append(name)
        return True

    monkeypatch.setattr(runner, "_perform_step", perform)

    def start(*steps: str, **options) -> None:
        script = registry.upsert_script(ScriptProfile("main", "g", "主脚本", description="把奖励领完", steps=steps))
        opts = RunOptions(run_id="run-1", trigger="mcp", **{"assist": True, "assist_timeout_seconds": 20, **options})
        state.thread = threading.Thread(target=lambda: setattr(state, "result", runner.run_script(script, options=opts)), daemon=True)
        state.thread.start()

    def child(script_id: str, *steps: str) -> None:
        registry.upsert_script(ScriptProfile(script_id, "g", script_id, steps=steps))

    def wait_help(previous: str = "") -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            asked = runner.get_status().assist
            if asked and asked["id"] != previous:
                return asked
            time.sleep(0.01)
        pytest.fail(f"没有求助：{runner.get_status().json()}")

    def finish() -> dict:
        state.thread.join(8)
        assert not state.thread.is_alive()
        return run_reports.get("run-1")

    state.start, state.child, state.wait_help, state.finish = start, child, wait_help, finish
    yield state
    runner.stop()
    # 等执行线程真的退出：它收尾时会写报告，别写进下一个用例的目录
    assert runner._run_slot.acquire(timeout=8)
    runner._run_slot.release()


def test_retry_redoes_the_step_and_everything_is_reported(play) -> None:
    play.fail["b"] = (1, None)
    play.start("do(a)", "do(b)", "do(c)")
    asked = play.wait_help()
    status = play.runner.get_status()
    assert status.status == "needs_help" and status.is_running
    assert asked["reason"] == "b 没成" and asked["step"] == "do(b)" and asked["script_id"] == "main"
    assert asked["goal"] == "把奖励领完"
    assert asked["seen_text"] == ["大厅", "领取"] and asked["actions_left"] == 20
    assert asked["screenshot_url"].startswith(f"/api/execution/assist/{asked['id']}/screenshot")
    assert 0 < asked["expires_at"] - time.time() <= 20.1  # 截止时间保留一位小数

    shown = play.runner.assist_act("run-1", asked["id"], "click", note="关弹窗", x=500, y=300)
    assert shown["ok"] and shown["seen_text"] == ["大厅", "领取"] and shown["actions_left"] == 19
    assert ("move_to", 500, 300) in play.pad.calls and ("mouse_down", "left") in play.pad.calls
    play.runner.assist_finish(asked["id"], "retry", note="弹窗关了", run_id="run-1")

    report = play.finish()
    assert play.done == ["a", "b", "c"] and report["outcome"] == "succeeded"
    (entry,) = report["assists"]
    assert (entry["resolution"], entry["by"], entry["note"]) == ("retry", "agent", "弹窗关了")
    assert [(item["kind"], item["note"], item["result"]) for item in entry["actions"]] == [("click", "关弹窗", "ok")]
    assert report["waits"]["assist_seconds"] >= 0 and play.runner.get_status().assist is None


@pytest.mark.parametrize(
    ("resolution", "done", "outcome"),
    [("continue", ["a", "c"], "succeeded"), ("skip_script", ["a"], "partial"), ("abort", ["a"], "failed")],
)
def test_other_resolutions(play, resolution, done, outcome) -> None:
    play.fail["b"] = (9, None)
    play.start("do(a)", "do(b)", "do(c)")
    play.runner.assist_finish(play.wait_help()["id"], resolution, by="user")
    report = play.finish()
    assert play.done == done and report["outcome"] == outcome and report["assists"][0]["by"] == "user"


def test_inner_step_of_a_loop_asks_and_only_that_step_is_affected(play) -> None:
    play.child("inner", "do(x)", "do(y)", "do(z)")
    play.child("outer", 'loop(script_id="inner", count=3)')
    play.fail["y"] = (2, None)
    play.start('run_script(script_id="outer")', "do(end)")
    first = play.wait_help()
    assert first["step"] == "do(y)"
    play.runner.assist_finish(first["id"], "continue")
    second = play.wait_help(first["id"])
    play.runner.assist_finish(second["id"], "retry")
    play.finish()
    # 第一圈的 y 当作做完，第二圈重试成功；循环次数不变，外层没有重来
    assert play.done == ["x", "z", "x", "y", "z", "x", "y", "z", "end"]


def test_a_failure_is_asked_about_once_not_at_every_level(play) -> None:
    play.child("inner", "do(x)")
    play.child("outer", 'loop(script_id="inner", count=2)')
    play.fail["x"] = (9, None)
    play.start('run_script(script_id="outer")')
    play.runner.assist_finish(play.wait_help()["id"], "abort")
    report = play.finish()
    assert len(report["assists"]) == 1 and report["outcome"] == "failed" and report["outcome_reason"] == "x 没成"


def test_timeout_falls_back_to_the_original_policy(play) -> None:
    play.fail["b"] = (9, None)
    play.start("do(a)", "do(b)", assist_timeout_seconds=0.2)
    report = play.finish()
    assert report["outcome"] == "failed" and report["outcome_reason"] == "b 没成"
    assert (report["assists"][0]["resolution"], report["assists"][0]["by"]) == ("timeout", "timeout")


def test_help_is_limited_per_run(play) -> None:
    play.fail["b"] = (9, None)
    play.start("do(b)", assist_limit=2)
    first = play.wait_help()
    play.runner.assist_finish(first["id"], "retry")
    play.runner.assist_finish(play.wait_help(first["id"])["id"], "retry")
    report = play.finish()
    assert len(report["assists"]) == 2 and report["outcome"] == "failed"


def test_normal_branches_do_not_ask(play) -> None:
    play.child("branch", 'if_text(text="没有的字", on_failure="skip_script")')
    play.start(
        'find_text(text="没有的字", on_failure="skip")',
        'if_text(text="没有的字", then_script="branch")',
        'run_script(script_id="branch")',
        "do(never)",
    )
    report = play.finish()
    assert report["assists"] == [] and report["outcome"] == "partial" and play.done == []


@pytest.mark.parametrize("error", [GameHungError("卡死"), ValueError("步骤写错"), PermissionError("权限不够")])
def test_hopeless_failures_do_not_ask(play, error) -> None:
    play.child("inner", "do(x)")
    play.fail["x"] = (9, error)
    play.start('run_script(script_id="inner")')
    report = play.finish()
    assert report["assists"] == [] and report["outcome"] == "failed"


def test_running_out_of_stamina_does_not_ask(play, monkeypatch) -> None:
    monkeypatch.setattr("gamesight.stamina.read_stamina_from_frame", lambda *_a, **_k: (1, 300))
    from gamesight.stamina import StaminaManager

    target = StaminaManager(paths=play.registry.paths).get("starrail").target_options[0]
    play.start(f'smart_clear_stamina(game_id="starrail", target_id="{target.id}", open_survival=false)')
    report = play.finish()
    assert report["assists"] == [] and report["outcome"] == "partial" and report["stamina"]["spent"] == 0


def test_find_text_failure_with_skip_script_asks_first(play) -> None:
    play.start('find_text(text="没有的字", on_failure="skip_script")', "do(next)")
    asked = play.wait_help()
    play.texts = ["没有的字"]
    play.runner.assist_finish(asked["id"], "retry")
    assert play.finish()["outcome"] == "succeeded" and play.done == ["next"]


@pytest.mark.parametrize(("policy", "outcome"), [("ask_agent", "failed"), ("ask_agent|skip_script", "partial"), ("ask_agent|skip", "succeeded")])
def test_ask_agent_works_without_assist_and_has_its_own_fallback(play, policy, outcome) -> None:
    play.start(f'find_text(text="没有的字", on_failure="{policy}")', assist=False, assist_timeout_seconds=0.1)
    report = play.finish()
    assert len(report["assists"]) == 1 and report["outcome"] == outcome


def test_assist_off_never_asks(play) -> None:
    play.fail["b"] = (9, None)
    play.start("do(b)", assist=False)
    assert play.finish()["assists"] == []


@pytest.mark.parametrize("running", [False, True])
def test_no_frame_asks_only_while_the_game_is_running(play, monkeypatch, running) -> None:
    """游戏没开时协助动作帮不上忙，直接按失败策略走，不干等。"""
    play.registry.upsert_game(GameProfile("g", "游戏", process_name="g.exe"))
    monkeypatch.setattr(script_runner, "_FRAME_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(script_runner, "_process_is_running", lambda _name: running)
    runner = play.runner
    monkeypatch.setattr(runner, "_latest_match_frame", lambda: ScriptRunner._latest_match_frame(runner))
    runner._capture_manager = SimpleNamespace(latest_frame=lambda: None, selected=None)
    play.start('find_text(text="领取", on_failure="skip_script")', "do(next)")
    if running:
        assert "最小化" in play.wait_help()["reason"]
        return
    report = play.finish()
    assert report["assists"] == [] and report["outcome"] == "failed" and play.done == []
    assert "没开着" in report["outcome_reason"]


def test_whole_steps_ask_once_for_the_whole_step(play) -> None:
    (play.registry.paths.workspace_dir / "games" / "g").mkdir(parents=True, exist_ok=True)
    (play.registry.paths.workspace_dir / "games" / "g" / "screens.json").write_text(
        '{"screens": [{"id": "world", "all": ["大世界"]}, {"id": "stuck", "kind": "stop", "all": ["大厅"], "reason": "要人处理"}]}',
        encoding="utf-8",
    )
    play.start("ensure_screen(screen=world, timeout_seconds=5)", "do(next)")
    asked = play.wait_help()
    assert asked["step"].startswith("ensure_screen") and "要人处理" in asked["reason"]
    play.texts = ["大世界"]
    play.runner.assist_finish(asked["id"], "retry")
    assert play.finish()["outcome"] == "succeeded" and play.done == ["next"]


def test_retry_until_asks_after_its_own_attempts_and_starts_over(play) -> None:
    play.start(
        'retry_until(scan_code="F1", until_text="指南", max_attempts=2, interval_seconds=0.2, on_failure="skip_script")', "do(next)"
    )
    asked = play.wait_help()
    pressed = play.pad.calls.count(("key_down", 59))
    # 自己的次数用完才求助，中间几次不求
    assert asked["step"].startswith("retry_until") and pressed == 2
    play.runner.assist_finish(asked["id"], "retry")
    second = play.wait_help(asked["id"])
    assert play.pad.calls.count(("key_down", 59)) == 2 * pressed
    play.texts = ["指南"]
    play.runner.assist_finish(second["id"], "retry")
    assert play.finish()["outcome"] == "succeeded" and play.done == ["next"]


@pytest.mark.parametrize("game_id", ["game_02", "starrail"])
def test_shipped_rules_mark_payment_and_gacha(game_id) -> None:
    from pathlib import Path

    from gamesight.vision.screens import forbidden_screen, load_rules

    rules = load_rules(Path(__file__).parents[1] / "workspace", game_id)
    for text, rule_id in (("立即充值", "payment"), ("注销账号", "account")):
        hit = forbidden_screen(rules, [ocr.TextLine(text, 0.99, Rect(100, 500, 100, 20))], (1920, 1080))
        assert hit is not None and hit.id == rule_id
    assert {"payment", "gacha", "account"} <= {rule.id for rule in rules if rule.forbidden}
    assert forbidden_screen(rules, [ocr.TextLine("领取", 0.99, Rect(100, 500, 100, 20))], (1920, 1080)) is None


# ---- 停止、暂停、并发、过期 ----


def test_stop_is_immediate_while_waiting(play) -> None:
    play.fail["b"] = (9, None)
    play.start("do(b)", "do(c)")
    asked = play.wait_help()
    began = time.monotonic()
    assert play.runner.stop()
    report = play.finish()
    assert time.monotonic() - began < 1.0
    assert report["outcome"] == "cancelled" and report["assists"][0]["resolution"] == "stopped" and play.done == []
    with pytest.raises(AssistError, match="已经结束"):
        play.runner.assist_act("run-1", asked["id"], "click", x=1, y=1)


def test_pause_freezes_the_countdown_and_is_counted_apart(play) -> None:
    play.fail["b"] = (1, None)
    play.start("do(b)", assist_timeout_seconds=0.6)
    asked = play.wait_help()
    assert play.runner.pause()
    time.sleep(1.0)
    assert play.runner.get_status().assist["id"] == asked["id"]
    with pytest.raises(AssistError, match="暂停"):
        play.runner.assist_act("run-1", asked["id"], "click", x=1, y=1)
    play.runner.resume()
    assert play.runner.get_status().status == "needs_help"
    play.runner.assist_finish(asked["id"], "retry")
    waits = play.finish()["waits"]
    assert waits["paused_seconds"] >= 0.9 and waits["assist_seconds"] < 0.6


def test_only_the_first_finish_counts(play) -> None:
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    results: list[str] = []

    def finish(resolution: str) -> None:
        try:
            results.append(str(play.runner.assist_finish(asked["id"], resolution)["resolution"]))
        except AssistError as error:
            results.append(str(error.code))

    threads = [threading.Thread(target=finish, args=("retry",)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["409"] * 5 + ["retry"]
    assert len(play.finish()["assists"]) == 1


def test_wrong_ids_and_bad_requests_send_nothing(play) -> None:
    with pytest.raises(AssistError) as nothing:
        play.runner.assist_act("run-1", "assist-x", "click", x=1, y=1)
    assert nothing.value.code == 404
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    for run_id, assist_id, action in (("run-2", asked["id"], "click"), ("run-1", "assist-x", "click"), ("run-1", asked["id"], "type")):
        with pytest.raises(AssistError):
            play.runner.assist_act(run_id, assist_id, action, x=1, y=1)
    with pytest.raises(AssistError):
        play.runner.assist_finish(asked["id"], "whatever")
    bad = [
        ("click", {"x": 5000, "y": 10}), ("click", {"x": -1, "y": 10}), ("click", {}), ("key", {"key": "Win"}), ("key", {"key": 'a"'}),
        ("drag", {"x": 10, "y": 10, "dx": 9000}), ("scroll", {}), ("click_text", {"text": "不存在"}), ("click", {"x": float("nan"), "y": 1}),
    ]
    for action, params in bad:
        assert play.runner.assist_act("run-1", asked["id"], action, **params)["ok"] is False
    assert not [call for call in play.pad.calls if call[0] in {"mouse_down", "key_down", "scroll"}]


def test_actions_run_out(play) -> None:
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    for _ in range(assist_module.MAX_ACTIONS):
        play.runner.assist_act("run-1", asked["id"], "key", key="Esc")
    with pytest.raises(AssistError, match="用完"):
        play.runner.assist_act("run-1", asked["id"], "key", key="Esc")
    assert play.runner.get_status().assist["actions_left"] == 0


def test_forbidden_screen_blocks_input_even_when_another_rule_matches_first(play) -> None:
    folder = play.registry.paths.workspace_dir / "games" / "g"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "screens.json").write_text(
        '{"screens": [{"id": "hall", "all": ["大厅"]}, {"id": "pay", "name": "充值", "forbidden": true, "all": ["立即支付"]}]}',
        encoding="utf-8",
    )
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    assert play.runner.assist_act("run-1", asked["id"], "click", x=1, y=1)["ok"]
    play.pad.calls.clear()
    play.texts = ["大厅", "立即支付"]
    for action, params in (("click", {"x": 1, "y": 1}), ("click_text", {"text": "立即支付"}), ("key", {"key": "Enter"})):
        refused = play.runner.assist_act("run-1", asked["id"], action, **params)
        assert refused["ok"] is False and "充值" in refused["error"] and refused["forbidden"] == "充值"
    assert play.pad.calls == []
    # 不小心进去了，只能按 Esc 退出来
    assert play.runner.assist_act("run-1", asked["id"], "key", key="Esc")["ok"] is True


def test_unreadable_screen_is_treated_as_forbidden(play, monkeypatch) -> None:
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()

    def broken(*_a, **_k):
        raise RuntimeError("OCR 坏了")

    monkeypatch.setattr(ocr.TextReader, "read", broken)
    assert play.runner.assist_act("run-1", asked["id"], "click", x=1, y=1)["ok"] is False
    assert play.pad.calls == []


def test_ambiguous_text_needs_a_position(play) -> None:
    play.texts = ["领取", "领取"]
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    assert "2 处" in play.runner.assist_act("run-1", asked["id"], "click_text", text="领取")["error"]
    assert play.runner.assist_act("run-1", asked["id"], "click_text", text="领取", x=150, y=170)["ok"]
    assert ("move_to", 150, 160) in play.pad.calls


def test_a_line_that_is_exactly_the_text_wins_over_one_that_mentions_it(play) -> None:
    play.texts = ["请谨慎选择", "选择"]
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    done = play.runner.assist_act("run-1", asked["id"], "click_text", text="选择")
    assert done["ok"] and done["detail"].startswith("「选择」")


def test_stop_in_the_middle_of_a_drag_releases_the_mouse(play) -> None:
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    answers: list[object] = []

    def drag() -> None:
        try:
            answers.append(play.runner.assist_act("run-1", asked["id"], "drag", x=10, y=10, dx=500, seconds=3))
        except AssistError as error:
            answers.append(error)

    thread = threading.Thread(target=drag)
    thread.start()
    while ("mouse_down", "left") not in play.pad.calls:
        time.sleep(0.01)
    play.runner.stop()
    thread.join(3)
    report = play.finish()
    assert not thread.is_alive() and answers and ("mouse_up", "left") in play.pad.calls
    assert play.pad.calls[-1][0] == "mouse_up" and report["outcome"] == "cancelled"
    assert report["assists"][0]["actions"][0]["result"] != "ok"


def test_held_keys_are_released_while_waiting_and_pressed_again(play) -> None:
    play.fail["b"] = (1, None)
    play.start("input_key_down(scan_code=Alt)", "do(b)", "input_key_up(scan_code=Alt)")
    asked = play.wait_help()
    assert play.pad.calls == [("key_down", 56), ("key_up", 56)]
    play.runner.assist_finish(asked["id"], "retry")
    play.finish()
    assert play.pad.calls == [("key_down", 56), ("key_up", 56)] * 2


def test_input_goes_through_the_input_session_and_can_be_withdrawn(play, monkeypatch) -> None:
    sessions: list[tuple[str, str]] = []
    gate = threading.Event()

    class Session:
        def __init__(self, kind: str, reason: str) -> None:
            sessions.append((kind, reason))
            self.waited = 0.0

        def __enter__(self):
            gate.wait(5)
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(ScriptRunner, "input_session", lambda self, kind="tap", reason="", **_options: Session(kind, reason), raising=False)
    monkeypatch.setattr(assist_module, "_START_WAIT_SECONDS", 0.2)
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    with pytest.raises(AssistError, match="没有执行"):
        play.runner.assist_act("run-1", asked["id"], "click", x=1, y=1)
    gate.set()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            assert play.runner.assist_act("run-1", asked["id"], "click", x=7, y=8)["ok"]
            break
        except AssistError:
            time.sleep(0.02)
    # 调用方走了以后那一下不能再点出来
    assert ("move_to", 7, 8) in play.pad.calls and ("move_to", 1, 1) not in play.pad.calls
    assert sessions[0][0] == "tap"


def test_waiting_for_help_does_not_eat_the_loop_time_limit(play, monkeypatch) -> None:
    from gamesight.vision.template import TemplateMatcher

    shot = play.tmp / "x.png"
    shot.write_bytes(b"x")
    monkeypatch.setattr(TemplateMatcher, "locate_detailed", lambda *_a, **_k: (True, 1.0, None, None))
    play.child("inner", "do(x)")
    play.fail["x"] = (1, None)
    play.start(f'while_template(path="{shot}", script_id="inner", max_iterations=3, interval_seconds=0, max_duration=0.8)')
    asked = play.wait_help()
    time.sleep(1.0)
    play.runner.assist_finish(asked["id"], "retry")
    play.finish()
    assert play.done == ["x", "x", "x"]


# ---- 接口和 MCP ----


@pytest.fixture
def client(play, monkeypatch):
    monkeypatch.setattr(web_app, "script_runner", play.runner)
    return TestClient(web_app.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


def test_web_endpoints(play, client) -> None:
    play.fail["b"] = (1, None)
    assert client.post("/api/execution/assist/none/finish", json={"resolution": "retry"}).status_code == 404
    play.start("do(b)")
    asked = play.wait_help()
    shown = client.get("/api/execution/status").json()["status"]
    assert shown["assist"]["id"] == asked["id"] and shown["status"] == "needs_help" and shown["run_id"] == "run-1"
    assert client.get(asked["screenshot_url"]).headers["content-type"] == "image/jpeg"
    assert client.get("/api/runs/run-1").json()["outcome"] == "running"
    acted = client.post(f"/api/execution/assist/{asked['id']}/act", json={"run_id": "run-1", "action": "key", "key": "Esc"}).json()
    assert acted["ok"] and acted["assist"]["actions_left"] == 19
    assert client.post(f"/api/execution/assist/{asked['id']}/act", json={"run_id": "zz", "action": "key", "key": "Esc"}).status_code == 409
    assert client.post(f"/api/execution/assist/{asked['id']}/finish", json={"resolution": "retry", "note": "好了"}).json()["ok"]
    play.finish()
    assert client.post(f"/api/execution/assist/{asked['id']}/finish", json={"resolution": "retry"}).status_code == 409
    report = client.get("/api/runs/run-1").json()
    assert report["assists"][0]["by"] == "user" and "owner" not in report
    assert client.get("/api/runs?limit=5").json()["runs"][0]["run_id"] == "run-1"
    assert client.get("/api/runs/stats?days=1").json()["succeeded"] == 1
    assert client.get("/api/runs/nope").status_code == 404


def test_web_run_takes_options_and_refuses_a_second_run(play, client, monkeypatch) -> None:
    monkeypatch.setattr(web_app, "profile_registry", play.registry)
    play.child("slow", "sleep(seconds=30)")
    body = client.post("/api/scripts/slow/run", json={"run_id": "from-mcp", "trigger": "mcp", "assist": True}).json()
    assert body["run_id"] == "from-mcp"
    deadline = time.monotonic() + 3
    while not play.runner.get_status().is_running and time.monotonic() < deadline:
        time.sleep(0.01)
    status = play.runner.get_status()
    assert status.run_id == "from-mcp" and status.assist_enabled
    assert client.post("/api/scripts/slow/run").status_code == 409
    assert client.post("/api/scripts/slow/run", json={"run_id": "../x"}).status_code == 422
    play.runner.stop()
    assert client.get("/api/runs/from-mcp").json()["trigger"] == "mcp"


@pytest.fixture
def agent(play, monkeypatch):
    monkeypatch.setattr(mcp_server, "script_runner", play.runner)
    monkeypatch.setattr(mcp_server, "profile_registry", play.registry)
    monkeypatch.setattr(mcp_server, "_audit", lambda *_a, **_k: None)
    monkeypatch.setattr(mcp_server, "_capture_error_snapshot", lambda *_: None)
    return play


def test_agent_is_told_helps_and_gets_the_report(agent) -> None:
    agent.fail["b"] = (1, None)
    agent.child("job", "do(a)", "do(b)", 'report(key="n", label="次数", value="2")')
    run_id = mcp_server.start_run("job")["run_id"]
    asked = agent.wait_help()
    result = mcp_server.get_run_result(run_id, wait_seconds=5)
    assert result["state"] == "needs_help" and result["assist"]["reason"] == "b 没成"
    assert result["async_continuation"] == {
        "state": "needs_help", "terminal": False, "poll_key": f"gamesight-run:{run_id}", "poll_tool": "get_run_result",
        "poll_args": {"run_id": run_id, "wait_seconds": 0.0}, "retry_after": 3.0, "attention": True, "attention_id": asked["id"],
        "attention_tools": ["assist_act", "assist_finish"],
    }
    assert mcp_server._assist_view(asked["id"]).startswith(b"\xff\xd8")
    acted = mcp_server.assist_act(run_id, asked["id"], "click_text", "领奖", text="领取")
    assert acted["ok"] and "seen_text" in acted
    after = mcp_server.assist_finish(run_id, asked["id"], "retry", "好了")
    assert after["async_continuation"]["state"] == "running" and after["async_continuation"]["attention"] is False
    final = mcp_server.get_run_result(run_id, wait_seconds=8)
    assert final["outcome"] == "succeeded" and final["report"]["metrics"][0]["value"] == 2
    assert final["report"]["assists"] == [{"reason": "b 没成", "step": "do(b)", "resolution": "retry", "by": "agent", "actions": 1}]
    assert mcp_server.list_runs(stats_days=1)["stats"]["runs"] == 1


@pytest.mark.parametrize("assist", [True, False])
def test_continuation_says_whether_help_may_be_asked(agent, assist) -> None:
    """开着求助的运行平时就带 attention=false，调用方据此不拉长查询间隔；没开的不带这个字段。"""
    expected = {"attention": False} if assist else {}

    def flag(result: dict) -> dict:
        return {k: v for k, v in result["async_continuation"].items() if k.startswith("attention")}

    agent.child("job", 'find_text(text="没有的字", on_failure="ask_agent")', "sleep(seconds=30)")
    started = mcp_server.start_run("job", assist=assist)
    assert flag(started) == expected
    asked = agent.wait_help()
    run_id = started["run_id"]
    # 步骤里点名要求助时，没开 assist 也照样提醒
    assert flag(mcp_server.get_run_result(run_id))["attention_id"] == asked["id"]
    assert flag(mcp_server.assist_finish(run_id, asked["id"], "continue")) == expected
    while agent.runner.get_status().assist:
        time.sleep(0.01)
    assert flag(mcp_server.get_run_result(run_id)) == expected
    mcp_server._RUN_HISTORY.clear()
    assert flag(mcp_server.get_run_result(run_id)) == expected
    agent.runner.stop()
    assert flag(mcp_server.get_run_result(run_id)) == {}


def test_agent_cannot_touch_the_game_outside_a_help_request(agent) -> None:
    with pytest.raises(RuntimeError, match="needs_help"):
        mcp_server.assist_act("run-1", "assist-1", "click", x=5, y=5)
    agent.start("sleep(seconds=30)")
    while not agent.runner.get_status().is_running:
        time.sleep(0.01)
    with pytest.raises(RuntimeError, match="needs_help"):
        mcp_server.assist_act("run-1", "assist-1", "click", x=5, y=5)
    with pytest.raises(ValueError):
        mcp_server.assist_act("", "", "click", x=5, y=5)
    assert agent.pad.calls == []


def test_old_webui_is_explained(monkeypatch) -> None:
    def old(method, path, payload=None, **_kwargs):
        raise RuntimeError('GameSight WebUI 请求失败 (404): {"detail":"Not Found"}')

    monkeypatch.setattr(mcp_server, "_preferred_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_audit", lambda *_a, **_k: None)
    monkeypatch.setattr(mcp_server, "_web_json", old)
    for call in (
        lambda: mcp_server.assist_act("r", "a", "click", x=1, y=1),
        lambda: mcp_server.assist_finish("r", "a", "retry"),
        lambda: mcp_server.list_runs(),
    ):
        with pytest.raises(RuntimeError, match="旧版本"):
            call()
    assert mcp_server._old_web_note({"success": True})["assist_available"] is False
    assert mcp_server._old_web_note({"run_id": "x"}) == {}


def test_result_survives_a_webui_restart(agent, monkeypatch) -> None:
    agent.child("job", "sleep(seconds=30)")
    run_id = mcp_server.start_run("job")["run_id"]
    while not agent.runner.get_status().is_running:
        time.sleep(0.01)
    agent.runner.interrupt("GameSight 重启，运行被打断。")
    fresh = ScriptRunner(profile_registry=agent.registry)
    monkeypatch.setattr(mcp_server, "script_runner", fresh)
    result = mcp_server.get_run_result(run_id)
    assert result["outcome"] == "failed" and "被打断" in result["error_message"]
    assert result["async_continuation"]["terminal"] is True


def test_run_started_in_the_webui_can_be_looked_up_by_its_id(agent) -> None:
    agent.child("job", "do(a)")
    task = agent.registry.upsert_task(TaskProfile("daily", "g", "每日", scripts=("job",)))
    agent.runner.run_task(task, {s.id: s for s in agent.registry.scripts()}, options=RunOptions(run_id="from-web"))
    assert mcp_server.get_run_result()["run_id"] == "from-web"
    mcp_server._RUN_HISTORY.clear()
    result = mcp_server.get_run_result("from-web")
    assert result["outcome"] == "succeeded" and result["report"]["run_id"] == "from-web"


def test_step_validation_knows_report_and_ask_agent(agent) -> None:
    good = ['find_text(text="领取", on_failure="ask_agent|skip_script")', 'report(key="n", text_region="0 0 0.5 0.5", pattern="(\\d+)/")']
    assert mcp_server._validate_step_list(good, "g")["valid"]
    for step in ('if_text(text="x", on_failure="ask_agent")', 'report(key="n")', 'report(key="n", pattern="(")', 'report(value="1")'):
        assert not mcp_server._validate_step_list([step], "g")["valid"], step


def _icon_frame(color=(240, 240, 240)):
    import cv2
    import numpy as np

    frame = np.full((1080, 1920, 3), 25, np.uint8)
    cv2.rectangle(frame, (300, 160), (1500, 260), (90, 90, 90), 2)  # 长边框不能把里面的图标连成一块
    for x in (400, 520, 640):
        cv2.circle(frame, (x, 210), 26, color, 4)
        cv2.line(frame, (x - 14, 224), (x + 14, 196), color, 4)
    cv2.putText(frame, "TITLE", (900, 225), cv2.FONT_HERSHEY_SIMPLEX, 1.4, color, 3)
    return frame


def test_icons_without_text_are_numbered() -> None:
    from gamesight.vision.icon_marks import draw_marks, find_icons

    frame = _icon_frame()
    marks = find_icons(frame, [Rect(895, 185, 160, 50)])
    assert [mark.id for mark in marks] == [1, 2, 3]
    for mark, x in zip(marks, (400, 520, 640), strict=True):
        assert abs(mark.center[0] - x) <= 4 and abs(mark.center[1] - 210) <= 4
    assert draw_marks(frame, marks).shape == frame.shape  # 原样大小，图上的像素就是坐标


def test_click_by_number_uses_the_picture_the_caller_saw(play, monkeypatch) -> None:
    shown = {"frame": _icon_frame()}
    monkeypatch.setattr(play.runner, "_latest_match_frame", lambda: (shown["frame"], 1, (0, 0)))
    play.fail["b"] = (1, None)
    play.start("do(b)")
    asked = play.wait_help()
    assert play.runner.assist_screenshot(asked["id"], marked=True) != play.runner.assist_screenshot(asked["id"])
    done = play.runner.assist_act("run-1", asked["id"], "click", mark=2)
    assert done["ok"] is True and done["detail"] == "(520, 210)"
    assert "没有编号 9" in play.runner.assist_act("run-1", asked["id"], "click", mark=9)["error"]
    play.pad.calls.clear()
    shown["frame"] = _icon_frame((60, 60, 60))[::-1].copy()  # 换了画面，原来的编号不算数
    assert "已经变了" in play.runner.assist_act("run-1", asked["id"], "click", mark=2)["error"]
    assert play.pad.calls == []


# ---- 请人几选一 ----


@pytest.fixture
def pick(play, monkeypatch):
    before = play.runner._perform_step
    play.picked = []

    def perform(expr, *args, **kwargs):
        if expr != "pick()":
            return before(expr, *args, **kwargs)
        play.picked.append(play.runner.ask_choice("选哪个", ["金币", "装备"], seconds=play.seconds, step="pick()"))
        return True

    monkeypatch.setattr(play.runner, "_perform_step", perform)
    play.seconds = 20
    return play


def test_a_choice_is_answered_with_a_number_and_never_touches_the_screen(pick) -> None:
    pick.start("pick()", assist_limit=0)  # 不占求助次数
    asked = pick.wait_help()
    assert asked["options"] == ["金币", "装备"]
    with pytest.raises(assist_module.AssistError) as refused:
        pick.runner.assist_act("run-1", asked["id"], "click", x=500, y=300)
    assert refused.value.code == 409
    for choice, note in ((0, ""), (0, "2星角色多"), (3, "都要"), (1, "2 缺装备")):
        with pytest.raises(assist_module.AssistError) as refused:
            pick.runner.assist_finish(asked["id"], "continue", note=note, run_id="run-1", choice=choice)
        assert refused.value.code == 422
    pick.runner.assist_finish(asked["id"], "choice", note="缺装备", run_id="run-1", choice=2)  # 编号对了就行
    report = pick.finish()
    assert pick.picked == [("continue", 2, "agent", "缺装备")] and report["outcome"] == "succeeded"
    assert not any(call[0] == "mouse_down" for call in pick.pad.calls)


def test_abort_is_still_abort_with_a_number(pick) -> None:
    pick.start("pick()")
    asked = pick.wait_help()
    pick.runner.assist_finish(asked["id"], "abort", run_id="run-1", choice=2)
    pick.finish()
    assert pick.picked[0][:2] == ("abort", 0)


def test_the_number_may_also_lead_the_note(pick) -> None:
    pick.start("pick()")
    asked = pick.wait_help()
    pick.runner.assist_finish(asked["id"], "continue", note="选 2，缺装备", run_id="run-1")
    pick.finish()
    assert pick.picked[0][:2] == ("continue", 2)


def test_nobody_to_ask_means_no_waiting(pick) -> None:
    pick.start("pick()", assist=False)
    report = pick.finish()
    assert pick.picked == [("unavailable", 0, "", "")] and report["assists"] == []


def test_an_unanswered_choice_times_out_and_later_failures_can_still_ask(pick) -> None:
    pick.seconds = 0.1
    pick.fail["b"] = (1, None)
    pick.start("pick()", "do(b)")
    asked = pick.wait_help()
    if asked.get("options"):
        asked = pick.wait_help(asked["id"])
    pick.runner.assist_finish(asked["id"], "retry", run_id="run-1")
    pick.finish()
    assert pick.picked[0][:2] == ("timeout", 0) and pick.done == ["b"]


@pytest.mark.parametrize("note", ["78 血是通关职级的本钱，选难度低的", "78，留着生命"])
def test_a_note_that_starts_with_some_other_number_is_fine(note) -> None:
    from gamesight.core.assist import _picked_option

    assert _picked_option(1, note, 3) == 1
    with pytest.raises(AssistError):
        _picked_option(1, "选 3，更稳", 3)
    with pytest.raises(AssistError):
        _picked_option(1, "3。更稳", 3)
