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
        "GameSight 是游戏画面识别 + 键鼠自动化。脚本（script）是一串步骤表达式，任务（task）按顺序跑多个脚本。"
        "键鼠只能通过脚本执行，没有直接点击/按键的工具。GameSight 跑在游戏所在的那台 Windows 上，"
        "游戏没开就用 launch_game(game_id) 启动（会自动绑定窗口），不需要也不要去自己的命令行环境里找 exe。\n"
        "跑现成的：list_runnables 拿 id → start_run(target_id) → 按 async_continuation 轮询 get_run_result，"
        "terminal=true 就停。结论看 outcome：succeeded 才是全部做完；partial 表示有脚本中途跳过（没做成）；"
        "failed 表示中断。scripts[] 写着每个脚本的结局和原因，issues[] 是警告和错误原文。\n"
        "修脚本 / 写新脚本的循环：\n"
        "1. get_run_result 或 get_logs(level=WARN) 找到失败的步骤和相似度（最高相似度远低于阈值=模板过时，略低=调阈值）；\n"
        "2. capture_snapshot 看当前画面（带坐标网格，坐标就是原图像素）；需要细看就传 x/y/width/height 放大局部；\n"
        "按钮上有字时优先写 find_text（OCR 找字，不用素材、不怕分辨率），read_screen_text 看画面上认得出哪些字；\n"
        "3. 模板过时就 capture_crop_asset 从当前画面裁新模板，再用 test_template 验证能匹配（score 高于阈值）；"
        "只是分辨率/窗口大小变了不用重裁：找图会按裁剪时的分辨率自动缩放（test_template 的 scale 就是用到的缩放），"
        "scale 明显不是 1 而 score 仍低，才是界面真变了；\n"
        "4. step_reference 查步骤写法，validate_script 校验草稿，update_script 写回（自动备份）或 create_script 新建；"
        "update_task 调整任务里的脚本顺序；\n"
        "5. start_run 只跑改过的那个脚本验证，看 outcome 和截图，不行再回到 1；改坏了用 rollback_script 回滚。\n"
        "游戏画面不对（不在要找的界面）时先别改模板，脚本前面的步骤可能没走到。"
        "截图和模板图以图片内容返回，调用方能直接看到像素。"
    ),
)

_TERMINAL_STATES = {"completed", "failed", "stopped"}
_START_GRACE_SECONDS = 5.0
_MAX_RUN_HISTORY = 20
_POLL_TOOL = "get_run_result"
_POLL_WAIT_SECONDS = 0.0
_POLL_RETRY_AFTER_SECONDS = 3.0
# 调用方（foxran 等）对单次 MCP 请求一般 60 秒超时；长轮询要留余量
_MAX_WAIT_SECONDS = 40.0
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
    "find_text",
    "if_text",
    "if_not_text",
    "wait_ocr",
    "run_script",
    "loop",
    "if_template",
    "if_not_template",
    "while_template",
    "while_not_template",
}


_STEP_REFERENCE: dict[str, object] = {
    "syntax": (
        "每个步骤是一行 kind(key=value, key=value)；没有参数可以只写 kind。字符串值用双引号。"
        "参数之间用逗号分隔，值里不能再有逗号。坐标都是捕获画面（游戏客户区）里的像素。"
    ),
    "on_failure": {
        "abort": "找不到就让整个运行失败（find_template 默认；排查时最直观）",
        "skip_script": "提前结束当前脚本、任务继续下一个脚本（结果记为 skipped，不算做成）",
        "skip": "只跳过这一步，继续后面的步骤",
    },
    "steps": {
        "find_template": {
            "params": "path=\"asset://<素材id>\", confidence=0.85, action=click|double_click|right_click|move|none, "
            "anchor=center|top_left|top_right|bottom_left|bottom_right, offset_x=0, offset_y=0, "
            "timeout_seconds=0（0 只看一帧，>0 持续等待）, stable_frames=2, stable_tolerance_px=8, on_failure=abort, "
            "scale=auto|off|wide",
            "use": "在画面里找模板图，找到后按 action 点击。等界面出现时给 timeout_seconds。"
            "scale 默认 auto：窗口分辨率和裁模板时不一样会自动按比例缩放找；off 只按原尺寸找；"
            "wide 每次都做全尺度搜索（慢，模板来源分辨率不明时用）。if_/while_template 同样支持 scale。",
        },
        "find_text": {
            "params": "text=\"领取|Claim\"（| 分隔候选）, match=contains|exact|regex, region=\"x y 宽 高\"（画面比例 0~1，空格分隔，"
            "例如 \"0.6 0.75 0.4 0.25\" 是右下角）, action=click|double_click|right_click|move|none, anchor=center, offset_x=0, offset_y=0, "
            "timeout_seconds=0, min_score=0.5, nth=1（第几个匹配，从上到下从左到右）, lang=（空=游戏档案的 OCR 语言）, on_failure=abort",
            "use": "用 OCR 在画面里找文字并点它（只点匹配到的那几个字）。不怕分辨率、背景和颜色变化，也不用裁素材；"
            "按钮上有字时优先用它，图标再用 find_template。给 region 只认一块会快很多。",
        },
        "if_text / if_not_text": {
            "params": "text, match, region, lang, min_score, timeout=0, then_script, else_script, on_failure=continue",
            "use": "按画面里有没有某段文字分支执行子脚本。",
        },
        "if_template / if_not_template": {
            "params": "path, confidence, timeout=0, then_script=<脚本id>, else_script=<脚本id>, on_failure=continue",
            "use": "按画面里有没有模板分支执行子脚本。",
        },
        "while_template / while_not_template": {
            "params": "path, confidence, script_id=<每轮执行的脚本>, max_iterations=20, interval_seconds=1, "
            "initial_wait=0, max_duration=60, on_failure=continue",
            "use": "画面里一直有（或一直没有）模板时重复执行子脚本，比如连续领取奖励。",
        },
        "run_script": {"params": "script_id=<脚本id>", "use": "执行另一个脚本（子流程复用）"},
        "loop": {"params": "script_id, count=1, interval_seconds=0", "use": "把子脚本重复执行固定次数"},
        "sleep": {"params": "seconds=1.0", "use": "等待"},
        "press_scan_codes": {"params": "scan_code=Esc（键名或扫描码）", "use": "按一下键"},
        "input_key_down / input_key_up": {"params": "scan_code=Alt", "use": "按住 / 松开键，配对使用"},
        "press_chord": {"params": "keys=\"ctrl+shift+a\"", "use": "组合键"},
        "type_text": {"params": "text=\"...\"", "use": "输入文字"},
        "click / input_click": {"params": "x, y, button=left", "use": "按坐标点击（界面会变时优先用 find_text / find_template）"},
        "input_move": {"params": "x, y", "use": "移动鼠标"},
        "input_mouse_down / input_mouse_up": {"params": "button=left", "use": "按下 / 松开鼠标"},
        "input_scroll": {"params": "dx=0, dy=-3", "use": "滚轮"},
        "launch_process": {
            "params": "skip_if_running=true, auto_bind=true, wait_window_seconds, executable, args, cwd",
            "use": "启动游戏（默认用游戏档案里的程序），并自动绑定捕获窗口",
        },
        "wait_window": {"params": "process_name, timeout_seconds", "use": "等游戏窗口出现"},
        "foreground_window": {"params": "process_name", "use": "把游戏窗口切到前台"},
        "bind_capture / attach_hud / detach_hud": {"params": "process_name", "use": "绑定捕获源 / 显示或关闭 HUD"},
        "check_process / is_running": {"params": "process_name", "use": "检查进程是否在运行"},
        "kill_process / close_process / close_window": {"params": "process_name, force=true, tree=true", "use": "关闭游戏"},
    },
    "examples": [
        "foreground_window",
        "find_template(path=\"asset://crop_046836\", confidence=0.85, action=\"click\", timeout_seconds=15, on_failure=\"abort\")",
        "find_text(text=\"领取\", region=\"0.55 0.7 0.45 0.3\", timeout_seconds=10, on_failure=\"skip_script\")",
        "sleep(seconds=1)",
        "press_scan_codes(scan_code=Esc)",
        "while_template(path=\"asset://crop_388259\", script_id=\"starrail_script_05\", max_iterations=10)",
    ],
    "tips": [
        "按钮上有字就用 find_text，不用裁模板；read_screen_text 能列出画面上认得出的所有文字和位置。",
        "模板要裁界面上稳定不变的部分（按钮文字、图标），别带会变的数字和背景。",
        "相似度一般在 0.9 以上才稳；最高相似度只有 0.3~0.6 说明模板和画面对不上，要重裁，不是调阈值。",
        "界面切换后先 sleep 或给 find_template 一个 timeout_seconds，别在动画中途找图。",
        "调试新脚本时 on_failure 用 abort，跑通后再按需要改成 skip_script。",
    ],
}


def step_reference() -> dict[str, object]:
    """Step expression syntax, parameters, failure strategies and examples."""

    return {**_STEP_REFERENCE, "known_kinds": sorted(_KNOWN_STEP_KINDS)}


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
        if kind in {"find_text", "if_text", "if_not_text"} and not params.get("text", "").strip():
            errors.append({"index": index, "step": step, "message": f"{kind} requires text"})
        if kind in {"find_text", "if_text", "if_not_text", "wait_ocr"} and params.get("region", "").strip():
            from gamesight.vision.ocr import parse_region

            try:
                parse_region(params["region"], (1920, 1080))
            except ValueError as error:
                errors.append({"index": index, "step": step, "message": str(error)})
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


def update_script(
    script_id: str,
    steps: list[str],
    expected_revision: str = "",
    name: str = "",
    description: str | None = None,
) -> dict[str, object]:
    """Update the ordered steps (and optionally name/description) after validating and backing up the script."""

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
            name.strip() or script.name,
            script.description if description is None else description.strip(),
            script.enabled,
            tuple(step.strip() for step in steps),
            script.scope,
        )
    )
    _audit("update_script", script_id=updated.id, backup_id=backup_id, previous_revision=current_revision)
    result = inspect_script(updated.id)
    result.update({"updated": True, "backup_id": backup_id, "validation": validation})
    return result


def create_script(
    game_id: str,
    name: str,
    steps: list[str],
    description: str = "",
    script_id: str = "",
) -> dict[str, object]:
    """Create a new enabled script for a game after validating its steps."""

    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    if not name.strip():
        raise ValueError("name is required")
    clean_id = script_id.strip()
    if clean_id and any(item.id == clean_id for item in profile_registry.scripts()):
        raise ValueError(f"Script id already exists: {clean_id}; use update_script to change it")
    validation = _validate_step_list(list(steps), game.id)
    if not validation["valid"]:
        raise ValueError(json.dumps(validation, ensure_ascii=False))
    created = profile_registry.upsert_script(
        ScriptProfile(
            clean_id,
            game.id,
            name.strip(),
            description.strip(),
            True,
            tuple(step.strip() for step in steps),
            "game",
        )
    )
    _audit("create_script", script_id=created.id, game_id=game.id)
    result = inspect_script(created.id)
    result.update({"created": True, "validation": validation})
    return result


def _find_task(task_id: str):
    profile_registry.ensure_defaults()
    key = task_id.strip()
    task = next((item for item in profile_registry.tasks() if item.id == key), None)
    if task is None:
        raise ValueError(f"Unknown task id: {key}")
    return task


def update_task(
    task_id: str,
    script_ids: list[str],
    disabled_ids: list[str] | None = None,
    name: str = "",
    description: str | None = None,
) -> dict[str, object]:
    """Replace the ordered script list of a task (scripts must exist); backs up the old task first.

    disabled_ids keeps a script in the pipeline but skips it when the task runs.
    """

    from gamesight.profiles import TaskProfile

    task = _find_task(task_id)
    known = {item.id for item in profile_registry.scripts()}
    clean = [str(item).strip() for item in script_ids if str(item).strip()]
    if not clean:
        raise ValueError("script_ids cannot be empty")
    disabled = {str(item).strip() for item in disabled_ids or []}
    missing = [item for item in clean if item not in known]
    if missing:
        raise ValueError(f"Unknown script ids: {', '.join(missing)}")
    backup_dir = profile_registry.paths.workspace_dir / ".archive" / "agent" / "tasks" / safe_id(task.id, "task")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_id = f"{stamp}-before-update.json"
    write_json(backup_dir / backup_id, {"schema_version": 2, **task.json()})
    updated = profile_registry.upsert_task(
        TaskProfile(
            task.id,
            task.game_id,
            name.strip() or task.name,
            task.description if description is None else description.strip(),
            task.enabled,
            tuple({"script_id": item, "enabled": item not in disabled} for item in clean),
            task.steps,
            task.scope,
        )
    )
    _audit("update_task", task_id=updated.id, backup_id=backup_id)
    return {"task": updated.json(), "updated": True, "backup_id": backup_id}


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


_LOG_MESSAGE_CHARS = 600
_LOG_DETAIL_CHARS = 800


def _compact_log_entry(entry: dict[str, object]) -> dict[str, object]:
    """Drop inline screenshots and cap long text so one log page stays small for the agent."""

    compact = dict(entry)
    message = str(compact.get("message", ""))
    if len(message) > _LOG_MESSAGE_CHARS:
        compact["message"] = message[:_LOG_MESSAGE_CHARS] + "…"
    detail = compact.get("detail")
    if isinstance(detail, dict):
        cleaned: dict[str, object] = {}
        for key, value in detail.items():
            if isinstance(value, str) and (value.startswith("data:image") or len(value) > _LOG_DETAIL_CHARS):
                cleaned[key] = "[截图已省略，用 get_run_result 看]" if value.startswith("data:image") else value[:_LOG_DETAIL_CHARS] + "…"
            else:
                cleaned[key] = value
        compact["detail"] = cleaned
    return compact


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

    bounded_limit = max(1, min(int(limit), 300))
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
        logs = [_compact_log_entry(entry) for entry in logs if isinstance(entry, dict)]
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
    entries = [_compact_log_entry(entry) for entry in entries if _log_entry_matches(entry, keyword)]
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

    from gamesight.storage import template_metadata

    parent_meta = template_metadata(source)
    parent_rect = parent_meta.get("source_rect")
    with PILImage.open(source) as image:
        right, bottom = x + width, y + height
        if right > image.width or bottom > image.height:
            raise ValueError(f"Crop rectangle exceeds image bounds {image.width}x{image.height}")
        cropped = image.crop((x, y, right, bottom)).convert("RGBA")
        buffer = BytesIO()
        cropped.save(buffer, format="PNG")
    record = register_asset(
        profile_registry.paths,
        game.id,
        output_name,
        buffer.getvalue(),
        # A crop of a crop keeps the frame size it was originally cut at.
        source_size=parent_meta.get("source_size"),
        source_rect=(parent_rect[0] + x, parent_rect[1] + y, width, height) if parent_rect else None,
    )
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
    """Crop the current full-resolution game frame and register it as a new template asset."""

    if width <= 0 or height <= 0 or x < 0 or y < 0:
        raise ValueError("Crop coordinates and dimensions must be positive")
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    import cv2
    from gamesight.storage import register_asset

    _status, frame = _current_frame()
    frame_h, frame_w = frame.shape[:2]
    right, bottom = x + width, y + height
    if right > frame_w or bottom > frame_h:
        raise ValueError(f"Crop rectangle exceeds frame bounds {frame_w}x{frame_h}")
    success, encoded = cv2.imencode(".png", frame[y:bottom, x:right])
    if not success:
        raise RuntimeError("Unable to encode the cropped template")
    record = register_asset(
        profile_registry.paths,
        game.id,
        output_name,
        encoded.tobytes(),
        source_size=(frame_w, frame_h),
        source_rect=(x, y, width, height),
    )
    _audit(
        "capture_crop_asset",
        game_id=game.id,
        output=record["id"],
        rectangle={"x": x, "y": y, "width": width, "height": height},
    )
    from gamesight.vision.template import template_quality_warning

    warning = template_quality_warning(frame[y:bottom, x:right])
    return {
        "asset": {**record, "path": f"asset://{record['id']}"},
        "frame_size": {"width": frame_w, "height": frame_h},
        **({"template_warning": warning} if warning else {}),
        "next": "用 test_template 验证这个素材在当前画面能匹配，再写进脚本。",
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
    result: dict[str, object] = {"selected": source.json(), "capture_bound": True}
    from gamesight.windowing import hold_game_window

    held = hold_game_window(game, source.hwnd)
    if held:
        result["window_size_lock"] = held
    return result


_SNAPSHOT_MAX_SIDE = 1600


def _current_frame():
    """Full-resolution BGR frame of the selected capture source (same pixels find_template sees)."""

    status = get_capture_status()
    if not status.get("selected"):
        raise RuntimeError(
            "还没绑定游戏窗口：游戏开着就 auto_bind_capture(game_id=...)，没开就 launch_game(game_id=...) 启动并绑定。"
        )
    import cv2
    import numpy as np

    if _capture_backend() == "web":
        # /api/capture/preview 是缩到 640x360 的预览，坐标和模板尺寸都对不上；这里要原尺寸帧
        try:
            raw = _web_bytes("/api/capture/frame", timeout=8.0)
        except RuntimeError as error:
            if "(503)" in str(error) or "(504)" in str(error) or "(422)" in str(error):
                raise RuntimeError(
                    "截不到绑定的游戏窗口：游戏可能没开、最小化了或窗口已经换了。"
                    "先确认游戏开着且没最小化，再用 auto_bind_capture(game_id=...) 重新绑定；"
                    f"游戏没开就用 launch_game(game_id=...) 启动。原始错误：{error}"
                ) from error
            raise
        frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise RuntimeError("Unable to decode the captured frame")
    else:
        frame = capture_manager.latest_frame()
        if frame is None:
            raise RuntimeError("Unable to capture the selected source")
        if frame.ndim == 3 and frame.shape[2] == 4:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    return status, frame


def _draw_grid(image, *, origin_x: int, origin_y: int, scale: float):
    """Coordinate grid labelled in original frame pixels, so crop rectangles can be read off the picture."""

    import cv2

    height, width = image.shape[:2]
    span = max(width, height) / scale
    step = 50 if span <= 800 else 100 if span <= 2000 else 200
    first_x = ((origin_x + step - 1) // step) * step
    first_y = ((origin_y + step - 1) // step) * step
    for value in range(first_x, origin_x + int(width / scale) + 1, step):
        x = int(round((value - origin_x) * scale))
        cv2.line(image, (x, 0), (x, height - 1), (0, 255, 255), 1)
        cv2.putText(image, str(value), (x + 2, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 0), 3)
        cv2.putText(image, str(value), (x + 2, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 255, 255), 1)
    for value in range(first_y, origin_y + int(height / scale) + 1, step):
        y = int(round((value - origin_y) * scale))
        cv2.line(image, (0, y), (width - 1, y), (0, 255, 255), 1)
        cv2.putText(image, str(value), (2, max(12, y - 3)), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 0), 3)
        cv2.putText(image, str(value), (2, max(12, y - 3)), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 255, 255), 1)
    return image


def _view_image(frame, *, x: int = 0, y: int = 0, width: int = 0, height: int = 0, grid: bool = True):
    """Crop/zoom/annotate a frame for the agent to look at; returns (jpeg bytes, view info)."""

    import cv2

    frame_h, frame_w = frame.shape[:2]
    if width > 0 and height > 0:
        left, top = max(0, int(x)), max(0, int(y))
        right, bottom = min(frame_w, left + int(width)), min(frame_h, top + int(height))
        if right <= left or bottom <= top:
            raise ValueError(f"Region is outside the frame {frame_w}x{frame_h}")
    else:
        left, top, right, bottom = 0, 0, frame_w, frame_h
    view = frame[top:bottom, left:right].copy()
    view_h, view_w = view.shape[:2]
    # 整帧缩小到 1600 以内；局部放大到长边约 1000，方便看清小按钮
    if (left, top, right, bottom) == (0, 0, frame_w, frame_h):
        scale = min(1.0, _SNAPSHOT_MAX_SIDE / max(view_w, view_h))
    else:
        scale = min(4.0, max(1.0, 1000 / max(view_w, view_h)))
    if scale != 1.0:
        interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
        view = cv2.resize(view, (max(1, round(view_w * scale)), max(1, round(view_h * scale))), interpolation=interpolation)
    if grid:
        view = _draw_grid(view, origin_x=left, origin_y=top, scale=scale)
    success, encoded = cv2.imencode(".jpg", view, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    if not success:
        raise RuntimeError("Unable to encode the snapshot")
    info = {
        "frame_size": {"width": frame_w, "height": frame_h},
        "region": {"x": left, "y": top, "width": right - left, "height": bottom - top},
        "display_scale": round(scale, 4),
        "grid": grid,
        "coordinates": "网格上的数字是原始帧像素坐标；capture_crop_asset / click 直接用这些坐标，不用按显示缩放换算。",
    }
    return encoded.tobytes(), info


_LAUNCH_HTTP_EXTRA_SECONDS = 20.0
_LAUNCH_BIND_WAIT_SECONDS = 30.0


def _running_window(process_name: str) -> dict[str, object] | None:
    if not process_name:
        return None
    key = process_name.strip().lower()
    for source in list_capture_sources().get("sources") or []:
        if isinstance(source, dict) and str(source.get("process_name") or "").lower() == key:
            return source
    return None


def launch_game(game_id: str, wait_seconds: float = _LAUNCH_BIND_WAIT_SECONDS) -> dict[str, object]:
    """Start a game from its profile (or reuse the running one) and bind its window as capture source."""

    game = _game_for_id(game_id)
    if game is None:
        known = ", ".join(item.id for item in profile_registry.games()) or "(none)"
        raise ValueError(f"Unknown game id: {game_id}; games: {known}")
    wait = max(0.0, min(float(wait_seconds), _MAX_WAIT_SECONDS))
    if _running_window(game.process_name) is not None:
        bound = auto_bind_capture(game.id, game.process_name, "", min(wait, 10.0))
        return {"game_id": game.id, "already_running": True, "launched": False, **bound}
    if not game.launch_path:
        raise ValueError(
            f"游戏「{game.name}」没有配置启动程序路径，请用户在 GameSight WebUI 的游戏设置里填一下 EXE 路径。"
        )
    if _capture_backend() == "web":
        launched = _web_json(
            "POST",
            f"/api/games/{quote(game.id, safe='')}/launch",
            timeout=float(game.launch_wait_seconds) + _LAUNCH_HTTP_EXTRA_SECONDS,
        )
    else:
        from gamesight.core.script_runner import launch_executable

        pid = launch_executable(game.launch_path, args=game.launch_args, cwd=game.launch_cwd, auto_elevate=True)
        launched = {"started": True, "pid": pid or 0, "capture_bound": False}
    _audit("launch_game", game_id=game.id, pid=launched.get("pid"))
    result: dict[str, object] = {"game_id": game.id, "already_running": False, "launched": True, **launched}
    if not launched.get("capture_bound") and wait > 0:
        # 大游戏窗口出来得慢，WebUI 只等档案里的几秒；这里接着等
        try:
            result.update(auto_bind_capture(game.id, game.process_name, "", wait))
        except Exception as error:
            result["capture_error"] = str(error)
            result["next"] = "游戏已经在启动，窗口还没出来；过一会儿再调 auto_bind_capture(game_id=...) 绑定。"
    return result


def capture_snapshot(
    x: int = 0,
    y: int = 0,
    width: int = 0,
    height: int = 0,
    grid: bool = True,
) -> dict[str, object]:
    """Capture the selected application frame and persist it as an MCP artifact.

    The full-resolution frame is saved (for cropping templates); ``view_jpeg``
    is what the agent looks at: whole frame or a zoomed region, with a grid.
    """

    import base64
    import cv2

    status, frame = _current_frame()
    success, encoded_png = cv2.imencode(".png", frame)
    if not success:
        raise RuntimeError("Unable to encode the selected source frame")
    view_bytes, info = _view_image(frame, x=x, y=y, width=width, height=height, grid=grid)
    snapshot_id = f"capture-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
    data_uri = "data:image/png;base64," + base64.b64encode(encoded_png.tobytes()).decode("ascii")
    saved = mcp_artifacts.save_run_artifacts(snapshot_id, result={"selected": status["selected"]}, log_lines=[], screenshot_data_uri=data_uri)
    file_name = saved["files"].get("screenshot")
    if not file_name:
        raise RuntimeError("Unable to save the selected source frame")
    return {
        "selected": status["selected"],
        **info,
        "screenshot_url": f"{mcp_artifacts.artifact_base_url()}/artifacts/{snapshot_id}/{file_name}",
        "image_path": str(Path(saved["directory"]) / file_name),
        "view_jpeg": view_bytes,
    }


def _template_resolution_facts(path: Path) -> dict[str, object]:
    from gamesight.storage import template_metadata

    meta = template_metadata(path)
    facts: dict[str, object] = {}
    try:
        import cv2
        from gamesight.vision.template import template_quality_warning

        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        warning = template_quality_warning(image) if image is not None else None
        if warning:
            facts["template_warning"] = warning
    except Exception:
        pass
    if meta.get("source_size"):
        facts["cut_at"] = "{}x{}".format(*meta["source_size"])
    if meta.get("reference_resolution"):
        facts["game_reference_resolution"] = "{}x{}".format(*meta["reference_resolution"])
    return facts


def check_template(
    game_id: str,
    asset_ref: str,
    confidence: float = 0.85,
    anchor: str = "center",
    offset_x: int = 0,
    offset_y: int = 0,
    scale: str = "auto",
) -> dict[str, object]:
    """Match one template against the current frame without clicking anything."""

    import cv2
    from gamesight.vision.template import TemplateMatcher, annotate_match_on_image
    from gamesight.core.script_runner import _calculate_anchor_point

    _game, path = _resolve_asset(game_id, asset_ref)
    status, frame = _current_frame()
    found = TemplateMatcher().locate_best(frame, path, threshold=float(confidence), scale_mode=scale)
    matched, score, box = found.matched, found.score, found.box
    target_point = _calculate_anchor_point(box, anchor, int(offset_x), int(offset_y)) if box else None
    annotated = annotate_match_on_image(frame, box, score, target_point=target_point, matched=matched)
    if box is not None:
        pad = max(box.width, box.height, 120)
        view_bytes, info = _view_image(
            annotated,
            x=box.x - pad,
            y=box.y - pad,
            width=box.width + pad * 2,
            height=box.height + pad * 2,
            grid=True,
        )
        overview_bytes, _ = _view_image(annotated, grid=False)
    else:
        view_bytes, info = _view_image(annotated, grid=True)
        overview_bytes = b""
    if score >= confidence:
        verdict = "能匹配：脚本里用这个阈值可以找到。"
    elif score >= confidence - 0.1:
        verdict = "差一点：画面对的话可以略降阈值，或重裁更紧的模板。"
    else:
        verdict = "对不上：要么当前画面不是这个界面，要么模板过时，需要重裁。"
    return {
        "asset_ref": asset_ref,
        "matched": matched,
        "score": round(score, 4),
        "threshold": confidence,
        "verdict": verdict,
        "scale": found.scale,
        "scale_method": found.method,
        "frame_size": {"width": int(frame.shape[1]), "height": int(frame.shape[0])},
        **_template_resolution_facts(path),
        "best_rect": {"x": box.x, "y": box.y, "width": box.width, "height": box.height} if box else None,
        "target_point": {"x": target_point[0], "y": target_point[1]} if target_point else None,
        "selected": status.get("selected"),
        **info,
        "view_jpeg": view_bytes,
        "overview_jpeg": overview_bytes,
    }


def read_screen_text(
    game_id: str = "",
    text: str = "",
    region: str = "",
    lang: str = "",
    match: str = "contains",
) -> dict[str, object]:
    """OCR the current frame: every text line with its box, or whether ``text`` is there."""

    import cv2
    from gamesight.vision.ocr import find_in_lines, parse_region, text_reader
    from gamesight.vision.template import annotate_match_on_image

    game = _game_for_id(game_id) if game_id else None
    use_lang = lang.strip() or str(getattr(game, "ocr_lang", "") or "")
    status, frame = _current_frame()
    height, width = frame.shape[:2]
    area = parse_region(region, (width, height))
    started = time.monotonic()
    lines = text_reader.read(frame, region=area, lang=use_lang)
    elapsed_ms = round((time.monotonic() - started) * 1000)
    hits = find_in_lines(lines, text, match=match, min_score=0.0) if text.strip() else []
    annotated = frame.copy()
    if area is not None:
        cv2.rectangle(annotated, (area.x, area.y), (area.x + area.width, area.y + area.height), (255, 160, 0), 2)
    for line in lines:
        cv2.rectangle(annotated, (line.box.x, line.box.y), (line.box.x + line.box.width, line.box.y + line.box.height), (0, 200, 255), 1)
    for hit in hits:
        annotated = annotate_match_on_image(annotated, hit.box, hit.line.score, target_point=hit.center, matched=True)
    view_bytes, info = _view_image(annotated, grid=True)
    result: dict[str, object] = {
        "frame_size": {"width": width, "height": height},
        "region": {"x": area.x, "y": area.y, "width": area.width, "height": area.height} if area else None,
        "lang": use_lang or "auto",
        "elapsed_ms": elapsed_ms,
        "lines": [line.json() for line in lines],
        "selected": status.get("selected"),
        **info,
        "view_jpeg": view_bytes,
    }
    if text.strip():
        result["query"] = text
        result["found"] = bool(hits)
        result["hits"] = [
            {
                "line": hit.line.text,
                "score": round(hit.line.score, 3),
                "box": {"x": hit.box.x, "y": hit.box.y, "width": hit.box.width, "height": hit.box.height},
                "click_point": {"x": hit.center[0], "y": hit.center[1]},
            }
            for hit in hits
        ]
    return result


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
        {
            "id": item.id,
            "name": item.name,
            "process_name": item.process_name,
            "can_launch": bool(getattr(item, "launch_path", "")),
            "reference_resolution": getattr(item, "reference_resolution", "") or None,
            "window_size_lock": getattr(item, "window_size", "") or None,
            "ocr_lang": getattr(item, "ocr_lang", "") or "auto",
        }
        for item in profile_registry.games()
    ]
    return {
        "version": __version__,
        "workspace": str(profile_registry.paths.workspace_dir),
        "note": (
            "start_run 只接受 scripts[]/tasks[] 中出现的 id；game_id 仅表示脚本绑定的游戏，不能作为 start_run 的目标。"
            "游戏没开时用 launch_game(game_id) 启动。"
        ),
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
    Waits up to wait_seconds (capped at 40, below the client's request timeout) for completion.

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

    deadline = time.monotonic() + max(0.0, min(_MAX_WAIT_SECONDS, float(wait_seconds)))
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


_MAX_ISSUES = 20
_REPORT_TAIL_LINES = 15


def _skips_from_logs(records: list[tuple[str, str]]) -> list[dict[str, object]]:
    """Older WebUI builds don't report script outcomes; recover skipped scripts from the log text."""

    skipped = []
    for _level, message in records:
        match = re.search(r"脚本「(.+?)」在步骤 \[(\d+)\] 触发失败策略【跳过本脚本】: (.*)", message)
        if match:
            skipped.append(
                {"name": match.group(1), "outcome": "skipped", "step_index": int(match.group(2)), "reason": match.group(3)}
            )
    return skipped


def _run_outcome(status: ExecutionStatus, scripts: list[dict[str, object]]) -> tuple[str, str]:
    if status.status == "stopped":
        return "cancelled", "运行被手动停止。"
    if status.status != "completed":
        return "failed", f"运行中断：{status.error_message or '未知错误'}"
    skipped = [item for item in scripts if item.get("outcome") == "skipped"]
    if skipped:
        names = "、".join(str(item.get("name") or item.get("script_id")) for item in skipped)
        return "partial", f"跑完了，但 {len(skipped)} 个脚本中途跳过没做成：{names}。不能说全部完成。"
    return "succeeded", "全部脚本都执行到了最后一步。"


def _build_terminal_result(run_id: str, meta: dict[str, object], status: ExecutionStatus) -> dict[str, object]:
    if meta.get("backend") == "web":
        query = urlencode({"since_id": int(meta.get("log_since_id", 0)), "limit": 0})
        response = _web_json("GET", f"/api/logs?{query}")
        entries = response.get("logs") if isinstance(response.get("logs"), list) else []
        records = [
            (str(entry.get("level", "")).upper(), str(entry.get("message", "")))
            for entry in entries
            if isinstance(entry, dict)
        ]
        lines = [
            f"[{entry.get('timestamp', '')}] [{str(entry.get('level', '')).upper()}] "
            f"[{entry.get('category', '')}] {entry.get('message', '')}"
            for entry in entries
            if isinstance(entry, dict)
        ]
    else:
        entries = log_service.list(since_id=int(meta.get("log_since_id", 0)), limit=0)
        records = [(str(entry.level).upper(), str(entry.message)) for entry in entries]
        lines = [f"[{entry.timestamp}] [{str(entry.level).upper()}] [{entry.category}] {entry.message}" for entry in entries]
    scripts = [dict(item) for item in (getattr(status, "script_outcomes", None) or []) if isinstance(item, dict)]
    if not scripts:
        scripts = _skips_from_logs(records)
    outcome, summary = _run_outcome(status, scripts)
    issues = [
        message[:_LOG_MESSAGE_CHARS]
        for level, message in records
        if level in {"WARN", "WARNING", "ERROR"} and message
    ][:_MAX_ISSUES]
    snapshot: str | None = None
    try:
        snapshot = status.error_screenshot or (
            None if meta.get("backend") == "web" else _capture_error_snapshot(capture_manager)
        )
    except Exception:
        snapshot = None
    payload: dict[str, object] = {
        "state": status.status,
        "outcome": outcome,
        "summary": summary,
        "success": outcome == "succeeded",
        "scripts": scripts,
        "issues": issues,
        "report_tail": [line[:_LOG_MESSAGE_CHARS] for line in lines[-_REPORT_TAIL_LINES:]],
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
        if "screenshot" in files:
            payload["screenshot_path"] = str(Path(saved["directory"]) / files["screenshot"])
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
# 每个工具都写 description：调用方（agent）只看得到这段说明和参数表。


def _json_text(payload: object) -> TextContent:
    return TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _jpeg_content(data: bytes) -> object:
    return Image(data=data, format="jpeg").to_image_content()


@mcp.tool(
    name="list_runnables",
    description="列出所有游戏、脚本和任务（id、名称、步骤数、是否启用）。start_run / inspect_script 等用的 id 都从这里拿。",
)
async def _mcp_list_runnables() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_runnables)


@mcp.tool(
    name="step_reference",
    description="脚本步骤的写法说明：每种步骤的参数、失败策略 on_failure、示例和写模板的经验。写或改脚本前先看一次。",
)
async def _mcp_step_reference() -> dict[str, object]:
    return step_reference()


@mcp.tool(
    name="inspect_script",
    description="读取一个脚本的全部步骤、当前 revision（update_script 时作为 expected_revision）和可回滚的备份。",
)
async def _mcp_inspect_script(script_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: inspect_script(script_id))


@mcp.tool(
    name="validate_script",
    description="校验脚本步骤（不执行）：传 script_id 校验已存的，或传 steps + game_id 校验草稿。报告未知步骤、缺参数、素材不存在、子脚本不存在。",
)
async def _mcp_validate_script(
    script_id: str = "",
    steps: list[str] | None = None,
    game_id: str = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: validate_script(script_id, steps, game_id))


@mcp.tool(
    name="update_script",
    description=(
        "用新的步骤列表整体替换一个脚本的步骤（可同时改 name / description）。先校验，校验不过不写；"
        "写之前自动备份，可用 rollback_script 回滚。expected_revision 填 inspect_script 拿到的 revision 防止覆盖别人的改动。"
    ),
)
async def _mcp_update_script(
    script_id: str,
    steps: list[str],
    expected_revision: str = "",
    name: str = "",
    description: str | None = None,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: update_script(script_id, steps, expected_revision, name, description)
    )


@mcp.tool(
    name="create_script",
    description="为某个游戏新建一个脚本（校验通过才创建，默认启用）。script_id 可不填自动生成。新建后可用 update_task 加进任务。",
)
async def _mcp_create_script(
    game_id: str,
    name: str,
    steps: list[str],
    description: str = "",
    script_id: str = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: create_script(game_id, name, steps, description, script_id))


@mcp.tool(
    name="update_task",
    description=(
        "整体替换一个任务按顺序执行的脚本列表（script_ids 依次执行；disabled_ids 里的保留但跳过）。"
        "改之前自动备份到工作区 .archive/agent/tasks/。"
    ),
)
async def _mcp_update_task(
    task_id: str,
    script_ids: list[str],
    disabled_ids: list[str] | None = None,
    name: str = "",
    description: str | None = None,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: update_task(task_id, script_ids, disabled_ids, name, description))


@mcp.tool(name="list_script_revisions", description="列出脚本当前 revision 和 agent 改动前留下的备份（backup_id）。")
async def _mcp_list_script_revisions(script_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_script_revisions(script_id))


@mcp.tool(name="rollback_script", description="把脚本恢复到某个备份（backup_id 来自 inspect_script / list_script_revisions）。")
async def _mcp_rollback_script(script_id: str, backup_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: rollback_script(script_id, backup_id))


@mcp.tool(
    name="get_logs",
    description=(
        "查 GameSight 结构化日志。level=WARN 或 ERROR 只看问题；keyword 过滤（如素材名、脚本名）；since_id 增量翻页；"
        "date=YYYY-MM-DD 查历史。找图失败的日志里有最高相似度和阈值。"
    ),
)
async def _mcp_get_logs(
    date: str = "",
    since_id: int = 0,
    limit: int = 50,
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


@mcp.tool(name="list_log_archives", description="列出有历史日志的日期，给 get_logs(date=...) 用。")
async def _mcp_list_log_archives() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_log_archives)


@mcp.tool(name="list_assets", description="列出某个游戏的全部模板素材（asset://id、文件名、尺寸），脚本里用 path=\"asset://id\" 引用。")
async def _mcp_list_assets(game_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_assets(game_id))


@mcp.tool(name="get_asset_image", description="看一张模板素材的图片（返回图片内容）和尺寸。")
async def _mcp_get_asset_image(game_id: str, asset_ref: str) -> CallToolResult:
    metadata, path = await anyio.to_thread.run_sync(lambda: get_asset_image(game_id, asset_ref))
    return CallToolResult(content=[_json_text(metadata), Image(path=path).to_image_content()])


@mcp.tool(name="crop_asset", description="从已有模板图里再裁一块，注册成新素材（坐标是那张模板图内的像素）。")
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


@mcp.tool(
    name="capture_crop_asset",
    description=(
        "从当前游戏画面（原始分辨率，和脚本找图用的同一帧）裁一块注册成新模板素材。"
        "坐标照抄 capture_snapshot 网格上的数字。裁完用 test_template 验证。"
    ),
)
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


@mcp.tool(
    name="test_template",
    description=(
        "用当前游戏画面测试一个模板能不能匹配（只识别，不点击）：返回相似度、命中位置、结论，"
        "以及标出命中框的局部放大图和整帧图。改阈值或换模板之后先用它验证。"
        "scale 是找到时用的缩放（窗口分辨率和裁模板时不同会自动缩放），cut_at 是模板裁剪时的画面分辨率。"
    ),
)
async def _mcp_test_template(
    game_id: str,
    asset_ref: str,
    confidence: float = 0.85,
    anchor: str = "center",
    offset_x: int = 0,
    offset_y: int = 0,
    scale: str = "auto",
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(
        lambda: check_template(game_id, asset_ref, confidence, anchor, offset_x, offset_y, scale)
    )
    view = result.pop("view_jpeg", b"")
    overview = result.pop("overview_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if view:
        content.append(_jpeg_content(view))
    if overview:
        content.append(_jpeg_content(overview))
    return CallToolResult(content=content)


@mcp.tool(
    name="read_screen_text",
    description=(
        "用 OCR 读当前游戏画面上的文字（只识别，不点击）：返回每行文字、置信度和位置，附标注图。"
        "传 text 就顺带告诉你能不能找到、find_text 会点在哪。region 是画面比例「x y 宽 高」（0~1，空格分隔），"
        "只看一块更快。写 find_text 步骤前先用它确认认得出这个字。"
    ),
)
async def _mcp_read_screen_text(
    game_id: str = "",
    text: str = "",
    region: str = "",
    lang: str = "",
    match: str = "contains",
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(lambda: read_screen_text(game_id, text, region, lang, match))
    view = result.pop("view_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if view:
        content.append(_jpeg_content(view))
    return CallToolResult(content=content)


@mcp.tool(
    name="launch_game",
    description=(
        "在游戏所在的电脑上启动游戏（用游戏档案里配置的程序路径），并等窗口出来后绑定为捕获源；"
        "游戏已经开着就直接绑定。game_id 来自 list_runnables 的 games[]。截图、找图、跑脚本前游戏没开就先调它。"
    ),
)
async def _mcp_launch_game(game_id: str, wait_seconds: float = _LAUNCH_BIND_WAIT_SECONDS) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: launch_game(game_id, wait_seconds))


@mcp.tool(name="list_capture_sources", description="列出显示器和可见窗口（捕获源）。一般不用，auto_bind_capture 会按游戏自动找窗口。")
async def _mcp_list_capture_sources() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_capture_sources)


@mcp.tool(name="get_capture_status", description="当前绑定的捕获窗口（selected 为空表示还没绑）和帧率。")
async def _mcp_get_capture_status() -> dict[str, object]:
    return await anyio.to_thread.run_sync(get_capture_status)


@mcp.tool(
    name="auto_bind_capture",
    description="按游戏（game_id）或进程名 / 窗口标题等待并绑定游戏窗口为捕获源。截图、找图前必须先绑上。",
)
async def _mcp_auto_bind_capture(
    game_id: str = "",
    process_name: str = "",
    window_title: str = "",
    wait_seconds: float = 8.0,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: auto_bind_capture(game_id, process_name, window_title, wait_seconds)
    )


@mcp.tool(
    name="capture_snapshot",
    description=(
        "截当前游戏画面给你看（返回图片内容），画面上画着坐标网格，数字是原始帧像素。"
        "传 x / y / width / height 只看并放大这一块（看清小按钮、量裁剪坐标）；grid=false 不画网格。"
    ),
)
async def _mcp_capture_snapshot(
    x: int = 0,
    y: int = 0,
    width: int = 0,
    height: int = 0,
    grid: bool = True,
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(lambda: capture_snapshot(x, y, width, height, grid))
    result.pop("image_path", None)
    view = result.pop("view_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if view:
        content.append(_jpeg_content(view))
    return CallToolResult(content=content)


@mcp.tool(
    name="start_run",
    description=(
        "启动一个脚本或任务（target_id 必须是 list_runnables 里 scripts[] / tasks[] 的 id）。"
        "立即返回 run_id，之后按 async_continuation 用 get_run_result 轮询。修脚本时只跑改过的那个脚本验证。"
    ),
)
async def _mcp_start_run(
    target_id: Annotated[
        str,
        Field(description="Exact scripts[].id or tasks[].id returned by list_runnables (for example starrail_task_01)."),
    ],
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: start_run(target_id))


@mcp.tool(name="stop_run", description="停止正在执行的脚本或任务。")
async def _mcp_stop_run() -> dict[str, object]:
    return await anyio.to_thread.run_sync(stop_run)


@mcp.tool(
    name="get_run_result",
    description=(
        "查一次运行的进度或结果（run_id 不填为最近一次）。wait_seconds 最多 40，运行中会等到结束或超时。"
        "结束后看 outcome：succeeded=全做完，partial=有脚本跳过没做成，failed=中断，cancelled=被停；"
        "scripts[] 是每个脚本的结局和原因，issues[] 是警告/错误原文，失败现场截图作为图片附上。"
    ),
)
async def _mcp_get_run_result(run_id: str = "", wait_seconds: float = 0) -> CallToolResult:
    result = await anyio.to_thread.run_sync(lambda: get_run_result(run_id, wait_seconds))
    payload = dict(result)
    screenshot_path = str(payload.pop("screenshot_path", "") or "")
    content: list[object] = [_json_text(payload)]
    if screenshot_path and Path(screenshot_path).is_file():
        try:
            import cv2

            frame = cv2.imread(screenshot_path, cv2.IMREAD_COLOR)
            if frame is not None:
                view, _info = _view_image(frame, grid=True)
                content.append(_jpeg_content(view))
        except Exception:
            pass
    return CallToolResult(content=content)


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
