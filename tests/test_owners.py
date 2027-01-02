"""谁能用谁的设备：票据怎么来、能看能操作什么、谁先用着、权限没了怎么停。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session
import pytest
import uvicorn

from gamesight import mcp_server
from gamesight.core import callers, script_runner as runner_module
from gamesight.core.callers import HEADER, META_KEY, CallerBook
from gamesight.core.script_runner import ScriptRunner
from gamesight.profiles import ScriptProfile
from gamesight.web import app as web_app, desk as desk_module
from gamesight.web.desk import Desk
from test_remote_control import GAME
from test_remote_source import AGENT, BROWSER, LOCAL, SOURCE, Feed, _settings, _until, feed, manager  # noqa: F401

OTHER = "remote:a2"
ZHANG, LI, BOSS, VIEWER = "zhang-ticket-1", "li-ticket-1", "boss-ticket-1", "viewer-ticket-1"
LOOK = ScriptProfile(id="look", game_id="demo", name="看一会儿", steps=("sleep(seconds=30)",))
CLICK = ScriptProfile(id="click", game_id="demo", name="点一下", steps=("click(x=3, y=4)",))
BROKEN = ScriptProfile(id="broken", game_id="demo", name="会失败", steps=("find_text(text=秘密的字, action=none, timeout=0)",))


def _device(watch: bool = True, operate: bool = True, name: str = "测试电脑", assist: str = "a1", why: str = "") -> dict:
    return {"id": assist, "name": name, "watch": watch, "operate": operate, "why": why}


@pytest.fixture
def people(feed, monkeypatch):  # noqa: F811
    """票据 -> 接口答的身份。改它就是改权限。"""
    known = {
        ZHANG: {"name": "张三", "local": False, "assists": [_device()]},
        LI: {"name": "李四", "local": False, "assists": [_device(assist="a2", name="李四的电脑")]},
        BOSS: {"name": "主人", "local": True, "assists": []},
        VIEWER: {"name": "王五", "local": False, "assists": [_device(operate=False, why="只分享了看")]},
    }
    real = Feed.handle

    def handle(self, http, name, body):
        def say(status, value):
            data = json.dumps(value).encode()
            http.send_response(status)
            http.send_header("Content-Length", str(len(data)))
            http.end_headers()
            http.wfile.write(data)

        if name == "caller":
            self.calls.append((name, body))
            return say(200, known[body["ticket"]]) if body["ticket"] in known else say(404, {"detail": "票据不认识"})
        if name == "list":
            self.calls.append((name, body))
            live = {"state": self.session, "purpose": self.purpose} if self.session else None
            shared = {"online": True, "screen": "ask", "live": live, "error": self.error}
            return say(200, {"sources": [{"id": "a1", "name": "测试电脑", **shared}, {"id": "a2", "name": "李四的电脑", **shared}]})
        return real(self, http, name, body)

    monkeypatch.setattr(Feed, "handle", handle)
    monkeypatch.setattr(callers, "FRESH_SECONDS", 0.0)
    return known


@pytest.fixture
def web(manager, people, monkeypatch, tmp_path):  # noqa: F811
    """整套 WebUI：真的捕获管理器和执行器，本机的键鼠和程序一碰就算失败。"""
    registry = SimpleNamespace(
        games=lambda: [GAME], scripts=lambda: [LOOK, CLICK, BROKEN], tasks=lambda: [], ensure_defaults=lambda: None,
        paths=SimpleNamespace(workspace_dir=tmp_path),
    )
    touched: list[str] = []
    monkeypatch.setattr(runner_module, "SendInputController", lambda: touched.append("键鼠"))
    monkeypatch.setattr(runner_module.subprocess, "Popen", lambda *_a, **_k: touched.append("Popen"))
    runner = ScriptRunner(profile_registry=registry, capture_manager=manager)
    monkeypatch.setattr(web_app, "capture_manager", manager)
    monkeypatch.setattr(web_app, "remote_settings", manager._remote_settings)
    monkeypatch.setattr(web_app, "caller_book", CallerBook(manager._remote_settings))
    monkeypatch.setattr(web_app, "script_runner", runner)
    monkeypatch.setattr(web_app, "profile_registry", registry)
    for name in ("_holder", "_run"):
        monkeypatch.setattr(web_app.device_desk, name, None)
    yield SimpleNamespace(manager=manager, runner=runner, desk=web_app.device_desk, touched=touched)
    runner.stop()
    _until(lambda: runner.running_source() is None)
    assert touched == []


def _as(ticket: str | None, headers=AGENT) -> TestClient:
    given = {**headers, **({HEADER: ticket} if ticket else {})}
    return TestClient(web_app.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000), headers=given)


def _choose(who: TestClient, source: str = SOURCE):
    return who.post(f"/api/capture/source/{source}", json={})


def _operating(web, feed, who: TestClient) -> None:  # noqa: F811
    assert _choose(who).status_code == 200
    web.manager.grab(3)
    assert who.post("/api/capture/remote/control", json={"window": "0x9", "game_id": "demo"}).status_code == 200
    feed.session = "ready"
    _until(lambda: web.manager.remote_input is not None)
    web.manager.grab(3)


# ---- 票据 ----


def test_wrong_or_unknown_tickets_have_no_rights(manager, feed, people) -> None:  # noqa: F811
    book = CallerBook(manager._remote_settings)
    assert book.resolve(ZHANG).may_operate(SOURCE) and not book.resolve(ZHANG).may_operate("remote:a2")
    asked = feed.count("caller")
    for bad in ("", "有中文", "a b", "a\nb", "x" * 600, 7, {"a": 1}):
        nobody = book.resolve(bad)
        assert nobody.problem and not nobody.local and not nobody.devices
    assert feed.count("caller") == asked  # 看着就不对的不拿去问
    assert "过期" in book.resolve("someone-else").problem
    feed.down()
    lost = book.resolve(ZHANG)
    assert lost.problem and not lost.may_watch(SOURCE) and not lost.may_watch("") and ZHANG not in lost.problem
    assert ZHANG not in repr(CallerBook._ask(_settings(feed, token=""), ZHANG))


@pytest.mark.parametrize("answer", [{}, {"name": 3, "local": "true", "assists": "x"}, {"local": 1, "assists": [{"id": "a1", "watch": "yes", "operate": 1}, 5]}])
def test_only_a_plain_true_counts(manager, people, answer) -> None:  # noqa: F811
    people["odd"] = answer
    caller = CallerBook(manager._remote_settings).resolve("odd")
    assert not caller.local and not caller.may_watch(SOURCE) and not caller.may_operate(SOURCE)


def test_operating_needs_watching_too(manager, people) -> None:  # noqa: F811
    people["odd"] = {"name": "x", "local": False, "assists": [_device(watch=False)]}
    assert not CallerBook(manager._remote_settings).resolve("odd").may_operate(SOURCE)


def test_identity_is_asked_once_in_five_seconds(manager, feed, people, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(callers, "FRESH_SECONDS", 5.0)
    book = CallerBook(manager._remote_settings)
    assert all(book.resolve(ZHANG).name == "张三" for _ in range(5)) and feed.count("caller") == 1
    book._known = {key: (at - 6, caller) for key, (at, caller) in book._known.items()}
    people[ZHANG]["assists"] = []
    assert not book.resolve(ZHANG).may_watch(SOURCE) and feed.count("caller") == 2


# ---- MCP 协议 ----


async def _call(tool: str, arguments: dict | None = None, ticket: object = None):
    async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as session:
        return await session.call_tool(tool, arguments or {}, meta={META_KEY: ticket} if ticket is not None else None)


def _ask(tool: str, arguments: dict | None = None, ticket: object = None):
    """走一遍真的 MCP 协议，返回（文字, 有没有图, 是不是报错）。"""
    result = asyncio.run(_call(tool, arguments, ticket))
    texts = [item.text for item in result.content if item.type == "text"]
    return "\n".join(texts), any(item.type == "image" for item in result.content), bool(result.isError)


def test_ticket_travels_in_the_request_and_is_not_mixed_up(manager, people, monkeypatch) -> None:  # noqa: F811
    """同一个会话里同时来几个调用，线程池里也各是各的。"""
    manager._remote_settings.save(replace(manager._remote_settings.load(), identify=False))  # 其中一个不带票据
    monkeypatch.setattr(mcp_server, "_caller_book", CallerBook(manager._remote_settings))
    together = threading.Barrier(4, timeout=10)

    def who() -> dict:
        before = mcp_server._caller_headers().get(HEADER, "")
        together.wait()  # 四个都进来了才往下走
        caller = mcp_server._caller()
        return {"before": before, "after": mcp_server._caller_headers().get(HEADER, ""), "name": caller.name if caller else None}

    monkeypatch.setattr(mcp_server, "list_runnables", who)

    async def all_at_once():
        async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as session:
            metas = [{META_KEY: ZHANG}, {META_KEY: LI}, None, {META_KEY: BOSS, "progressToken": 3}]
            return await asyncio.gather(*(session.call_tool("list_runnables", {}, meta=meta) for meta in metas))

    got = [json.loads(result.content[0].text) for result in asyncio.run(all_at_once())]
    assert [item["name"] for item in got] == ["张三", "李四", None, "主人"]
    assert [item["before"] for item in got] == [ZHANG, LI, "", BOSS] == [item["after"] for item in got]
    assert mcp_server._ticket.get() is None


@pytest.fixture
def mcp_and_web(web, monkeypatch):
    """MCP 走真的 HTTP 找 WebUI，和正式用时一样。"""
    server = uvicorn.Server(uvicorn.Config(web_app.app, host="127.0.0.1", port=0, lifespan="off", log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _until(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]
    monkeypatch.setattr(mcp_server, "_WEB_API_BASE", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("GAMESIGHT_MCP_SERVER", "1")
    monkeypatch.setattr(mcp_server, "_caller_book", CallerBook(web.manager._remote_settings))
    monkeypatch.setattr(mcp_server, "profile_registry", web_app.profile_registry)
    monkeypatch.setattr(mcp_server, "script_runner", SimpleNamespace())  # MCP 自己这边什么都不能跑
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])
    yield web
    server.should_exit = True
    thread.join(5)


def test_from_asking_to_running_through_mcp(mcp_and_web, feed, tmp_path) -> None:  # noqa: F811
    web = mcp_and_web
    listed = json.loads(_ask("list_capture_sources", ticket=ZHANG)[0])
    assert [(item["id"], item["may_operate"]) for item in listed["sources"]] == [(SOURCE, True)]
    first = json.loads(_ask("list_remote_windows", {"source_id": SOURCE}, ZHANG)[0])
    assert first["windows"] == [] or first["windows"][-1]["game_id"] == "demo"
    web.manager.grab(3)
    windows = json.loads(_ask("list_remote_windows", {"source_id": SOURCE}, ZHANG)[0])["windows"]
    assert [(item["id"], item["game_id"]) for item in windows] == [("w1", ""), ("0x9", "demo")]
    text, _image, wrong = _ask("request_remote_control", {"source_id": SOURCE, "window": "w1", "game_id": "demo"}, ZHANG)
    assert wrong and "notepad.exe" in text and feed.count("control") == 0
    text, _image, wrong = _ask("request_remote_control", {"game_id": "other"}, ZHANG)
    assert wrong and "没开着" in text and feed.count("control") == 0
    want = {"game_id": "demo"}  # 电脑和窗口都由它自己找
    assert json.loads(_ask("request_remote_control", want, ZHANG)[0])["state"] == "waiting"
    assert json.loads(_ask("request_remote_control", want, ZHANG)[0])["state"] == "waiting" and feed.count("control") == 1
    feed.session = "ready"
    _until(lambda: json.loads(_ask("remote_control_status", ticket=ZHANG)[0])["state"] == "ready")
    web.manager.grab(3)
    assert _ask("capture_snapshot", ticket=ZHANG)[1] is True
    started = json.loads(_ask("start_run", {"target_id": "click"}, ZHANG)[0])
    _until(lambda: json.loads(_ask("get_run_result", {"run_id": started["run_id"]}, ZHANG)[0])["state"] == "completed")
    assert [step["do"] for act in feed.acts for step in act["steps"]] == ["move", "wait", "down", "wait", "up"]
    assert json.loads(_ask("remote_control_status", {"stop": True}, ZHANG)[0])["state"] == "ended"
    for name in ("start", "control"):  # 替谁要的，Foxran 那边要知道
        assert next(body for called, body in feed.calls if called == name)["ticket"] == ZHANG


def test_someone_without_rights_gets_nothing_through_mcp(mcp_and_web, feed) -> None:  # noqa: F811
    web = mcp_and_web
    web.manager.select(LOCAL.id)
    for ticket in (ZHANG, "someone-else", 5):
        for tool, arguments in (
            ("capture_snapshot", {}), ("read_screen_text", {}), ("start_run", {"target_id": "click"}), ("probe_step", {"step": "sleep(seconds=0)"}),
            ("launch_game", {"game_id": "demo"}), ("close_game", {"game_id": "demo"}), ("get_logs", {}), ("list_runs", {}),
            ("update_game_guide", {"game_id": "demo", "content": "x"}), ("list_assets", {"game_id": "demo"}), ("get_stamina_status", {}),
            ("auto_bind_capture", {"game_id": "demo"}), ("create_script", {"script_id": "x", "game_id": "demo", "name": "x", "steps": ["click(x=1, y=1)"]}),
        ):
            text, image, wrong = _ask(tool, arguments, ticket)
            assert wrong and not image, (tool, text)
        runnable, _image, wrong = _ask("list_runnables", ticket=ticket)
        assert not wrong and "click" in runnable and "workspace" not in json.loads(runnable)
        assert json.loads(_ask("list_capture_sources", ticket=ticket)[0])["sources"] == ([] if ticket != ZHANG else json.loads(_ask("list_capture_sources", ticket=ZHANG)[0])["sources"])
    assert web.manager.selected.id == LOCAL.id and feed.count("start") == 0
    web.manager.save_remote_settings(_settings(feed, identify=False))
    text, _image, wrong = _ask("request_remote_control", {"source_id": SOURCE, "window": "0x9", "game_id": "demo"})
    assert wrong and "没有允许 agent" in text  # 没带票据的照旧不能申请


def test_web_down_does_not_turn_into_this_computer(web, monkeypatch) -> None:
    monkeypatch.setenv("GAMESIGHT_MCP_SERVER", "1")
    monkeypatch.setattr(mcp_server, "_WEB_API_BASE", "http://127.0.0.1:9")
    monkeypatch.setattr(mcp_server, "_caller_book", CallerBook(web.manager._remote_settings))
    monkeypatch.setattr(mcp_server, "script_runner", SimpleNamespace(run_script=lambda *_a, **_k: pytest.fail("不该在本机跑")))
    monkeypatch.setattr(mcp_server, "profile_registry", web_app.profile_registry)
    for tool, arguments in (("start_run", {"target_id": "click"}), ("probe_step", {"step": "click(x=1, y=1)"}), ("capture_snapshot", {})):
        text, _image, wrong = _ask(tool, arguments, ZHANG)
        assert wrong and "WebUI 没开" in text, text


def test_result_details_only_go_to_who_may_look(mcp_and_web, feed, people, tmp_path, monkeypatch) -> None:  # noqa: F811
    """程序代查没有票据：远程的只有文字状态；有权的人看得到细节；谁的都不存文件。"""
    web = mcp_and_web
    monkeypatch.setattr(web.runner, "_worth_asking", lambda *_a: True)
    _choose(_as(ZHANG))
    web.manager.grab(3)
    monkeypatch.setattr("gamesight.vision.ocr.text_reader.read", lambda *_a, **_k: [])
    run_id = json.loads(_ask("start_run", {"target_id": "broken"}, ZHANG)[0])["run_id"]
    _until(lambda: web.runner.get_status().assist is not None)
    text, image, wrong = _ask("get_run_result", {"run_id": run_id})
    plain = json.loads(text)
    assert not wrong and not image and plain["state"] == "needs_help" and plain["async_continuation"]["attention_id"]
    assert "秘密的字" not in text and "assist" not in plain
    assert _ask("get_run_result", ticket=LI)[1] is False and "秘密的字" not in _ask("get_run_result", ticket=LI)[0]
    text, image, _wrong = _ask("get_run_result", {"run_id": run_id}, ZHANG)
    assert image and "秘密的字" in text
    assist = json.loads(text)["assist"]["id"]
    for path in ("/api/execution/assist/%s/screenshot" % assist, "/api/runs/" + run_id):
        assert [_as(who).get(path).status_code < 400 for who in (None, LI, ZHANG)] == [False, False, True], path
    _ask("assist_finish", {"run_id": run_id, "assist_id": assist, "resolution": "abort"}, ZHANG)
    _until(lambda: web.runner.running_source() is None)
    for _ in range(2):  # 有权的人先查过，也不会从缓存里漏给别人
        assert "秘密的字" in _ask("get_run_result", {"run_id": run_id}, ZHANG)[0]
        done = _ask("get_run_result", {"run_id": run_id})
        assert json.loads(done[0])["outcome"] == "failed" and json.loads(done[0])["async_continuation"]["terminal"] and "秘密的字" not in done[0]
    web.manager.clear()  # 换回本机以后，那次运行的细节也还是只给有权的人
    assert "秘密的字" not in _ask("get_run_result", {"run_id": run_id})[0]
    assert _as(None).get("/api/runs/" + run_id).status_code == 403
    assert run_id not in _as(BOSS).get("/api/runs").text
    assert "秘密的字" not in _as(None).get("/api/execution/status").text
    people[ZHANG]["assists"] = []
    assert "秘密的字" not in _ask("get_run_result", {"run_id": run_id}, ZHANG)[0]
    assert not list(tmp_path.rglob("result.json"))


def test_ticket_is_not_written_down(mcp_and_web, feed, tmp_path, monkeypatch) -> None:  # noqa: F811
    said: list[str] = []
    web_app.log_service.add_listener(lambda entry: said.append(repr(entry)))
    monkeypatch.setattr(mcp_server, "_audit", lambda *args, **details: said.append(repr((args, details))))
    _operating(mcp_and_web, feed, _as(ZHANG))
    run_id = json.loads(_ask("start_run", {"target_id": "click"}, ZHANG)[0])["run_id"]
    _until(lambda: json.loads(_ask("get_run_result", {"run_id": run_id}, ZHANG)[0])["async_continuation"]["terminal"])
    _ask("probe_step", {"step": "type_text(text=hi)", "game_id": "demo"}, ZHANG)
    written = "".join(path.read_text(encoding="utf-8", errors="replace") for path in tmp_path.rglob("*") if path.is_file())
    assert run_id in written and ZHANG not in written
    assert said and ZHANG not in "".join(said)
    assert ZHANG not in repr(mcp_and_web.desk._holder) + repr(mcp_and_web.desk._run)


# ---- 能看、能操作 ----


def test_who_may_watch_and_who_may_operate(web, feed) -> None:  # noqa: F811
    viewer = _as(VIEWER)
    assert _choose(viewer, OTHER).status_code == 403 and _choose(_as("someone-else")).status_code == 403
    assert _choose(viewer).status_code == 200
    web.manager.grab(3)
    assert viewer.get("/api/capture/frame").status_code == 200
    assert viewer.get("/api/capture/status").json()["selected"]["id"] == SOURCE
    for path in ("/api/capture/remote/control", "/api/scripts/click/run", "/api/scripts/step/run", "/api/execution/stop", "/api/execution/assist/a/act"):
        reply = viewer.post(path, json={"window": "0x9", "step_expr": "click(x=1, y=1)"})
        assert reply.status_code == 403 and "只分享了看" in reply.json()["detail"], path
    assert feed.count("control") == 0 and web.manager._remote_settings.load().agent_access is False  # 和那个开关没关系


def test_before_a_token_is_filled_in_everyone_is_a_stranger(web, feed) -> None:  # noqa: F811
    """核对不了是谁，就照没带票据的来：本机照旧能用，远程的还是不行。"""
    web.manager.save_remote_settings(_settings(feed, enabled=False, token=""))
    someone = _as(ZHANG)
    assert someone.get("/api/capture/sources").status_code == 200 and "caller" not in someone.get("/api/capture/sources").json()
    assert someone.get("/api/runs").status_code == 200
    assert someone.post("/api/capture/remote/control", json={"window": "0x9"}).status_code == 403
    assert _choose(someone).status_code == 403 and feed.count("caller") == 0


def test_type_text_and_local_actions_stay_refused_for_the_owner(web, feed) -> None:  # noqa: F811
    zhang = _as(ZHANG)
    _operating(web, feed, zhang)
    for step in ("type_text(text=hi)", "launch_process(path=C:/a.exe)", "kill_process(process_name=demo.exe)", "close_window"):
        assert zhang.post("/api/scripts/step/run", json={"step_expr": step, "game_id": "demo"}).status_code >= 400, step
    for path in ("/api/games/demo/launch", "/api/games/demo/terminate", "/api/macro/play", "/api/capture/source/window:7", "/api/capture/auto-bind"):
        assert zhang.post(path, json={"game_id": "demo"}).status_code == 403, path
    assert zhang.put("/api/settings/remote-source", json={"agent_access": True}).status_code == 403
    assert _as(BOSS).put("/api/settings/remote-source", json={"agent_access": True}).status_code == 403
    assert feed.acts == []


def test_local_games_need_the_local_right(web, feed) -> None:  # noqa: F811
    web.manager.save_remote_settings(_settings(feed, identify=False))
    web.manager.select(LOCAL.id)
    boss, zhang = _as(BOSS), _as(ZHANG)
    assert zhang.get("/api/capture/status").json()["selected"] is None
    assert boss.get("/api/capture/status").json()["selected"]["id"] == LOCAL.id
    for method, path in (("GET", "/api/capture/frame"), ("GET", "/api/live/7/frame"), ("GET", "/api/logs"), ("PUT", "/api/scripts"), ("POST", "/api/scripts/look/run")):
        assert zhang.request(method, path, json={} if method != "GET" else None).status_code == 403, path
    assert zhang.get("/api/health").status_code == 200
    assert boss.get("/api/logs?limit=1").status_code == 200 == _as(None).get("/api/logs?limit=1").status_code
    assert boss.post("/api/scripts/look/run", json={}).status_code == 200
    _until(lambda: web.runner.get_status().is_running)
    seen = zhang.get("/api/execution/status").json()
    assert seen["limited"] and "error_message" not in seen["status"] and "limited" not in _as(None).get("/api/execution/status").json()
    assert zhang.post("/api/execution/stop").status_code == 403 and web.runner.get_status().is_running
    assert boss.post("/api/execution/stop").status_code == 200


# ---- 谁先用着 ----


def test_others_wait_until_the_first_one_is_done(web, feed) -> None:  # noqa: F811
    zhang, li, boss = _as(ZHANG), _as(LI), _as(BOSS)
    _choose(zhang)
    web.manager.grab(3)
    for who, path in ((li, f"/api/capture/source/{OTHER}"), (boss, "/api/capture/auto-bind"), (boss, "/api/capture/source/window:7"), (boss, "/api/scripts/look/run")):
        reply = who.post(path, json={"game_id": "demo"})
        assert reply.status_code == 409 and "张三正在用" in reply.json()["detail"], path
    assert boss.get("/api/capture/frame").status_code == 409  # 本机的主人经 agent 也看不到别人的画面
    assert boss.get("/api/capture/status").json()["selected"] is None
    assert web.manager.selected.id == SOURCE
    web.desk._holder.at -= desk_module.IDLE_SECONDS + 1  # 5 分钟没动静
    assert _choose(li, OTHER).status_code == 200 and web.manager.selected.id == OTHER
    assert _choose(zhang).status_code == 409
    assert li.post("/api/capture/stop", json={}).status_code == 200  # 用完了自己停
    assert _choose(zhang).status_code == 200


def test_the_same_person_may_move_between_own_devices(web, people) -> None:
    people[ZHANG]["assists"].append(_device(assist="a2"))
    people["same-name"] = {"name": "张三", "local": False, "assists": [_device(assist="a2")]}
    zhang = _as(ZHANG)
    assert [_choose(zhang, source).status_code for source in (SOURCE, OTHER, SOURCE)] == [200] * 3
    assert _choose(_as("same-name"), OTHER).status_code == 409  # 只是名字一样，用不了正被占着的那台


def test_people_are_told_apart_by_number_not_by_name(web, people) -> None:
    people[ZHANG].update(who="p1", assists=[_device(), _device(assist="a2")])
    people["renamed"] = {**people[ZHANG], "name": "张三丰"}
    people["same-name"] = {**people[ZHANG], "who": "p2"}
    people["no-number"] = {key: value for key, value in people[ZHANG].items() if key != "who"}
    _choose(_as(ZHANG))
    assert _choose(_as("same-name"), OTHER).status_code == 409 == _choose(_as("no-number"), OTHER).status_code
    assert _choose(_as("renamed"), OTHER).status_code == 200  # 改了名还是他
    web.manager.grab(3)
    _running(web, _as("renamed"))
    _as("same-name").get("/api/execution/status")
    assert web.desk._run.ticket == "renamed"
    _as(ZHANG).get("/api/execution/status")
    assert web.desk._run.ticket == ZHANG


def test_a_failed_choice_does_not_hold_the_place(web, people) -> None:
    people[ZHANG]["assists"].append(_device(assist="gone"))
    assert _choose(_as(ZHANG), "remote:gone").status_code == 404
    assert web.desk.user() == "" and _choose(_as(LI), OTHER).status_code == 200


def test_the_user_at_the_web_page_goes_first(web, feed) -> None:  # noqa: F811
    user = _as(None, BROWSER)
    assert user.post("/api/capture/source/window:7", json={}).status_code == 200
    reply = _choose(_as(ZHANG))
    assert reply.status_code == 409 and "网页上的用户正在用" in reply.json()["detail"]
    web.desk._holder.at -= desk_module.IDLE_SECONDS + 1
    assert _choose(_as(ZHANG)).status_code == 200
    assert user.post("/api/capture/source/window:7", json={}).status_code == 200  # 用户自己要换，随时能换
    assert _choose(_as(ZHANG)).status_code == 409


def test_nobody_takes_over_while_a_script_runs(web, feed, people) -> None:  # noqa: F811
    people[ZHANG]["assists"].append(_device(assist="a2"))
    zhang = _as(ZHANG)
    _choose(zhang)
    web.manager.grab(3)
    assert zhang.post("/api/scripts/look/run", json={}).status_code == 200
    _until(lambda: web.runner.get_status().is_running)
    web.desk._holder.at -= desk_module.IDLE_SECONDS + 1  # 跑着就算在用，多久都是
    web.desk.check()
    assert _choose(_as(LI), OTHER).status_code == 409 and "还在跑" in _choose(zhang, OTHER).json()["detail"]
    assert _as(BOSS).post("/api/execution/stop").status_code == 409
    assert web.manager.selected.id == SOURCE and web.runner.get_status().is_running
    assert zhang.post("/api/execution/stop").json()["stopped"] is True


def test_agent_without_a_ticket_cannot_push_someone_out(web, feed) -> None:  # noqa: F811
    web.manager.save_remote_settings(_settings(feed, agent_access=True, identify=False))
    _choose(_as(ZHANG))
    stranger = _as(None)
    for path in ("/api/capture/source/window:7", "/api/capture/auto-bind", f"/api/capture/source/{OTHER}", "/api/scripts/look/run"):
        assert stranger.post(path, json={"game_id": "demo"}).status_code == 409, path
    assert web.manager.selected.id == SOURCE


def test_left_over_picture_is_let_go(web, feed) -> None:  # noqa: F811
    _choose(_as(ZHANG))
    web.manager.grab(3)
    web.desk.check()
    assert web.manager.selected.id == SOURCE
    web.desk._holder.at -= desk_module.IDLE_SECONDS + 1
    web.desk.check()
    assert web.manager.selected is None
    _until(lambda: feed.count("stop") == 1)


def test_what_the_user_chose_is_not_let_go(web) -> None:
    _choose(_as(None, BROWSER))
    web.manager.grab(3)
    assert _as(VIEWER).get("/api/capture/frame").status_code == 200  # 有权的人可以一起看
    web.desk._holder.at -= desk_module.IDLE_SECONDS + 1
    web.desk.check()
    assert web.manager.selected.id == SOURCE


def test_picture_is_withheld_when_the_source_changes_on_the_way(web, monkeypatch) -> None:
    zhang = _as(ZHANG)
    _choose(zhang)
    web.manager.grab(3)
    real = web.manager.grab

    def grab(timeout=1.0):
        frame = real(timeout)
        web.manager.select(LOCAL.id)
        return frame

    monkeypatch.setattr(web.manager, "grab", grab)
    reply = zhang.get("/api/capture/frame")
    assert reply.status_code == 409 and "刚换了" in reply.json()["detail"]


# ---- 停 ----


def _running(web, who: TestClient, script: str = "look") -> str:
    run_id = who.post(f"/api/scripts/{script}/run", json={}).json()["run_id"]
    _until(lambda: web.runner.current_run_id() == run_id and web.runner.get_status().is_running)
    return run_id


def test_run_stops_when_the_right_is_taken_back(web, feed, people) -> None:  # noqa: F811
    zhang = _as(ZHANG)
    _choose(zhang)
    web.manager.grab(3)
    run_id = _running(web, zhang)
    web.desk.check()
    assert web.runner.get_status().is_running
    people[ZHANG] = {"name": "张三", "local": False, "assists": [_device(operate=False, why="分享收回了")]}
    web.desk.check()
    _until(lambda: web.runner.running_source() is None)
    status = web.runner.get_status()
    assert status.status == "stopped" and "分享收回了" in status.error_message
    report = zhang.get(f"/api/runs/{run_id}").json()
    assert report["outcome"] == "cancelled" and "分享收回了" in report["outcome_reason"] and report["source"] == SOURCE


def test_an_expired_ticket_does_not_stop_a_long_run_but_the_end_of_control_does(web, feed, people) -> None:  # noqa: F811
    zhang = _as(ZHANG)
    _operating(web, feed, zhang)
    _running(web, zhang)
    people["zhang-ticket-2"] = people.pop(ZHANG)
    web.desk.check()
    assert web.runner.get_status().is_running
    assert _as("zhang-ticket-2").get("/api/execution/status").status_code == 200
    assert web.desk._run.ticket == "zhang-ticket-2"  # 他又来过，接着用新的核对
    feed.session, feed.error = None, "主人收回了分享"
    _until(lambda: web.manager.remote_ended or web.manager.remote_control["state"] != "ready")
    web.desk.check()
    _until(lambda: web.runner.running_source() is None)
    assert "主人收回了分享" in web.runner.get_status().error_message


def test_a_namesake_cannot_disturb_the_check(web, people) -> None:
    web.manager.select(LOCAL.id)
    boss = _as(BOSS)
    _running(web, boss)
    people["fake"] = {"name": "主人", "local": False, "assists": []}
    _as("fake").get("/api/execution/status")
    web.desk.check()
    assert web.runner.get_status().is_running
    people[BOSS]["local"] = False
    web.desk.check()
    _until(lambda: web.runner.running_source() is None)


def test_watcher_thread_does_the_checking(web, people, monkeypatch) -> None:
    monkeypatch.setattr(desk_module, "_TICK_SECONDS", 0.05)
    zhang = _as(ZHANG)
    _choose(zhang)
    web.manager.grab(3)
    _running(web, zhang)
    web.desk.start()
    try:
        people[ZHANG]["assists"] = []
        _until(lambda: web.runner.running_source() is None)
    finally:
        web.desk.stop()


def test_a_run_for_a_remote_never_lands_on_this_computer(web, feed, monkeypatch) -> None:  # noqa: F811
    """放行之后、开始之前，用户把来源换回了本机。"""
    zhang = _as(ZHANG)
    _operating(web, feed, zhang)
    real = web.runner.run_script

    def switched(script, *args, **options):
        web.manager.select(LOCAL.id)
        return real(script, *args, **options)

    monkeypatch.setattr(web.runner, "run_script", switched)
    run_id = zhang.post("/api/scripts/click/run", json={}).json()["run_id"]
    _until(lambda: web.runner.get_status().run_id == run_id and web.runner.running_source() is None)
    assert web.runner.get_status().status == "failed" and "来源刚换了" in web.runner.get_status().error_message
    with pytest.raises(RuntimeError, match="刚换了"):
        web.runner.run_single_step("click(x=1, y=1)", game=GAME, source=SOURCE)
    assert feed.acts == []


def test_a_run_does_not_carry_over_to_another_persons_computer(web, feed) -> None:  # noqa: F811
    _operating(web, feed, _as(ZHANG))
    web.runner._run_source = "remote:someone"
    try:
        with pytest.raises(PermissionError):
            web.runner.run_single_step("click(x=1, y=1)", game=GAME)
        with pytest.raises(RuntimeError, match="另一台电脑"):
            web.runner._latest_match_frame()
    finally:
        web.runner._run_source = None
    assert feed.acts == []


def test_desk_says_nothing_is_used_at_first() -> None:
    idle = SimpleNamespace(selected=None, remote_ended="", remote_control={})
    desk = Desk(lambda: idle, lambda: SimpleNamespace(running_source=lambda: None, current_run_id=lambda: ""), lambda _t: None)
    assert desk.source() == "" and desk.user() == "" and desk.held_for_someone() == ""
    desk.check()
