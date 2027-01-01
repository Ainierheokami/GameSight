import base64
import contextlib
import io
import json
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from gamesight import mcp_artifacts, mcp_server
from gamesight.core.logging_service import LogEntry
from gamesight.profiles import ScriptProfile, TaskProfile
from gamesight.core.script_runner import ExecutionStatus
from gamesight.mcp_server import mcp

TOOLS = mcp._tool_manager._tools

_JPEG_URI = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0fake-jpeg-bytes").decode()


def _registry(monkeypatch, scripts=(), tasks=(), games=()) -> SimpleNamespace:
    registry = SimpleNamespace(
        ensure_defaults=lambda: None,
        scripts=lambda: list(scripts),
        tasks=lambda: list(tasks),
        games=lambda: list(games),
        paths=SimpleNamespace(workspace_dir="<workspace>"),
    )
    monkeypatch.setattr(mcp_server, "profile_registry", registry)
    return registry


class FakeRunner:
    def __init__(self) -> None:
        self.status = ExecutionStatus()
        self.ran: list[object] = []
        self.ran_tasks: list[object] = []
        self._event = threading.Event()

    def get_status(self) -> ExecutionStatus:
        return self.status

    def stop(self) -> bool:
        self.status.is_running = False
        self.status.is_paused = False
        self.status.status = "stopped"
        self.status.error_message = "执行已被用户手动中止。"
        return True

    def run_script(self, script, *, params=None, options=None) -> None:
        self.ran.append(script)
        self._event.set()

    def run_task(self, task, mapping, *, from_script="", params=None, options=None) -> None:
        self.ran_tasks.append((task, mapping))
        self._event.set()

    def wait_called(self, timeout: float = 2.0) -> bool:
        return self._event.wait(timeout)


class FakeLogService:
    def __init__(self, entries=()) -> None:
        self.entries = list(entries)

    def list(self, since_id: int = 0, limit: int = 200, category=None, level=None):
        items = [entry for entry in self.entries if entry.id > since_id]
        return items[-limit:] if limit > 0 else items


def _entries() -> list[LogEntry]:
    return [
        LogEntry(1, "2026-08-22 10:00:00", "INFO", "SCRIPT", "开始执行脚本"),
        LogEntry(2, "2026-08-22 10:00:01", "ERROR", "SCRIPT", "步骤失败", {"step": "click(1,2)"}),
    ]


def test_mcp_server_has_expected_name() -> None:
    assert mcp.name == "GameSight"


def test_module_entrypoint_is_treated_as_mcp_console(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "__name__", "__main__")
    monkeypatch.setattr(mcp_server.sys, "argv", ["python"])

    assert mcp_server._is_mcp_console_entrypoint() is True


def test_main_marks_wrapper_launch_as_mcp_console(monkeypatch) -> None:
    monkeypatch.delenv("GAMESIGHT_MCP_SERVER", raising=False)
    monkeypatch.setattr(mcp_server, "enable_per_monitor_dpi_awareness", lambda: None)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda **_kwargs: None)

    mcp_server.main()

    assert mcp_server.os.environ["GAMESIGHT_MCP_SERVER"] == "1"
    mcp_server.os.environ.pop("GAMESIGHT_MCP_SERVER", None)


def test_input_and_window_tools_are_removed() -> None:
    removed = {
        "press_scan_codes",
        "press_chord",
        "type_text",
        "move_mouse",
        "click_screen_position",
        "resize_foreground_window",
        "set_foreground_window_aspect",
        "select_capture_source",
        "selected_capture_source",
        "foreground_window",
        "gamesight_status",
    }
    assert removed.isdisjoint(TOOLS)


def test_only_execution_tools_are_registered() -> None:
    assert set(TOOLS) == {
        "list_runnables",
        "start_run",
        "stop_run",
        "get_run_result",
        "inspect_script",
        "validate_script",
        "update_script",
        "list_script_revisions",
        "rollback_script",
        "get_logs",
        "list_log_archives",
        "list_assets",
        "get_asset_image",
        "crop_asset",
        "capture_crop_asset",
        "detect_ui_objects",
        "pick_ui_object",
        "list_capture_sources",
        "list_remote_windows",
        "request_remote_control",
        "remote_control_status",
        "add_remote_game",
        "create_task",
        "get_capture_status",
        "auto_bind_capture",
        "capture_snapshot",
        "step_reference",
        "create_script",
        "update_task",
        "test_template",
        "read_screen_text",
        "launch_game",
        "close_game",
        "probe_step",
        "get_game_guide",
        "update_game_guide",
        "ask_user",
        "get_user_answer",
        "cancel_user_prompt",
        "organize_asset",
        "list_characters",
        "identify_characters",
        "list_combat_profiles",
        "save_combat_profile",
        "inspect_combat_perception",
        "get_stamina_status",
        "configure_stamina",
        "sync_stamina",
        "run_stamina_clear",
        "assist_act",
        "assist_finish",
        "list_runs",
    }


def test_launch_game_binds_running_game_without_relaunching(monkeypatch) -> None:
    game = SimpleNamespace(id="starrail", name="星铁", process_name="starrail.exe", launch_path="C:/g/StarRail.exe",
                           launch_args="", launch_cwd="", launch_wait_seconds=8)
    _registry(monkeypatch, games=[game])
    monkeypatch.setattr(mcp_server, "list_capture_sources", lambda: {"sources": [{"id": "window:1", "process_name": "StarRail.exe"}]})
    monkeypatch.setattr(mcp_server, "auto_bind_capture", lambda *args: {"selected": {"id": "window:1"}, "capture_bound": True})
    monkeypatch.setattr(mcp_server, "_web_json", lambda *a, **k: pytest.fail("must not launch again"))

    result = mcp_server.launch_game("starrail")

    assert result["already_running"] is True and result["capture_bound"] is True


def test_launch_game_starts_through_webui_and_waits_for_window(monkeypatch) -> None:
    game = SimpleNamespace(id="starrail", name="星铁", process_name="starrail.exe", launch_path="C:/g/StarRail.exe",
                           launch_args="", launch_cwd="", launch_wait_seconds=8)
    _registry(monkeypatch, games=[game])
    monkeypatch.setattr(mcp_server, "list_capture_sources", lambda: {"sources": []})
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_audit", lambda *a, **k: None)
    calls = []

    def fake_web_json(method, path, payload=None, *, timeout=0):
        calls.append((method, path, timeout))
        return {"started": True, "pid": 42, "capture_bound": False}

    monkeypatch.setattr(mcp_server, "_web_json", fake_web_json)
    monkeypatch.setattr(mcp_server, "auto_bind_capture", lambda game_id, process, title, wait: {"selected": {"id": "window:9"}, "capture_bound": True, "waited": wait})

    result = mcp_server.launch_game("starrail", wait_seconds=30)

    assert calls == [("POST", "/api/games/starrail/launch", 28.0)]
    assert result["launched"] is True and result["capture_bound"] is True and result["waited"] == 30


def test_launch_game_without_launch_path_explains_what_to_configure(monkeypatch) -> None:
    game = SimpleNamespace(id="g", name="某游戏", process_name="g.exe", launch_path="", launch_args="", launch_cwd="", launch_wait_seconds=8)
    _registry(monkeypatch, games=[game])
    monkeypatch.setattr(mcp_server, "list_capture_sources", lambda: {"sources": []})

    with pytest.raises(ValueError, match="EXE 路径"):
        mcp_server.launch_game("g")


def test_close_game_needs_no_running_script_and_reports_the_launcher(monkeypatch) -> None:
    _registry(monkeypatch, games=[SimpleNamespace(id="g", name="某游戏", process_name="g.exe")])
    running = SimpleNamespace(is_running=True, target_id="daily")
    calls = []
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_backend_status", lambda _backend: running)
    monkeypatch.setattr(mcp_server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "list_capture_sources", lambda: {"sources": []})
    monkeypatch.setattr(
        mcp_server,
        "_web_json",
        lambda method, path, payload=None, **_k: calls.append((method, path)) or {"terminated": True, "launcher_closed": True},
    )

    with pytest.raises(RuntimeError, match="stop_run"):
        mcp_server.close_game("g")
    assert calls == []

    running.is_running = False
    result = mcp_server.close_game("g")
    assert calls == [("POST", "/api/games/g/terminate")]
    assert result["closed"] is True and result["launcher_closed"] is True


def test_every_tool_has_a_description() -> None:
    # 调用方只看得到说明；没有说明的工具 agent 不知道干什么用
    missing = [name for name, tool in TOOLS.items() if not (tool.description or "").strip()]
    assert missing == []


def test_partial_run_is_not_reported_as_success(monkeypatch, tmp_path) -> None:
    task = TaskProfile("daily", "demo", "每日", "", True, ("a", "b"))
    _registry(monkeypatch, tasks=[task])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService([
        LogEntry(1, "08:15:23", "WARN", "SCRIPT", "⚠️ 在 5.0 秒内未匹配到素材「a.png」(最高相似度 0.412 < 0.85)，按失败策略【跳过本脚本】"),
    ]))
    monkeypatch.setattr(mcp_server, "_capture_error_snapshot", lambda manager: None)
    monkeypatch.setattr(mcp_server, "mcp_artifacts", SimpleNamespace(
        save_run_artifacts=lambda run_id, **kwargs: {"directory": str(tmp_path / run_id), "files": {"result": "r", "report": "l"}},
        artifact_base_url=lambda: "http://127.0.0.1:9",
        artifact_path=mcp_artifacts.artifact_path,
    ))
    run_id = _seed_run(monkeypatch, target="daily", kind="task")
    runner.status = ExecutionStatus(
        target_id="daily",
        status="completed",
        total_steps=2,
        current_step_index=2,
        script_outcomes=[
            {"script_id": "a", "name": "领奖励", "outcome": "skipped", "step_index": 2, "reason": "找图超时"},
            {"script_id": "b", "name": "关游戏", "outcome": "completed"},
        ],
    )

    result = mcp_server.get_run_result(run_id)

    assert result["state"] == "completed"
    assert result["outcome"] == "partial"
    assert result["success"] is False
    assert "领奖励" in result["summary"]
    assert any("0.412" in line for line in result["issues"])


def test_skips_are_recovered_from_logs_of_older_webui() -> None:
    skipped = mcp_server._skips_from_logs([
        ("INFO", "⏩ 脚本「自动培养目标」在步骤 [2] 触发失败策略【跳过本脚本】: 找图超时「x.png」(5.0s)"),
    ])
    assert skipped == [{"name": "自动培养目标", "outcome": "skipped", "step_index": 2, "reason": "找图超时「x.png」(5.0s)"}]


def test_start_run_schema_explains_exact_target_parameter() -> None:
    schema = TOOLS["start_run"].parameters
    assert schema["required"] == ["target_id"]
    assert "list_runnables" in schema["properties"]["target_id"]["description"]


def test_list_runnables_reports_scripts_tasks_and_games(monkeypatch) -> None:
    game = SimpleNamespace(id="demo", name="演示游戏", process_name="demo.exe")
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("press_scan_codes(Esc)",))
    task = TaskProfile("demo-task", "demo", "示例任务", "", True, ("demo-script",))
    _registry(monkeypatch, scripts=[script], tasks=[task], games=[game])

    result = mcp_server.list_runnables()

    assert result["scripts"] == [
        {
            "kind": "script",
            "id": "demo-script",
            "game_id": "demo",
            "name": "示例脚本",
            "description": "",
            "enabled": True,
            "scope": "game",
            "step_count": 1,
        }
    ]
    assert result["tasks"] == [
        {
            "kind": "task",
            "id": "demo-task",
            "game_id": "demo",
            "name": "示例任务",
            "description": "",
            "enabled": True,
            "scope": "game",
            "script_ids": ["demo-script"],
        }
    ]
    assert result["games"] == [
        {
            "id": "demo",
            "name": "演示游戏",
            "process_name": "demo.exe",
            "can_launch": False,
            "reference_resolution": None,
            "window_size_lock": None,
            "ocr_lang": "auto",
            "editable": True,
        }
    ]
    assert result["workspace"] == "<workspace>"
    assert "start_run" in result["note"]


@pytest.mark.parametrize(
    ("status", "said"),
    [
        ({"selected": None}, "这台服务器"),
        ({"selected": {"kind": "window", "id": "window:1", "label": "演示"}}, "这台服务器"),
        ({"selected": {"kind": "remote", "id": "remote:7", "label": "小王的电脑"}}, "小王的电脑"),
        ({"selected": None, "remote_hidden": True}, "别人"),
    ],
)
def test_says_which_computer_it_would_run_on(monkeypatch, status, said) -> None:
    _registry(monkeypatch)
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_web_json", lambda *_a, **_k: status)
    assert said in mcp_server.list_runnables()["runs_on"]

    monkeypatch.setattr(mcp_server, "_web_json", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("没开")))
    assert "看不出来" in mcp_server.list_runnables()["runs_on"]


def test_start_run_rejects_unknown_disabled_or_busy(monkeypatch) -> None:
    disabled = ScriptProfile("off-script", "demo", "停用脚本", "", False, ())
    task = TaskProfile("demo-task", "demo", "示例任务", "", True, ())
    _registry(monkeypatch, scripts=[disabled], tasks=[task])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)

    try:
        mcp_server.start_run("starrail")
    except ValueError as error:
        message = str(error)
        assert "Unknown target id" in message
        assert "off-script (script)" in message and "demo-task (task)" in message
        assert "not game, device, window, or process names" in message
    else:
        raise AssertionError("unknown target must raise")

    try:
        mcp_server.start_run("off-script")
    except ValueError as error:
        assert "disabled" in str(error)
    else:
        raise AssertionError("disabled target must raise")

    runner.status = ExecutionStatus(target_id="off-script", is_running=True, status="running")
    try:
        mcp_server.start_run("off-script")
    except RuntimeError as error:
        assert "already active" in str(error)
    else:
        raise AssertionError("busy runner must raise")


def test_start_run_spawns_background_thread(monkeypatch) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a", "b"))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService(_entries()))

    result = mcp_server.start_run("demo-script")

    assert result["started"] is True
    assert result["run_id"].startswith("demo-script-")
    assert result["step_count"] == 2
    assert runner.wait_called()
    assert runner.ran == [script]


def test_normal_integrity_mcp_delegates_execution_to_elevated_webui(monkeypatch) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a", "b"))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    runner.status = ExecutionStatus(status="idle")
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "_is_mcp_console_entrypoint", lambda: True)
    monkeypatch.setattr(mcp_server, "_process_is_elevated", lambda: False)
    monkeypatch.setattr(mcp_server, "_web_status", lambda **_kwargs: runner.status)
    calls: list[tuple[str, str]] = []

    def fake_web_json(method: str, path: str, payload=None):
        calls.append((method, path))
        if path == "/api/execution/status":
            return {"process_elevated": True, "status": runner.status.json()}
        if path.startswith("/api/logs"):
            return {"logs": []}
        return {"success": True}

    monkeypatch.setattr(mcp_server, "_web_json", fake_web_json)

    result = mcp_server.start_run("demo-script")

    assert result["execution_backend"] == "web"
    assert ("POST", "/api/scripts/demo-script/run") in calls
    assert runner.ran == []


def test_normal_integrity_mcp_delegates_to_webui_even_without_admin_and_falls_back_locally(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "_is_mcp_console_entrypoint", lambda: True)
    monkeypatch.setattr(mcp_server, "_process_is_elevated", lambda: False)

    # 1. WebUI 可连接（哪怕不是管理员权限）时优先委托 WebUI，由执行层按目标窗口实际权限校验
    monkeypatch.setattr(mcp_server, "_web_status", lambda **_kwargs: ExecutionStatus(status="idle"))
    assert mcp_server._preferred_backend() == "web"

    # 2. WebUI 未启动/连不上时回退 local，不再一刀切误报“没有管理员权限”
    monkeypatch.setattr(mcp_server, "_web_status", lambda **_kwargs: None)
    assert mcp_server._preferred_backend() == "local"


class _FakeOpener:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls: list[float] = []

    def open(self, request, timeout=None):
        self.calls.append(timeout)
        raise self.error


def test_web_timeout_is_not_reported_as_missing_webui_and_is_not_retried(monkeypatch) -> None:
    opener = _FakeOpener(urllib.error.URLError(TimeoutError("timed out")))
    monkeypatch.setattr(mcp_server, "_LOCAL_WEB_OPENER", opener)

    with pytest.raises(RuntimeError) as caught:
        mcp_server._web_json("POST", "/api/capture/auto-bind", {"game_id": "starrail"}, timeout=7)

    assert "超过 7 秒还没返回" in str(caught.value)
    assert "start_webui.bat" not in str(caught.value)
    assert opener.calls == [7]


def test_web_connection_refused_reports_real_connection_error(monkeypatch) -> None:
    opener = _FakeOpener(urllib.error.URLError(ConnectionRefusedError("refused")))
    monkeypatch.setattr(mcp_server, "_LOCAL_WEB_OPENER", opener)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError) as caught:
        mcp_server._web_json("GET", "/api/execution/status")

    msg = str(caught.value)
    assert "无法连接本地 GameSight WebUI 服务" in msg
    assert "127.0.0.1:8787" in msg
    assert "refused" in msg
    assert "无法连接管理员权限" not in msg
    assert opener.calls == [mcp_server._WEB_TIMEOUT_SECONDS] * 2


def test_auto_bind_waits_longer_than_the_window_wait(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")
    seen: dict[str, object] = {}

    def fake_web_json(method: str, path: str, payload=None, *, timeout: float = 3.0):
        seen.update(method=method, path=path, payload=payload, timeout=timeout)
        return {"capture_bound": True}

    monkeypatch.setattr(mcp_server, "_web_json", fake_web_json)

    assert mcp_server.auto_bind_capture(game_id="starrail", wait_seconds=20) == {"capture_bound": True}
    assert seen["path"] == "/api/capture/auto-bind"
    assert seen["timeout"] == 20 + mcp_server._AUTO_BIND_EXTRA_SECONDS


def _seed_run(monkeypatch, target: str = "demo-script", kind: str = "script", queued_at: float | None = None) -> str:
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])
    monkeypatch.setattr(mcp_server, "_load_persisted_runs", lambda: {})
    monkeypatch.setattr(mcp_server, "_save_persisted_runs", lambda h: None)
    run_id = mcp_server._new_run_id(target)
    mcp_server._remember_run(
        run_id,
        {
            "kind": kind,
            "target_id": target,
            "target_name": "示例脚本",
            "queued_at": time.time() if queued_at is None else queued_at,
            "log_since_id": 0,
            "result": None,
        },
    )
    return run_id


def test_start_run_returns_async_continuation_and_keeps_legacy_fields(monkeypatch) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a",))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService())

    result = mcp_server.start_run("demo-script")
    continuation = result["async_continuation"]

    assert {"started", "run_id", "kind", "target_id", "name", "step_count"} <= set(result)
    assert result["state"] == "submitted" and "这台服务器" in result["runs_on"]
    assert continuation["state"] == "submitted"
    assert continuation["terminal"] is False
    assert continuation["poll_tool"] == "get_run_result"
    assert continuation["poll_args"]["run_id"] == result["run_id"]
    assert continuation["poll_args"]["wait_seconds"] == 0.0
    assert continuation["retry_after"] >= 1
    assert continuation["poll_key"] == f"gamesight-run:{result['run_id']}"


def test_get_run_result_running_async_continuation(monkeypatch) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a",))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService())
    started = mcp_server.start_run("demo-script")
    runner.status = ExecutionStatus(
        target_id="demo-script",
        is_running=True,
        status="running",
        total_steps=4,
        current_step_index=2,
        current_step_hint="点击开始",
        elapsed_seconds=6.5,
    )

    result = mcp_server.get_run_result(started["run_id"])
    continuation = result["async_continuation"]

    assert {
        "run_id",
        "kind",
        "target_id",
        "target_name",
        "state",
        "paused",
        "total_steps",
        "step_index",
        "step_hint",
        "elapsed_seconds",
    } <= set(result)
    assert result["state"] == "running"
    assert continuation["terminal"] is False
    assert continuation["poll_tool"] == "get_run_result"
    assert continuation["poll_args"]["run_id"] == started["run_id"]
    assert continuation["retry_after"] >= 1
    assert continuation["poll_key"] == f"gamesight-run:{started['run_id']}"


def test_get_run_result_grace_period_still_offers_polling(monkeypatch) -> None:
    _registry(monkeypatch)
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    run_id = _seed_run(monkeypatch)

    result = mcp_server.get_run_result(run_id)

    assert result["state"] == "running"
    continuation = result["async_continuation"]
    assert continuation["terminal"] is False
    assert continuation["poll_tool"] == "get_run_result"
    assert continuation["poll_args"]["run_id"] == run_id
    assert continuation["poll_key"] == f"gamesight-run:{run_id}"


@pytest.mark.parametrize(
    ("status_name", "canonical"),
    [("completed", "succeeded"), ("failed", "failed"), ("stopped", "cancelled")],
)
def test_get_run_result_terminal_async_continuation(monkeypatch, tmp_path, status_name, canonical) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a",))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService())
    monkeypatch.setattr(mcp_server, "_capture_error_snapshot", lambda manager: None)
    fake_artifacts = SimpleNamespace(
        save_run_artifacts=lambda run_id, **kwargs: {"directory": str(tmp_path / run_id), "files": {}},
        artifact_base_url=lambda: "http://127.0.0.1:9",
        artifact_path=mcp_artifacts.artifact_path,
    )
    monkeypatch.setattr(mcp_server, "mcp_artifacts", fake_artifacts)
    run_id = _seed_run(monkeypatch)
    runner.status = ExecutionStatus(
        target_id="demo-script",
        is_running=False,
        status=status_name,
        error_message=None,
        total_steps=3,
        current_step_index=3,
        elapsed_seconds=9.9,
    )

    result = mcp_server.get_run_result(run_id, wait_seconds=0)
    continuation = result["async_continuation"]

    assert result["run_id"] == run_id
    assert result["state"] == status_name
    assert result["success"] == (status_name == "completed")
    assert continuation == {
        "state": canonical,
        "terminal": True,
        "poll_key": f"gamesight-run:{run_id}",
    }
    assert "poll_tool" not in continuation and "poll_args" not in continuation


def test_get_run_result_stale_maps_to_failed_terminal(monkeypatch) -> None:
    _registry(monkeypatch)
    monkeypatch.setattr(mcp_server, "script_runner", FakeRunner())
    run_id = _seed_run(monkeypatch, queued_at=time.time() - 3600)

    result = mcp_server.get_run_result(run_id)
    continuation = result["async_continuation"]

    assert result["state"] == "stale"
    assert result["success"] is False
    assert continuation["state"] == "failed"
    assert continuation["terminal"] is True
    assert continuation["poll_key"] == f"gamesight-run:{run_id}"
    assert "poll_tool" not in continuation


def test_execution_logs_do_not_contaminate_mcp_stdout() -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()

    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        mcp_server.log_service.info("MCP", "中文执行日志")

    assert stdout.getvalue() == ""
    assert "中文执行日志" in stderr.getvalue()


def test_stop_run_only_when_active(monkeypatch) -> None:
    _registry(monkeypatch)
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)

    idle = mcp_server.stop_run()
    assert idle == {"stopped": False, "reason": "No execution is currently running."}

    runner.status = ExecutionStatus(target_id="demo", is_running=True, status="running")
    stopped = mcp_server.stop_run()
    assert stopped == {"stopped": True, "target_id": "demo"}
    assert runner.status.status == "stopped"


def test_get_run_result_unknown_run_raises(monkeypatch) -> None:
    _registry(monkeypatch)
    monkeypatch.setattr(mcp_server, "script_runner", FakeRunner())
    try:
        mcp_server.get_run_result(run_id="nope")
    except ValueError as error:
        assert "Unknown run id" in str(error)
    else:
        raise AssertionError("unknown run id must raise")


def test_get_run_result_running_snapshot(monkeypatch) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a",))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService())

    started = mcp_server.start_run("demo-script")
    runner.status = ExecutionStatus(
        target_id="demo-script",
        is_running=True,
        status="running",
        total_steps=4,
        current_step_index=2,
        current_step_hint="点击开始",
        elapsed_seconds=6.5,
    )

    result = mcp_server.get_run_result(started["run_id"])
    assert result["state"] == "running"
    assert result["step_index"] == 2
    assert result["total_steps"] == 4


def test_get_run_result_failed_builds_local_artifacts(monkeypatch, tmp_path) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a",))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    logs = FakeLogService(_entries()[:1])
    monkeypatch.setattr(mcp_server, "log_service", logs)
    monkeypatch.setattr(mcp_server, "_capture_error_snapshot", lambda manager: None)

    server = mcp_artifacts.ArtifactServer(tmp_path)
    try:
        fake_artifacts = SimpleNamespace(
            save_run_artifacts=lambda run_id, **kwargs: mcp_artifacts.save_run_artifacts(run_id, base_dir=tmp_path, **kwargs),
            artifact_base_url=server.start,
            artifact_path=mcp_artifacts.artifact_path,
        )
        monkeypatch.setattr(mcp_server, "mcp_artifacts", fake_artifacts)

        started = mcp_server.start_run("demo-script")
        logs.entries.append(_entries()[1])
        runner.status = ExecutionStatus(
            target_id="demo-script",
            is_running=False,
            status="failed",
            error_message="找不到模板图片",
            failed_step_expr="find_template(play.png)",
            total_steps=3,
            current_step_index=1,
            elapsed_seconds=12.3,
            error_screenshot=_JPEG_URI,
        )

        result = mcp_server.get_run_result(wait_seconds=0)

        assert result["success"] is False
        assert result["error_message"] == "找不到模板图片"
        assert result["screenshot_url"].startswith(f"{server.base_url}{mcp_artifacts.artifact_path(started['run_id'])}/screenshot.jpg")
        assert result["log_url"].endswith("/report.log")

        run_dir = tmp_path / started["run_id"]
        raw = (run_dir / "screenshot.jpg").read_bytes()
        assert raw == b"\xff\xd8\xff\xe0fake-jpeg-bytes"
        report = (run_dir / "report.log").read_text(encoding="utf-8")
        assert "[ERROR]" in report and "步骤失败" in report
        summary = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        assert summary["success"] is False

        again = mcp_server.get_run_result(started["run_id"])
        assert again == result
    finally:
        server.shutdown()


def test_artifact_server_serves_whitelist_and_rejects_traversal(tmp_path) -> None:
    run_dir = tmp_path / "demo-run"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text('{"ok": true}', encoding="utf-8")
    (run_dir / "report.log").write_text("hello", encoding="utf-8")
    (run_dir / "secret.txt").write_text("top secret", encoding="utf-8")

    server = mcp_artifacts.ArtifactServer(tmp_path)
    base = server.start()
    try:
        assert base.startswith("http://127.0.0.1:")

        with urllib.request.urlopen(f"{base}{mcp_artifacts.artifact_path('demo-run')}/result.json") as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("application/json")
            assert json.loads(response.read()) == {"ok": True}

        with urllib.request.urlopen(f"{base}{mcp_artifacts.artifact_path('demo-run')}/report.log") as response:
            assert response.status == 200
            assert response.read() == b"hello"

        for bad_path in (
            f"{mcp_artifacts.artifact_path('demo-run')}/secret.txt",
            f"{mcp_artifacts.artifact_path('demo-run')}/../storage.json",
            "/artifacts/demo-run/result.json",  # 没有随机的那段
            f"/artifacts/{'0' * 32}/demo-run/result.json",
            f"{mcp_artifacts.artifact_path('other').replace('other', 'demo-run')}/result.json",
            "/artifacts/demo%2e%2e/result.json",
            f"{mcp_artifacts.artifact_path('a' * 200)}/result.json",
            f"{mcp_artifacts.artifact_path('does-not-exist')}/result.json",
        ):
            try:
                urllib.request.urlopen(f"{base}{bad_path}")
            except urllib.error.HTTPError as error:
                assert error.code == 404, bad_path
            else:
                raise AssertionError(f"expected 404 for {bad_path}")
    finally:
        server.shutdown()


def test_save_run_artifacts_rejects_bad_run_id(tmp_path) -> None:
    for bad_id in ("../escape", "", "a/b", ".hidden"):
        try:
            mcp_artifacts.save_run_artifacts(bad_id, result={}, log_lines=[], base_dir=tmp_path)
        except ValueError:
            continue
        else:
            raise AssertionError(f"run id {bad_id!r} must be rejected")


def test_save_run_artifacts_ignores_invalid_screenshot(tmp_path) -> None:
    saved = mcp_artifacts.save_run_artifacts(
        "demo-run",
        result={"ok": True},
        log_lines=["line"],
        screenshot_data_uri="data:image/gif;base64,AAAA",
        base_dir=tmp_path,
    )
    assert saved["files"]["screenshot_error"] == "invalid"
    assert (tmp_path / "demo-run" / "result.json").is_file()


def test_run_history_persistence_and_reload(monkeypatch, tmp_path) -> None:
    history_file = tmp_path / "history.json"
    monkeypatch.setattr(mcp_server, "_history_file_path", lambda: history_file)
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])

    run_id = "test-persist-run-001"
    meta = {
        "kind": "script",
        "target_id": "demo-script",
        "target_name": "示例脚本",
        "queued_at": time.time(),
        "backend": "local",
        "result": None,
    }
    mcp_server._remember_run(run_id, meta)
    assert history_file.is_file()

    # 模拟 MCP 进程重启：清空内存
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])

    loaded_meta = mcp_server._get_run_meta(run_id)
    assert loaded_meta is not None
    assert loaded_meta["target_id"] == "demo-script"
    assert run_id in mcp_server._RUN_ORDER


def test_get_run_result_from_disk_artifact(monkeypatch, tmp_path) -> None:
    history_file = tmp_path / "history.json"
    monkeypatch.setattr(mcp_server, "_history_file_path", lambda: history_file)
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])

    run_id = "disk-artifact-run-001"
    runs_dir = tmp_path / run_id
    runs_dir.mkdir(parents=True, exist_ok=True)
    result_json = {
        "run_id": run_id,
        "kind": "task",
        "target_id": "starrail_daily",
        "target_name": "星铁每日",
        "state": "completed",
        "success": True,
        "elapsed_seconds": 120.5,
    }
    (runs_dir / "result.json").write_text(json.dumps(result_json), encoding="utf-8")
    monkeypatch.setattr(mcp_artifacts, "runs_root", lambda base_dir=None: tmp_path)

    # 即使内存完全没有该 run_id，也能直接从磁盘加载已完成结果
    outcome = mcp_server.get_run_result(run_id, wait_seconds=0)
    assert outcome["run_id"] == run_id
    assert outcome["success"] is True
    assert outcome["state"] == "completed"


def test_nonblocking_polling_returns_immediately(monkeypatch) -> None:
    script = ScriptProfile("demo-script", "demo", "示例脚本", "", True, ("a",))
    _registry(monkeypatch, scripts=[script])
    runner = FakeRunner()
    monkeypatch.setattr(mcp_server, "script_runner", runner)
    monkeypatch.setattr(mcp_server, "log_service", FakeLogService())

    started = mcp_server.start_run("demo-script")
    runner.status = ExecutionStatus(
        target_id="demo-script",
        is_running=True,
        status="running",
        total_steps=5,
        current_step_index=3,
        current_step_hint="正在处理中",
        elapsed_seconds=15.0,
    )

    t0 = time.monotonic()
    result = mcp_server.get_run_result(started["run_id"], wait_seconds=0)
    duration = time.monotonic() - t0

    assert duration < 0.1  # 毫秒级非阻塞返回
    assert result["state"] == "running"
    assert result["step_index"] == 3
    assert result["total_steps"] == 5
    assert result["async_continuation"]["poll_args"]["wait_seconds"] == 0.0


def test_probe_step_returns_frame_and_ocr_diff(monkeypatch) -> None:
    import numpy as np
    from gamesight.core.contracts import Rect
    from gamesight.vision import ocr

    game = SimpleNamespace(id="starrail", name="星铁", process_name="starrail.exe", ocr_lang="")
    _registry(monkeypatch, games=[game])
    monkeypatch.setattr(mcp_server, "_preferred_backend", lambda: "local")
    monkeypatch.setattr(mcp_server, "_audit", lambda *a, **k: None)

    before_frame = np.zeros((180, 320, 3), dtype=np.uint8)
    after_frame = np.full((180, 320, 3), 240, dtype=np.uint8)
    frames = iter([
        ({"selected": {"id": "window:1"}}, before_frame),
        ({"selected": {"id": "window:1"}}, after_frame),
    ])
    monkeypatch.setattr(mcp_server, "_current_frame", lambda: next(frames))

    ocr_results = iter([
        [ocr.TextLine("主界面", 0.99, Rect(10, 10, 40, 20))],
        [ocr.TextLine("星际和平指南", 0.99, Rect(20, 20, 80, 25))],
    ])
    monkeypatch.setattr(ocr.TextReader, "read", lambda self, frame, **kwargs: next(ocr_results))

    called_steps = []

    class ProbeRunner:
        def get_status(self):
            return ExecutionStatus(status="idle")

        def run_single_step(self, step_expr, game=None, *, snap_back=None):
            called_steps.append((step_expr, getattr(game, "id", ""), snap_back))
            return True

    monkeypatch.setattr(mcp_server, "script_runner", ProbeRunner())

    result = mcp_server.probe_step("press_scan_codes(scan_code=F1)", game_id="starrail", settle_seconds=0)

    assert called_steps == [("press_scan_codes(scan_code=F1)", "starrail", True)]
    assert result["executed"] is True
    assert result["screen_changed"] is True
    assert result["change_ratio"] == 1.0
    assert result["appeared_texts"] == ["星际和平指南"]
    assert result["disappeared_texts"] == ["主界面"]
    assert result["view_jpeg"][:2] == b"\xff\xd8"


def test_probe_step_rejects_flow_control_and_busy_runner(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "_preferred_backend", lambda: "local")
    runner = FakeRunner()
    runner.status = ExecutionStatus(is_running=True, runner_type="task", target_id="t1")
    monkeypatch.setattr(mcp_server, "script_runner", runner)

    with pytest.raises(ValueError, match="不支持"):
        mcp_server.probe_step('run_script(script_id="x")')

    with pytest.raises(RuntimeError, match="already active"):
        mcp_server.probe_step("press_scan_codes(scan_code=Esc)")


def test_game_guide_read_and_update(monkeypatch, tmp_path) -> None:
    game = SimpleNamespace(id="starrail", name="星铁", process_name="starrail.exe")
    registry = _registry(monkeypatch, games=[game])
    registry.paths = SimpleNamespace(workspace_dir=tmp_path)
    monkeypatch.setattr(mcp_server, "_audit", lambda *a, **k: None)

    missing = mcp_server.get_game_guide("starrail")
    assert missing["exists"] is False
    assert missing["content"] == ""

    saved = mcp_server.update_game_guide("starrail", "# 星铁交互指南\n- F1 打开指南")
    assert saved["updated"] is True

    loaded = mcp_server.get_game_guide("starrail")
    assert loaded["exists"] is True
    assert "F1 打开指南" in loaded["content"]


def test_run_outcome_warns_when_completed_script_skipped_steps() -> None:
    status = ExecutionStatus(status="completed")
    outcome, summary = mcp_server._run_outcome(
        status,
        [{"script_id": "s1", "name": "领委托", "outcome": "completed", "skipped_steps": 4}],
    )
    assert outcome == "succeeded"
    assert "4 步未命中被 skip" in summary


def test_get_run_result_ignores_stale_terminal_status_from_previous_run(monkeypatch, tmp_path) -> None:
    _registry(
        monkeypatch,
        scripts=[SimpleNamespace(id="s2", game_id="starrail", name="刷材料", enabled=True, steps=("sleep(seconds=1)",))],
    )
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])
    monkeypatch.setattr(mcp_server, "_history_file_path", lambda: tmp_path / "history.json")
    monkeypatch.setattr(mcp_artifacts, "runs_root", lambda base_dir=None: tmp_path)
    monkeypatch.setattr(mcp_server, "_preferred_backend", lambda: "web")
    monkeypatch.setattr(mcp_server, "_web_log_cursor", lambda: 10)
    monkeypatch.setattr(mcp_server, "_audit", lambda *a, **k: None)

    # 上一次运行停在 failed，started_at=1000.0；刚 POST /run 后 50ms 还没切换到新线程的 started_at=2000.0
    states = iter([
        ExecutionStatus(is_running=False, target_id="s2", status="failed", started_at=1000.0, error_message="旧错误"),
        ExecutionStatus(is_running=False, target_id="s2", status="failed", started_at=1000.0, error_message="旧错误"),
        ExecutionStatus(is_running=True, target_id="s2", status="running", started_at=2000.0, total_steps=1, current_step_index=1),
        ExecutionStatus(is_running=False, target_id="s2", status="completed", started_at=2000.0, total_steps=1, elapsed_seconds=1.2),
    ])
    monkeypatch.setattr(mcp_server, "_backend_status", lambda _b: next(states))
    monkeypatch.setattr(mcp_server, "_web_json", lambda _m, path, *_a, **_k: {"logs": []} if "/logs" in path else {"started": True})

    started = mcp_server.start_run("s2")
    # 第一次轮询时服务端还停在上次 started_at=1000.0 的 failed，必须仍视为 running 而非返回旧失败
    first = mcp_server.get_run_result(started["run_id"], wait_seconds=0)
    assert first["state"] == "running"

    second = mcp_server.get_run_result(started["run_id"], wait_seconds=0)
    assert second["state"] == "running"

    done = mcp_server.get_run_result(started["run_id"], wait_seconds=0)
    assert done["state"] == "completed"
    assert done["success"] is True


def test_launch_game_runs_the_launch_script_when_the_game_has_one(monkeypatch) -> None:
    game = SimpleNamespace(id="g", name="某游戏", process_name="g.exe", launch_path="C:/L/Launcher.exe", launch_args="",
                           launch_cwd="", launch_wait_seconds=8, launch_script="open_g")
    _registry(monkeypatch, games=[game])
    monkeypatch.setattr(mcp_server, "list_capture_sources", lambda: {"sources": []})
    monkeypatch.setattr(mcp_server, "start_run", lambda target: {"started": True, "run_id": "r1", "target_id": target})

    result = mcp_server.launch_game("g")

    assert result["run_id"] == "r1" and result["target_id"] == "open_g" and result["capture_bound"] is False


def test_records_say_which_computer_they_are_from(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "_list_runs", lambda *_a: {"runs": [{"run_id": "a", "source": ""}, {"run_id": "b", "source": "remote:7"}]})
    here, there = mcp_server.list_runs()["runs"]
    assert "这台服务器" in here["runs_on"] and "remote:7" in there["runs_on"]
    monkeypatch.setattr(mcp_server, "_stamina_status", lambda _game: {"games": []})
    assert "这台服务器" in mcp_server.get_stamina_status()["runs_on"]
    monkeypatch.setattr(mcp_server, "_run_result", lambda *_a: {"run_id": "a", "report": {"source": "remote:7"}})
    assert "remote:7" in mcp_server.get_run_result()["runs_on"]
