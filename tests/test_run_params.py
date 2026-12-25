"""脚本声明的运行参数：声明检查、取值检查、传给步骤，以及 agent 看得到、传得进。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gamesight import mcp_server
from gamesight.core.run_params import declared_params, normalize_params, resolve_params, task_script_ids
from gamesight.core.script_runner import ExecutionStatus, ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.stamina import StaminaManager
from gamesight.storage import AppPaths

TIMES = {"name": "times", "type": "integer", "description": "刷几次", "default": 2, "min": 1, "max": 9}


@pytest.fixture
def registry(tmp_path) -> ProfileRegistry:
    item = ProfileRegistry(paths=AppPaths.for_project(tmp_path))
    item.upsert_game(GameProfile("demo", "示例", "demo.exe", stamina_sync_script="sync", stamina_exit_script="leave"))
    item.upsert_script(ScriptProfile("hit", "demo", "打一下", steps=('type_text(text="{word}")',)))
    item.upsert_script(
        ScriptProfile(
            "farm",
            "demo",
            "刷本",
            steps=('loop(script_id="hit", count="{times}")',),
            params=(TIMES, {"name": "word", "type": "text"}),
        )
    )
    item.upsert_script(ScriptProfile("outer", "demo", "外层", steps=('run_script(script_id="farm")',)))
    item.upsert_task(TaskProfile("daily", "demo", "每日", scripts=({"script_id": "outer", "enabled": True},)))
    return item


def test_declarations_survive_a_save_and_plain_scripts_stay_clean(registry) -> None:
    scripts = {item.id: item for item in registry.scripts()}
    assert scripts["farm"].params[0] == TIMES
    assert "params" not in scripts["hit"].json()
    game = registry.games()[0]
    assert (game.stamina_sync_script, game.stamina_exit_script) == ("sync", "leave")


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "Bad Name"},
        {"name": "x", "type": "list"},
        {"name": "x", "type": "integer", "default": "many"},
        {"name": "x", "type": "text", "min": 1},
        {"name": "x", "type": "integer", "min": 5, "default": 1},
    ],
)
def test_bad_declarations_are_rejected(bad) -> None:
    with pytest.raises(ValueError):
        normalize_params([bad])


def test_a_task_offers_the_params_of_nested_scripts(registry) -> None:
    task = registry.tasks()[0]
    assert [p["name"] for p in declared_params(registry, task_script_ids(task))] == ["times", "word"]


@pytest.mark.parametrize("given", [{"time": 3}, {"times": "三"}, {"times": 2.5}, {"times": True}, {"times": 10}])
def test_wrong_names_and_values_are_reported(given) -> None:
    with pytest.raises(ValueError):
        resolve_params([TIMES], given)


def test_values_reach_nested_steps_for_this_run_only(registry, monkeypatch) -> None:
    runner = ScriptRunner(profile_registry=registry)
    runner._programs = None
    typed: list[str] = []
    monkeypatch.setattr("gamesight.core.script_runner._ensure_input_access", lambda *_a: None)
    controller = SimpleNamespace(type_text=lambda text, *_a, **_k: typed.append(text))
    monkeypatch.setattr(runner, "_get_controller", lambda: controller)
    monkeypatch.setattr(runner, "_remember_work_window", lambda *_a: False)
    monkeypatch.setattr("gamesight.core.script_runner._find_window_by_process", lambda *_a, **_k: None)
    outer = next(s for s in registry.scripts() if s.id == "outer")
    # 值里的逗号、引号和等号只当文字，不会改掉步骤的其他参数
    assert runner.run_script(outer, params={"times": 3, "word": 'a", count="99'})
    assert typed == ['a", count="99'] * 3
    assert runner.get_status().params["times"] == 3
    typed.clear()
    assert runner.run_script(outer, params={"word": "b"})
    assert typed == ["b", "b"]


def test_stamina_targets_are_listed_as_choices(registry) -> None:
    paths = registry.paths
    target = next(iter(StaminaManager(paths=paths).get("starrail").target_options))
    script = SimpleNamespace(
        id="clear", game_id="starrail", steps=(), params=({"name": "target_id", "type": "text", "choices_from": "stamina_targets"},)
    )
    declared = declared_params(SimpleNamespace(paths=paths, scripts=lambda: [script]), ["clear"])
    assert declared[0]["choices"][target.id] == target.label
    with pytest.raises(ValueError, match="nowhere"):
        resolve_params(declared, {"target_id": "nowhere"})


def test_agent_sees_passes_and_resumes_with_params(registry, monkeypatch) -> None:
    sent: list[tuple[str, object]] = []
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    monkeypatch.setattr(mcp_server, "_preferred_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_backend_status", lambda _b: ExecutionStatus())
    monkeypatch.setattr(mcp_server, "_web_log_cursor", lambda: 0)
    monkeypatch.setattr(mcp_server, "_audit", lambda *_a, **_k: None)
    monkeypatch.setattr(mcp_server, "_web_json", lambda _m, path, payload=None, **_k: sent.append((path, payload)) or {})
    listed = mcp_server.list_runnables()
    assert [p["name"] for p in listed["tasks"][0]["params"]] == ["times", "word"]
    with pytest.raises(ValueError, match="times"):
        mcp_server.start_run("daily", params={"count": 1})
    assert sent == []
    mcp_server.start_run("daily", params={"times": 4})
    assert [(path, body["params"], body["trigger"], body["assist"]) for path, body in sent] == [
        ("/api/tasks/daily/run", {"times": 4}, "mcp", True)
    ]
    status = ExecutionStatus(status="failed", params={"times": 4})
    hint = mcp_server._rescue_hint({"target_id": "daily", "kind": "task"}, status, [])
    assert hint["resume"]["args"]["params"] == {"times": 4}


def test_agent_edits_keep_declarations_unless_told(registry, monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    monkeypatch.setattr(mcp_server, "_audit", lambda *_a, **_k: None)
    steps = ['loop(script_id="hit", count="{times}")', 'type_text(text="{nope}")']
    result = mcp_server.update_script("farm", steps)
    assert result["script"]["params"][0]["name"] == "times"
    assert any("nope" in item["message"] for item in result["validation"]["warnings"])
    assert "params" not in mcp_server.update_script("farm", steps, params=[])["script"]
