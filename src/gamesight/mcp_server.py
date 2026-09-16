"""MCP stdio server exposing GameSight script/task execution with loopback-only results.

The tool surface is intentionally minimal: list configured runnables, start or
stop one run, and fetch the finished-run outcome. Screenshots and execution
logs are written by :mod:`gamesight.mcp_artifacts` and served from
``127.0.0.1`` exclusively. Input injection and window manipulation are not
exposed through MCP.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import anyio
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from gamesight import __version__, mcp_artifacts
from gamesight.core.script_runner import ExecutionStatus, _capture_error_snapshot, _process_is_elevated
from gamesight.storage import app_paths
from gamesight.platform_windows import enable_per_monitor_dpi_awareness
from gamesight.web.app import capture_manager, log_service, profile_registry, script_runner

mcp = FastMCP(
    "GameSight",
    instructions=(
        "Operate pre-configured GameSight automation. Call list_runnables first: it returns the only "
        "valid targets, which are the ids inside scripts[] and tasks[]. The start_run parameter is named "
        "target_id (not runnable_id, task_id, game_id, or a user/account id). start_run(target_id) accepts "
        "exactly those ids - never a game, device, window, or process name; there is no device or "
        "capture-source selection tool because every run automatically attaches to the game window "
        "configured on its script/task profile (field game_id). After starting a run, drive polling "
        "from the returned async_continuation object: call its poll_tool with poll_args to inspect live "
        "step progress, wait at least retry_after seconds between checks, and stop as soon as "
        "async_continuation.terminal is true. Poll results carry real-time step hints, success/failure status, "
        "plus screenshot and execution-log URLs served from 127.0.0.1 only. Keyboard/mouse injection and "
        "window manipulation are intentionally not exposed."
    ),
)

_TERMINAL_STATES = {"completed", "failed", "stopped"}
_START_GRACE_SECONDS = 5.0
_MAX_RUN_HISTORY = 20
_POLL_TOOL = "get_run_result"
_POLL_WAIT_SECONDS = 0.0
_POLL_RETRY_AFTER_SECONDS = 3.0
_CANONICAL_TERMINAL_STATES = {
    "completed": "succeeded",
    "failed": "failed",
    "stopped": "cancelled",
    "stale": "failed",
}
_WEB_API_BASE = "http://127.0.0.1:8787"

_RUN_HISTORY: dict[str, dict[str, object]] = {}
_RUN_ORDER: list[str] = []
# Tool bodies now run on worker threads (see the async wrappers below), so the
# shared run-history structures need explicit guarding instead of the implicit
# serialization they enjoyed when tools ran on the event loop.
_RUN_STATE_LOCK = threading.RLock()


def _runs_root_path() -> Path:
    if hasattr(mcp_artifacts, "runs_root") and callable(mcp_artifacts.runs_root):
        return mcp_artifacts.runs_root()
    return app_paths.var_dir / "runs"


def _history_file_path() -> Path:
    return _runs_root_path() / "history.json"


def _load_persisted_runs() -> dict[str, dict[str, object]]:
    path = _history_file_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_persisted_runs(history: dict[str, dict[str, object]]) -> None:
    try:
        path = _history_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(path)
    except Exception:
        pass


def _check_disk_artifact_result(run_id: str) -> dict[str, object] | None:
    try:
        result_file = _runs_root_path() / run_id / "result.json"
        if result_file.is_file():
            data = json.loads(result_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return None


def _get_run_meta(run_id: str) -> dict[str, object] | None:
    with _RUN_STATE_LOCK:
        if run_id in _RUN_HISTORY:
            return _RUN_HISTORY[run_id]
        persisted = _load_persisted_runs()
        if run_id in persisted:
            meta = persisted[run_id]
            _RUN_HISTORY[run_id] = meta
            if run_id not in _RUN_ORDER:
                _RUN_ORDER.append(run_id)
            return meta
        return None


import os


def _is_mcp_console_entrypoint() -> bool:
    """Avoid auto-delegating library/test callers merely because port 8787 is open."""
    if os.environ.get("GAMESIGHT_MCP_SERVER") == "1":
        return True
    stem = Path(sys.argv[0]).stem.lower()
    if stem in {"gamesight-mcp", "mcp_server"} or sys.argv[0].endswith("mcp_server.py"):
        return True
    return False


def _web_json(method: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    headers["Connection"] = "close"
    request = Request(
        f"{_WEB_API_BASE}{path}",
        data=data,
        method=method,
        headers=headers,
    )
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=3.0) as response:
                decoded = json.loads(response.read().decode("utf-8"))
            if not isinstance(decoded, dict):
                raise RuntimeError("GameSight WebUI 返回了无效响应。")
            return decoded
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GameSight WebUI 请求失败 ({error.code}): {detail}") from error
        except (URLError, TimeoutError, OSError) as error:
            last_error = error
            if attempt == 0:
                time.sleep(0.05)
                continue
            raise RuntimeError(
                "无法连接管理员权限的 GameSight WebUI 服务；请先以管理员身份运行 start_webui.bat。"
            ) from last_error
    raise RuntimeError("无法连接管理员权限的 GameSight WebUI 服务；请先以管理员身份运行 start_webui.bat。")


def _web_status(*, require_elevated: bool = True) -> ExecutionStatus | None:
    try:
        response = _web_json("GET", "/api/execution/status")
    except (RuntimeError, Exception):
        if require_elevated:
            raise
        return None
    if require_elevated and response.get("process_elevated") is not True:
        raise RuntimeError(
            "GameSight WebUI 当前不是管理员权限；请关闭它，并以管理员身份重新运行 start_webui.bat。"
        )
    raw_status = response.get("status")
    if not isinstance(raw_status, dict):
        raise RuntimeError("GameSight WebUI 状态响应缺少 status。")
    fields = ExecutionStatus.__dataclass_fields__
    return ExecutionStatus(**{key: value for key, value in raw_status.items() if key in fields})


def _preferred_backend() -> str:
    """Select execution backend.

    When running under a standalone MCP server process:
    - If WebUI is running on 127.0.0.1:8787, prioritize delegating to WebUI (web broker)
      so that task executions are shared across WebUI and MCP, and survive MCP process reloads.
    - If WebUI is offline and the process has normal integrity, guide user to start WebUI as admin.
    - Otherwise, fallback to local script_runner.
    When running in tests or embedded Python (non-standalone MCP entrypoint), default to 'local'.
    """
    if not _is_mcp_console_entrypoint():
        return "local"

    web_stat = _web_status(require_elevated=False)
    if web_stat is not None:
        capability = _web_json("GET", "/api/execution/status")
        if capability.get("process_elevated") is True:
            return "web"
        if _process_is_elevated() is not False:
            return "web"
        raise RuntimeError(
            "检测到的 GameSight WebUI 未以管理员权限运行（或仍是旧版本）；"
            "请关闭并以管理员身份重新运行 start_webui.bat。"
        )

    if _process_is_elevated() is False:
        raise RuntimeError(
            "GameSight MCP 当前是普通权限，无法直接控制需要管理员权限的游戏；"
            "请先以管理员身份运行 start_webui.bat，再重试任务。"
        )

    return "local"


def _backend_status(backend: str) -> ExecutionStatus:
    if backend == "web":
        status = _web_status()
        assert status is not None
        return status
    return script_runner.get_status()


def _web_log_cursor() -> int:
    response = _web_json("GET", "/api/logs?limit=1")
    logs = response.get("logs")
    if isinstance(logs, list) and logs and isinstance(logs[-1], dict):
        return int(logs[-1].get("id", 0))
    return 0


def _audit(action: str, **details: object) -> None:
    path = app_paths.var_dir / "logs" / "mcp-input.jsonl"; path.parent.mkdir(parents=True, exist_ok=True)
    with _RUN_STATE_LOCK, path.open("a", encoding="utf-8") as file:
        file.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "action": action, **details}) + "\n")


def _remember_run(run_id: str, meta: dict[str, object]) -> None:
    with _RUN_STATE_LOCK:
        _RUN_HISTORY[run_id] = meta
        if run_id not in _RUN_ORDER:
            _RUN_ORDER.append(run_id)
        while len(_RUN_ORDER) > _MAX_RUN_HISTORY:
            pop_id = _RUN_ORDER.pop(0)
            _RUN_HISTORY.pop(pop_id, None)

        persisted = _load_persisted_runs()
        persisted[run_id] = meta
        if len(persisted) > _MAX_RUN_HISTORY:
            keys_to_keep = set(_RUN_ORDER)
            persisted = {k: v for k, v in persisted.items() if k in keys_to_keep}
        _save_persisted_runs(persisted)


def _new_run_id(target_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]", "-", target_id.strip())[:40].strip("-.") or "run"
    return f"{clean}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"


def _async_continuation(state: str, run_id: str, *, terminal: bool) -> dict[str, object]:
    """Build the async_continuation block for a run observation.

    Non-terminal states point clients at :func:`get_run_result` with immediate non-blocking
    ``poll_args`` plus a ``retry_after`` floor; terminal states normalize to canonical
    states (succeeded/failed/cancelled) and omit polling hints.
    """
    payload: dict[str, object] = {
        "state": _CANONICAL_TERMINAL_STATES.get(state, state) if terminal else state,
        "terminal": terminal,
        "poll_key": f"gamesight-run:{run_id}",
    }
    if not terminal:
        payload["poll_tool"] = _POLL_TOOL
        payload["poll_args"] = {"run_id": run_id, "wait_seconds": _POLL_WAIT_SECONDS}
        payload["retry_after"] = _POLL_RETRY_AFTER_SECONDS
    return payload


def list_runnables() -> dict[str, object]:
    """List runnable scripts and tasks with ids, names, enabled flags, and step counts."""
    profile_registry.ensure_defaults()
    scripts = [
        {
            "kind": "script",
            "id": item.id,
            "game_id": item.game_id,
            "name": item.name,
            "description": item.description,
            "enabled": item.enabled,
            "scope": item.scope,
            "step_count": len(item.steps),
        }
        for item in profile_registry.scripts()
    ]
    tasks = [
        {
            "kind": "task",
            "id": item.id,
            "game_id": item.game_id,
            "name": item.name,
            "description": item.description,
            "enabled": item.enabled,
            "scope": item.scope,
            "script_ids": list(item.scripts),
        }
        for item in profile_registry.tasks()
    ]
    games = [
        {"id": item.id, "name": item.name, "process_name": item.process_name}
        for item in profile_registry.games()
    ]
    return {
        "version": __version__,
        "workspace": str(profile_registry.paths.workspace_dir),
        "note": "start_run 只接受 scripts[]/tasks[] 中出现的 id；game_id 仅表示脚本绑定的游戏，不能作为启动目标。",
        "games": games,
        "scripts": scripts,
        "tasks": tasks,
    }


def start_run(
    target_id: Annotated[
        str,
        Field(description="Exact scripts[].id or tasks[].id returned by list_runnables (for example starrail_task_01)."),
    ],
) -> dict[str, object]:
    """Start a script or task by id; fails when another execution is already active.

    Returns state="submitted" plus an async_continuation block: follow its
    poll_tool/poll_args and retry_after to poll get_run_result (long-poll via
    wait_seconds); do not tight-loop.
    """
    profile_registry.ensure_defaults()
    target_id = target_id.strip()
    script = next((item for item in profile_registry.scripts() if item.id == target_id), None)
    task = next((item for item in profile_registry.tasks() if item.id == target_id), None)
    profile = script or task
    if profile is None:
        available = [f"{item.id} (script)" for item in profile_registry.scripts()]
        available += [f"{item.id} (task)" for item in profile_registry.tasks()]
        raise ValueError(
            f"Unknown target id: {target_id}. Targets must be script or task ids from list_runnables - "
            f"not game, device, window, or process names. Available targets: {'; '.join(available) or '(none)'}"
        )
    backend = _preferred_backend()
    current = _backend_status(backend)
    if current.is_running:
        raise RuntimeError(
            f"Execution already active ({current.runner_type}:{current.target_id}); call stop_run first."
        )
    if not profile.enabled:
        raise ValueError(f"Target '{target_id}' is disabled; enable it in the WebUI first.")

    kind = "script" if script is not None else "task"
    run_id = _new_run_id(target_id)
    if backend == "web":
        log_since_id = _web_log_cursor()
    else:
        recent = log_service.list(limit=1)
        log_since_id = recent[-1].id if recent else 0
    _audit("start_run", run_id=run_id, target_id=target_id, kind=kind)
    _remember_run(
        run_id,
        {
            "kind": kind,
            "target_id": target_id,
            "target_name": profile.name,
            "queued_at": time.time(),
            "log_since_id": log_since_id,
            "backend": backend,
            "result": None,
        },
    )
    if backend == "web":
        try:
            encoded_target = quote(target_id, safe="")
            if script is not None:
                _web_json("POST", f"/api/scripts/{encoded_target}/run")
                extra = {"step_count": len(script.steps)}
            else:
                _web_json("POST", f"/api/tasks/{encoded_target}/run")
                extra = {"script_count": len(task.scripts)}
        except Exception:
            _RUN_HISTORY.pop(run_id, None)
            if run_id in _RUN_ORDER:
                _RUN_ORDER.remove(run_id)
            raise
    elif script is not None:
        threading.Thread(target=script_runner.run_script, args=(script,), name=f"mcp-run-{target_id}", daemon=True).start()
        extra = {"step_count": len(script.steps)}
    else:
        mapping = {item.id: item for item in profile_registry.scripts()}
        threading.Thread(target=script_runner.run_task, args=(task, mapping), name=f"mcp-run-{target_id}", daemon=True).start()
        extra = {"script_count": len(task.scripts)}
    return {
        "started": True,
        "run_id": run_id,
        "kind": kind,
        "target_id": target_id,
        "name": profile.name,
        "state": "submitted",
        "execution_backend": backend,
        **extra,
        "async_continuation": _async_continuation("submitted", run_id, terminal=False),
    }


def stop_run() -> dict[str, object]:
    """Stop the currently running script or task."""
    backend = str(_RUN_HISTORY.get(_RUN_ORDER[-1], {}).get("backend", "")) if _RUN_ORDER else ""
    if backend not in {"local", "web"}:
        backend = _preferred_backend()
    current = _backend_status(backend)
    if not current.is_running:
        return {"stopped": False, "reason": "No execution is currently running."}
    _audit("stop_run", target_id=current.target_id)
    if backend == "web":
        stopped = bool(_web_json("POST", "/api/execution/stop").get("stopped"))
    else:
        stopped = script_runner.stop()
    return {"stopped": stopped, "target_id": current.target_id}


def get_run_result(run_id: str = "", wait_seconds: float = 0) -> dict[str, object]:
    """Fetch a run outcome (default: latest run).

    Returns immediately when wait_seconds is 0 (recommended for non-blocking polling).
    Waits up to wait_seconds (capped at 120) for completion when wait_seconds > 0.

    While state is running the response carries async_continuation pointing back
    at this tool: poll again using its poll_args and honor retry_after instead of
    tight-looping. Once terminal is true, stop polling.
    """
    key = run_id.strip() or (_RUN_ORDER[-1] if _RUN_ORDER else "")
    if not key:
        persisted = _load_persisted_runs()
        if persisted:
            key = list(persisted.keys())[-1]
    if not key:
        raise ValueError("No run has been started yet; call start_run first.")
    meta = _get_run_meta(key)
    if meta is None:
        disk_res = _check_disk_artifact_result(key)
        if disk_res is not None:
            return disk_res
        known = ", ".join(_RUN_ORDER) or "(none)"
        raise ValueError(f"Unknown run id: {key}; known runs: {known}")

    deadline = time.monotonic() + max(0.0, min(120.0, float(wait_seconds)))
    payload = _observe(key)
    while payload.get("state") == "running" and time.monotonic() < deadline:
        time.sleep(0.25)
        payload = _observe(key)
    return payload


def _observe(run_id: str) -> dict[str, object]:
    meta = _get_run_meta(run_id)
    if meta is None:
        disk_res = _check_disk_artifact_result(run_id)
        if disk_res is not None:
            return disk_res
        raise ValueError(f"Unknown run id: {run_id}")

    cached = meta.get("result")
    if isinstance(cached, dict):
        return cached

    disk_res = _check_disk_artifact_result(run_id)
    if disk_res is not None and isinstance(disk_res, dict):
        meta["result"] = disk_res
        _remember_run(run_id, meta)
        return disk_res

    backend = str(meta.get("backend", "local"))
    status = _backend_status(backend)
    matched = bool(status.target_id) and status.target_id == meta["target_id"]
    base = {
        "run_id": run_id,
        "kind": meta["kind"],
        "target_id": meta["target_id"],
        "target_name": meta["target_name"],
    }
    if matched and status.is_running:
        return {
            **base,
            "state": "running",
            "paused": status.is_paused,
            "total_steps": status.total_steps,
            "step_index": status.current_step_index,
            "step_hint": status.current_step_hint,
            "elapsed_seconds": status.elapsed_seconds,
            "async_continuation": _async_continuation("running", run_id, terminal=False),
        }
    if matched and status.status in _TERMINAL_STATES:
        built = _build_terminal_result(run_id, meta, status)
        meta["result"] = built
        _remember_run(run_id, meta)
        return built
    if time.time() - float(meta["queued_at"]) <= _START_GRACE_SECONDS:
        return {
            **base,
            "state": "running",
            "note": "等待执行线程启动",
            "async_continuation": _async_continuation("running", run_id, terminal=False),
        }
    return {
        **base,
        "state": "stale",
        "success": False,
        "error_message": (
            f"运行记录已失效（当前执行器状态: {status.status}/{status.target_id or 'idle'}），"
            "该运行可能已被 WebUI 等其他入口的执行覆盖。"
        ),
        "async_continuation": _async_continuation("stale", run_id, terminal=True),
    }


def _build_terminal_result(run_id: str, meta: dict[str, object], status: ExecutionStatus) -> dict[str, object]:
    if meta.get("backend") == "web":
        query = urlencode({"since_id": int(meta.get("log_since_id", 0)), "limit": 0})
        response = _web_json("GET", f"/api/logs?{query}")
        entries = response.get("logs") if isinstance(response.get("logs"), list) else []
        lines = [
            f"[{entry.get('timestamp', '')}] [{str(entry.get('level', '')).upper()}] "
            f"[{entry.get('category', '')}] {entry.get('message', '')}"
            for entry in entries
            if isinstance(entry, dict)
        ]
    else:
        entries = log_service.list(since_id=int(meta.get("log_since_id", 0)), limit=0)
        lines = [f"[{entry.timestamp}] [{str(entry.level).upper()}] [{entry.category}] {entry.message}" for entry in entries]
    snapshot: str | None = None
    try:
        snapshot = status.error_screenshot or (
            None if meta.get("backend") == "web" else _capture_error_snapshot(capture_manager)
        )
    except Exception:
        snapshot = None
    payload: dict[str, object] = {
        "state": status.status,
        "success": status.status == "completed",
        "error_message": status.error_message,
        "elapsed_seconds": status.elapsed_seconds,
        "total_steps": status.total_steps,
        "steps_done": status.current_step_index,
        "failed_step_expr": status.failed_step_expr,
    }
    try:
        saved = mcp_artifacts.save_run_artifacts(run_id, result=payload, log_lines=lines, screenshot_data_uri=snapshot)
        files = saved["files"]
        base_url = mcp_artifacts.artifact_base_url()
        payload.update(
            {
                "result_url": f"{base_url}/artifacts/{run_id}/{files['result']}",
                "log_url": f"{base_url}/artifacts/{run_id}/{files['report']}",
                "screenshot_url": (
                    f"{base_url}/artifacts/{run_id}/{files['screenshot']}" if "screenshot" in files else None
                ),
                "artifact_dir": saved["directory"],
            }
        )
    except Exception as error:
        payload["artifact_error"] = str(error)
    return {
        "run_id": run_id,
        "kind": meta["kind"],
        "target_id": meta["target_id"],
        "target_name": meta["target_name"],
        **payload,
        "async_continuation": _async_continuation(status.status, run_id, terminal=True),
    }


# FastMCP executes synchronous tool handlers directly on its event-loop thread.
# Keep the tested synchronous cores above, but expose async wrappers that move
# every blocking operation (HTTP, filesystem, and long-poll sleeps) to a worker.
@mcp.tool(name="list_runnables")
async def _mcp_list_runnables() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_runnables)


@mcp.tool(name="start_run")
async def _mcp_start_run(
    target_id: Annotated[
        str,
        Field(description="Exact scripts[].id or tasks[].id returned by list_runnables (for example starrail_task_01)."),
    ],
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: start_run(target_id))


@mcp.tool(name="stop_run")
async def _mcp_stop_run() -> dict[str, object]:
    return await anyio.to_thread.run_sync(stop_run)


@mcp.tool(name="get_run_result")
async def _mcp_get_run_result(run_id: str = "", wait_seconds: float = 0) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: get_run_result(run_id, wait_seconds))


def main() -> None:
    """Run as an MCP stdio server. Keep stdout reserved for MCP protocol frames."""
    enable_per_monitor_dpi_awareness()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
