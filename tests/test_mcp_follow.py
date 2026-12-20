import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

from gamesight import mcp_follow, mcp_server
from gamesight.mcp_follow import CallTracker, code_build, follow_web_build, should_exit


def test_code_build_tracks_content_only(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    before = code_build(tmp_path)
    (tmp_path / "a.py").write_bytes(b"x = 1\r\n")
    (tmp_path / "notes.txt").write_text("ignored")
    assert code_build(tmp_path) == before
    (tmp_path / "a.py").write_bytes(b"x = 2\n")
    assert code_build(tmp_path) != before


@pytest.mark.parametrize("web, disk, expected", [
    (None, "new", False),  # WebUI 没开，或是不报版本的旧版
    ("old", "old", False),  # 一致
    ("old", "new", False),  # 代码改了，WebUI 还没重启
    ("new", "newer", False),  # WebUI 重启后又改了，现在重启也对不上
    ("new", "new", True),
])
def test_should_exit_only_when_restart_would_match_webui(web, disk, expected):
    assert should_exit(web, running="old", on_disk=lambda: disk) is expected


def _start(monkeypatch, **overrides):
    monkeypatch.setattr(mcp_follow, "CHECK_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(mcp_follow, "IDLE_SECONDS", 0.05)
    exited, stop = threading.Event(), threading.Event()
    options = {
        "get_web_build": lambda: "new", "is_busy": lambda: False, "on_exit": exited.set,
        "calls": CallTracker(), "running": "old", "on_disk": lambda: "new", "stop": stop, **overrides,
    }
    thread = threading.Thread(target=follow_web_build, kwargs=options, daemon=True)
    thread.start()
    return exited, stop, thread


def test_waits_for_running_call_and_local_script(monkeypatch):
    calls, busy = CallTracker(), threading.Event()
    busy.set()
    with calls:
        exited, _stop, thread = _start(monkeypatch, calls=calls, is_busy=busy.is_set)
        assert not exited.wait(0.3)
    assert not exited.wait(0.3)  # 调用结束了，本进程里的脚本还在跑
    busy.clear()
    assert exited.wait(3)
    thread.join(3)
    assert not thread.is_alive()


def test_check_errors_do_not_stop_following(monkeypatch):
    results = iter([RuntimeError("boom"), None])

    def get_web_build():
        value = next(results, "new")
        if isinstance(value, Exception):
            raise value
        return value

    exited, _stop, _thread = _start(monkeypatch, get_web_build=get_web_build)
    assert exited.wait(3)


def test_tool_calls_are_tracked(monkeypatch):
    seen = []

    async def fake(self, name, arguments):
        seen.append(mcp_server._calls.idle_for(0))
        return name

    monkeypatch.setattr(mcp_server.FastMCP, "call_tool", fake)
    assert asyncio.run(mcp_server.mcp.call_tool("x", {})) == "x"
    assert seen == [False] and mcp_server._calls.idle_for(0)


def test_webui_reports_its_build_and_mcp_reads_it(monkeypatch):
    from gamesight.web.app import app

    payload = TestClient(app, base_url="http://127.0.0.1:8787").get("/api/health").json()
    assert payload["build"] == mcp_follow.RUNNING_BUILD

    monkeypatch.setattr(mcp_server, "_web_json", lambda *a, **k: payload)
    assert mcp_server._web_build() == payload["build"]
    monkeypatch.setattr(mcp_server, "_web_json", lambda *a, **k: {"status": "ready"})
    assert mcp_server._web_build() is None

    def offline(*_a, **_k):
        raise RuntimeError("offline")

    monkeypatch.setattr(mcp_server, "_web_json", offline)
    assert mcp_server._web_build() is None
