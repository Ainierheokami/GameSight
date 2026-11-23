"""MCP stdio server exposing GameSight automation and bounded script editing.

The server exposes workspace-scoped profile editing, validation, capture
observation, and script execution. Screenshots and execution logs are written
by :mod:`gamesight.mcp_artifacts` and served from ``127.0.0.1`` exclusively.
"""
from __future__ import annotations

import json
import hashlib
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, ProxyHandler, build_opener

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from gamesight import __version__, mcp_artifacts
from gamesight.core.script_runner import (
    ExecutionStatus,
    _capture_error_snapshot,
    _parse_step_expression,
    _process_is_elevated,
    _resolve_template_path,
)
from gamesight.profiles import ScriptProfile
from gamesight.storage import app_paths, read_json, safe_id, write_json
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
        "plus screenshot and execution-log URLs served from 127.0.0.1 only. Use inspect_script, "
        "validate_script, update_script, list_script_revisions, and rollback_script for bounded script "
        "editing. Use list_capture_sources, get_capture_status, auto_bind_capture, and capture_snapshot "
        "to observe or bind the configured application window. Use get_logs and list_log_archives "
        "for filtered structured logs. Use list_assets, get_asset_image, crop_asset, and "
        "capture_snapshot to inspect and edit template images. Image tools return MCP image content "
        "so the calling agent can see the actual pixels."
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
_LOCAL_WEB_OPENER = build_opener(ProxyHandler({}))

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
    if __name__ == "__main__":
        return True
    stem = Path(sys.argv[0]).stem.lower()
    if stem in {"gamesight-mcp", "mcp_server"} or sys.argv[0].endswith("mcp_server.py"):
        return True
    return False


_WEB_TIMEOUT_SECONDS = 3.0
# auto-bind 会在 WebUI 里等游戏窗口出现（wait_seconds），HTTP 超时要比它长
_AUTO_BIND_EXTRA_SECONDS = 15.0


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    reason = getattr(error, "reason", None)
    return isinstance(reason, TimeoutError) or "timed out" in str(reason or error).lower()


def _web_json(
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    *,
    timeout: float = _WEB_TIMEOUT_SECONDS,
) -> dict[str, object]:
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
            with _LOCAL_WEB_OPENER.open(request, timeout=timeout) as response:
                decoded = json.loads(response.read().decode("utf-8"))
            if not isinstance(decoded, dict):
                raise RuntimeError("GameSight WebUI 返回了无效响应。")
            return decoded
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GameSight WebUI 请求失败 ({error.code}): {detail}") from error
        except (URLError, TimeoutError, OSError) as error:
            if _is_timeout(error):
                # 服务连上了只是还没处理完：不重试（POST 重发会重复执行），也不要说成没开 WebUI
                raise RuntimeError(
                    f"GameSight WebUI 处理 {method} {path} 超过 {timeout:.0f} 秒还没返回；"
                    "服务在运行，可能还在等待游戏窗口或执行中，可以稍后用 get_capture_status 或 get_run_result 查看结果。"
                ) from error
            last_error = error
            if attempt == 0:
                time.sleep(0.05)
                continue
            raise RuntimeError(
                "无法连接管理员权限的 GameSight WebUI 服务；请先以管理员身份运行 start_webui.bat。"
            ) from last_error
    raise RuntimeError("无法连接管理员权限的 GameSight WebUI 服务；请先以管理员身份运行 start_webui.bat。")


def _web_bytes(path: str, *, timeout: float = _WEB_TIMEOUT_SECONDS) -> bytes:
    request = Request(f"{_WEB_API_BASE}{path}", headers={"Connection": "close"})
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with _LOCAL_WEB_OPENER.open(request, timeout=timeout) as response:
                return response.read()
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


_KNOWN_STEP_KINDS = {
    "foreground_window",
    "wait_window",
    "attach_hud",
    "detach_hud",
    "bind_capture",
    "launch_process",
    "check_process",
    "is_running",
    "capture_and_verify",
    "kill_process",
    "close_process",
    "close_window",
    "press_chord",
    "type_text",
    "press_scan_codes",
    "sleep",
    "click",
    "input_click",
    "input_move",
    "input_mouse_down",
    "input_mouse_up",
    "input_scroll",
    "input_key_down",
    "input_key_up",
    "find_template",
    "run_script",
    "loop",
    "if_template",
    "if_not_template",
    "while_template",
    "while_not_template",
}


def _find_script(script_id: str):
    profile_registry.ensure_defaults()
    key = script_id.strip()
    script = next((item for item in profile_registry.scripts() if item.id == key), None)
    if script is None:
        raise ValueError(f"Unknown script id: {key}")
    return script


def _game_for_id(game_id: str):
    key = game_id.strip().lower()
    if not key:
        return None
    return next((item for item in profile_registry.games() if item.id.lower() == key), None)


def _script_document_path(script: ScriptProfile) -> Path:
    if getattr(profile_registry, "_legacy_mode", False):
        return profile_registry.scripts_path
    return profile_registry._item_path("scripts", script.id, script.game_id, script.scope)


def _script_revision(document: dict[str, object]) -> str:
    canonical = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _agent_backup_dir(script_id: str) -> Path:
    return profile_registry.paths.workspace_dir / ".archive" / "agent" / "scripts" / safe_id(script_id, "script")


def _save_script_backup(script: ScriptProfile, *, reason: str) -> str:
    document = {"schema_version": 2, **script.json()}
    revision = _script_revision(document)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_id = f"{stamp}-{revision}-{safe_id(reason, 'change')}.json"
    write_json(_agent_backup_dir(script.id) / backup_id, document)
    return backup_id


def _validate_step_list(steps: list[str], game_id: str = "") -> dict[str, object]:
    errors: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []
    game = _game_for_id(game_id)
    for index, raw_step in enumerate(steps):
        step = raw_step.strip() if isinstance(raw_step, str) else ""
        if not step:
            errors.append({"index": index, "message": "Step expression cannot be empty"})
            continue
        if not re.fullmatch(r"\w+(?:\(.*\))?", step):
            errors.append({"index": index, "step": step, "message": "Invalid step expression"})
            continue
        kind, params = _parse_step_expression(step)
        if kind not in _KNOWN_STEP_KINDS:
            errors.append({"index": index, "step": step, "message": f"Unsupported step kind: {kind}"})
            continue
        if kind in {"find_template", "if_template", "if_not_template", "while_template", "while_not_template"}:
            path = params.get("path", "").strip()
            if not path:
                errors.append({"index": index, "step": step, "message": "Template step requires path"})
            elif _resolve_template_path(path, game=game, profile_registry=profile_registry) is None:
                warnings.append({"index": index, "step": step, "message": f"Template asset not found: {path}"})
        if kind == "run_script":
            child_id = params.get("script_id", "").strip()
            if not child_id:
                errors.append({"index": index, "step": step, "message": "run_script requires script_id"})
            elif not any(item.id == child_id for item in profile_registry.scripts()):
                errors.append({"index": index, "step": step, "message": f"Unknown child script: {child_id}"})
    return {"valid": not errors, "errors": errors, "warnings": warnings, "step_count": len(steps)}


def inspect_script(script_id: str) -> dict[str, object]:
    """Return a script, its content revision, and available agent backups."""

    script = _find_script(script_id)
    document = {"schema_version": 2, **script.json()}
    path = _script_document_path(script)
    try:
        display_path = str(path.relative_to(profile_registry.paths.workspace_dir))
    except ValueError:
        display_path = str(path)
    backups = []
    backup_dir = _agent_backup_dir(script.id)
    if backup_dir.is_dir():
        for item in sorted(backup_dir.glob("*.json"), reverse=True):
            raw = read_json(item, {})
            backups.append(
                {
                    "backup_id": item.name,
                    "revision": _script_revision(raw) if raw else "",
                    "created_at": item.stat().st_mtime,
                }
            )
    return {
        "script": script.json(),
        "revision": _script_revision(document),
        "path": display_path,
        "backups": backups,
    }


def validate_script(script_id: str = "", steps: list[str] | None = None, game_id: str = "") -> dict[str, object]:
    """Validate a stored script or a draft step list without executing it."""

    if steps is None:
        if not script_id.strip():
            raise ValueError("script_id or steps is required")
        script = _find_script(script_id)
        steps = list(script.steps)
        game_id = game_id.strip() or script.game_id
    return {"script_id": script_id.strip(), **_validate_step_list(list(steps), game_id)}


def update_script(script_id: str, steps: list[str], expected_revision: str = "") -> dict[str, object]:
    """Update only the ordered steps after validating and backing up the current script."""

    script = _find_script(script_id)
    current = inspect_script(script.id)
    current_revision = str(current["revision"])
    if expected_revision.strip() and expected_revision.strip() != current_revision:
        raise RuntimeError(
            f"Script revision conflict for {script.id}: expected {expected_revision.strip()}, current {current_revision}"
        )
    validation = _validate_step_list(list(steps), script.game_id)
    if not validation["valid"]:
        raise ValueError(json.dumps(validation, ensure_ascii=False))
    backup_id = _save_script_backup(script, reason="before-update")
    updated = profile_registry.upsert_script(
        ScriptProfile(
            script.id,
            script.game_id,
            script.name,
            script.description,
            script.enabled,
            tuple(step.strip() for step in steps),
            script.scope,
        )
    )
    _audit("update_script", script_id=updated.id, backup_id=backup_id, previous_revision=current_revision)
    result = inspect_script(updated.id)
    result.update({"updated": True, "backup_id": backup_id, "validation": validation})
    return result


def list_script_revisions(script_id: str) -> dict[str, object]:
    """List the current script revision and agent-created rollback points."""

    return {"script_id": script_id.strip(), **inspect_script(script_id)}


def rollback_script(script_id: str, backup_id: str) -> dict[str, object]:
    """Restore a previously saved agent backup for one script."""

    script = _find_script(script_id)
    clean_backup_id = Path(backup_id.strip()).name
    if clean_backup_id != backup_id.strip() or not clean_backup_id.endswith(".json"):
        raise ValueError("Invalid backup_id")
    backup_path = _agent_backup_dir(script.id) / clean_backup_id
    document = read_json(backup_path, {})
    if not isinstance(document, dict) or not isinstance(document.get("steps"), list):
        raise ValueError(f"Unknown or invalid backup: {clean_backup_id}")
    validation = _validate_step_list([str(step) for step in document["steps"]], script.game_id)
    if not validation["valid"]:
        raise ValueError(json.dumps(validation, ensure_ascii=False))
    current_backup_id = _save_script_backup(script, reason="before-rollback")
    restored = profile_registry.upsert_script(
        ScriptProfile(
            script.id,
            script.game_id,
            str(document.get("name", script.name)),
            str(document.get("description", script.description)),
            bool(document.get("enabled", script.enabled)),
            tuple(str(step).strip() for step in document["steps"]),
            str(document.get("scope", script.scope)),
        )
    )
    _audit("rollback_script", script_id=restored.id, backup_id=clean_backup_id, previous_backup_id=current_backup_id)
    result = inspect_script(restored.id)
    result.update({"restored": True, "restored_backup_id": clean_backup_id, "validation": validation})
    return result


def _log_entry_matches(entry: dict[str, object], keyword: str) -> bool:
    if not keyword:
        return True
    haystack = " ".join(
        str(entry.get(key, ""))
        for key in ("date", "timestamp", "level", "category", "message")
    )
    haystack += " " + json.dumps(entry.get("detail", {}), ensure_ascii=False)
    return keyword.casefold() in haystack.casefold()


def get_logs(
    *,
    date: str = "",
    since_id: int = 0,
    limit: int = 200,
    level: str = "ALL",
    category: str = "ALL",
    keyword: str = "",
) -> dict[str, object]:
    """Return structured logs with date, level, category, and keyword filters."""

    bounded_limit = max(1, min(int(limit), 2000))
    date = date.strip()
    level = level.strip() or "ALL"
    category = category.strip() or "ALL"
    keyword = keyword.strip()
    if _capture_backend() == "web":
        if date:
            query = urlencode(
                {
                    "limit": bounded_limit,
                    "level": level,
                    "category": category,
                    "search": keyword,
                }
            )
            result = _web_json("GET", f"/api/logs/archives/{quote(date, safe='')}?{query}")
        else:
            query = urlencode(
                {
                    "since_id": max(0, int(since_id)),
                    "limit": bounded_limit,
                    "level": level,
                    "category": category,
                    "search": keyword,
                }
            )
            result = _web_json("GET", f"/api/logs?{query}")
        logs = result.get("logs") if isinstance(result.get("logs"), list) else []
        return {
            "date": date or None,
            "filters": {
                "since_id": since_id,
                "limit": bounded_limit,
                "level": level,
                "category": category,
                "keyword": keyword,
            },
            "count": len(logs),
            "logs": logs,
        }

    entries = [
        entry.json()
        for entry in log_service.list(
            since_id=max(0, int(since_id)),
            limit=bounded_limit,
            category=category,
            level=level,
        )
    ]
    if date:
        entries = [entry for entry in entries if str(entry.get("date", "")) == date]
    entries = [entry for entry in entries if _log_entry_matches(entry, keyword)]
    return {
        "date": date or None,
        "filters": {
            "since_id": since_id,
            "limit": bounded_limit,
            "level": level,
            "category": category,
            "keyword": keyword,
        },
        "count": len(entries),
        "logs": entries,
    }


def list_log_archives() -> dict[str, object]:
    """List available dated log archives for historical filtering."""

    if _capture_backend() == "web":
        return _web_json("GET", "/api/logs/archives")
    return {"archives": log_service.list_archives()}


def _resolve_asset(game_id: str, asset_ref: str) -> tuple[object, Path]:
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    from gamesight.storage import resolve_asset_reference

    raw = asset_ref.strip()
    path = resolve_asset_reference(profile_registry.paths, game.id, raw) if raw.startswith("asset://") else None
    if path is None:
        candidate = (profile_registry.paths.assets_dir(game.id) / raw.removeprefix("asset://")).resolve()
        root = profile_registry.paths.assets_dir(game.id).resolve()
        if root not in candidate.parents or candidate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}:
            raise ValueError(f"Asset not found: {asset_ref}")
        path = candidate
    if not path.is_file():
        raise ValueError(f"Asset not found: {asset_ref}")
    return game, path


def list_assets(game_id: str) -> dict[str, object]:
    """List image templates with stable asset references and preview URLs."""

    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    from gamesight.storage import asset_records

    records = asset_records(profile_registry.paths, game.id)
    base_url = f"{_WEB_API_BASE}/api/games/{quote(game.id, safe='')}/assets"
    assets = []
    for record in records:
        asset_ref = f"asset://{record['id']}"
        assets.append(
            {
                **record,
                "path": asset_ref,
                "image_url": f"{base_url}/{quote(record['file'], safe='/')}",
                "preview_url": (
                    f"{_WEB_API_BASE}/api/assets/preview?game_id={quote(game.id, safe='')}"
                    f"&path={quote(asset_ref, safe='')}"
                ),
            }
        )
    return {"game_id": game.id, "count": len(assets), "assets": assets}


def _asset_metadata(game_id: str, asset_ref: str, path: Path) -> dict[str, object]:
    from PIL import Image as PILImage

    with PILImage.open(path) as image:
        width, height = image.size
        mode = image.mode
        fmt = image.format or path.suffix.removeprefix(".").upper()
    return {
        "game_id": game_id,
        "asset_ref": asset_ref,
        "path": str(path),
        "filename": path.name,
        "width": width,
        "height": height,
        "mode": mode,
        "format": fmt,
    }


def get_asset_image(game_id: str, asset_ref: str) -> tuple[dict[str, object], Path]:
    """Return image metadata and a local path for MCP image content."""

    _game, path = _resolve_asset(game_id, asset_ref)
    return _asset_metadata(game_id, asset_ref, path), path


def crop_asset(
    game_id: str,
    asset_ref: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
) -> dict[str, object]:
    """Crop an existing template image and register the result as a new asset."""

    game, source = _resolve_asset(game_id, asset_ref)
    if width <= 0 or height <= 0 or x < 0 or y < 0:
        raise ValueError("Crop coordinates and dimensions must be positive")
    from PIL import Image as PILImage
    from io import BytesIO
    from gamesight.storage import register_asset

    with PILImage.open(source) as image:
        right, bottom = x + width, y + height
        if right > image.width or bottom > image.height:
            raise ValueError(f"Crop rectangle exceeds image bounds {image.width}x{image.height}")
        cropped = image.crop((x, y, right, bottom)).convert("RGBA")
        buffer = BytesIO()
        cropped.save(buffer, format="PNG")
    record = register_asset(profile_registry.paths, game.id, output_name, buffer.getvalue())
    _audit(
        "crop_asset",
        game_id=game.id,
        source=asset_ref,
        output=record["id"],
        rectangle={"x": x, "y": y, "width": width, "height": height},
    )
    return {"asset": {**record, "path": f"asset://{record['id']}"}, "source": asset_ref}


def capture_crop_asset(
    game_id: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
) -> dict[str, object]:
    """Crop the current game frame and register it as a new template asset."""

    if width <= 0 or height <= 0 or x < 0 or y < 0:
        raise ValueError("Crop coordinates and dimensions must be positive")
    snapshot = capture_snapshot()
    image_path = Path(str(snapshot.get("image_path", "")))
    if not image_path.is_file():
        raise RuntimeError("The captured frame is unavailable for cropping")
    from io import BytesIO
    from PIL import Image as PILImage
    from gamesight.storage import register_asset

    with PILImage.open(image_path) as image:
        right, bottom = x + width, y + height
        if right > image.width or bottom > image.height:
            raise ValueError(f"Crop rectangle exceeds image bounds {image.width}x{image.height}")
        cropped = image.crop((x, y, right, bottom)).convert("RGBA")
        buffer = BytesIO()
        cropped.save(buffer, format="PNG")
    record = register_asset(profile_registry.paths, game_id, output_name, buffer.getvalue())
    _audit(
        "capture_crop_asset",
        game_id=game_id,
        output=record["id"],
        rectangle={"x": x, "y": y, "width": width, "height": height},
    )
    return {
        "asset": {**record, "path": f"asset://{record['id']}"},
        "screenshot_url": snapshot.get("screenshot_url"),
    }


def _capture_backend() -> str:
    if _is_mcp_console_entrypoint():
        try:
            if _web_status(require_elevated=False) is not None:
                return "web"
        except Exception:
            pass
    return "local"


def list_capture_sources() -> dict[str, object]:
    """List monitor and visible-window capture sources."""

    if _capture_backend() == "web":
        return _web_json("GET", "/api/capture/sources")
    return {"sources": [source.json() for source in capture_manager.sources()]}


def get_capture_status() -> dict[str, object]:
    """Return the selected capture source and capture settings."""

    if _capture_backend() == "web":
        return _web_json("GET", "/api/capture/status")
    return {
        "selected": capture_manager.selected.json() if capture_manager.selected else None,
        "fps": capture_manager.fps,
        "gpu_accelerated": True,
    }


def auto_bind_capture(
    game_id: str = "",
    process_name: str = "",
    window_title: str = "",
    wait_seconds: float = 8.0,
) -> dict[str, object]:
    """Find a launched application window and select it as the capture source."""

    payload = {
        "game_id": game_id.strip(),
        "process_name": process_name.strip(),
        "window_title": window_title.strip(),
        "wait_seconds": max(0.0, min(float(wait_seconds), 120.0)),
    }
    if _capture_backend() == "web":
        return _web_json(
            "POST",
            "/api/capture/auto-bind",
            payload,
            timeout=float(payload["wait_seconds"]) + _AUTO_BIND_EXTRA_SECONDS,
        )
    game = _game_for_id(payload["game_id"]) if payload["game_id"] else None
    source = capture_manager.auto_select(
        process_name=payload["process_name"] or (getattr(game, "process_name", "") if game else ""),
        window_title=payload["window_title"] or (getattr(game, "name", "") if game else ""),
        timeout=payload["wait_seconds"],
    )
    return {"selected": source.json(), "capture_bound": True}


def capture_snapshot() -> dict[str, object]:
    """Capture the selected application frame and persist it as an MCP artifact."""

    status = get_capture_status()
    if not status.get("selected"):
        raise RuntimeError("No capture source selected; call auto_bind_capture first")
    import base64

    if _capture_backend() == "web":
        image_bytes = _web_bytes("/api/capture/preview", timeout=5.0)
    else:
        frame = capture_manager.latest_frame()
        if frame is None:
            raise RuntimeError("Unable to capture the selected source")
        import cv2

        success, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not success:
            raise RuntimeError("Unable to encode the selected source frame")
        image_bytes = encoded.tobytes()
    snapshot_id = f"capture-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
    data_uri = "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")
    saved = mcp_artifacts.save_run_artifacts(snapshot_id, result={"selected": status["selected"]}, log_lines=[], screenshot_data_uri=data_uri)
    file_name = saved["files"].get("screenshot")
    if not file_name:
        raise RuntimeError("Unable to save the selected source frame")
    return {
        "selected": status["selected"],
        "screenshot_url": f"{mcp_artifacts.artifact_base_url()}/artifacts/{snapshot_id}/{file_name}",
        "image_path": str(Path(saved["directory"]) / file_name),
    }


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


@mcp.tool(name="inspect_script")
async def _mcp_inspect_script(script_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: inspect_script(script_id))


@mcp.tool(name="validate_script")
async def _mcp_validate_script(
    script_id: str = "",
    steps: list[str] | None = None,
    game_id: str = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: validate_script(script_id, steps, game_id))


@mcp.tool(name="update_script")
async def _mcp_update_script(
    script_id: str,
    steps: list[str],
    expected_revision: str = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: update_script(script_id, steps, expected_revision))


@mcp.tool(name="list_script_revisions")
async def _mcp_list_script_revisions(script_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_script_revisions(script_id))


@mcp.tool(name="rollback_script")
async def _mcp_rollback_script(script_id: str, backup_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: rollback_script(script_id, backup_id))


@mcp.tool(name="get_logs")
async def _mcp_get_logs(
    date: str = "",
    since_id: int = 0,
    limit: int = 200,
    level: str = "ALL",
    category: str = "ALL",
    keyword: str = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: get_logs(
            date=date,
            since_id=since_id,
            limit=limit,
            level=level,
            category=category,
            keyword=keyword,
        )
    )


@mcp.tool(name="list_log_archives")
async def _mcp_list_log_archives() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_log_archives)


@mcp.tool(name="list_assets")
async def _mcp_list_assets(game_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_assets(game_id))


@mcp.tool(name="get_asset_image")
async def _mcp_get_asset_image(game_id: str, asset_ref: str) -> CallToolResult:
    metadata, path = await anyio.to_thread.run_sync(lambda: get_asset_image(game_id, asset_ref))
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False)),
            Image(path=path).to_image_content(),
        ]
    )


@mcp.tool(name="crop_asset")
async def _mcp_crop_asset(
    game_id: str,
    asset_ref: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: crop_asset(game_id, asset_ref, x, y, width, height, output_name)
    )


@mcp.tool(name="capture_crop_asset")
async def _mcp_capture_crop_asset(
    game_id: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: capture_crop_asset(game_id, x, y, width, height, output_name)
    )


@mcp.tool(name="list_capture_sources")
async def _mcp_list_capture_sources() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_capture_sources)


@mcp.tool(name="get_capture_status")
async def _mcp_get_capture_status() -> dict[str, object]:
    return await anyio.to_thread.run_sync(get_capture_status)


@mcp.tool(name="auto_bind_capture")
async def _mcp_auto_bind_capture(
    game_id: str = "",
    process_name: str = "",
    window_title: str = "",
    wait_seconds: float = 8.0,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: auto_bind_capture(game_id, process_name, window_title, wait_seconds)
    )


@mcp.tool(name="capture_snapshot")
async def _mcp_capture_snapshot() -> CallToolResult:
    result = await anyio.to_thread.run_sync(capture_snapshot)
    image_path = str(result.pop("image_path", ""))
    content: list[object] = [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
    if image_path:
        content.append(Image(path=image_path).to_image_content())
    return CallToolResult(content=content)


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
    # Mark module-based and wrapper-based launches so tool calls use the
    # elevated WebUI broker when one is running. Without this marker, a
    # launcher such as ``python -c 'from gamesight.mcp_server import main; main()'``
    # looks like a normal library caller and may try to inject input locally.
    os.environ["GAMESIGHT_MCP_SERVER"] = "1"
    enable_per_monitor_dpi_awareness()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
