"""GameSight 只操作 WebUI 里添加过的游戏。"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from gamesight.core import script_runner
from gamesight.core.managed import ManagedPrograms, NotManagedError
from gamesight.core.script_runner import ScriptRunner
from gamesight.input.guarded import GuardedInputController
from gamesight.web import access
from gamesight.web import app as web_app

GAME = SimpleNamespace(
    id="demo",
    name="演示游戏",
    process_name="demo.exe",
    launcher_process="DemoLauncher.exe",
    launch_path="C:\\Games\\Demo\\Launcher.exe",
    launch_args="--game=demo",
    launch_cwd="C:\\Games\\Demo",
    virtual_display=False,
)


def _programs() -> ManagedPrograms:
    return ManagedPrograms(lambda: [GAME])


def test_only_the_game_and_its_launcher_are_managed() -> None:
    programs = _programs()
    assert programs.owner("Demo.exe") is GAME
    assert programs.owner("demolauncher") is GAME
    for name in ("explorer.exe", "demo2.exe", "", "demo.exe.exe"):
        assert programs.owner(name) is None
    # 标题里带游戏名的浏览器标签页不算游戏
    assert programs.window_owner("chrome.exe", "演示游戏 攻略") is None
    assert programs.window_owner(None, "演示游戏") is GAME


def test_a_game_added_a_moment_ago_counts() -> None:
    games: list[object] = []
    programs = ManagedPrograms(lambda: games)
    assert programs.owner("demo.exe") is None
    games.append(GAME)
    assert programs.owner("demo.exe") is GAME


@pytest.mark.parametrize(
    ("executable", "args", "cwd", "allowed"),
    [
        ("c:/games/demo/launcher.exe", "", "", True),
        ("C:\\Games\\Demo\\Launcher.exe", "--game=demo", "C:\\Games\\Demo\\", True),
        ("C:\\Games\\Demo\\Launcher.exe", "--run=cmd", "", False),
        ("C:\\Games\\Demo\\Launcher.exe", "", "C:\\Temp", False),
        ("C:\\Windows\\System32\\cmd.exe", "/c calc", "", False),
        ("C:\\Games\\Demo\\..\\..\\Windows\\System32\\cmd.exe", "", "", False),
    ],
)
def test_only_the_configured_program_starts(executable, args, cwd, allowed) -> None:
    if allowed:
        _programs().require_launch(executable, args, cwd)
    else:
        with pytest.raises(NotManagedError):
            _programs().require_launch(executable, args, cwd)


@pytest.mark.parametrize(
    "step",
    [
        'kill_process(process_name="explorer.exe")',
        'close_window(process_name="chrome.exe")',
        'foreground_window(process_name="chrome.exe")',
        'bind_capture(process_name="chrome.exe")',
        'wait_window(process_name="chrome.exe", timeout_seconds=1)',
        'move_to_monitor(process_name="chrome.exe")',
        'launch_process(executable="C:/Windows/System32/cmd.exe", args="/c calc")',
    ],
)
def test_steps_refuse_other_programs(monkeypatch, step: str) -> None:
    def touched(*_args, **_kwargs):
        raise AssertionError("不该碰到别的程序")

    for name in ("terminate_process_by_name", "launch_executable", "_find_window_by_process", "_bring_to_foreground"):
        monkeypatch.setattr(script_runner, name, touched)
    runner = ScriptRunner(profile_registry=SimpleNamespace(games=lambda: [GAME]))
    runner._controller = SimpleNamespace()
    with pytest.raises(NotManagedError):
        runner.execute_step(step, game=GAME)


def test_agent_scripts_with_other_programs_are_not_saved(monkeypatch) -> None:
    from gamesight import mcp_server

    monkeypatch.setattr(mcp_server, "profile_registry", SimpleNamespace(games=lambda: [GAME], scripts=lambda: []))
    result = mcp_server._validate_step_list(['kill_process(process_name="explorer.exe")', "kill_process()"], "demo")
    assert result["valid"] is False
    assert [item["index"] for item in result["errors"]] == [0]


def test_agent_only_sees_game_windows(monkeypatch) -> None:
    from gamesight import mcp_server

    sources = [
        {"id": "monitor:0", "kind": "monitor", "label": "主显示器", "process_name": None},
        {"id": "window:1", "kind": "window", "label": "演示游戏", "process_name": "demo.exe"},
        {"id": "window:2", "kind": "window", "label": "私人聊天", "process_name": "chat.exe"},
    ]
    monkeypatch.setattr(mcp_server, "profile_registry", SimpleNamespace(games=lambda: [GAME]))
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    monkeypatch.setattr(
        mcp_server,
        "_web_json",
        lambda _method, path, *_a, **_k: {"sources": sources} if path.endswith("sources") else {"selected": sources[2]},
    )
    assert [item["id"] for item in mcp_server.list_capture_sources()["sources"]] == ["window:1"]
    status = mcp_server.get_capture_status()
    assert status["selected"] is None and "私人聊天" not in str(status)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        return lambda *_args, **_kwargs: self.calls.append(name)


def test_input_goes_nowhere_unless_the_game_is_in_front() -> None:
    inner = _Recorder()
    front = {"game": False, "cursor": True}
    programs = SimpleNamespace(
        foreground_is_managed=lambda: front["game"], cursor_is_on_managed=lambda: front["cursor"]
    )
    controller = GuardedInputController(inner, programs)
    for send in (
        lambda: controller.key_down(1),
        lambda: controller.type_text("x"),
        lambda: controller.mouse_down("left"),
        lambda: controller.move_to(1, 1),
    ):
        with pytest.raises(NotManagedError):
            send()
    assert inner.calls == []
    controller.key_up(1)  # 已经按下的键必须能松开
    controller.mouse_up("left")
    assert inner.calls == ["key_up", "mouse_up"]

    # 焦点被抢走时先切回游戏再发
    refocusing = GuardedInputController(inner, programs, refocus=lambda: front.update(game=True))
    refocusing.key_down(1)
    assert inner.calls[-1] == "key_down"

    front["cursor"] = False
    with pytest.raises(NotManagedError):
        refocusing.mouse_down("left")


def test_unbound_steps_do_not_pick_an_arbitrary_game() -> None:
    other = SimpleNamespace(id="other", name="另一个", process_name="other.exe", launch_path="")
    script = SimpleNamespace(game_id="")
    two = SimpleNamespace(ensure_defaults=lambda: None, games=lambda: [GAME, other])
    one = SimpleNamespace(ensure_defaults=lambda: None, games=lambda: [GAME])
    assert script_runner._resolve_game_for_script(script, None, two) is None
    assert script_runner._resolve_game_for_script(script, None, one) is GAME


def test_network_paths_are_never_probed() -> None:
    client = TestClient(web_app.app, base_url="http://127.0.0.1:8787")
    assert script_runner._resolve_template_path("\\\\attacker\\share\\a.png") is None
    assert script_runner._resolve_template_path("//attacker/share/a.png") is None
    assert client.get("/api/assets/preview", params={"path": "//attacker/share/a.png"}).status_code == 422


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),
        ({"origin": "http://127.0.0.1:8787", "sec-fetch-site": "same-origin"}, 200),
        ({"origin": "http://localhost:5173"}, 200),
        ({"host": "localhost:8787"}, 200),
        ({"host": "evil.example:8787"}, 403),
        ({"host": "host.docker.internal:8787"}, 403),
        ({"host": "127.0.0.1.evil.example"}, 403),
        ({"origin": "https://evil.example"}, 403),
        ({"origin": "http://127.0.0.1:9000"}, 403),
        ({"origin": "null"}, 403),
        ({"sec-fetch-site": "cross-site"}, 403),
    ],
)
def test_other_websites_cannot_reach_the_api(headers: dict[str, str], status: int) -> None:
    client = TestClient(web_app.app, base_url="http://127.0.0.1:8787")
    assert client.get("/api/health", headers=headers).status_code == status


def test_traffic_relayed_from_containers_is_refused() -> None:
    async def inner(_scope, _receive, _send) -> None: ...

    scope = {"type": "http", "path": "/api/games", "headers": [(b"host", b"127.0.0.1:8787")],
             "client": ("127.0.0.1", 50001), "server": ("127.0.0.1", 8787)}
    assert access.LocalAccessMiddleware(inner, relayed=lambda *_: True).refusal(scope)
    assert access.LocalAccessMiddleware(inner, relayed=lambda *_: False).refusal(scope) is None


def test_connection_owner_finds_the_calling_process() -> None:
    import os
    import socket

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            assert access.connection_owner(client.getsockname()[1], port) == os.getpid()
            assert access._relayed(client.getsockname()[1], port) is False
        assert access.connection_owner(1, port) is None
