"""对方电脑上开着、这里还没有的游戏：登记、写脚本、只在远程跑，碰不到这台电脑。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from gamesight import mcp_server
from gamesight.core import script_runner as runner_module
from gamesight.core.callers import Caller, CallerBook
from gamesight.core.managed import ManagedPrograms, NotManagedError
from gamesight.core.script_runner import ScriptRunner
from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import AppPaths
from gamesight.web import app as web_app
from test_owners import VIEWER, ZHANG, _as, _choose, people  # noqa: F401
from test_remote_source import BROWSER, SOURCE, feed, manager  # noqa: F401

BOSS_AWAY = "boss-remote-only"
WINDOWS = [
    {"id": "0x9", "title": "演示", "app": "demo.exe", "minimized": False},
    {"id": "0xd", "title": "鸣潮  ", "app": "Client-Win64-Shipping.exe", "minimized": False},
]


@pytest.fixture
def registry(tmp_path, monkeypatch):
    found = ProfileRegistry(paths=AppPaths.for_project(tmp_path, tmp_path / "workspace"))
    found.upsert_game(GameProfile("demo", "演示", process_name="demo.exe", launch_path="C:/demo.exe"))
    found.upsert_script(ScriptProfile("old", "demo", "现成的", steps=("sleep(seconds=1)",)))
    monkeypatch.setattr(mcp_server, "profile_registry", found)
    return found


@pytest.fixture
def web(manager, people, registry, monkeypatch):  # noqa: F811
    people[ZHANG]["who"] = "zhang"
    people[BOSS_AWAY] = {**people[ZHANG], "name": "主人", "who": "boss", "trusted": True}
    monkeypatch.setattr(web_app.FeedClient, "windows", lambda *_a: {"screens": [], "windows": [dict(item) for item in WINDOWS]})
    monkeypatch.setattr(runner_module, "SendInputController", lambda: pytest.fail("不该用这台电脑的键鼠"))
    runner = ScriptRunner(profile_registry=registry, capture_manager=manager)
    for name, value in {"capture_manager": manager, "remote_settings": manager._remote_settings, "caller_book": CallerBook(manager._remote_settings),
                        "script_runner": runner, "profile_registry": registry}.items():
        monkeypatch.setattr(web_app, name, value)
    for name in ("_holder", "_run"):
        monkeypatch.setattr(web_app.device_desk, name, None)
    return SimpleNamespace(manager=manager, runner=runner)


def _act_as(monkeypatch, **who) -> None:
    monkeypatch.setattr(mcp_server, "_caller", lambda: Caller(**who))


def _wuwa(registry, **more) -> GameProfile:
    return registry.upsert_game(GameProfile("", "鸣潮", process_name="Client-Win64-Shipping.exe", remote_only=True, added_by="zhang", **more))


def test_register_the_open_window(web, registry) -> None:
    zhang = _as(ZHANG)
    assert _choose(zhang).status_code == 200
    web.manager.grab(3)
    made = zhang.post("/api/capture/remote/games", json={"window": "0xd", "name": "鸣潮"}).json()
    assert made["added"] and made["game"]["remote_only"] and made["game"]["process_name"] == "client-win64-shipping.exe"
    assert "added_by" not in made["game"]
    saved = next(game for game in registry.games() if game.id == made["game"]["id"])
    assert (saved.name, saved.remote_only, saved.added_by, saved.launch_path) == ("鸣潮", True, "zhang", "")
    listed = zhang.get("/api/capture/remote/windows").json()["windows"]
    assert {item["id"]: item["game_id"] for item in listed}["0xd"] == saved.id
    again = zhang.post("/api/capture/remote/games", json={"window": "0xd", "name": "换个名字"}).json()
    assert not again["added"] and again["game"]["id"] == saved.id and len(registry.games()) == 2
    assert zhang.post("/api/capture/remote/games", json={"window": "0x404"}).status_code == 409


def test_only_those_who_may_operate_can_register(web, registry) -> None:
    viewer = _as(VIEWER)
    assert _choose(viewer).status_code == 200
    web.manager.grab(3)
    assert viewer.post("/api/capture/remote/games", json={"window": "0xd"}).status_code == 403
    assert _as(None).post("/api/capture/remote/games", json={"window": "0xd"}).status_code == 403
    assert len(registry.games()) == 1


def test_the_same_program_here_is_not_ours(registry, web) -> None:
    game = _wuwa(registry)
    programs = ManagedPrograms(registry.games)
    assert programs.owner("Client-Win64-Shipping.exe") is None and programs.owner("demo.exe") is not None
    user = _as(None, BROWSER)
    for act in ("launch", "terminate", "goto"):
        assert user.post(f"/api/games/{game.id}/{act}", json={}).status_code in (403, 409)
    with pytest.raises(NotManagedError, match="只能在远程"):
        web.runner.run_single_step("press_scan_codes(scan_code=17)", game=game)
    script = registry.upsert_script(ScriptProfile("", game.id, "每日", steps=("press_scan_codes(scan_code=17)",)))
    assert web.runner.run_script(script) is False
    assert "只能在远程" in web.runner.get_status().error_message


@pytest.mark.parametrize("step", ["run_script(script_id=daily)", "loop(script_id=daily, count=1)", "if_stamina_batch(min_units=0, then_script=daily, else_script=daily)"])
def test_a_local_script_cannot_borrow_one(web, registry, step) -> None:
    game = _wuwa(registry)
    registry.upsert_script(ScriptProfile("daily", game.id, "每日", steps=("sleep(seconds=0)",)))
    outer = registry.upsert_script(ScriptProfile("outer", "demo", "套一层", steps=(step,)))
    web.runner.run_script(outer)
    assert web.runner.get_status().status == "failed" and "只能在远程" in web.runner.get_status().error_message


def test_a_local_task_cannot_include_one(web, registry) -> None:
    game = _wuwa(registry)
    registry.upsert_script(ScriptProfile("daily", game.id, "每日", steps=("sleep(seconds=0)",)))
    task = registry.upsert_task(TaskProfile("", "demo", "混着", scripts=("old", "daily")))
    assert web.runner.run_task(task, {item.id: item for item in registry.scripts()}) is False
    assert "只能在远程" in web.runner.get_status().error_message


def test_who_can_write_scripts(registry, monkeypatch) -> None:
    game = _wuwa(registry)
    _act_as(monkeypatch, name="张三", who="zhang")
    made = mcp_server.create_script(game.id, "每日", ["foreground_window(process_name=Client-Win64-Shipping.exe)", "press_scan_codes(scan_code=17)"])["script"]
    assert mcp_server.update_script(made["id"], ["sleep(seconds=1)"])["updated"]
    task = mcp_server.create_task(game.id, "每日", [made["id"]])["task"]
    assert mcp_server.update_task(task["id"], [made["id"]], [made["id"]])["updated"]
    assert mcp_server.update_game_guide(game.id, "Esc 返回")["updated"]
    assert mcp_server.save_combat_profile(game.id, {"id": "team"})["profile"]["id"] == "team"
    assert [item["id"] for item in mcp_server.list_combat_profiles(game.id)["profiles"]] == ["team"]
    assert mcp_server.get_stamina_status(game.id)["stamina"]["game_id"] == game.id
    with pytest.raises(ValueError, match="没有这些脚本"):
        mcp_server.create_task(game.id, "混进来", ["old"])
    for refused in (lambda: mcp_server.update_script("old", ["sleep(seconds=1)"]), lambda: mcp_server.create_script("demo", "x", ["sleep(seconds=1)"]),
                    lambda: mcp_server.save_combat_profile("demo", {"id": "x"}), lambda: mcp_server.list_combat_profiles("demo"),
                    lambda: mcp_server.get_stamina_status("demo"),
                    lambda: mcp_server.update_game_guide("demo", "x"), lambda: mcp_server.list_assets("demo"), lambda: mcp_server.create_task("demo", "x", ["old"])):
        with pytest.raises(PermissionError, match="不能改"):
            refused()
    editable = {item["id"]: item["editable"] for item in mcp_server.list_runnables()["games"]}
    assert editable == {"demo": False, game.id: True}
    _act_as(monkeypatch, name="李四", who="li")
    with pytest.raises(PermissionError):
        mcp_server.update_script(made["id"], ["sleep(seconds=2)"])
    _act_as(monkeypatch, name="主人", who="boss", trusted=True)  # 主人这一次只限远程
    assert mcp_server.update_script(made["id"], ["sleep(seconds=2)"])["updated"]
    with pytest.raises(PermissionError):
        mcp_server.update_script("old", ["sleep(seconds=2)"])
    _act_as(monkeypatch, name="主人", local=True)
    assert mcp_server.update_script("old", ["sleep(seconds=2)"])["updated"]


def test_remote_scripts_cannot_name_other_programs(registry) -> None:
    game = _wuwa(registry)
    for step in ("foreground_window(process_name=demo.exe)", "launch_process(executable=C:/Windows/System32/cmd.exe)"):
        assert not mcp_server.validate_script(steps=[step], game_id=game.id)["valid"]


@pytest.mark.parametrize("control, size, problem", [
    ({"state": "ready", "game_id": "demo"}, 40, None),
    ({"state": "ready", "game_id": "demo"}, 90, "小块"),
    ({"state": "ready", "game_id": "other"}, 40, "不能从上面裁模板"),
    ({"state": "asking", "game_id": "demo"}, 40, "不能从上面裁模板"),
    ({}, 40, "不能从上面裁模板"),
])
def test_small_crops_from_the_window_he_agreed_to(registry, monkeypatch, control, size, problem) -> None:
    monkeypatch.setattr(mcp_server, "_remote_selected", lambda: True)
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_remote_status", lambda *_a: {"control": control})
    frame = np.random.default_rng(1).integers(0, 255, (200, 200, 3), np.uint8)
    monkeypatch.setattr(mcp_server, "_current_frame", lambda: ({}, frame))
    if problem is None:
        assert mcp_server.capture_crop_asset("demo", 10, 10, size, size, "icon")["asset"]["path"].startswith("asset://")
    else:
        with pytest.raises((RuntimeError, ValueError), match=problem):
            mcp_server.capture_crop_asset("demo", 10, 10, size, size, "icon")


def test_the_web_page_keeps_the_mark(web, registry) -> None:
    game = _wuwa(registry)
    body = {"id": game.id, "name": "鸣潮", "process_name": game.process_name}
    web_app.save_game(web_app.GameProfileRequest(**body))  # 旧页面不带这个字段
    saved = next(item for item in registry.games() if item.id == game.id)
    assert saved.remote_only and saved.added_by == "zhang"
    web_app.save_game(web_app.GameProfileRequest(**body, remote_only=False))
    assert not next(item for item in registry.games() if item.id == game.id).remote_only
