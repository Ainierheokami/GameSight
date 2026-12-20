"""刷本场次、留存体力、失败处理，以及清体力运行能被 get_run_result 查到。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight import mcp_server
from gamesight.core.script_runner import ExecutionStatus, ScriptRunner, SkipScriptException
from gamesight.stamina import StaminaManager
from gamesight.storage import AppPaths
from gamesight.vision.glow import find_moving_glow


def _script(script_id: str, *steps: str) -> SimpleNamespace:
    return SimpleNamespace(id=script_id, name=script_id, game_id="game_02", steps=steps)


@pytest.fixture
def clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """跑一次清体力；刷本脚本换成最小版本，返回（执行过的步骤, 剩余体力）。"""

    def run(stamina: int, *, reserve: int | None = None, fail_at: int = 0, on_failure: str = "skip_script"):
        paths = AppPaths.for_project(tmp_path)
        manager = StaminaManager(paths=paths)
        manager.calibrate("game_02", stamina, max_stamina=360)
        round_steps = (
            'if_stamina_batch(min_units=2, then_script="two", else_script="one")',
            'run_script(script_id="claim")',
            "stamina_batch_done()",
        )
        registry = SimpleNamespace(
            paths=paths,
            ensure_defaults=lambda: None,
            games=lambda: [],
            scripts=lambda: [
                _script(
                    "endfield_helper_protocol_clear",
                    'run_script(script_id="round")',
                    'if_stamina_batch(then_script="round", else_script="leave")',
                ),
                _script("round", *round_steps),
                _script("two", "mark_two()"),
                _script("one", "mark_one()"),
                _script("claim", "mark_claim()"),
                _script("leave", "mark_leave()"),
                _script("endfield_helper_leave_stage", "mark_quit()"),
            ],
        )
        runner = ScriptRunner(profile_registry=registry)
        runner._programs = None
        marks: list[str] = []
        original = runner.execute_step

        def execute(expr, **kwargs):
            if expr.startswith("mark_"):
                marks.append(expr[5:-2])
                if fail_at and marks.count("claim") == fail_at and expr == "mark_claim()":
                    raise RuntimeError("没找到裂隙")
                return True
            return original(expr, **kwargs)

        monkeypatch.setattr(runner, "execute_step", execute)
        monkeypatch.setattr(runner, "_capture_error_snapshot", lambda: None)
        params = {"calibrate": "false", "open_survival": "false", "target_id": "protocol_exp", "on_failure": on_failure}
        if reserve is not None:
            params["reserve"] = str(reserve)
        error = None
        try:
            runner._execute_smart_clear_stamina(
                params, game=SimpleNamespace(id="game_02", stamina_exit_script="endfield_helper_leave_stage"), stop_event=runner._stop_event, depth=0, max_depth=10
            )
        except SkipScriptException as skipped:
            error = skipped.reason
        return marks, StaminaManager(paths=paths).get("game_02").last_known_stamina, error

    return run


def test_second_round_is_skipped_when_it_would_eat_into_the_reserve(clear) -> None:
    marks, left, _ = clear(986, reserve=800)
    assert marks == ["two", "claim", "leave"]
    assert left == 826


def test_two_rounds_are_played_and_recorded_without_a_reserve(clear) -> None:
    marks, left, _ = clear(986)
    assert marks == ["two", "claim", "two", "claim"]
    assert left == 666


def test_single_unit_batch_picks_the_small_reward(clear) -> None:
    marks, left, _ = clear(900, reserve=800)
    assert marks == ["one", "claim", "leave"]
    assert left == 820


def test_failed_fight_leaves_the_stage_and_only_skips_this_script(clear) -> None:
    marks, left, reason = clear(986, fail_at=1)
    assert marks == ["two", "claim", "quit"]
    assert left == 986
    assert "没找到裂隙" in reason


def test_failure_after_first_reward_records_one_batch(clear) -> None:
    marks, left, reason = clear(986, fail_at=2)
    assert marks[-1] == "quit"
    assert left == 826
    assert "领到 1 场" in reason


def _scene(*, glow_x: int | None, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    frame = np.full((540, 960, 3), 60, np.uint8)
    frame[60:120, 700:800] = (20, 170, 220)  # 不动的黄色灯箱
    if glow_x is not None:
        noise = rng.integers(60, 200, (150, 40), np.uint8)
        frame[30:180, glow_x - 20 : glow_x + 20] = np.dstack([noise // 5, (noise * 0.7).astype(np.uint8), noise])
    return frame


def test_glow_is_found_by_flicker_and_still_yellow_things_are_ignored() -> None:
    hit = find_moving_glow([_scene(glow_x=300, seed=i) for i in range(6)])
    assert abs(hit.x - 300 / 960) < 0.03 and hit.score > 400
    assert find_moving_glow([_scene(glow_x=None, seed=i) for i in range(6)]).score == 0


def _web(monkeypatch, tmp_path, responses):
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_preferred_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_audit", lambda *_a, **_kw: None)
    monkeypatch.setattr(mcp_server, "_runs_root_path", lambda: tmp_path / "runs")
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])
    monkeypatch.setattr(mcp_server, "_web_json", responses)


def test_stamina_clear_can_be_followed_by_its_run_id(monkeypatch, tmp_path) -> None:
    sent = {}
    status = ExecutionStatus()

    def web(method, path, payload=None, **_kw):
        if path.endswith("/stamina/run-now"):
            sent.update(payload)
            return {"ok": True, "summary": "s", "run": {"kind": "task", "target_id": "daily", "target_name": "每日", "steps": ["a"]}}
        return {"logs": [{"id": 7}]}

    _web(monkeypatch, tmp_path, web)
    monkeypatch.setattr(mcp_server, "_backend_status", lambda _b: status)
    started = mcp_server.run_stamina_clear("game_02", reserve_stamina=800)
    assert sent["reserve_stamina"] == 800
    assert started["async_continuation"]["poll_args"]["run_id"] == started["run_id"]

    status = ExecutionStatus(
        is_running=True, runner_type="task", target_id="daily", target_name="每日", status="running", started_at=time.time()
    )
    assert mcp_server.get_run_result()["run_id"] == started["run_id"]
    assert mcp_server.get_run_result()["state"] == "running"


def test_latest_result_is_the_run_started_elsewhere_not_an_older_one(monkeypatch, tmp_path) -> None:
    _web(monkeypatch, tmp_path, lambda *_a, **_kw: {"logs": []})
    now = time.time()
    mcp_server._remember_run(
        "old-run", {"target_id": "sync", "target_name": "同步", "kind": "script", "queued_at": now - 3600, "result": {"run_id": "old-run", "state": "completed"}}
    )
    status = ExecutionStatus(
        is_running=True, runner_type="task", target_id="daily", target_name="每日", status="running", started_at=now - 60
    )
    monkeypatch.setattr(mcp_server, "_backend_status", lambda _b: status)
    first = mcp_server.get_run_result()
    assert (first["target_id"], first["state"]) == ("daily", "running")
    assert mcp_server.get_run_result()["run_id"] == first["run_id"]


@pytest.mark.anyio
async def test_unknown_tool_arguments_are_rejected() -> None:
    with pytest.raises(Exception, match="task_id"):
        await mcp_server.mcp.call_tool("get_run_result", {"task_id": "daily"})
    schema = mcp_server.mcp._tool_manager._tools["get_run_result"].parameters
    assert schema["additionalProperties"] is False


def test_protocol_scripts_reference_existing_helpers() -> None:
    folder = Path(__file__).parents[1] / "workspace" / "games" / "game_02" / "scripts"
    scripts = {path.stem: json.loads(path.read_text(encoding="utf-8"))["steps"] for path in folder.glob("*.json")}
    import re

    used = {name for steps in scripts.values() for step in steps for name in re.findall(r'script(?:_id)?="(\w+)"', step)}
    assert used <= set(scripts)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
