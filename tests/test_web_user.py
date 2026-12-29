"""怎么认出网页上的用户；没说明是谁在用的能碰到什么。"""

from __future__ import annotations

import json

import pytest
from starlette.websockets import WebSocketDisconnect

from gamesight import mcp_server
from gamesight.capture.remote import RemoteSettings, RemoteSettingsStore
from gamesight.core.callers import NOBODY, CallerBook
from gamesight.web import app as web_app
from gamesight.web.web_user import COOKIE, WebKey, web_key
from test_owners import BOSS, _as, _ask, mcp_and_web, people, web  # noqa: F401
from test_remote_source import BROWSER, LOCAL, _settings, _until, feed, manager  # noqa: F401

FAKE = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140.0", "Sec-Fetch-Mode": "navigate"}


def _entered(who) -> bool:
    return COOKIE in who.cookies


# ---- 口令和 cookie ----


def test_key_is_random_and_survives_a_restart(tmp_path) -> None:
    path = tmp_path / "web_key.json"
    first, again = WebKey(path), WebKey(path)
    assert len(first.key) >= 40 and first.fresh and first.key == again.key and not again.fresh
    assert WebKey(tmp_path / "other.json").key != first.key
    assert first.key not in first.cookie and first.key not in repr(first)
    path.write_text("{", encoding="utf-8")
    assert WebKey(path).key not in ("", first.key)  # 文件坏了就换新的


def test_opening_the_address_never_hands_out_the_cookie(web) -> None:  # noqa: F811
    for headers in (FAKE, {"User-Agent": "curl"}, {**FAKE, "Cookie": f"{COOKIE}=wrong"}, {**FAKE, "Cookie": f"{COOKIE}="}):
        visitor = _as(None, headers)
        for path in ("/", "/api/enter", "/api/enter?key=", "/api/enter?key=wrong", "/api/health", "/api/web-session", "/api/capture/frame"):
            reply = visitor.get(path, follow_redirects=False)
            assert "set-cookie" not in reply.headers and web_key.key not in reply.text + str(reply.headers), path
        assert visitor.get("/").status_code == 200
        assert visitor.get("/api/web-session").json() == {"signed_in": False, "required": True}
        assert visitor.post("/api/web-session", json={"key": "wrong"}).status_code == 403
        assert visitor.post("/api/web-session", content=b'{"key": "\\ud800"}').status_code in (403, 422)
        assert not _entered(visitor)


def test_the_link_lets_a_browser_in(web) -> None:  # noqa: F811
    code = web_key.once()
    user = _as(None, FAKE)
    reply = user.get(f"/api/enter?key={code}", follow_redirects=False)
    assert reply.status_code == 303 and reply.headers["location"] == "/"
    given = reply.headers["set-cookie"].lower()
    assert "httponly" in given and "samesite=strict" in given and "max-age=" in given and code not in given
    assert user.get("/api/web-session").json() == {"signed_in": True, "required": True}
    assert user.get("/api/logs?limit=1").status_code == 200
    late = _as(None, FAKE)
    late.get(f"/api/enter?key={code}")
    assert not _entered(late)  # 自动打开用的码只能用一次
    for given in (web_key.key, f" http://127.0.0.1:8787/api/enter?key={web_key.key} "):  # 口令、整条链接都能粘贴，可以反复用
        other = _as(None, FAKE)
        assert other.post("/api/web-session", json={"key": given}).status_code == 200 and _entered(other)


def test_an_unused_code_runs_out(web, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr("gamesight.web.web_user._CODE_SECONDS", -1.0)
    assert not web_key.opens(web_key.once())


def test_cookie_is_renewed_on_every_visit(web) -> None:  # noqa: F811
    assert "max-age=" in _as(None, BROWSER).get("/api/web-session").headers["set-cookie"].lower()


def test_link_is_only_written_to_a_real_window(monkeypatch, capsys) -> None:
    web_app._show_entry()
    assert web_key.key not in capsys.readouterr().out  # 转存到文件的
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    web_app._show_entry()
    assert web_key.key in capsys.readouterr().out


def test_restart_right_after_the_update_opens_the_page_once(monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)

    class Ready:
        status = 200

        def open(self, *_a, **_k):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr("urllib.request.build_opener", lambda *_a: Ready())
    monkeypatch.setenv("GAMESIGHT_OPEN_BROWSER", "0")
    monkeypatch.setattr(web_key, "fresh", False)
    web_app._open_browser_when_ready()
    monkeypatch.setattr(web_key, "fresh", True)
    web_app._open_browser_when_ready()
    _until(lambda: opened)
    assert len(opened) == 1 and "/api/enter?key=" in opened[0]


# ---- 没说明是谁 ----


@pytest.mark.parametrize("headers", [FAKE, {"User-Agent": "Python-urllib/3.12"}, {**FAKE, "Cookie": f"{COOKIE}={'0' * 64}"}])
def test_looking_like_a_browser_gets_nothing(web, headers) -> None:  # noqa: F811
    web.manager.select(LOCAL.id)
    visitor = _as(None, headers)
    for method, path in (
        ("GET", "/api/capture/frame"), ("GET", "/api/capture/preview"), ("GET", "/api/live/7/frame"), ("GET", "/api/capture/sources"),
        ("GET", "/api/capture/status"), ("GET", "/api/logs"), ("GET", "/api/runs"), ("GET", "/api/runs/r1"), ("GET", "/api/games"),
        ("GET", "/api/assets/preview?path=a.png"), ("GET", "/api/settings/remote-source"), ("PUT", "/api/settings/remote-source"),
        ("GET", "/api/agent/prompts"), ("GET", "/api/agent/prompts/latest"), ("GET", "/api/agent/prompts/%20LATEST"),
        ("POST", "/api/scripts/look/run"), ("POST", "/api/scripts/step/run"), ("POST", "/api/games/demo/launch"), ("POST", "/api/execution/stop"),
        ("POST", "/api/capture/source/window:7"), ("POST", "/api/system/restart"), ("POST", "/api/agent/prompts"),
    ):
        reply = visitor.request(method, path, json={} if method != "GET" else None)
        assert reply.status_code == 403 and reply.json()["detail"] == NOBODY.problem, path
    assert web.runner.running_source() is None
    for path in ("/api/health", "/api/system/info", "/"):
        assert visitor.get(path).status_code == 200, path
    assert visitor.get("/api/execution/status").json()["limited"] is True
    with pytest.raises(WebSocketDisconnect):
        visitor.websocket_connect("/api/anything").__enter__()


def test_the_user_with_the_cookie_works_as_before(web) -> None:  # noqa: F811
    user = _as(None, BROWSER)
    assert user.post("/api/capture/source/window:7", json={}).status_code == 200
    assert web.desk.user() == "网页上的用户"
    assert user.get("/api/logs?limit=1").status_code == 200 == user.get("/api/settings/remote-source").status_code
    assert "limited" not in user.get("/api/execution/status").json()
    assert user.post("/api/scripts/look/run", json={}).status_code == 200
    _until(lambda: web.runner.get_status().is_running)
    assert user.post("/api/execution/stop").status_code == 200


def test_the_setting_lets_other_clients_in_again(web, feed) -> None:  # noqa: F811
    visitor, user = _as(None, FAKE), _as(None, BROWSER)
    web.manager.select(LOCAL.id)
    assert visitor.post("/api/scripts/look/run", json={}).status_code == 403
    assert user.put("/api/settings/remote-source", json={"identify": False}).json()["remote"]["identify"] is False
    assert web.manager.selected.id == LOCAL.id
    assert visitor.get("/api/logs?limit=1").status_code == 200
    assert visitor.post("/api/scripts/look/run", json={}).status_code == 200
    _until(lambda: web.runner.get_status().is_running)
    assert visitor.post("/api/execution/stop").status_code == 200
    user.put("/api/settings/remote-source", json={"agent_access": True})
    for method in ("GET", "PUT"):  # 改得了地址，就能给自己发权限
        assert visitor.request(method, "/api/settings/remote-source", json={"base_url": "http://127.0.0.1:1"}).status_code == 403


def test_without_a_token_nothing_changes(web, feed) -> None:  # noqa: F811
    web.manager.save_remote_settings(_settings(feed, enabled=False, token=""))
    visitor = _as(None, FAKE)
    assert visitor.get("/api/web-session").json() == {"signed_in": False, "required": False}
    assert visitor.get("/api/runs").status_code == 200 == visitor.get("/api/logs?limit=1").status_code
    assert visitor.put("/api/settings/remote-source", json={"token": "x"}).status_code == 403


def test_settings_from_before_and_damaged_ones(tmp_path) -> None:
    store = RemoteSettingsStore(tmp_path / "remote_source.json")
    assert not store.load().must_identify  # 从没设置过
    store.path.write_text(json.dumps({"enabled": True, "token": "abc"}), encoding="utf-8")
    assert store.load().must_identify  # 旧版存的，没有这一项
    for text in ("{", "[]", json.dumps({"token": "有中文", "identify": False}), json.dumps({"base_url": "http://example.com"})):
        store.path.write_text(text, encoding="utf-8")
        assert store.load().must_identify and not store.load().token, text
    assert not store.save(RemoteSettings()).must_identify and "broken" not in store.path.read_text(encoding="utf-8")


# ---- MCP ----


def test_mcp_calls_without_a_ticket_only_get_the_text_status(mcp_and_web, feed) -> None:  # noqa: F811
    web_ = mcp_and_web
    web_.manager.select(LOCAL.id)
    for tool, arguments in (
        ("list_runnables", {}), ("capture_snapshot", {}), ("start_run", {"target_id": "look"}), ("get_logs", {}), ("stop_run", {}),
        ("probe_step", {"step": "sleep(seconds=0)"}), ("list_capture_sources", {}), ("launch_game", {"game_id": "demo"}), ("list_runs", {}),
    ):
        text, image, wrong = _ask(tool, arguments)
        assert wrong and not image and "没说明是谁" in text, tool
    run_id = json.loads(_ask("start_run", {"target_id": "look"}, BOSS)[0])["run_id"]
    _until(lambda: web_.runner.get_status().is_running)
    polled = json.loads(_ask("get_run_result", {"run_id": run_id})[0])  # Foxran 的程序自己来查，不带票据
    assert polled["state"] == "running" and polled["async_continuation"]["poll_args"]["run_id"] == run_id and "step_hint" not in polled
    assert "step_hint" in json.loads(_ask("get_run_result", {"run_id": run_id}, BOSS)[0])
    _ask("stop_run", {}, BOSS)
    _until(lambda: web_.runner.running_source() is None)
    assert json.loads(_ask("get_run_result", {"run_id": run_id})[0])["async_continuation"]["terminal"] is True
    prompt = web_app.user_prompt_broker.create_prompt(question="选哪个", options=["a", "b"])["prompt_id"]
    assert json.loads(_ask("get_user_answer", {"prompt_id": prompt, "wait_seconds": 0})[0])["prompt_id"] == prompt
    assert _ask("get_user_answer", {"wait_seconds": 0})[2] is True  # 没有编号就不给
    web_app.user_prompt_broker.cancel(prompt)
    web_.manager.save_remote_settings(_settings(feed, identify=False))
    assert _ask("list_runnables")[2] is False and _ask("get_logs")[2] is False


def test_mcp_on_its_own_asks_who_it_is_too(web, feed, monkeypatch) -> None:  # noqa: F811
    """WebUI 没开，MCP 自己在本机干活。"""
    monkeypatch.setenv("GAMESIGHT_MCP_SERVER", "1")
    monkeypatch.setattr(mcp_server, "_WEB_API_BASE", "http://127.0.0.1:9")
    monkeypatch.setattr(mcp_server, "_caller_book", CallerBook(web.manager._remote_settings))
    monkeypatch.setattr(mcp_server, "script_runner", web.runner)
    monkeypatch.setattr(mcp_server, "profile_registry", web_app.profile_registry)
    monkeypatch.setattr(mcp_server, "capture_manager", web.manager)
    for tool, arguments in (("start_run", {"target_id": "look"}), ("probe_step", {"step": "sleep(seconds=0)"}), ("capture_snapshot", {})):
        text, image, wrong = _ask(tool, arguments)
        assert wrong and not image and "没说明是谁" in text, tool
    for act in (lambda: mcp_server.start_run("look"), mcp_server.capture_snapshot):  # 绕过工具入口直接调也一样
        with pytest.raises((PermissionError, RuntimeError), match="没说明是谁"):
            act()
    run_id = json.loads(_ask("start_run", {"target_id": "look"}, BOSS)[0])["run_id"]
    _until(lambda: web.runner.get_status().is_running)
    assert json.loads(_ask("get_run_result", {"run_id": run_id})[0])["state"] == "running"
    _ask("stop_run", {}, BOSS)
    _until(lambda: web.runner.running_source() is None)
    web.manager.save_remote_settings(_settings(feed, identify=False))
    assert _ask("start_run", {"target_id": "look"})[2] is False
    _until(lambda: web.runner.get_status().is_running)
