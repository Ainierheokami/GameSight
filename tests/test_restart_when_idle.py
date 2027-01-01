"""更新代码的程序不带口令也能重启，但只能在没人用的时候。"""

import time
from types import SimpleNamespace

import pytest

from gamesight.web import app as web_app
from gamesight.web import system_ops
from test_owners import ZHANG, _as, people, web  # noqa: F401
from test_remote_source import feed, manager  # noqa: F401

PATH = "/api/system/restart-when-idle"


@pytest.fixture
def restarts(web, monkeypatch):  # noqa: F811
    done = []
    monkeypatch.setattr(system_ops, "schedule_service_restart", lambda: done.append(1) or {"restarting": True})
    monkeypatch.setattr(system_ops, "SERVER_STARTED_AT", 0.0)
    return done


def test_anyone_on_this_computer_can_restart_when_idle(restarts) -> None:
    for who in (None, ZHANG):
        assert _as(who).post(PATH).status_code == 202
    assert len(restarts) == 2
    assert _as(None).post("/api/system/restart", json={"force": True}).status_code == 403  # 能强制的那个照旧只认用户


def test_other_pages_and_other_hosts_cannot(restarts) -> None:
    for headers in ({"Origin": "http://evil.example"}, {"Host": "192.168.1.5:8787"}):
        assert _as(None).post(PATH, headers=headers).status_code == 403
    assert not restarts


@pytest.mark.parametrize("busy", ["script", "macro", "remote", "prompt", "fresh"])
def test_it_never_interrupts(restarts, monkeypatch, busy) -> None:
    if busy == "script":
        monkeypatch.setattr(web_app.script_runner, "get_status", lambda: SimpleNamespace(is_running=True))
    elif busy == "macro":
        monkeypatch.setattr(web_app.macro_runtime, "status", lambda: SimpleNamespace(state="playing"))
    elif busy == "remote":
        monkeypatch.setattr(web_app.device_desk, "held_for_someone", lambda: "张三")
    elif busy == "prompt":
        monkeypatch.setattr(web_app.user_prompt_broker, "pending_snapshots", lambda: [object()])
    else:
        monkeypatch.setattr(system_ops, "SERVER_STARTED_AT", time.time())
    assert _as(None).post(PATH).status_code == 409 and not restarts


def test_consent_left_over_from_earlier_does_not_block(monkeypatch) -> None:
    """对方同意过操作，但早就没人在动了。"""
    monkeypatch.setattr(web_app, "capture_manager", SimpleNamespace(remote_control={"state": "ready"}))
    monkeypatch.setattr(web_app.device_desk, "held_for_someone", lambda: "")
    monkeypatch.setattr(system_ops, "SERVER_STARTED_AT", time.time() - 3600)
    for name, blocked in (("", False), ("张三", True)):
        monkeypatch.setattr(web_app.device_desk, "user", lambda name=name: name)
        assert ("远程电脑" in web_app._why_not_restart()) is blocked
