"""运行报告：不管怎么结束都有收尾，数据真实，列表和统计经得起坏文件。"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight import mcp_artifacts
from gamesight.core import run_reports as reports_module
from gamesight.core.contracts import Rect
from gamesight.core.run_reports import RunOptions, RunRecorder, RunReportStore, clean_value, run_reports
from gamesight.core.script_runner import ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.stamina import StaminaManager
from gamesight.storage import AppPaths
from gamesight.vision import ocr


@pytest.fixture
def world(tmp_path, monkeypatch):
    registry = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    registry.upsert_game(GameProfile("g", "游戏"))
    runner = ScriptRunner(profile_registry=registry)
    runner._programs = None
    monkeypatch.setattr(runner, "_capture_error_snapshot", lambda: None)

    def script(script_id: str, *steps: str) -> ScriptProfile:
        return registry.upsert_script(ScriptProfile(script_id, "g", f"脚本{script_id}", steps=steps))

    def task(*ids: str, options: RunOptions | None = None) -> bool:
        profile = registry.upsert_task(TaskProfile("t", "g", "每日", scripts=ids))
        return runner.run_task(profile, {s.id: s for s in registry.scripts()}, options=options)

    yield SimpleNamespace(runner=runner, registry=registry, script=script, task=task)
    runner.stop()
    assert runner._run_slot.acquire(timeout=8)
    runner._run_slot.release()


def _only() -> dict:
    (row,) = run_reports.list()["runs"]
    return run_reports.get(row["run_id"])


def test_task_report_has_every_script_and_the_real_outcome(world) -> None:
    world.script("a", 'report(key="n", label="任务数", value="3", unit="个")', 'report(key="n", label="任务数", value="4", unit="个")')
    world.script("b", 'find_template(path="none.png", on_failure="skip_script")')
    assert world.task("a", "b", options=RunOptions(run_id="mine-1", trigger="schedule"))

    report = _only()
    assert (report["run_id"], report["trigger"], report["target_type"], report["game_name"]) == ("mine-1", "schedule", "task", "游戏")
    assert report["outcome"] == "partial" and "脚本b" in report["outcome_reason"]
    assert [item["status"] for item in report["scripts"]] == ["succeeded", "skipped"]
    assert report["metrics"] == [{"key": "n", "label": "任务数", "value": 4, "unit": "个", "group": ""}]
    assert report["stamina"] is None
    assert report["finished_at"] >= report["started_at"] and "owner" not in report
    assert any("none.png" in item["message"] for item in report["issues"])
    assert "脚本b" in report["summary"] and world.runner.get_status().run_id == "mine-1"


def test_failed_run_reports_the_reason(world) -> None:
    world.script("a", 'run_script(script_id="gone")')
    world.script("b", "sleep(seconds=0)")
    assert not world.task("a", "b")
    report = _only()
    assert report["outcome"] == "failed" and "gone" in report["outcome_reason"]
    assert [item["status"] for item in report["scripts"]] == ["failed"]


@pytest.mark.parametrize("as_task", [True, False])
def test_stopped_run_is_cancelled_not_completed(world, as_task) -> None:
    script = world.script("a", "sleep(seconds=30)")
    results: list[bool] = []
    thread = threading.Thread(target=lambda: results.append(world.task("a") if as_task else world.runner.run_script(script)))
    thread.start()
    while not world.runner.get_status().current_step_expr.startswith("sleep"):
        time.sleep(0.01)
    assert world.runner.stop()
    # 停止那一刻报告就已经收尾，不用等执行线程退出
    assert run_reports.list()["runs"][0]["outcome"] == "cancelled"
    thread.join(5)
    assert results == [False] and world.runner.get_status().status == "stopped"
    report = _only()
    assert report["outcome"] == "cancelled" and [item["status"] for item in report["scripts"]] == ["cancelled"]


def test_error_raised_while_stopping_is_not_a_failure(world, monkeypatch) -> None:
    script = world.script("a", "sleep(seconds=1)")

    def step(expr, **_kwargs):
        world.runner.stop()
        raise RuntimeError("截不到游戏画面")

    monkeypatch.setattr(world.runner, "execute_step", step)
    assert not world.runner.run_script(script)
    assert world.runner.get_status().status == "stopped" and _only()["outcome"] == "cancelled"


def test_run_that_never_got_going_is_reported_as_failed(world) -> None:
    script = world.script("a", "sleep(seconds=0)")
    with pytest.raises(ValueError):
        world.runner.run_script(script, params={"nope": 1})
    status = world.runner.get_status()
    assert (status.target_id, status.status, status.is_running) == ("a", "failed", False)
    assert "nope" in _only()["outcome_reason"]


def test_report_that_cannot_be_written_does_not_hurt_the_script(world, monkeypatch) -> None:
    def broken(self, report):
        raise OSError("磁盘满了")

    monkeypatch.setattr(RunReportStore, "write", broken)
    assert world.runner.run_script(world.script("a", 'report(key="n", value="1")'))
    assert world.runner.get_status().status == "completed"


def test_service_shutdown_closes_the_report_as_interrupted(world) -> None:
    script = world.script("a", "sleep(seconds=30)")
    thread = threading.Thread(target=world.runner.run_script, args=(script,))
    thread.start()
    while not world.runner.get_status().is_running:
        time.sleep(0.01)
    world.runner.interrupt("服务重启")
    assert _only()["outcome"] == "failed" and _only()["outcome_reason"] == "服务重启"
    thread.join(5)
    assert _only()["outcome"] == "failed"


def test_only_one_run_at_a_time_and_restart_waits_for_the_old_thread(world) -> None:
    long, short = world.script("a", "sleep(seconds=30)"), world.script("b", "sleep(seconds=0)")
    thread = threading.Thread(target=world.runner.run_script, args=(long,))
    thread.start()
    while not world.runner.get_status().is_running:
        time.sleep(0.01)
    assert not world.runner.run_script(short)
    assert world.runner.get_status().target_id == "a"
    world.runner.stop()
    assert world.runner.run_script(short)
    thread.join(5)
    assert sorted(item["outcome"] for item in run_reports.list()["runs"]) == ["cancelled", "succeeded"]


def test_toggle_pause_does_not_deadlock_and_pause_is_counted(world) -> None:
    script = world.script("a", "sleep(seconds=0.3)")
    thread = threading.Thread(target=world.runner.run_script, args=(script,))
    thread.start()
    while not world.runner.get_status().is_running:
        time.sleep(0.01)
    assert world.runner.toggle_pause() and world.runner.get_status().is_paused
    time.sleep(0.3)
    assert world.runner.toggle_pause() and not world.runner.get_status().is_paused
    thread.join(5)
    waits = _only()["waits"]
    assert waits["paused_seconds"] >= 0.2 and waits["assist_seconds"] == 0


def test_user_wait_has_an_entry_point(world, monkeypatch) -> None:
    script = world.script("a", "sleep(seconds=0)")
    monkeypatch.setattr(world.runner, "execute_step", lambda *_a, **_k: world.runner.add_user_wait(12.5) or True)
    world.runner.run_script(script)
    assert _only()["waits"]["user_seconds"] == 12.5


def _lines(*texts: str) -> list[ocr.TextLine]:
    return [ocr.TextLine(text, 0.99, Rect(10, 10 + 30 * i, 100, 20)) for i, text in enumerate(texts)]


def test_report_step_reads_numbers_from_the_screen(world, monkeypatch) -> None:
    monkeypatch.setattr(world.runner, "_latest_match_frame", lambda: (np.zeros((100, 200, 3), np.uint8), None, (0, 0)))
    monkeypatch.setattr(ocr.TextReader, "read", lambda self, *_a, **_k: _lines("积分 1,250/8,000", "剩余 3 次"))
    script = world.script(
        "a",
        r'report(key="score", label="积分", text_region="0 0 1 1", pattern="积分\s*([\d,]+)")'.replace(",]", "]"),
        r'report(key="left", label="剩余次数", text_region="0 0 1 1", pattern="剩余 (\d+)", unit="次", group="副本")',
        r'report(key="gone", label="没有的", text_region="0 0 1 1", pattern="胜场(\d+)")',
        r'report(key="bad", label="写坏的", text_region="0 0 1 1", pattern="(")',
    )
    assert world.runner.run_script(script)
    report = _only()
    assert {item["key"]: item["value"] for item in report["metrics"]} == {"score": 1, "left": 3}
    assert report["outcome"] == "succeeded"
    assert any("没有的" in item["message"] for item in report["issues"])


def test_values_become_numbers_only_when_they_are() -> None:
    values = ["1,250", "3.5", "007", "12/30", "", 2.0, True, "1,2"]
    assert [clean_value(value) for value in values] == [1250, 3.5, "007", "12/30", "", 2, True, "1,2"]


# ---- 体力 ----


@pytest.fixture
def stamina(tmp_path, monkeypatch):
    """清体力走真实流程，画面读数和刷本动作换成替身。"""

    def run(game_id: str, target_id: str, readings: list, *, scripts=(), hook=None, stamina=180, assist=False):
        paths = AppPaths.for_project(tmp_path)
        manager = StaminaManager(paths=paths)
        manager.calibrate(game_id, stamina)
        registry = SimpleNamespace(paths=paths, ensure_defaults=lambda: None, games=lambda: [], scripts=lambda: list(scripts))
        runner = ScriptRunner(profile_registry=registry)
        runner._programs = None
        monkeypatch.setattr(runner, "_capture_error_snapshot", lambda: None)
        monkeypatch.setattr(runner, "_latest_match_frame", lambda: (np.zeros((1080, 1920, 3), np.uint8), None, (0, 0)))
        seen = iter(readings)
        monkeypatch.setattr("gamesight.stamina.read_stamina_from_frame", lambda *_a, **_k: next(seen, None))
        original = runner.execute_step

        def execute(expr, **kwargs):
            if expr.startswith(("smart_clear_stamina", "run_script", "if_stamina_batch", "stamina_batch_done")):
                return original(expr, **kwargs)
            return True if hook is None else hook(runner, expr)

        monkeypatch.setattr(runner, "execute_step", execute)
        step = f'smart_clear_stamina(target_id="{target_id}", open_survival=false)'
        script = ScriptProfile("clear", game_id, "清体力", steps=(step,))
        runner.run_script(script, SimpleNamespace(id=game_id, name="游戏"), options=RunOptions(assist=assist))
        return _only(), StaminaManager(paths=paths).get(game_id).last_known_stamina

    return run


def _native_target(root: Path):
    """走内置流程（不指定脚本）的刷本目标。"""
    options = StaminaManager(paths=AppPaths.for_project(root)).get("starrail").target_options
    return next(item for item in options if not item.script_id and not item.id.startswith("cultivate_"))


def test_spent_counts_settled_fights_not_the_difference(stamina, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(ScriptRunner, "_has_script", lambda *_: False)
    target = _native_target(tmp_path)
    # 刷完画面上读到的数比「刷前 - 消耗」多：中途回了体力，消耗不能跟着变小
    report, _left = stamina("starrail", target.id, [(180, 300), (150, 300)])
    entry = report["stamina"]
    fights = entry["spent"] // target.cost_per_unit
    assert entry["before"] == 180 and entry["after"] == 150 and entry["limit"] == 300
    assert fights >= 1 and entry["spent"] == fights * target.cost_per_unit != 30
    assert [m["value"] for m in report["metrics"] if m["key"] == "stamina_spent"] == [entry["spent"]]


@pytest.mark.parametrize("how", ["stop", "error"])
def test_fight_without_a_settlement_screen_makes_spent_unknown(stamina, how, tmp_path) -> None:
    target = _native_target(tmp_path)

    def hook(runner, expr):
        if "退出关卡" not in expr:
            return True
        if how == "stop":
            runner.stop()
            return False
        raise TimeoutError("没看到结算")

    report, left = stamina("starrail", target.id, [(180, 300)], hook=hook)
    assert report["outcome"] == ("cancelled" if how == "stop" else "failed")
    assert report["stamina"]["spent"] is None and report["stamina"]["after"] is None
    assert left == 180 and not report["metrics"]


def _child(script_id: str, *steps: str) -> SimpleNamespace:
    return SimpleNamespace(id=script_id, name=script_id, game_id="game_02", steps=steps)


@pytest.mark.parametrize(("steps", "spent"), [(("mark()", "stamina_batch_done()"), 160), (("mark()",), None), (("mark()", 'if_stamina_batch(min_units=99, then_script="x")', "sleep(seconds=0)"), None)])
def test_spent_is_only_known_when_the_script_counts_rewards(stamina, steps, spent) -> None:
    report, _left = stamina("game_02", "protocol_exp", [], scripts=[_child("endfield_helper_protocol_clear", *steps)], stamina=360)
    assert report["stamina"]["spent"] == spent
    assert report["stamina"]["before"] is None


def test_not_enough_stamina_is_zero_spent(stamina) -> None:
    report, _left = stamina("game_02", "protocol_exp", [(3, 360)], scripts=[_child("endfield_helper_protocol_clear", "mark()")], stamina=3)
    assert report["outcome"] == "partial" and report["stamina"]["spent"] == 0 and report["stamina"]["before"] == 3


def test_one_unknown_part_makes_the_total_unknown(tmp_path) -> None:
    recorder = RunRecorder(RunReportStore(tmp_path), run_id="r", target_type="script", target_id="a", target_name="a")
    recorder.stamina(reading=200, limit=300, name="体力")
    recorder.stamina(reading=190)
    recorder.stamina(spent=40)
    assert recorder.snapshot()["stamina"] == {"before": 200, "after": None, "spent": 40, "limit": 300, "name": "体力"}
    recorder.stamina(spent_unknown=True)
    recorder.stamina(spent=40)
    snapshot = recorder.snapshot()
    assert snapshot["stamina"]["spent"] is None and snapshot["metrics"] == []


# ---- 列表、坏文件、被打断 ----


def _write(root: Path, run_id: str, started: float, **extra) -> Path:
    report = {
        "schema_version": 1, "run_id": run_id, "target_type": "task", "target_id": "t", "target_name": "每日", "game_id": "g",
        "started_at": started, "finished_at": started + 60, "duration_seconds": 60, "outcome": "succeeded",
        "scripts": [], "metrics": [], "stamina": None, "waits": {}, "assists": [], "issues": [], "summary": "", **extra,
    }
    path = root / run_id / "report.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return path


def test_list_pages_filters_and_survives_bad_files(tmp_path) -> None:
    store = RunReportStore(tmp_path)
    for index in range(5):
        _write(tmp_path, f"r{index}", 1000.0 + index, game_id="g" if index % 2 else "h", scripts=[{"name": "x", "status": "succeeded"}])
    (tmp_path / "old-run").mkdir()  # 旧版本留下的运行没有报告
    (tmp_path / "old-run" / "result.json").write_text("{}", encoding="utf-8")
    (tmp_path / "history.json").write_text("{}", encoding="utf-8")
    for name, text in {"torn": '{"run_id": "torn", "sta', "list": "[]", "nodate": '{"run_id": "nodate", "outcome": "failed"}'}.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "report.json").write_text(text, encoding="utf-8")

    first = store.list(limit=2)
    assert [item["run_id"] for item in first["runs"]] == ["r4", "r3"] and "scripts" not in first["runs"][0]
    second = store.list(limit=2, before=first["next_before"])
    assert [item["run_id"] for item in second["runs"]] == ["r2", "r1"]
    assert store.list(limit=2, before=second["next_before"]) == {"runs": store.list()["runs"][-1:], "next_before": None}
    assert [item["run_id"] for item in store.list(game_id="g")["runs"]] == ["r3", "r1"]
    assert store.get("torn") is None and store.get("missing") is None
    with pytest.raises(ValueError):
        store.get("../etc")


def test_finished_reports_are_read_once(tmp_path, monkeypatch) -> None:
    store = RunReportStore(tmp_path)
    for index in range(30):
        _write(tmp_path, f"r{index}", 1000.0 + index)
    assert len(store.list()["runs"]) == 30
    monkeypatch.setattr(store, "_load", lambda _path: pytest.fail("读过的不该再读"))
    assert len(store.list()["runs"]) == 30


def test_run_cut_off_by_a_restart_is_closed_when_read(tmp_path) -> None:
    store = RunReportStore(tmp_path)
    started = time.time() - 500
    path = _write(
        tmp_path, "cut", started, outcome="running", finished_at=None, owner={"pid": 2**22 + 5, "created": 1.0},
        assists=[{"id": "a1", "reason": "卡住", "step": "", "opened_at": started, "closed_at": None, "resolution": "", "by": "", "actions": []}],
    )
    os.utime(path, (started + 120, started + 120))
    (row,) = store.list()["runs"]
    assert row["outcome"] == "failed" and row["duration_seconds"] == pytest.approx(120, abs=2)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["assists"][0]["resolution"] == "interrupted" and "被打断" in saved["outcome_reason"]


def test_run_of_another_living_process_is_left_alone(tmp_path) -> None:
    owner = reports_module._process_identity()
    _write(tmp_path, "live", time.time() - 5, outcome="running", finished_at=None, owner=owner)
    (row,) = RunReportStore(tmp_path).list()["runs"]
    assert row["outcome"] == "running" and row["duration_seconds"] >= 4


def test_stats_only_count_finished_recent_runs(tmp_path) -> None:
    now = time.time()
    _write(tmp_path, "a", now - 100, stamina={"spent": 120}, duration_seconds=60)
    _write(tmp_path, "b", now - 200, outcome="failed", stamina={"spent": None}, duration_seconds=30)
    _write(tmp_path, "c", now - 300, target_id="other", target_name="别的", stamina={"spent": 40})
    _write(tmp_path, "old", now - 9 * 86400)
    _write(tmp_path, "live", now, outcome="running", owner=reports_module._process_identity())
    stats = RunReportStore(tmp_path).stats(days=7)
    assert (stats["runs"], stats["succeeded"], stats["failed"], stats["cancelled"]) == (3, 2, 1, 0)
    assert stats["stamina_spent"] == 160 and stats["total_seconds"] == 150
    assert stats["by_target"][0] == {"target_id": "t", "target_name": "每日", "runs": 2, "succeeded": 1, "avg_seconds": 45.0}


def test_run_ids_in_the_same_second_do_not_overwrite(tmp_path) -> None:
    first = reports_module.new_run_id("每日 a", tmp_path)
    _write(tmp_path, first, 1.0)
    second = reports_module.new_run_id("每日 a", tmp_path)
    assert second != first and mcp_artifacts.validate_run_id(second)
