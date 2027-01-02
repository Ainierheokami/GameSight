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
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, ProxyHandler, build_opener

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from mcp.server.fastmcp.utilities.types import Image
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from gamesight.core.run_params import declared_params, launch_phase, normalize_params, placeholders, resolve_params, task_script_ids
from gamesight import __version__, mcp_artifacts, mcp_follow
from gamesight.core.assist import MAX_ACTIONS, AssistError
from gamesight.core.managed import ManagedPrograms, NotManagedError, game_process_name, remote_only
from gamesight.core.run_reports import RunOptions, brief_report, new_run_id, run_reports
from gamesight.input import combo
from gamesight.core.script_runner import (
    _process_is_running,
    check_step_programs,
    ExecutionStatus,
    _capture_error_snapshot,
    _parse_step_expression,
    _process_is_elevated,
    _resolve_scancode,
    _resolve_template_path,
)
from gamesight.profiles import ScriptProfile
from gamesight.storage import app_paths, read_json, safe_id, write_json
from gamesight.platform_windows import enable_per_monitor_dpi_awareness
from gamesight.core import view_only
from gamesight.core.callers import HEADER as CALLER_HEADER, LOCAL, META_KEY, NOBODY, Caller, CallerBook, is_remote_source
from gamesight.web.agent_access import MESSAGE as AGENT_REFUSED
from gamesight.web.app import capture_manager, log_service, profile_registry, remote_settings, script_runner

_calls = mcp_follow.CallTracker()
# 默认会悄悄丢掉不认识的参数，调用方以为生效了其实没有；改成报错。要在注册工具之前设。
ArgModelBase.model_config["extra"] = "forbid"


# 这次调用带来的身份票据；没带是 None。同时处理的几个调用各有各的，放进线程池也跟着走
_ticket: ContextVar[object | None] = ContextVar("gamesight_ticket", default=None)
_caller_book = CallerBook(remote_settings)

# 不能用这台电脑上的游戏的人能用的工具：看有什么能跑，和对着远程电脑做的。能不能看、能不能操作由 WebUI 判断
_REMOTE_TOOLS = frozenset(
    {
        "list_runnables", "step_reference", "inspect_script", "validate_script", "get_game_guide",
        "list_capture_sources", "get_capture_status", "auto_bind_capture", "capture_snapshot", "read_screen_text",
        "test_template", "detect_ui_objects", "pick_ui_object", "probe_step",
        "start_run", "stop_run", "get_run_result", "assist_act", "assist_finish",
        "list_remote_windows", "request_remote_control", "remote_control_status", "add_remote_game",
        # 下面这些改东西的，里面再按游戏判断：只能改自己从远程电脑上登记的
        "create_script", "update_script", "list_script_revisions", "rollback_script", "create_task", "update_task",
        "list_assets", "get_asset_image", "capture_crop_asset", "crop_asset", "update_game_guide",
        "list_combat_profiles", "save_combat_profile", "inspect_combat_perception", "get_stamina_status",
    }
)  # fmt: skip
# 必须说明是谁时，没说的也能用的：Foxran 的程序自己来查结果时不带票据，只给它文字状态
_POLL_TOOLS = frozenset({"get_run_result", "get_user_answer"})


def _caller() -> Caller | None:
    """这次是谁在用；没带票据、又不要求说明时返回 None。每次都按现在的权限，5 秒内不重复问。"""
    ticket = _ticket.get()
    if ticket is not None and _caller_book.ready():
        return _caller_book.resolve(ticket)
    return NOBODY if _caller_book.required() else None


def _only_remote() -> bool:
    """这台电脑上的游戏不给他用。"""
    caller = _caller()
    return caller is not None and not caller.local


def _may_read(source: str) -> bool:
    """能不能看对着这台电脑的画面和运行细节。不要求说明是谁时，没说的只能看本机的。"""
    caller = _caller()
    return source == LOCAL if caller is None else caller.may_watch(source)


def _may_edit(game: object) -> bool:
    caller = _caller()
    return caller is None or caller.may_edit(game)


def _require_edit(game: object) -> None:
    """改脚本、素材和知识卡之前。不能用这台电脑的人，改不了会在这台电脑上跑的。"""
    if not _may_edit(game):
        problem = _caller().problem
        name = getattr(game, "name", "") or "通用的"
        raise PermissionError(problem or f"「{name}」不能改：你只能改自己用 add_remote_game 从远程电脑上登记的游戏，现成的脚本可以直接跑。")


def _check_tool(name: str) -> None:
    caller = _caller()
    if caller is NOBODY and name not in _POLL_TOOLS:
        raise PermissionError(NOBODY.problem)
    if caller is not None and caller is not NOBODY and not caller.local and name not in _REMOTE_TOOLS:
        raise PermissionError(caller.why_not(LOCAL))


class _TrackedMCP(FastMCP):
    """记下正在处理的调用，换版本退出时不打断它们；顺便取出这次是替谁调用的。"""

    async def call_tool(self, name, arguments):
        with _calls:
            token = _ticket.set(self._given_ticket())
            try:
                await anyio.to_thread.run_sync(_check_tool, name)
                return await super().call_tool(name, arguments)
            finally:
                _ticket.reset(token)

    def _given_ticket(self) -> object | None:
        try:
            meta = self.get_context().request_context.meta
        except (LookupError, ValueError):  # 不是从协议里来的，测试里直接调用
            return None
        return (getattr(meta, "model_extra", None) or {}).get(META_KEY)


mcp = _TrackedMCP(
    "GameSight",
    instructions=(
        "GameSight 是游戏画面识别 + 键鼠自动化。脚本（script）是一串步骤表达式，任务（task）按顺序跑多个脚本。"
        "没另外选电脑时，启动游戏、跑脚本、截图动的都是 GameSight 所在的这台服务器，不是用户手边的、也不是正在远程协助的电脑；"
        "现在对着哪台看 list_runnables 和 start_run 返回的 runs_on。"
        "这台服务器上的游戏没开就用 launch_game(game_id) 启动（会自动绑定窗口），不需要也不要去自己的命令行环境里找 exe。\n"
        "跑现成的：list_runnables 拿 id → 先看 get_game_guide(game_id) 了解该游戏的快捷键与已知经验 → "
        "start_run(target_id) → 按 async_continuation 轮询 get_run_result，terminal=true 就停。"
        "结论看 outcome：succeeded 才是全部做完；partial 表示有脚本中途跳过（没做成）；failed 表示中断。"
        "report 是这次运行的真实数据（用时、消耗体力、脚本记下的数字、等待、求助），汇报只用它有的数，没有的不要编；以前的运行用 list_runs 查。\n"
        "state=needs_help 表示脚本停在原地等你帮忙：看截图和 assist，用 assist_act 点几下把画面弄好（只有这时候能直接操作），"
        "再用 assist_finish 让它重试或往下走，然后接着轮询到结束。付费、抽卡、分解丢弃、账号设置的界面一律不点，交给用户。\n"
        "帮别人玩他自己电脑上的游戏：request_remote_control(game_id) 申请操作，等他在自己电脑上点同意 → 再 start_run。"
        "他的游戏没开就用远程协助的工具在他电脑上打开，launch_game 只会开这台服务器上的。"
        "要的游戏 GameSight 里还没有，就用 add_remote_game 把他那边开着的窗口登记成游戏，再申请操作、截图、probe_step 试、create_script 写脚本，不用让他去网页上加。"
        "这三个 remote 工具只为跑游戏脚本用，电脑要已经连上远程协助；发起协助、看普通窗口、替他点鼠标打字不归这里。\n"
        "scripts[] 里若有 skipped_steps，说明内部有动作没命中被跳过，要核查是否真做成。\n"
        "试错与写脚本的黄金循环（不要建一堆 tmp 临时脚本试点击！）：\n"
        "1. get_run_result / get_logs(level=WARN) 查失败步骤与画面认出的文字；\n"
        "2. get_game_guide(game_id) 看已有快捷键和区域经验；capture_snapshot 看当前画面；\n"
        "3. 想试按按键或点一下会怎样：直接用 probe_step(step=..., game_id=...) 做无盘单步试跑，"
        "它会直接返回动作前后的画面变化率、新出现/消失的文字和最新截图；\n"
        "4. 写脚本优先用闭环原语减少脆弱延时：\n"
        "   - 按钮有字优先 find_text（配 region 更快更稳）；图标+文字互补用 find_any；\n"
        "   - 怕吞键、动画延迟或怕开关按反，用 retry_until(text/path/scan_code, until_text=..., until_gone=...)；\n"
        "   - 模板过时才 capture_crop_asset 重裁并用 test_template 验证；\n"
        "5. validate_script 校验通过再 update_script / create_script，调试通的新规律写回 update_game_guide。\n"
        "遇到需要用户拍板的事项（例如想刷哪类材料、是否消耗药剂/储备体力、或界面遇到需人工接管的验证），"
        "直接调用 ask_user 在 GameSight WebUI 弹出带选项的交互卡片询问用户，并按 async_continuation 用 get_user_answer 拿到回答后再继续。"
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


def _web_connection_error(method: str, path: str, error: BaseException, timeout: float) -> RuntimeError:
    if _is_timeout(error):
        # 服务连上了只是还没处理完：不重试（POST 重发会重复执行），也不要说成没开 WebUI
        return RuntimeError(
            f"GameSight WebUI 处理 {method} {path} 超过 {timeout:.0f} 秒还没返回；"
            "服务在运行，可能还在等待游戏窗口或执行中，可以稍后用 get_capture_status 或 get_run_result 查看结果。"
        )
    reason = getattr(error, "reason", None) or error
    return RuntimeError(
        f"无法连接本地 GameSight WebUI 服务 ({_WEB_API_BASE}{path})：{reason}。"
        "请确认 WebUI 服务已启动（如需控制管理员权限游戏，可用 start_webui.bat 启动）。"
    )


def _caller_headers() -> dict[str, str]:
    """把票据转给 WebUI，由它按这个人的权限放行。写得不对的也要带上，不能当成没带。"""
    ticket = _ticket.get()
    if ticket is None:
        return {}
    good = isinstance(ticket, str) and ticket.isascii() and ticket.isprintable()
    return {CALLER_HEADER: ticket if good else "?"}


def _web_json(
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    *,
    timeout: float = _WEB_TIMEOUT_SECONDS,
) -> dict[str, object]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    headers.update(_caller_headers())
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
                raise _web_connection_error(method, path, error, timeout) from error
            last_error = error
            if attempt == 0:
                time.sleep(0.05)
                continue
            raise _web_connection_error(method, path, last_error, timeout) from last_error
    assert last_error is not None
    raise _web_connection_error(method, path, last_error, timeout)


def _web_bytes(path: str, *, timeout: float = _WEB_TIMEOUT_SECONDS) -> bytes:
    request = Request(f"{_WEB_API_BASE}{path}", headers={**_caller_headers(), "Connection": "close"})
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with _LOCAL_WEB_OPENER.open(request, timeout=timeout) as response:
                return response.read()
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GameSight WebUI 请求失败 ({error.code}): {detail}") from error
        except (URLError, TimeoutError, OSError) as error:
            if _is_timeout(error):
                raise _web_connection_error("GET", path, error, timeout) from error
            last_error = error
            if attempt == 0:
                time.sleep(0.05)
                continue
            raise _web_connection_error("GET", path, last_error, timeout) from last_error
    assert last_error is not None
    raise _web_connection_error("GET", path, last_error, timeout)


# 上一次查到的状态是不是去掉了细节的（来的人看不了那台电脑）
_limited: ContextVar[bool] = ContextVar("gamesight_limited_status", default=False)


def _web_status(*, require_elevated: bool = False, raise_on_error: bool = False) -> ExecutionStatus | None:
    try:
        response = _web_json("GET", "/api/execution/status")
    except (RuntimeError, Exception):
        if raise_on_error or require_elevated:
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
    status = ExecutionStatus(**{key: value for key, value in raw_status.items() if key in fields})
    _limited.set(response.get("limited") is True)
    return status


def _preferred_backend() -> str:
    """Select execution backend.

    When running under a standalone MCP server process:
    - If WebUI is reachable on 127.0.0.1:8787, delegate to WebUI (web broker)
      so executions and capture sources are shared across WebUI and MCP.
    - If WebUI is offline, fall back to local script_runner instead of failing
      with a false elevation error; actual elevated target windows are still
      checked accurately by ``_ensure_input_access`` when sending input.
    When running in tests or embedded Python, default to 'local'.
    """
    if _is_mcp_console_entrypoint() and _web_status(require_elevated=False, raise_on_error=False) is not None:
        return "web"
    _require_local_caller()
    return "local"


def _require_local_caller() -> None:
    """WebUI 没开就只剩这台电脑，不能用它的人到这里为止。"""
    if _only_remote():
        raise RuntimeError(_caller().problem or "GameSight WebUI 没开，用不了远程电脑，让用户先打开它。")


def _backend_status(backend: str) -> ExecutionStatus:
    if backend == "web":
        status = _web_status(require_elevated=False, raise_on_error=True)
        assert status is not None
        return status
    return script_runner.get_status()


def _web_log_cursor() -> int:
    response = _web_json("GET", "/api/logs?limit=1")
    logs = response.get("logs")
    if isinstance(logs, list) and logs and isinstance(logs[-1], dict):
        return int(logs[-1].get("id", 0))
    return 0


def _notify_stealth_bar_activity(action: str) -> None:
    if os.environ.get("GAMESIGHT_MCP_SERVER") != "1":
        return
    caller = _caller_headers()  # 另一个线程里取不到

    def _ping() -> None:
        try:
            req = Request(
                f"{_WEB_API_BASE}/api/stealth-bar/activity",
                data=json.dumps({"source": f"mcp:{action}", "ttl_seconds": 6.0}).encode("utf-8"),
                headers={**caller, "Content-Type": "application/json", "Connection": "close"},
                method="POST",
            )
            with _LOCAL_WEB_OPENER.open(req, timeout=0.35):
                pass
        except Exception:
            pass

    threading.Thread(target=_ping, name="mcp-stealth-ping", daemon=True).start()


def _audit(action: str, **details: object) -> None:
    path = app_paths.var_dir / "logs" / "mcp-input.jsonl"; path.parent.mkdir(parents=True, exist_ok=True)
    with _RUN_STATE_LOCK, path.open("a", encoding="utf-8") as file:
        file.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "action": action, **details}) + "\n")
    _notify_stealth_bar_activity(action)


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
    return new_run_id(target_id, _runs_root_path())


def _async_continuation(
    state: str, run_id: str, *, terminal: bool, assist: bool = False, attention_id: str = "", choice: bool = False
) -> dict[str, object]:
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
    if attention_id:
        # 还没结束，但需要调用方现在就看一眼；同一个 id 是同一件事
        payload["attention"] = True
        payload["attention_id"] = attention_id
        payload["attention_tools"] = ["assist_finish"] if choice else ["assist_act", "assist_finish"]
    elif assist and not terminal:
        # 随时可能求助：调用方看到这个字段就别把查询间隔拉得太长。没开求助的运行不带它
        payload["attention"] = False
    return payload


_KNOWN_STEP_KINDS = {
    "foreground_window",
    "move_to_monitor",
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
    "input_move_rel",
    "input_mouse_down",
    "input_mouse_up",
    "input_scroll",
    "drag",
    "input_key_down",
    "input_key_up",
    "hold_key",
    "combo",
    "find_template",
    "find_text",
    "find_any",
    "retry_until",
    "if_text",
    "if_not_text",
    "ensure_screen",
    "walk_to_glow",
    "walk_to_marker",
    "if_stamina_batch",
    "stamina_batch_done",
    "report",
    "wait_ocr",
    "run_script",
    "run_combat",
    "auto_chess",
    "smart_clear_stamina",
    "loop",
    "if_template",
    "if_not_template",
    "while_template",
    "while_not_template",
}

_VALID_ON_FAILURE = {"abort", "skip_script", "skip", "continue", "ignore", "exit_script", "abort_script"}
# 失败时先求助；| 后面是没人处理时用的策略
_VALID_ON_FAILURE |= {"ask_agent", *(f"ask_agent|{policy}" for policy in _VALID_ON_FAILURE)}
_VALID_ACTIONS = {"click", "click_left", "double_click", "right_click", "click_right", "move", "none"}
_VALID_ANCHORS = {
    "center", "top_left", "top", "top_center", "top_right",
    "left", "left_center", "right", "right_center",
    "bottom_left", "bottom", "bottom_center", "bottom_right",
}
_VALID_SCALES = {"auto", "off", "wide"}
_VALID_MATCH_MODES = {"contains", "exact", "regex"}


_STEP_REFERENCE: dict[str, object] = {
    "syntax": (
        "每个步骤是一行 kind(key=value, key=value)；没有参数可以只写 kind。字符串值用双引号。"
        "参数之间用逗号分隔，值里不能再有逗号。坐标都是捕获画面（游戏客户区）里的像素。"
    ),
    "on_failure": {
        "abort": "找不到就让整个运行失败（find_template 默认；排查时最直观）",
        "skip_script": "提前结束当前脚本、任务继续下一个脚本（结果记为 skipped，不算做成）",
        "skip": "只跳过这一步，继续后面的步骤（找不到也正常的步骤用它，不会触发求助）",
        "ask_agent": "失败时停在原地求助（不管启动时开没开 assist），没人处理就按 abort。"
        "可以写明没人处理时怎么办：ask_agent|skip_script、ask_agent|skip",
    },
    "assist": {
        "when": "start_run 默认开着 assist：原本会 abort / skip_script 的步骤失败时先求助，每次运行最多 5 次，"
        "默认等 180 秒，没人处理就按步骤自己的失败策略继续。if_text 这类条件不成立、on_failure=skip、体力不够、"
        "游戏卡死、步骤参数写错都不会求助。",
        "nested": "子脚本、loop、while、if 分支里的步骤失败，由真正失败的那一步求助。retry 只重做那一步，continue 当它做完了、"
        "接着做它后面的步骤，循环次数和外层都不会重来。retry_until、ensure_screen、walk_to_glow、walk_to_marker、run_combat、auto_chess 是整体："
        "它们内部的尝试不求助，整步失败才求助，retry 会把整步重新来一遍。skip_script 结束的是任务里的那个脚本（包括它调用的子脚本），"
        "abort 中断整个运行。",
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
        "find_any": {
            "params": "text=\"领取|Claim\", path=\"asset://btn1|asset://btn2\"（多模板可用 | 分隔）, region=\"...\", "
            "confidence=0.85, action=click, timeout_seconds=0, on_failure=abort",
            "use": "文字与模板联合定位：先尝试 OCR 找 text，未命中再用 path 里的备用模板兜底，最抗微调和红点干扰。",
        },
        "retry_until": {
            "params": "text=\"...\" 或 path=\"asset://...\" 或 scan_code=Esc, until_text=\"...\" / until_path=\"...\" / until_gone=true, "
            "until_region=\"...\", max_attempts=3, interval_seconds=1.2, region=\"...\", confidence=0.85, on_failure=abort",
            "use": "闭环重试动作直到目标状态达成：首轮先检查目标状态是否已在（已满足则跳过不误按），未满足则点击或按键并等待跳转，"
            "最多重试 max_attempts 次。适合防止吞键、动画未就绪或开关型按键按反。",
        },
        "if_text / if_not_text": {
            "params": "text, match, region, lang, min_score, timeout=0, then_script, else_script, on_failure=continue",
            "use": "按画面里有没有某段文字分支执行子脚本。",
        },
        "ensure_screen": {
            "params": "screen=world（画面 id，用 | 隔开时到任意一个就算到）, timeout_seconds=90, on_failure=abort",
            "use": "认清现在停在哪个画面（按 games/<游戏>/screens.json 的规则），一步步走到目标画面：有路就走最短的路，没有就先退回去再找。"
            "每个脚本开头用它，不管游戏停在菜单、对话还是弹窗里都能接上。能去哪些画面看 list_runnables 的 games[].screens；"
            "失败时会说清走过哪些画面、卡在哪一步。",
        },
        "walk_to_glow": {
            "params": "text=\"领取奖励\"（走到后会出现的文字）, region=\"...\", hue=12-27（光的 OpenCV 色相范围）, "
            "glow_region=\"0 0 1 0.36\", timeout_seconds=75, on_failure=abort",
            "use": "3D 场景里转视角找一团在动的彩色光（如清场后的领奖裂隙），对准后走过去，直到出现 text。",
        },
        "walk_to_marker": {
            "params": "path=\"asset://<图标素材>\", text=\"领取\"（走到后会出现的文字）, region=\"...\", confidence=0.75, "
            "full_turn=4300（转一整圈的鼠标位移，随游戏的灵敏度变）, timeout_seconds=75, on_failure=abort",
            "use": "游戏给目标标了图标（宝箱、任务点，在视野外时贴着画面中间一圈）时用：自己转视角对准、看着距离走过去，直到出现 text。"
            "不要一步步用 input_move_rel 试。素材只裁图标里面，别带背景。",
        },
        "if_stamina_batch / stamina_batch_done": {
            "params": "min_units=1, then_script, else_script",
            "use": "刷本脚本里用：下一场按体力安排还够不够刷 min_units 份；领完一场奖励后写 stamina_batch_done 记一场。",
        },
        "report": {
            "params": "key=\"quests_done\", label=\"完成任务\", value=\"\", unit=\"个\", text_region=\"x y 宽 高\", pattern=\"(\\d+)/\", group=\"\"",
            "use": "往这次运行的报告里记一项数据。直接写 value，或不写 value、给 text_region 让它用 OCR 读那一块，"
            "再用正则 pattern 取数（取第一个括号里的，没有括号取整段；正则里不能有逗号）。同一个 key 后写的覆盖前面的；"
            "读不到只记一条警告，不影响脚本。界面上有奖励数量、积分、剩余次数时用它，汇报时就有真实数字。",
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
        "run_combat": {
            "params": "profile=<战斗档案id>, adapter=generic|endfield|starrail|wuwa, timeout_seconds=90, tempo=1.0",
            "use": "按已配置的配队、起手/循环轴及微区 HUD 反应式插轴规则执行一场战斗",
        },
        "auto_chess": {
            "params": "profile=（空=游戏的 autochess 目录）, runs=1（打几局）, max_rounds=（最多出战几次）, max_minutes=（最多多少分钟）, "
            "mode=（ui.json 的 modes 里的一种，空=default_mode；影响职级的模式和不影响的在那里写明）, difficulty=（敌人难度上限，空=已解锁的最高难度；难度由职级定的模式不起作用）, choices=hybrid|auto|agent（几选一谁定：本地拿不准才问 / 只用本地规则 / 每次都问，空=hybrid；没开求助时都用本地规则）, "
            "ask_seconds=240（请人选时最多等几秒）, unfinished=continue（没打完的是另一种、且不影响职级的模式时先打完它；stop 停下）, action=play（leave=存进度退到选模式页）, skip_if_full=auto（积分满了：影响职级的模式接着打，别的不打；也可写 true/false）, trial=false, on_failure=abort",
            "use": "自动打自走棋类玩法：认画面、读金币和角色、买卖升级站位、选投资、战斗中只看不动，从当前画面接着打。"
            "choices=agent 时每次几选一先求助。位置数据没在真机上校准过会直接停下说明缺哪些；"
            "trial=true 只放宽靠文字对上的画面和按钮，用来校准时试跑。到次数或时间上限算正常结束。",
        },
        "smart_clear_stamina": {
            "params": "target_id=<去向id>, reserve=0, calibrate=true, open_survival=true, sync_only=false, open_detail=false, dry_run=false, on_failure=skip_script",
            "use": "OCR校准或推算当前体力（支持星铁/终末地）-> 可选仅同步锁相(sync_only)或按所选材料/培养目标分批零浪费刷取并继承相位回写",
        },
        "loop": {"params": "script_id, count=1, interval_seconds=0", "use": "把子脚本重复执行固定次数"},
        "sleep": {"params": "seconds=1.0", "use": "等待"},
        "press_scan_codes": {"params": "scan_code=Esc（键名或扫描码）", "use": "按一下键"},
        "input_key_down / input_key_up": {"params": "scan_code=Alt", "use": "按住 / 松开键，配对使用"},
        "combo": {
            "params": "keys=\"左键*4@0.3 E 0.2 R 左键:1.5\"",
            "use": "照着节奏连按一串键，战斗、连招都用它：空格隔开；E 按一下，E:0.5 按住 0.5 秒，左键*4@0.3 每 0.3 秒一下共四下，"
            "0.4 是等 0.4 秒（要带小数点，单写 1、2、3 是切人的键）；左键、右键、中键是鼠标。远程时整段发给对方照时间做，"
            "比一步一步的按键准得多：那样每一下都要等网络来回，普攻会变成重击。一次最多 180 秒",
        },
        "hold_key": {"params": "scan_code=W, seconds=1.0", "use": "按住某键保持 seconds 秒后自动松开（中断或暂停时也会安全释放，适合跑图移动）"},
        "press_chord": {"params": "keys=\"ctrl+shift+a\"", "use": "组合键"},
        "type_text": {"params": "text=\"...\"", "use": "输入文字"},
        "click / input_click": {"params": "x, y 或 at=\"0.5 0.25\"（占画面宽高的比例）, button=left", "use": "按坐标点击（界面会变时优先用 find_text / find_template）"},
        "input_move": {"params": "x, y", "use": "移动鼠标"},
        "input_move_rel": {"params": "dx=0, dy=0, steps=1, interval_seconds=0.01", "use": "相对位移鼠标（3D 游戏转视角用，steps>1 时分步平滑移动）"},
        "input_mouse_down / input_mouse_up": {"params": "button=left", "use": "按下 / 松开鼠标"},
        "input_scroll": {"params": "dx=0, dy=-3", "use": "滚轮"},
        "drag": {"params": "x, y, to_x, to_y, seconds=0.5", "use": "从一点按住拖到另一点再松开（画面像素）"},
        "launch_process": {
            "params": "skip_if_running=true, auto_bind=true, wait_window_seconds, then_script",
            "use": "启动游戏（只能启动游戏档案里配置的程序，参数也用档案里的），并自动绑定捕获窗口；启动的是启动器时，then_script 写点「开始游戏」的脚本，游戏已在运行就不会执行",
        },
        "wait_window": {"params": "process_name, timeout_seconds, foreground=true", "use": "等游戏窗口出现并绑定画面；游戏还在启动时用 foreground=false，不抢焦点"},
        "foreground_window": {"params": "process_name", "use": "把游戏窗口切到前台"},
        "move_to_monitor": {
            "params": "process_name, monitor_index, device_name, hide_from_taskbar=true, ensure_vdd=false",
            "use": "把目标窗口移至独立扩展虚拟屏（自动避开主屏与串流屏，可选从任务栏隐藏）",
        },
        "bind_capture / attach_hud / detach_hud": {"params": "process_name", "use": "绑定捕获源 / 显示或关闭 HUD"},
        "check_process / is_running": {"params": "process_name", "use": "检查进程是否在运行"},
        "kill_process / close_process / close_window": {"params": "process_name, force=true, tree=true", "use": "关闭游戏"},
    },
    "examples": [
        "foreground_window",
        "retry_until(scan_code=F1, until_text=\"星际和平指南\", max_attempts=3, interval_seconds=1.5)",
        "find_any(text=\"领取\", path=\"asset://lingqu_btn_1920\", region=\"0.55 0.7 0.45 0.3\", timeout_seconds=8, on_failure=\"skip_script\")",
        "find_template(path=\"asset://crop_046836\", confidence=0.85, action=\"click\", timeout_seconds=15, on_failure=\"abort\")",
        "find_text(text=\"领取\", region=\"0.55 0.7 0.45 0.3\", timeout_seconds=10, on_failure=\"skip_script\")",
        "sleep(seconds=1)",
        "press_scan_codes(scan_code=Esc)",
        "while_template(path=\"asset://crop_388259\", script_id=\"starrail_script_05\", max_iterations=10)",
    ],
    "params": (
        "需要每次运行时再定的值（留多少体力、刷哪里、刷几次），写成脚本参数，不要为它另建脚本或改长期设置。"
        "create_script / update_script 的 params 里声明：{name, type: integer|number|text|boolean, description, "
        "default, min, max, choices}，步骤里用 {name} 取值，例如 loop(script_id=\"x\", count={times})；"
        "没传也没有默认值时当作没写。子脚本里也能用。启动时 start_run(params={name: 值})。"
    ),
    "tips": [
        "process_name 只能写已添加的游戏或它的启动器；别的程序不能启动、关闭、点击或截图。",
        "优先用 probe_step 试跑单步并看前后变化，不要为试点击创建一堆 tmp 脚本。",
        "优先使用游戏快捷键 + retry_until（如 F1 打开指南），比 Esc 再找图标少两跳状态且幂等防按反。",
        "按钮上有字就用 find_text 或 find_any，不用硬编码 click(x, y)。",
        "模板要裁界面上稳定不变的部分（按钮文字、图标），别带会变的数字和背景。",
        "相似度一般在 0.9 以上才稳；最高相似度只有 0.3~0.6 说明模板和画面对不上，要重裁，不是调阈值。",
        "调试新脚本时 on_failure 用 abort，跑通后再按需要改成 skip_script（尽量少用只跳单步的 skip）。",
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


def _require_script_edit(script: ScriptProfile) -> None:
    _require_edit(_game_for_id(script.game_id))


def _save_script_backup(script: ScriptProfile, *, reason: str) -> str:
    document = {"schema_version": 2, **script.json()}
    revision = _script_revision(document)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_id = f"{stamp}-{revision}-{safe_id(reason, 'change')}.json"
    write_json(_agent_backup_dir(script.id) / backup_id, document)
    return backup_id


def _validate_step_list(
    steps: list[str], game_id: str = "", params_declared: Iterable[dict[str, Any]] = ()
) -> dict[str, object]:
    # 子脚本可以用调用它的脚本声明的参数，所以同游戏其他脚本的声明也算数
    declared = {str(item.get("name")) for item in params_declared}
    declared |= {
        str(item.get("name"))
        for script in profile_registry.scripts()
        if script.game_id == game_id
        for item in (getattr(script, "params", ()) or ())
    }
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
        for name in placeholders(step):
            if name not in declared:
                warnings.append({"index": index, "step": step, "message": f"{{{name}}} 没有在 params 里声明，运行时会原样当文字用"})
        if kind not in _KNOWN_STEP_KINDS:
            errors.append({"index": index, "step": step, "message": f"Unsupported step kind: {kind}"})
            continue
        try:
            check_step_programs(ManagedPrograms(lambda: [game], remote_too=True) if remote_only(game) else _programs(), kind, params)
        except NotManagedError as error:
            errors.append({"index": index, "step": step, "message": str(error)})
            continue
        if kind in {"find_template", "if_template", "if_not_template", "while_template", "while_not_template"}:
            path = params.get("path", "").strip()
            if not path:
                errors.append({"index": index, "step": step, "message": "Template step requires path"})
            elif _resolve_template_path(path, game=game, profile_registry=profile_registry) is None:
                warnings.append({"index": index, "step": step, "message": f"Template asset not found: {path}"})
        if kind == "find_any":
            raw_text = params.get("text", "").strip()
            raw_path = params.get("path", "").strip()
            if not raw_text and not raw_path:
                errors.append({"index": index, "step": step, "message": "find_any requires text or path"})
            for part in [p.strip() for p in raw_path.split("|") if p.strip()]:
                if _resolve_template_path(part, game=game, profile_registry=profile_registry) is None:
                    warnings.append({"index": index, "step": step, "message": f"Template asset not found: {part}"})
        if kind == "retry_until":
            raw_text = params.get("text", "").strip()
            raw_path = params.get("path", "").strip()
            scan_code = params.get("scan_code", params.get("key", "")).strip()
            until_text = params.get("until_text", "").strip()
            until_path = params.get("until_path", "").strip()
            if not raw_text and not raw_path and not scan_code:
                errors.append({"index": index, "step": step, "message": "retry_until requires text, path, or scan_code"})
            if scan_code and not until_text and not until_path and not raw_text and not raw_path:
                errors.append({"index": index, "step": step, "message": "retry_until with scan_code requires until_text or until_path"})
            for raw_item in (raw_path, until_path):
                for part in [p.strip() for p in raw_item.split("|") if p.strip()]:
                    if _resolve_template_path(part, game=game, profile_registry=profile_registry) is None:
                        warnings.append({"index": index, "step": step, "message": f"Template asset not found: {part}"})
        if kind in {"find_text", "if_text", "if_not_text", "walk_to_glow", "walk_to_marker"} and not params.get("text", "").strip():
            errors.append({"index": index, "step": step, "message": f"{kind} requires text"})
        if kind in {"find_text", "find_any", "retry_until", "if_text", "if_not_text", "wait_ocr", "report"}:
            from gamesight.vision.ocr import parse_region

            for region_key in ("region", "until_region", "text_region"):
                raw_region = params.get(region_key, "").strip()
                if raw_region:
                    try:
                        parse_region(raw_region, (1920, 1080))
                    except ValueError as error:
                        errors.append({"index": index, "step": step, "message": str(error)})
        if "on_failure" in params and params["on_failure"].strip().lower() not in _VALID_ON_FAILURE:
            errors.append(
                {
                    "index": index,
                    "step": step,
                    "message": f"Unsupported on_failure: {params['on_failure']} (use abort, skip_script, skip, or ask_agent)",
                }
            )
        if kind in {"if_text", "if_not_text", "if_template", "if_not_template", "while_template", "while_not_template"} and params.get(
            "on_failure", ""
        ).strip().lower().startswith("ask_agent"):
            errors.append({"index": index, "step": step, "message": f"{kind} 条件不成立是正常结果，不能用 ask_agent"})
        if kind == "report":
            if not params.get("key", "").strip() and not params.get("label", "").strip():
                errors.append({"index": index, "step": step, "message": "report requires key or label"})
            if not any(params.get(name, "").strip() for name in ("value", "text_region", "pattern")):
                errors.append({"index": index, "step": step, "message": "report requires value, text_region, or pattern"})
            try:
                re.compile(params.get("pattern", ""))
            except re.error as error:
                errors.append({"index": index, "step": step, "message": f"pattern 不是合法的正则：{error}（里面不能有逗号）"})
        if "action" in params and params["action"].strip().lower() not in _VALID_ACTIONS:
            errors.append({"index": index, "step": step, "message": f"Unsupported action: {params['action']}"})
        if "anchor" in params and params["anchor"].strip().lower() not in _VALID_ANCHORS:
            errors.append({"index": index, "step": step, "message": f"Unsupported anchor: {params['anchor']}"})
        if "scale" in params and params["scale"].strip().lower() not in _VALID_SCALES:
            errors.append({"index": index, "step": step, "message": f"Unsupported scale: {params['scale']}"})
        for match_key in ("match", "until_match"):
            if match_key in params and params[match_key].strip().lower() not in _VALID_MATCH_MODES:
                errors.append({"index": index, "step": step, "message": f"Unsupported {match_key}: {params[match_key]}"})
        if kind in {"click", "input_click"}:
            warnings.append(
                {
                    "index": index,
                    "step": step,
                    "message": "裸像素坐标点击受分辨率和界面弹窗影响大，建议改用 find_text / find_any / find_template",
                }
            )
        if kind == "hold_key":
            raw_code = params.get("scan_code", params.get("key", "")).strip()
            if not raw_code:
                errors.append({"index": index, "step": step, "message": "hold_key requires scan_code"})
        if kind == "combo" and "{" not in params.get("keys", ""):
            try:
                combo.parse(params.get("keys", ""), _resolve_scancode)
            except ValueError as error:
                errors.append({"index": index, "step": step, "message": str(error)})
        if kind == "launch_process":
            child_id = params.get("then_script", "").strip()
            if child_id and not any(item.id == child_id for item in profile_registry.scripts()):
                errors.append({"index": index, "step": step, "message": f"Unknown child script: {child_id}"})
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
    params: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    """Update the ordered steps (and optionally name/description) after validating and backing up the script."""

    script = _find_script(script_id)
    _require_script_edit(script)
    current = inspect_script(script.id)
    current_revision = str(current["revision"])
    if expected_revision.strip() and expected_revision.strip() != current_revision:
        raise RuntimeError(
            f"Script revision conflict for {script.id}: expected {expected_revision.strip()}, current {current_revision}"
        )
    declared = script.params if params is None else normalize_params(params)
    validation = _validate_step_list(list(steps), script.game_id, declared)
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
            declared,
            script.finish_at,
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
    params: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    """Create a new enabled script for a game after validating its steps."""

    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    _require_edit(game)
    if not name.strip():
        raise ValueError("name is required")
    clean_id = script_id.strip()
    if clean_id and any(item.id == clean_id for item in profile_registry.scripts()):
        raise ValueError(f"Script id already exists: {clean_id}; use update_script to change it")
    declared = normalize_params(params)
    validation = _validate_step_list(list(steps), game.id, declared)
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
            declared,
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


def create_task(game_id: str, name: str, script_ids: list[str], description: str = "") -> dict[str, object]:
    """Create a task that runs existing scripts of one game in order."""

    from gamesight.profiles import TaskProfile

    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    _require_edit(game)
    clean = [str(item).strip() for item in script_ids if str(item).strip()]
    if not clean:
        raise ValueError("script_ids cannot be empty")
    usable = {item.id for item in profile_registry.scripts() if item.game_id == game.id or item.scope == "global"}
    if missing := [item for item in clean if item not in usable]:
        raise ValueError(f"这个游戏没有这些脚本: {', '.join(missing)}")
    created = profile_registry.upsert_task(
        TaskProfile("", game.id, name, description, scripts=tuple({"script_id": item, "enabled": True} for item in clean))
    )
    _audit("create_task", task_id=created.id, game_id=game.id)
    return {"task": created.json(), "created": True}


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
    _require_edit(_game_for_id(task.game_id))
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
            task.finish_at,
            task.recover,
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
    _require_script_edit(script)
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
            tuple(document.get("params") or ()),
            script.finish_at,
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


def list_assets(game_id: str, *, category: str = "") -> dict[str, object]:
    """List image templates with stable asset references, categories and preview URLs."""

    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    from gamesight.storage import asset_records

    _require_edit(game)
    records = asset_records(profile_registry.paths, game.id, category=category)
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

    game, path = _resolve_asset(game_id, asset_ref)
    _require_edit(game)
    return _asset_metadata(game_id, asset_ref, path), path


def crop_asset(
    game_id: str,
    asset_ref: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
    *,
    overwrite: bool = False,
    category: str = "ui",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
) -> dict[str, object]:
    """Crop an existing template image and register the result as a new asset."""

    game, source = _resolve_asset(game_id, asset_ref)
    _require_edit(game)
    if width <= 0 or height <= 0 or x < 0 or y < 0:
        raise ValueError("Crop coordinates and dimensions must be positive")
    from PIL import Image as PILImage
    from io import BytesIO
    import cv2
    from gamesight.storage import register_asset, template_metadata
    from gamesight.vision.template import annotate_crop_context, encode_crop_preview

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
        overwrite=overwrite,
        category=category,
        character_id=character_id,
        character_name=character_name,
        role=role,
        variant=variant,
    )
    _audit(
        "crop_asset",
        game_id=game.id,
        source=asset_ref,
        output=record["id"],
        rectangle={"x": x, "y": y, "width": width, "height": height},
    )
    preview_jpeg = b""
    context_jpeg = b""
    parent_bgr = cv2.imread(str(source), cv2.IMREAD_COLOR)
    if parent_bgr is not None:
        preview_jpeg = encode_crop_preview(parent_bgr[y : y + height, x : x + width])
        annotated = annotate_crop_context(parent_bgr, x, y, width, height)
        pad = max(32, max(width, height))
        context_jpeg, _info = _view_image(
            annotated,
            x=max(0, x - pad),
            y=max(0, y - pad),
            width=width + pad * 2,
            height=height + pad * 2,
            grid=True,
        )
    return {
        "asset": {**record, "path": f"asset://{record['id']}"},
        "source": asset_ref,
        "preview_jpeg": preview_jpeg,
        "context_jpeg": context_jpeg,
    }


_REMOTE_CROP_SHARE = 0.3  # 从对方的游戏窗口上最多裁这么宽、这么高：够放图标和按钮，存不下整个画面


def _check_remote_crop(game_id: str, frame, width: int, height: int) -> None:
    """对方的画面平常只在内存里看。他同意操作的那个游戏窗口，可以裁小块界面图案当素材。"""
    selected = _remote_status() if _capture_backend() == "web" else None
    control = (selected or {}).get("control")
    if not isinstance(control, dict) or control.get("state") != "ready" or control.get("game_id") != game_id:
        raise RuntimeError("远程画面只在内存里看，不存成文件，不能从上面裁模板。先用 request_remote_control 申请操作这个游戏的窗口，对方同意后才能裁。")
    frame_h, frame_w = frame.shape[:2]
    if width > frame_w * _REMOTE_CROP_SHARE or height > frame_h * _REMOTE_CROP_SHARE:
        raise ValueError(f"从对方的画面上只能裁小块图案，宽高都不能超过画面的 {_REMOTE_CROP_SHARE:.0%}。有字的按钮用 find_text，不用裁。")


def _crop_frame_to_asset(
    frame,
    game_id: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
    *,
    auto_tighten: bool = False,
    overwrite: bool = False,
    audit_action: str = "capture_crop_asset",
    category: str = "ui",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
) -> dict[str, object]:
    """在指定全分辨率帧上执行裁剪、对齐诊断、资产登记与双图可视化生成。"""

    if width <= 0 or height <= 0 or x < 0 or y < 0:
        raise ValueError("Crop coordinates and dimensions must be positive")
    if _remote_selected():
        _check_remote_crop(game_id.strip(), frame, width, height)
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    _require_edit(game)
    import cv2
    from gamesight.storage import register_asset
    from gamesight.vision.template import (
        analyze_crop_alignment,
        annotate_crop_context,
        encode_crop_preview,
        template_quality_warning,
    )

    frame_h, frame_w = frame.shape[:2]
    req_rect = {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}
    right, bottom = int(x) + int(width), int(y) + int(height)
    if right > frame_w or bottom > frame_h:
        raise ValueError(f"Crop rectangle exceeds frame bounds {frame_w}x{frame_h}")

    alignment = analyze_crop_alignment(frame, int(x), int(y), int(width), int(height))
    final_x, final_y, final_w, final_h = int(x), int(y), int(width), int(height)
    auto_tightened = False
    if auto_tighten and isinstance(alignment.get("suggested_rect"), dict):
        sug = alignment["suggested_rect"]
        sx, sy, sw, sh = int(sug["x"]), int(sug["y"]), int(sug["width"]), int(sug["height"])
        if sw >= 10 and sh >= 10 and sx >= 0 and sy >= 0 and sx + sw <= frame_w and sy + sh <= frame_h:
            final_x, final_y, final_w, final_h = sx, sy, sw, sh
            auto_tightened = True
            alignment = analyze_crop_alignment(frame, final_x, final_y, final_w, final_h)

    final_right, final_bottom = final_x + final_w, final_y + final_h
    patch = frame[final_y:final_bottom, final_x:final_right]
    success, encoded = cv2.imencode(".png", patch)
    if not success:
        raise RuntimeError("Unable to encode the cropped template")
    record = register_asset(
        profile_registry.paths,
        game.id,
        output_name,
        encoded.tobytes(),
        source_size=(frame_w, frame_h),
        source_rect=(final_x, final_y, final_w, final_h),
        overwrite=overwrite,
        category=category,
        character_id=character_id,
        character_name=character_name,
        role=role,
        variant=variant,
    )
    _audit(
        audit_action,
        game_id=game.id,
        output=record["id"],
        rectangle={"x": final_x, "y": final_y, "width": final_w, "height": final_h},
    )

    warning = template_quality_warning(patch)
    suggested_for_draw = alignment.get("suggested_rect") if isinstance(alignment.get("suggested_rect"), dict) else None
    annotated = annotate_crop_context(
        frame,
        final_x,
        final_y,
        final_w,
        final_h,
        suggested_rect=suggested_for_draw,
    )
    pad = max(48, max(final_w, final_h))
    context_jpeg, _ctx_info = _view_image(
        annotated,
        x=max(0, final_x - pad),
        y=max(0, final_y - pad),
        width=final_w + pad * 2,
        height=final_h + pad * 2,
        grid=True,
    )
    preview_jpeg = encode_crop_preview(patch)
    next_hint = "请直接查看返回的裁出图和红框上下文图：若歪了或切边，请按青框 suggested_rect 用 overwrite=true 重裁；确认完整后调 test_template 验证。"
    return {
        "asset": {**record, "path": f"asset://{record['id']}"},
        "frame_size": {"width": frame_w, "height": frame_h},
        "requested_rect": req_rect,
        "final_rect": {"x": final_x, "y": final_y, "width": final_w, "height": final_h},
        "auto_tightened": auto_tightened,
        **alignment,
        **({"template_warning": warning} if warning else {}),
        "next": next_hint,
        "preview_jpeg": preview_jpeg,
        "context_jpeg": context_jpeg,
    }


def capture_crop_asset(
    game_id: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
    *,
    auto_tighten: bool = False,
    overwrite: bool = False,
    category: str = "ui",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
) -> dict[str, object]:
    """Crop the current full-resolution game frame and register it as a new template asset."""

    _status, frame = _current_frame()
    return _crop_frame_to_asset(
        frame,
        game_id,
        x,
        y,
        width,
        height,
        output_name,
        auto_tighten=auto_tighten,
        overwrite=overwrite,
        category=category,
        character_id=character_id,
        character_name=character_name,
        role=role,
        variant=variant,
    )


def organize_asset(
    game_id: str,
    asset_ref: str,
    *,
    category: str = "",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
    move_to_category_dir: bool = True,
) -> dict[str, object]:
    """Update asset classification / character tags and optionally move it into category subfolder."""
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    from gamesight.storage import update_asset_metadata

    updated = update_asset_metadata(
        profile_registry.paths,
        game.id,
        asset_ref,
        category=category or None,
        character_id=character_id if character_id != "" else None,
        character_name=character_name if character_name != "" else None,
        role=role if role != "" else None,
        variant=variant if variant != "" else None,
        move_to_category_dir=move_to_category_dir,
    )
    return {"asset": {**updated, "path": f"asset://{updated['id']}"}}


def list_characters(game_id: str) -> dict[str, object]:
    """List recognized character asset groups for squad management."""
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    from gamesight.storage import character_catalog

    return {"game_id": game.id, "characters": character_catalog(profile_registry.paths, game.id)}


def identify_characters(
    game_id: str,
    *,
    region: str = "",
    slot_regions: list[str] | None = None,
    threshold: float = 0.80,
) -> dict[str, object]:
    """Identify characters currently visible in the captured game frame."""
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    from gamesight.vision.character_matcher import identify_characters_on_frame

    _status, frame = _current_frame()
    return identify_characters_on_frame(
        frame,
        paths=profile_registry.paths,
        game_id=game.id,
        threshold=threshold,
        region=region,
        slot_regions=slot_regions,
    )


def list_combat_profiles(game_id: str) -> dict[str, object]:
    """List combat / squad rotation profiles configured for a game."""
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    _require_edit(game)
    from gamesight.combat import CombatProfileRegistry, list_combat_adapters

    reg = CombatProfileRegistry(paths=profile_registry.paths)
    reg.ensure_default(game.id, game.name)
    return {
        "game_id": game.id,
        "adapters": list_combat_adapters(),
        "profiles": [p.json() for p in reg.list_profiles(game.id)],
    }


def save_combat_profile(game_id: str, profile: dict[str, object]) -> dict[str, object]:
    """Create or update a squad combat profile for a game."""
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    _require_edit(game)
    from gamesight.combat import CombatProfile, CombatProfileRegistry

    reg = CombatProfileRegistry(paths=profile_registry.paths)
    parsed = CombatProfile.from_dict({**profile, "game_id": game.id})
    saved = reg.upsert(parsed)
    return {"profile": saved.json()}


def inspect_combat_perception(game_id: str, profile_id: str) -> dict[str, object]:
    """Run one perception pass on the live frame and return indicator readings + annotated JPEG."""
    game = _game_for_id(game_id)
    if game is None:
        raise ValueError(f"Unknown game id: {game_id}")
    _require_edit(game)
    from gamesight.combat import CombatPerception, CombatProfileRegistry, annotate_indicators_preview

    reg = CombatProfileRegistry(paths=profile_registry.paths)
    profile = reg.get(game.id, profile_id)
    if profile is None:
        raise FileNotFoundError(f"Unknown combat profile: {game.id}/{profile_id}")
    _status, frame = _current_frame()
    perception = CombatPerception(paths=profile_registry.paths, game_id=game.id, ocr_lang=game.ocr_lang)
    readings = perception.evaluate_all(frame, profile.indicators, force_ocr=True)
    preview = annotate_indicators_preview(frame, profile.indicators, readings)
    return {
        "game_id": game.id,
        "profile_id": profile.id,
        "readings": [r.json() for r in readings.values()],
        "preview_jpeg": preview,
    }


def _capture_backend() -> str:
    if _is_mcp_console_entrypoint():
        try:
            if _web_status(require_elevated=False) is not None:
                return "web"
        except Exception:
            pass
    _require_local_caller()
    return "local"


def list_capture_sources() -> dict[str, object]:
    """List the visible windows of configured games and the computers seen through remote assist."""

    more: dict[str, object] = {}
    if _capture_backend() == "web":
        answer = _web_json("GET", "/api/capture/sources")
        sources = answer.get("sources") or []
        more = {key: answer[key] for key in ("caller", "in_use_by") if answer.get(key)}
    else:
        remote_too = _caller() is None and capture_manager.agent_may_watch()
        found = capture_manager.all_sources() if remote_too else capture_manager.sources()
        sources = [source.json() for source in found]
    return {"sources": [source for source in sources if isinstance(source, dict) and _is_game_source(source)], **more}


def _is_game_source(source: dict[str, object]) -> bool:
    """只给 agent 看已添加的游戏，用户的其他窗口连标题也不给。远程画面是用户自己启用的，可以看。"""

    if source.get("kind") == view_only.REMOTE_KIND:
        return True
    if source.get("kind", "window") != "window":
        return False
    return _programs().window_owner(str(source.get("process_name") or ""), str(source.get("label") or "")) is not None


def _programs() -> ManagedPrograms:
    return ManagedPrograms(profile_registry.games)


def get_capture_status() -> dict[str, object]:
    """Return the selected capture source and capture settings."""

    if _capture_backend() == "web":
        result = dict(_web_json("GET", "/api/capture/status"))
    else:
        result = {
            "selected": capture_manager.selected_json(),
            "fps": capture_manager.fps,
            "gpu_accelerated": True,
        }
        if _is_mcp_console_entrypoint():
            result["webui_connected"] = False
    selected = result.get("selected")
    if isinstance(selected, dict) and not _is_game_source(selected):
        result["selected"] = None
        result["note"] = "用户在 WebUI 里选的画面不是已添加的游戏，不提供给 agent。"
    return result


def _require_agent_access() -> None:
    """WebUI 没开、画面在本进程里时由这里判断；开着时由 WebUI 判断。"""

    if _capture_backend() != "web" and view_only.is_remote(capture_manager.selected):
        if _caller() is not None or not capture_manager.agent_may_watch():
            raise PermissionError(AGENT_REFUSED)


def _remote_selected() -> bool:
    if _capture_backend() != "web":
        return view_only.active()
    status = _web_json("GET", "/api/capture/status")
    if status.get("remote_hidden"):
        return True
    selected = status.get("selected")
    return isinstance(selected, dict) and selected.get("kind") == view_only.REMOTE_KIND


def _bind_remote(source_id: str) -> dict[str, object]:
    """选远程来源：向对方要一次画面，画面可能要等对方同意才来。"""

    if not source_id.startswith("remote:"):
        raise ValueError("source_id 只用来选远程来源（remote: 开头）；本机游戏用 game_id 绑定。")
    if _capture_backend() == "web":
        result = dict(_web_json("POST", f"/api/capture/source/{quote(source_id, safe=':')}", {}))
    else:
        if _caller() is not None:
            raise RuntimeError("GameSight WebUI 没开，用不了远程电脑，让用户先打开它。")
        if not capture_manager.agent_may_watch():
            raise PermissionError(AGENT_REFUSED)
        if script_runner.get_status().is_running:
            raise RuntimeError("有脚本在跑，等它结束或先停止，再换远程画面来源。")
        try:
            capture_manager.select(source_id)
        except KeyError:
            raise ValueError(f"没有这个远程来源：{source_id}，先用 list_capture_sources 看看") from None
        result = {"selected": capture_manager.selected_json()}
    note = "现在能截图、找图、认字。status 写着现在的状态，要等对方同意的话用 get_capture_status 再看。"
    note += "要操作就用 request_remote_control 申请。" if _caller() is not None else f"{view_only.MESSAGE}，不能点击、按键、启停游戏。"
    return {**result, "capture_bound": True, "view_only": True, "note": note}


def _remote_status(source_id: str = "") -> dict[str, Any] | None:
    """选着的远程电脑现在的样子；没选着（或不是 ``source_id``）返回 None。"""
    selected = _web_json("GET", "/api/capture/status").get("selected")
    ours = isinstance(selected, dict) and selected.get("kind") == view_only.REMOTE_KIND
    return selected if ours and source_id in ("", selected.get("id")) else None


_HERE = "GameSight 所在的这台服务器，不是正在远程协助的电脑"


def _where(source_id: str, label: str = "") -> str:
    return f"远程协助的电脑「{label or source_id}」" if source_id else _HERE


def _runs_on() -> str:
    """现在开始跑脚本会动哪台电脑。看不出来就说看不出来，不猜。"""
    try:
        status = _web_json("GET", "/api/capture/status") if _capture_backend() == "web" else {"selected": capture_manager.selected_json()}
    except Exception:
        return "现在看不出来，先用 get_capture_status 看"
    selected = status.get("selected")
    if isinstance(selected, dict) and selected.get("kind") == view_only.REMOTE_KIND:
        return _where(str(selected.get("id") or ""), str(selected.get("label") or ""))
    if status.get("remote_hidden"):
        return "另一台远程电脑，正被别人用着"
    return "还没选电脑，先用 request_remote_control(game_id) 申请操作他电脑上的游戏" if _only_remote() else _HERE


def _require_web_for_remote() -> None:
    if _capture_backend() != "web":
        raise RuntimeError("GameSight WebUI 没开，用不了远程电脑，让用户先打开它。")


_PAUSED = {
    "user": "对方正在动鼠标键盘，他停手几秒后自动恢复，不用重新申请。再查一次会等他停手（wait_seconds=50 等得久些）；等了两次还这样，再请他先别碰。",
    "button": "对方点了暂停，要他自己点继续。",
    "secure": "对方的电脑停在管理员确认框或锁屏上，要他自己处理完。",
}


def _control_state(selected: dict[str, Any] | None) -> dict[str, object]:
    """申请操作到哪一步了。"""
    if selected is None:
        return {"state": "none", "next": "现在没有选着远程电脑。"}
    control = selected.get("control") if isinstance(selected.get("control"), dict) else {}
    base = {"source_id": selected.get("id"), "picture": selected.get("status"), "window": control.get("window"), "game_id": control.get("game_id")}
    if selected.get("stopped"):
        return {**base, "state": "ended", "reason": selected.get("status"), "next": "已经停了。对方没同意就别马上再申请，先问问他。"}
    if control.get("state") == "asking":
        return {**base, "state": "waiting", "next": "等对方在自己电脑上点同意，用 remote_control_status 看，它会等对方点。"}
    if control.get("state") == "ready":
        paused = control.get("paused")
        return {**base, "state": "paused" if paused else "ready", "next": _PAUSED.get(str(paused), _PAUSED["user"]) if paused else "可以 start_run 跑这个游戏的脚本了。"}
    if control.get("problem"):
        return {**base, "state": "ended", "reason": control["problem"], "next": "没在操作。对方没同意就别马上再申请，先问问他。"}
    return {**base, "state": "watching", "next": "只在看，没有申请操作。"}


def _the_remote(source_id: str) -> str:
    """没写是哪台远程电脑时，只有一台就是它；不止一台不猜。"""
    if source_id := source_id.strip():
        return source_id
    found = [item for item in list_capture_sources()["sources"] if item.get("kind") == view_only.REMOTE_KIND]
    if len(found) == 1:
        return str(found[0]["id"])
    if not found:
        raise ValueError("现在没有能用的远程电脑，要先连上远程协助")
    raise ValueError("能用的远程电脑不止一台，source_id 写清是哪台：" + "、".join(f"{item.get('label')}（{item['id']}）" for item in found))


def list_remote_windows(source_id: str = "") -> dict[str, object]:
    """对方电脑上有哪些窗口；还没在看就先要画面。"""
    _require_web_for_remote()
    source_id = _the_remote(source_id)
    if not is_remote_source(source_id):
        raise ValueError("source_id 填 list_capture_sources 里 remote: 开头的")
    selected = _remote_status(source_id)
    if selected is None or selected.get("stopped"):
        selected = _bind_remote(source_id).get("selected")
    if not isinstance(selected, dict) or not selected.get("live"):
        status = selected.get("status") if isinstance(selected, dict) else ""
        return {"source_id": source_id, "windows": [], "status": status, "next": "画面还没来，可能在等对方同意。过几秒再调一次。"}
    windows = _web_json("GET", "/api/capture/remote/windows", timeout=15.0).get("windows") or []
    keep = ("id", "title", "app", "minimized", "game_id")
    return {
        "source_id": source_id,
        "windows": [{key: item[key] for key in keep if key in item} for item in windows if isinstance(item, dict)],
        "next": "只能申请操作带 game_id 的窗口。窗口开着但没有 game_id，是 GameSight 里还没有这个游戏，用 add_remote_game(window) 登记。"
                "窗口没开，就先用远程协助的工具在他电脑上打开，或者请他自己打开。",
    }


def add_remote_game(window: str, name: str = "", source_id: str = "") -> dict[str, object]:
    """把对方电脑上开着的一个窗口登记成游戏，只在远程跑。"""
    _require_web_for_remote()
    if not window.strip():
        raise ValueError("window 要填，从 list_remote_windows 拿")
    source_id = _the_remote(source_id)
    selected = _remote_status(source_id)
    if selected is None or selected.get("stopped"):
        raise RuntimeError("还没在看这台电脑，先用 list_remote_windows 看它开着哪些窗口。")
    payload = {"source_id": source_id, "window": window.strip(), "name": name.strip()}
    answer = _web_json("POST", "/api/capture/remote/games", payload, timeout=20.0)
    game = answer.get("game") if isinstance(answer.get("game"), dict) else {}
    game_id, added = str(game.get("id") or ""), answer.get("added") is True
    _audit("add_remote_game", game_id=game_id, added=added)
    return {
        "game_id": game_id,
        "name": game.get("name"),
        "process_name": game.get("process_name"),
        "added": added,
        "editable": _may_edit(_game_for_id(game_id)),
        "next": ("" if added else "GameSight 里已经有这个游戏了，直接用。")
        + f"接着 request_remote_control(game_id={game_id})，对方同意后截图看界面、probe_step 试单步，再 create_script 写脚本。",
    }


def request_remote_control(game_id: str, window: str = "", source_id: str = "") -> dict[str, object]:
    """向对方申请操作一个游戏窗口，马上返回。没写窗口就找这个游戏的那个。"""
    _require_web_for_remote()
    if not game_id.strip():
        raise ValueError("game_id 要填，从 list_runnables 的 games[] 拿")
    source_id = _the_remote(source_id)
    if not window.strip():
        listed = list_remote_windows(source_id)
        mine = [item for item in listed["windows"] if item.get("game_id") == game_id.strip()]
        if len(mine) != 1:
            if not listed["windows"]:
                return {"state": "waiting", **listed, "next": "画面还没来，可能在等对方同意。过几秒原样再调一次。"}
            why = "他电脑上没开着这个游戏，先用远程协助的工具打开，窗口出来后再申请" if not mine else "这个游戏不止一个窗口，window 写清是哪个"
            raise ValueError(f"{why}。现在开着的：{'、'.join(str(item.get('title') or item.get('app') or '') + '（' + str(item.get('id')) + '）' for item in listed['windows'][:12])}")
        window = str(mine[0]["id"])
    payload = {"source_id": source_id.strip(), "window": window.strip(), "game_id": game_id.strip()}
    selected = _web_json("POST", "/api/capture/remote/control", payload, timeout=20.0).get("selected")
    _audit("request_remote_control", **payload)
    return _control_state(selected if isinstance(selected, dict) else None)


_REMOTE_WAIT_SECONDS = 20.0


def remote_control_status(stop: bool = False, wait_seconds: float = _REMOTE_WAIT_SECONDS) -> dict[str, object]:
    """申请到哪一步了；``stop`` 就停下操作，画面也不看了。

    对方还没点同意、或者正在用电脑时，最多等 ``wait_seconds``，一有变化就返回：调用的一方自己不会等，只会反复查。"""
    _require_web_for_remote()
    selected = _remote_status()
    if stop and selected is not None:
        operating = bool((selected.get("control") or {}).get("state"))
        _web_json("POST", "/api/capture/remote/control/stop" if operating else "/api/capture/stop", {}, timeout=10.0)
        _audit("stop_remote_control", source_id=selected.get("id"))
        return {"source_id": selected.get("id"), "state": "ended", "reason": "已经停了", "next": "不用再查。"}
    until = time.monotonic() + max(0.0, min(float(wait_seconds), 50.0))
    while True:
        state = _control_state(selected)
        if state["state"] not in ("waiting", "paused") or time.monotonic() >= until:
            return state
        time.sleep(0.5)
        selected = _remote_status()


def auto_bind_capture(
    game_id: str = "",
    process_name: str = "",
    window_title: str = "",
    wait_seconds: float = 8.0,
    source_id: str = "",
) -> dict[str, object]:
    """Find a launched application window and select it as the capture source."""

    if source_id.strip():
        return _bind_remote(source_id.strip())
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
    if view_only.active() and script_runner.get_status().is_running:
        raise RuntimeError("有脚本在跑，等它结束或先停止，再换远程画面来源。")
    game = _game_for_id(payload["game_id"]) if payload["game_id"] else None
    if payload["process_name"]:
        _programs().require_process(str(payload["process_name"]))
    elif game is None and _programs().window_owner(None, str(payload["window_title"])) is None:
        raise ValueError(f"「{payload['window_title']}」不是已添加的游戏")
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

    _require_agent_access()
    status = get_capture_status()
    if status.get("remote_hidden"):
        raise PermissionError(AGENT_REFUSED)
    if not status.get("selected") and _only_remote():
        raise RuntimeError(f"{status.get('note') or ''}先用 list_capture_sources 找到远程电脑，再用 auto_bind_capture(source_id=...) 选。")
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
            if status["selected"].get("kind") == view_only.REMOTE_KIND:
                raise RuntimeError(
                    f"看不到远程画面：{status['selected'].get('status') or '还没有画面'}。"
                    "停了的话要重新选这个来源才会再向对方要画面。"
                ) from error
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
    step = 25 if span <= 500 else 50 if span <= 900 else 100 if span <= 2000 else 200
    first_x = ((origin_x + step - 1) // step) * step
    first_y = ((origin_y + step - 1) // step) * step

    def _put_label(text: str, lx: int, ly: int) -> None:
        cv2.putText(image, text, (lx, ly), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 0, 0), 3)
        cv2.putText(image, text, (lx, ly), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 255, 255), 1)

    for idx_x, value in enumerate(range(first_x, origin_x + int(width / scale) + 1, step)):
        x = int(round((value - origin_x) * scale))
        cv2.line(image, (x, 0), (x, height - 1), (0, 255, 255), 1)
        if x + 28 < width:
            _put_label(str(value), x + 2, 13)
            if height > 220 and idx_x % 2 == 0:
                _put_label(str(value), x + 2, height - 5)
    for idx_y, value in enumerate(range(first_y, origin_y + int(height / scale) + 1, step)):
        y = int(round((value - origin_y) * scale))
        cv2.line(image, (0, y), (width - 1, y), (0, 255, 255), 1)
        if y >= 13:
            _put_label(str(value), 2, y - 3)
            if width > 320 and idx_y % 2 == 0:
                _put_label(str(value), max(2, width - 38), y - 3)
    return image


def _view_image(frame, *, x: int = 0, y: int = 0, width: int = 0, height: int = 0, grid: bool = True, max_side: int = _SNAPSHOT_MAX_SIDE):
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
        scale = min(1.0, max_side / max(view_w, view_h))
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
        if _remote_selected():  # 不悄悄把用户正在看的远程画面换掉
            raise view_only.ViewOnlyError("启动游戏")
        bound = auto_bind_capture(game.id, game.process_name, "", min(wait, 10.0))
        return {"game_id": game.id, "already_running": True, "launched": False, **bound}
    launch_script = getattr(game, "launch_script", "")
    if launch_script:
        run = start_run(launch_script)
        return {
            "game_id": game.id,
            "already_running": False,
            "launched": False,
            "capture_bound": False,
            "launch_script": launch_script,
            **run,
            "next": "启动脚本正在打开游戏；用 get_run_result(run_id, wait_seconds) 等它跑完，成功就已经绑定好窗口。",
        }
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

        quiet = script_runner.launch_quietly(game, outside_run=True)
        pid = launch_executable(
            game.launch_path, args=game.launch_args, cwd=game.launch_cwd, auto_elevate=True, activate=not quiet
        )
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


def close_game(game_id: str) -> dict[str, object]:
    """Close a game (and the launcher opened with it); releases the virtual display and focus."""

    game = _game_for_id(game_id)
    if game is None:
        known = ", ".join(item.id for item in profile_registry.games()) or "(none)"
        raise ValueError(f"Unknown game id: {game_id}; games: {known}")
    if _capture_backend() != "web":
        raise RuntimeError("当前未连接到 GameSight WebUI 服务 (http://127.0.0.1:8787)，无法关闭游戏。")
    current = _backend_status("web")
    if current.is_running:
        raise RuntimeError(f"正在执行 {current.target_id}，先用 stop_run 停掉再关游戏。")
    result = _web_json("POST", f"/api/games/{quote(game.id, safe='')}/terminate", {})
    _audit("close_game", game_id=game.id, terminated=result.get("terminated"))
    still_running = _running_window(game.process_name) is not None
    return {
        "game_id": game.id,
        "name": game.name,
        "closed": not still_running,
        "was_running": bool(result.get("terminated")) or still_running,
        "launcher_closed": bool(result.get("launcher_closed")),
    }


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
    if status["selected"].get("kind") == view_only.REMOTE_KIND:  # 别人的屏幕只在内存里看，不存文件
        view_bytes, info = _view_image(frame, x=x, y=y, width=width, height=height, grid=grid)
        return {"selected": status["selected"], **info, "view_jpeg": view_bytes}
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
        "screenshot_url": f"{mcp_artifacts.artifact_base_url()}{mcp_artifacts.artifact_path(snapshot_id)}/{file_name}",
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


_PICKER_LOCK = threading.Lock()
_PICKER_SESSIONS: dict[str, dict[str, object]] = {}
_PICKER_SESSION_LIMIT = 10


def _resolve_picker_region(frame_shape: tuple[int, ...], region: str, x: int, y: int, width: int, height: int):
    from gamesight.core.contracts import Rect
    from gamesight.vision.ocr import parse_region

    frame_h, frame_w = int(frame_shape[0]), int(frame_shape[1])
    if width > 0 and height > 0:
        left = max(0, int(x))
        top = max(0, int(y))
        right = min(frame_w, left + int(width))
        bottom = min(frame_h, top + int(height))
        if right <= left or bottom <= top:
            raise ValueError(f"Region is outside the frame {frame_w}x{frame_h}")
        return Rect(left, top, right - left, bottom - top)
    if (region or "").strip():
        return parse_region(region, (frame_w, frame_h))
    return None


def detect_ui_objects(
    game_id: str = "",
    region: str = "",
    x: int = 0,
    y: int = 0,
    width: int = 0,
    height: int = 0,
    include_ocr: bool = False,
    max_objects: int = 45,
) -> dict[str, object]:
    """类似 PS 对象选择器：在全帧或指定区域内识别独立图标/按钮并标上 [1..N] 编号。"""

    from gamesight.vision.object_picker import detect_ui_objects as _detect_objects
    from gamesight.vision.object_picker import render_object_picker_image

    game = _game_for_id(game_id) if game_id.strip() else None
    status, frame = _current_frame()
    area = _resolve_picker_region(frame.shape, region, x, y, width, height)

    ocr_lines_payload: list[dict[str, object]] = []
    if include_ocr:
        from gamesight.vision.ocr import text_reader

        use_lang = str(getattr(game, "ocr_lang", "") or "") if game else ""
        try:
            ocr_lines_payload = [line.json() for line in text_reader.read(frame, region=area, lang=use_lang)]
        except Exception:
            ocr_lines_payload = []

    objects = _detect_objects(
        frame,
        region=area,
        max_objects=max_objects,
        ocr_lines=ocr_lines_payload,
    )
    view_bytes, view_info = render_object_picker_image(frame, objects, region=area)
    session_id = f"pick-{datetime.now().strftime('%H%M%S-%f')}"
    with _PICKER_LOCK:
        _PICKER_SESSIONS[session_id] = {
            "frame": frame.copy(),
            "objects": {obj.object_id: obj for obj in objects},
            "selected": status.get("selected"),
        }
        _PICKER_SESSIONS["latest"] = _PICKER_SESSIONS[session_id]
        while len(_PICKER_SESSIONS) > _PICKER_SESSION_LIMIT + 1:
            oldest = next((key for key in _PICKER_SESSIONS if key != "latest"), None)
            if oldest is None:
                break
            _PICKER_SESSIONS.pop(oldest, None)

    return {
        "session_id": session_id,
        "count": len(objects),
        "elements": [obj.json() for obj in objects],
        "selected": status.get("selected"),
        **view_info,
        "next": "看图挑出目标编号 [id]，调 pick_ui_object(object_id=id, action=\"crop\", game_id=..., output_name=...) 直接精确切图；也可直接用 action=\"click\" 试点击。",
        "view_jpeg": view_bytes,
    }


def _may_pick(selected: object) -> bool:
    """编号是谁都能报的，先看这个人能不能看认编号时的那台电脑。"""
    source = str(selected.get("id") or "") if isinstance(selected, dict) else ""
    if _caller() is None:
        return True
    return _may_read(source if is_remote_source(source) else LOCAL)


def pick_ui_object(
    object_id: int = 0,
    action: str = "crop",
    game_id: str = "",
    output_name: str = "",
    *,
    x: int = -1,
    y: int = -1,
    pad: int = 2,
    overwrite: bool = False,
    session_id: str = "latest",
) -> dict[str, object]:
    """按对象选择器编号（或 PS 点选坐标 x,y）精确裁下图标素材、点击或查看坐标。"""

    from gamesight.vision.object_picker import DetectedUiObject, select_object_at_point

    clean_action = (action or "crop").strip().lower()
    if clean_action not in {"crop", "click", "inspect"}:
        raise ValueError("action 必须是 crop、click 或 inspect")

    target_obj: DetectedUiObject | None = None
    frame = None
    if int(object_id) > 0:
        with _PICKER_LOCK:
            sess = _PICKER_SESSIONS.get((session_id or "latest").strip() or "latest")
        if not sess:
            raise ValueError("还没有对象选择器会话：请先调用 detect_ui_objects 扫描画面生成编号，或传 x / y 使用 PS 点选吸附。")
        if not _may_pick(sess.get("selected")):
            raise PermissionError("这个编号是在别人的画面上认出来的，先用 detect_ui_objects 扫描现在的画面。")
        objects_map = sess["objects"]
        target_obj = objects_map.get(int(object_id))
        if target_obj is None:
            known = sorted(objects_map.keys())
            raise ValueError(f"Unknown object_id: {object_id}; 可选编号: {known}")
        frame = sess["frame"]
        if clean_action != "inspect" and (sess.get("selected") or {}).get("kind") == view_only.REMOTE_KIND:
            # 画面来源后来换回本机也不行：这些位置是别人屏幕上的
            if clean_action == "click" or _remote_status(str(sess["selected"].get("id") or "?")) is None:
                raise view_only.ViewOnlyError("这个编号是在远程画面上认出来的")
            shape, frame = frame.shape, _current_frame()[1]  # 认编号时可能是整个屏幕，只裁现在这个窗口的
            if frame.shape != shape:
                raise RuntimeError("画面大小和认编号时不一样了，重新 detect_ui_objects。")
    elif int(x) >= 0 and int(y) >= 0:
        _status, frame = _current_frame()
        target_obj = select_object_at_point(frame, int(x), int(y))
        if target_obj is None:
            raise RuntimeError(f"在点 ({x}, {y}) 附近未找到可贴边吸附的独立 UI 对象，可先调用 detect_ui_objects 扫描。")
    else:
        raise ValueError("请提供 detect_ui_objects 返回的 object_id，或提供待吸附目标中心坐标 x, y")

    frame_h, frame_w = frame.shape[:2]
    margin = max(0, min(32, int(pad)))
    cx1 = max(0, target_obj.x - margin)
    cy1 = max(0, target_obj.y - margin)
    cx2 = min(frame_w, target_obj.x + target_obj.width + margin)
    cy2 = min(frame_h, target_obj.y + target_obj.height + margin)
    cw, ch = cx2 - cx1, cy2 - cy1

    if clean_action == "inspect":
        return {
            "object": target_obj.json(),
            "padded_rect": {"x": cx1, "y": cy1, "width": cw, "height": ch},
            "click_step": f"click(x={target_obj.center_x}, y={target_obj.center_y})",
        }
    if clean_action == "click":
        probe = probe_step(f"click(x={target_obj.center_x}, y={target_obj.center_y})", game_id=game_id)
        return {
            "object": target_obj.json(),
            **probe,
        }

    if not game_id.strip():
        raise ValueError("action='crop' 时必须传 game_id")
    final_name = (output_name or "").strip() or (
        safe_id(target_obj.text, "") if target_obj.text else ""
    ) or f"obj_{target_obj.object_id}_{target_obj.kind}"
    cropped = _crop_frame_to_asset(
        frame,
        game_id,
        cx1,
        cy1,
        cw,
        ch,
        final_name,
        auto_tighten=False,
        overwrite=overwrite,
        audit_action="pick_ui_object",
    )
    return {
        "picked_object": target_obj.json(),
        **cropped,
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


_PROBE_FORBIDDEN_KINDS = {
    "run_script",
    "loop",
    "while_template",
    "while_not_template",
    "if_template",
    "if_not_template",
    "if_text",
    "if_not_text",
    "launch_process",
    "kill_process",
    "close_process",
    "close_window",
    "wait_window",
}
_GUIDE_MAX_CHARS = 20000


def _game_guide_path(game_id: str) -> Path:
    game = _game_for_id(game_id)
    if game is None:
        known = ", ".join(item.id for item in profile_registry.games()) or "(none)"
        raise ValueError(f"Unknown game id: {game_id}; games: {known}")
    paths = profile_registry.paths
    if hasattr(paths, "game_dir") and callable(paths.game_dir):
        return Path(paths.game_dir(game.id)) / "guide.md"
    return Path(paths.workspace_dir) / "games" / safe_id(game.id, "game") / "guide.md"


def get_game_guide(game_id: str) -> dict[str, object]:
    """Read the persistent UI interaction guide (hotkeys, regions, reset rules) for a game."""

    guide_path = _game_guide_path(game_id)
    if not guide_path.is_file():
        return {
            "game_id": game_id.strip(),
            "exists": False,
            "path": str(guide_path),
            "content": "",
            "hint": "该游戏还没有交互知识卡；调试出稳定的快捷键、按钮 region 或回到主界面的方法后，用 update_game_guide 记下来。",
        }
    content = guide_path.read_text(encoding="utf-8")
    return {
        "game_id": game_id.strip(),
        "exists": True,
        "path": str(guide_path),
        "content": content,
    }


def update_game_guide(game_id: str, content: str) -> dict[str, object]:
    """Save or update the persistent UI interaction guide (guide.md) for a game."""

    text = (content or "").strip()
    if len(text) > _GUIDE_MAX_CHARS:
        raise ValueError(f"Guide content exceeds {_GUIDE_MAX_CHARS} characters")
    guide_path = _game_guide_path(game_id)
    _require_edit(_game_for_id(game_id))
    guide_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = guide_path.with_suffix(".md.tmp")
    tmp_path.write_text(text + ("\n" if text else ""), encoding="utf-8")
    tmp_path.replace(guide_path)
    _audit("update_game_guide", game_id=game_id.strip(), chars=len(text))
    return {
        "game_id": game_id.strip(),
        "updated": True,
        "path": str(guide_path),
        "chars": len(text),
    }


def _frame_change_ratio(before_frame, after_frame) -> float:
    import cv2
    import numpy as np

    if before_frame is None or after_frame is None:
        return 0.0
    a = cv2.cvtColor(cv2.resize(before_frame, (320, 180), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    b = cv2.cvtColor(cv2.resize(after_frame, (320, 180), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    diff = np.abs(a.astype(np.int16) - b.astype(np.int16))
    return round(float((diff > 15).mean()), 4)


def _safe_ocr_lines(frame, lang: str = "") -> list[str]:
    try:
        from gamesight.vision.ocr import text_reader

        return [line.text for line in text_reader.read(frame, lang=lang)]
    except Exception:
        return []


def _diff_text_lines(before_lines: list[str], after_lines: list[str]) -> tuple[list[str], list[str]]:
    from gamesight.vision.ocr import normalize_text

    before_norm = {normalize_text(item) for item in before_lines if normalize_text(item)}
    after_norm = {normalize_text(item) for item in after_lines if normalize_text(item)}
    appeared = [item for item in after_lines if normalize_text(item) and normalize_text(item) not in before_norm]
    disappeared = [item for item in before_lines if normalize_text(item) and normalize_text(item) not in after_norm]
    return appeared[:25], disappeared[:25]


def probe_step(
    step: str,
    game_id: str = "",
    settle_seconds: float = 0.8,
    snap_back: bool = True,
) -> dict[str, object]:
    """Execute one atomic step without saving any script, and return before/after frame and OCR diff."""

    clean_step = (step or "").strip()
    if not clean_step:
        raise ValueError("step cannot be empty")
    kind, _params = _parse_step_expression(clean_step)
    if kind in _PROBE_FORBIDDEN_KINDS:
        raise ValueError(f"probe_step 不支持流程控制或进程启停步骤「{kind}」，请写进脚本后用 start_run 执行。")
    validation = _validate_step_list([clean_step], game_id)
    if not validation["valid"]:
        raise ValueError(json.dumps(validation, ensure_ascii=False))

    backend = _preferred_backend()
    current = _backend_status(backend)
    if current.is_running:
        raise RuntimeError(f"Execution already active ({current.runner_type}:{current.target_id}); call stop_run first.")

    game = _game_for_id(game_id) if game_id.strip() else None
    use_lang = str(getattr(game, "ocr_lang", "") or "") if game else ""

    status, before_frame = _current_frame()
    before_texts = _safe_ocr_lines(before_frame, use_lang)

    if backend == "web":
        run_resp = _web_json(
            "POST",
            "/api/scripts/step/run",
            {
                "step_expr": clean_step,
                "game_id": game.id if game else game_id.strip(),
                "snap_back": snap_back,
            },
            timeout=25.0,
        )
        executed = bool(run_resp.get("success", True))
    else:
        executed = bool(script_runner.run_single_step(clean_step, game=game, snap_back=snap_back))

    settle = max(0.0, min(5.0, float(settle_seconds)))
    if settle > 0:
        time.sleep(settle)

    _after_status, after_frame = _current_frame()
    after_texts = _safe_ocr_lines(after_frame, use_lang)
    change_ratio = _frame_change_ratio(before_frame, after_frame)
    appeared, disappeared = _diff_text_lines(before_texts, after_texts)
    screen_changed = change_ratio >= 0.02 or bool(appeared) or bool(disappeared)
    view_bytes, info = _view_image(after_frame, grid=True)

    _audit(
        "probe_step",
        step=clean_step,
        game_id=game.id if game else game_id.strip(),
        executed=executed,
        screen_changed=screen_changed,
        change_ratio=change_ratio,
    )
    return {
        "step": clean_step,
        "executed": executed,
        "settle_seconds": settle,
        "screen_changed": screen_changed,
        "change_ratio": change_ratio,
        "appeared_texts": appeared,
        "disappeared_texts": disappeared,
        "after_texts": after_texts[:30],
        "validation_warnings": validation["warnings"],
        "selected": status.get("selected"),
        **info,
        "view_jpeg": view_bytes,
    }


def _params_entry(script_ids: list[str]) -> dict[str, object]:
    declared = declared_params(profile_registry, script_ids)
    return {"params": declared} if declared else {}


def _screens_entry(game_id: str) -> dict[str, object]:
    """ensure_screen 能去的画面；没有画面规则或写坏了就不带。"""
    from gamesight.core.screen_nav import destinations
    from gamesight.vision.screens import load_rules

    try:
        found = destinations(load_rules(Path(profile_registry.paths.workspace_dir), game_id))
    except (AttributeError, OSError, ValueError, KeyError, TypeError):
        return {}
    return {"screens": {rule.id: rule.name for rule in found}} if found else {}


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
            **_params_entry([item.id]),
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
            **_params_entry(task_script_ids(item)),
        }
        for item in profile_registry.tasks()
    ]
    games = [
        {
            "id": item.id,
            "name": item.name,
            "process_name": item.process_name,
            "can_launch": bool(getattr(item, "launch_path", "") or getattr(item, "launch_script", "")),
            "reference_resolution": getattr(item, "reference_resolution", "") or None,
            "window_size_lock": getattr(item, "window_size", "") or None,
            "ocr_lang": getattr(item, "ocr_lang", "") or "auto",
            **({"remote_only": True} if remote_only(item) else {}),
            "editable": _may_edit(item),
            **_screens_entry(item.id),
        }
        for item in profile_registry.games()
    ]
    return {
        "version": __version__,
        "runs_on": _runs_on(),
        **({} if _only_remote() else {"workspace": str(profile_registry.paths.workspace_dir)}),
        "note": (
            "start_run 只接受 scripts[]/tasks[] 中出现的 id；game_id 仅表示脚本绑定的游戏，不能作为 start_run 的目标。"
            "runs_on 是现在开始跑会动哪台电脑，下面列的只是有哪些脚本，不代表那台电脑上装了、开着这些游戏。"
            "要在用户自己的电脑上跑，先在那台上打开游戏，再 request_remote_control(game_id)，同意后 start_run。"
            "这台服务器上的游戏没开时用 launch_game(game_id) 启动。"
            "games[] 里 remote_only 的只能在远程电脑上跑；editable 是能不能改它的脚本和素材。"
            "带 params 的可以在 start_run 时传值，只对那一次运行有效，不用改脚本或长期设置。"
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
    from_script: str = "",
    params: dict[str, Any] | None = None,
    assist: bool = True,
    assist_timeout_seconds: float = 180.0,
) -> dict[str, object]:
    """Start a script or task by id; fails when another execution is already active.

    Returns state="submitted" plus an async_continuation block: follow its
    poll_tool/poll_args and retry_after to poll get_run_result (long-poll via
    wait_seconds); do not tight-loop.
    """

    _require_agent_access()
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

    from_script = from_script.strip()
    if from_script:
        members = [str(item.get("script_id")) for item in task.scripts if isinstance(item, dict)] if task else []
        if from_script not in members:
            raise ValueError(f"from_script 只能填任务里的脚本 id：{', '.join(members) or '（这个目标不是任务）'}")

    kind = "script" if script is not None else "task"
    params = dict(params or {})
    resolve_params(
        declared_params(profile_registry, [target_id] if script is not None else task_script_ids(task, from_script)), params
    )
    run_id = _new_run_id(target_id)
    launch = _launch_options(run_id, assist, assist_timeout_seconds)
    notes: dict[str, object] = {}
    if _only_remote():
        log_since_id = 0  # 日志里混着别人的，这种运行的结果都从报告里拿
    elif backend == "web":
        log_since_id = _web_log_cursor()
    else:
        recent = log_service.list(limit=1)
        log_since_id = recent[-1].id if recent else 0
    _audit("start_run", run_id=run_id, target_id=target_id, kind=kind, params=params)
    _remember_run(
        run_id,
        {
            "kind": kind,
            "target_id": target_id,
            "target_name": profile.name,
            "queued_at": time.time(),
            "prev_started_at": float(current.started_at or 0.0),
            "log_since_id": log_since_id,
            "backend": backend,
            "result": None,
            "assist": bool(assist),
        },
    )
    source = str(capture_manager.selected.id) if backend != "web" and view_only.is_remote(capture_manager.selected) else ""
    if backend == "web":
        try:
            encoded_target = quote(target_id, safe="")
            if script is not None:
                started = _web_json("POST", f"/api/scripts/{encoded_target}/run", {"params": params, **launch})
                extra = {"step_count": len(script.steps)}
            else:
                resume = f"?{urlencode({'from_script': from_script})}" if from_script else ""
                started = _web_json("POST", f"/api/tasks/{encoded_target}/run{resume}", {"params": params, **launch})
                extra = {"script_count": len(task.scripts)}
            notes = _old_web_note(started)
            source = str(started.get("source") or "")
        except Exception:
            _RUN_HISTORY.pop(run_id, None)
            if run_id in _RUN_ORDER:
                _RUN_ORDER.remove(run_id)
            raise
    elif script is not None:
        threading.Thread(
            target=script_runner.run_script, args=(script,), kwargs={"params": params, "options": RunOptions(**launch)}, name=f"mcp-run-{target_id}", daemon=True
        ).start()
        extra = {"step_count": len(script.steps)}
    else:
        mapping = {item.id: item for item in profile_registry.scripts()}
        options = {"from_script": from_script, "params": params, "options": RunOptions(**launch)}
        threading.Thread(
            target=script_runner.run_task, args=(task, mapping), kwargs=options, name=f"mcp-run-{target_id}", daemon=True
        ).start()
        extra = {"script_count": len(task.scripts)}
    if source:
        _RUN_HISTORY[run_id]["source"] = source
        _remember_run(run_id, _RUN_HISTORY[run_id])
    return {
        "started": True,
        "run_id": run_id,
        "kind": kind,
        "target_id": target_id,
        "name": profile.name,
        **({"params": params} if params else {}),
        "runs_on": _where(source),
        "state": "submitted",
        "execution_backend": backend,
        **extra,
        **notes,
        "async_continuation": _async_continuation("submitted", run_id, terminal=False, assist=bool(assist) and not notes),
    }


def _launch_options(run_id: str, assist: bool, timeout_seconds: float) -> dict[str, Any]:
    return {"run_id": run_id, "trigger": "mcp", "assist": bool(assist), "assist_timeout_seconds": float(timeout_seconds)}


_OLD_WEB_MESSAGE = "正在运行的 GameSight WebUI 是旧版本，没有运行报告和协助操作的接口；请用户重启 WebUI 后再用。"


def _old_web_note(started: dict[str, object]) -> dict[str, object]:
    """旧版 WebUI 会照常运行，但不认识这些选项，返回里也没有 run_id。"""
    return {} if started.get("run_id") else {"assist_available": False, "warning": _OLD_WEB_MESSAGE + "这次运行照常进行，失败时不会求助。"}


def stop_run() -> dict[str, object]:
    """Stop the currently running script or task."""
    backend = str(_RUN_HISTORY.get(_RUN_ORDER[-1], {}).get("backend", "")) if _RUN_ORDER else ""
    if backend not in {"local", "web"} or _caller() is not None:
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


def _adopt_external_run() -> str:
    """执行器里最近一次运行不是从这里启动的（WebUI 点的、定时触发的），补一条记录，免得拿更早的运行当最近一次。"""
    try:
        backend = _preferred_backend()
        status = _backend_status(backend)
    except Exception:
        return ""
    if not status.target_id or not status.started_at:
        return ""
    latest = max(
        (meta for meta in (*_load_persisted_runs().values(), *_RUN_HISTORY.values())),
        key=lambda meta: float(meta.get("queued_at", 0.0) or 0.0),
        default=None,
    )
    # 从这里启动的运行，登记时间总在真正开始之前一点
    if latest is not None and status.started_at - float(latest.get("queued_at", 0.0) or 0.0) < _START_GRACE_SECONDS:
        return ""
    if status.run_id and _get_run_meta(status.run_id) is not None:
        return status.run_id
    run_id = status.run_id or _new_run_id(status.target_id)
    _remember_run(
        run_id,
        {
            "kind": status.runner_type or "script",
            "target_id": status.target_id,
            "target_name": status.target_name,
            "queued_at": float(status.started_at),
            "prev_started_at": 0.0,
            "log_since_id": _log_id_before(backend, status.started_at),
            "backend": backend,
            "result": None,
            "assist": status.assist_enabled,
            **({"source": status.source} if status.source else {}),
        },
    )
    return run_id


def _log_id_before(backend: str, started_at: float) -> int:
    """这次运行开始之前最后一条日志的 id。"""
    if backend != "web" or _only_remote():
        return 0
    began = datetime.fromtimestamp(started_at - 1).strftime("%Y-%m-%d %H:%M:%S")
    try:
        logs = _web_json("GET", "/api/logs?limit=0").get("logs")
    except Exception:
        return 0
    before = [
        int(entry.get("id", 0))
        for entry in (logs if isinstance(logs, list) else [])
        if isinstance(entry, dict) and f"{entry.get('date', '')} {entry.get('timestamp', '')}" < began
    ]
    return max(before, default=0)


def get_run_result(run_id: str = "", wait_seconds: float = 0) -> dict[str, object]:
    """结果里写明是哪台电脑上的，说起来才不会张冠李戴。"""
    result = _run_result(run_id, wait_seconds)
    report = result.get("report")
    source = result.get("source") or (report.get("source") if isinstance(report, dict) else "") or (_get_run_meta(str(result.get("run_id") or "")) or {}).get("source")
    if not source and not _may_read(LOCAL):  # 不给他看细节的，也不猜是哪台
        return result
    return {**result, "runs_on": _where(str(source or ""))}


def _run_result(run_id: str = "", wait_seconds: float = 0) -> dict[str, object]:
    """Fetch a run outcome (default: latest run).

    Returns immediately when wait_seconds is 0 (recommended for non-blocking polling).
    Waits up to wait_seconds (capped at 40, below the client's request timeout) for completion.

    While state is running the response carries async_continuation pointing back
    at this tool: poll again using its poll_args and honor retry_after instead of
    tight-looping. Once terminal is true, stop polling.
    """
    key = run_id.strip() or _adopt_external_run() or (_RUN_ORDER[-1] if _RUN_ORDER else "")
    if not key:
        persisted = _load_persisted_runs()
        if persisted:
            key = list(persisted.keys())[-1]
    if not key:
        raise ValueError("No run has been started yet; call start_run first.")
    meta = _get_run_meta(key)
    if meta is None and not _may_read(LOCAL):
        return _result_from_report(key) or _text_only(key)
    if meta is None:
        disk_res = _check_disk_artifact_result(key)
        if disk_res is not None:
            return disk_res
        reported = _result_from_report(key)
        if reported is not None:
            return reported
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
        disk_res = _check_disk_artifact_result(run_id) if _may_read(LOCAL) else None
        if disk_res is not None:
            return disk_res
        raise ValueError(f"Unknown run id: {run_id}")

    # 对着远程跑的结果不缓存也不存盘：每次按现在的权限给
    source = str(meta.get("source") or "")
    if not _may_read(source):
        return _text_only(run_id)
    cached = meta.get("result")
    if isinstance(cached, dict) and not source:
        return cached

    disk_res = _check_disk_artifact_result(run_id) if not source else None
    if disk_res is not None and isinstance(disk_res, dict):
        meta["result"] = disk_res
        _remember_run(run_id, meta)
        return disk_res

    backend = str(meta.get("backend", "local"))
    status = _backend_status(backend)
    # 新版执行器会报自己的 run_id，按它对；旧版只能按目标猜
    matched = status.run_id == run_id if status.run_id else bool(status.target_id) and status.target_id == meta["target_id"]
    if matched and status.source and not source:
        source = meta["source"] = status.source
    if (_limited.get() and (matched or _caller() is None) and backend == "web") or not _may_read(source):
        return _text_only(run_id)
    base = {
        "run_id": run_id,
        "kind": meta["kind"],
        "target_id": meta["target_id"],
        "target_name": meta["target_name"],
    }
    if matched and status.is_running and status.assist:
        return _needs_help(run_id, base, status)
    if matched and status.is_running:
        return {
            **base,
            "state": "running",
            "paused": status.is_paused,
            "total_steps": status.total_steps,
            "step_index": status.current_step_index,
            "step_hint": status.current_step_hint,
            "elapsed_seconds": status.elapsed_seconds,
            "async_continuation": _async_continuation("running", run_id, terminal=False, assist=status.assist_enabled),
        }
    prev_started_at = float(meta.get("prev_started_at", 0.0) or 0.0)
    queued_at = float(meta.get("queued_at", 0.0) or 0.0)
    is_fresh_status = (
        status.started_at > prev_started_at + 1e-6
        if prev_started_at > 0
        else status.started_at >= queued_at - 2.0
    )
    if matched and status.status in _TERMINAL_STATES and (is_fresh_status or status.started_at == 0.0):
        return _keep_result(run_id, meta, _build_terminal_result(run_id, meta, status))
    report = _fetch_report(run_id, backend)
    if report is not None and not _may_read(str(report.get("source") or "")):
        return _text_only(run_id)
    if report is not None and report.get("outcome") != "running":
        # 执行器已经在跑别的，或 WebUI 重启过；报告里有这次的结局
        meta["source"] = str(report.get("source") or "")
        return _keep_result(run_id, meta, _build_terminal_result(run_id, meta, _status_from_report(report), report))
    if time.time() - float(meta["queued_at"]) <= _START_GRACE_SECONDS:
        return {
            **base,
            "state": "running",
            "note": "等待执行线程启动",
            "async_continuation": _async_continuation("running", run_id, terminal=False, assist=bool(meta.get("assist"))),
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


def _keep_result(run_id: str, meta: dict[str, object], built: dict[str, object]) -> dict[str, object]:
    if not meta.get("source"):
        meta["result"] = built
        _remember_run(run_id, meta)
    return built


_TEXT_ONLY_NOTE = "这次运行的画面、认出的字和报错细节只给能看那台电脑的人，这里只有文字状态。要细节就在他的对话里再调一次 get_run_result。"


def _text_only(run_id: str) -> dict[str, object]:
    """看不了那台电脑的人（包括没说是谁的程序代查）只拿到文字状态。"""
    if _is_mcp_console_entrypoint() and _web_status() is not None:
        try:
            found: dict[str, Any] | None = _web_json("GET", f"/api/runs/{quote(run_id, safe='')}/outcome")
        except RuntimeError as error:
            if "(404)" not in str(error):
                raise
            found = None
    else:
        found = script_runner.run_outcome(run_id)
    if found is None:
        meta = _get_run_meta(run_id)
        if meta is not None and time.time() - float(meta["queued_at"]) <= _START_GRACE_SECONDS:  # type: ignore[arg-type]
            return {"run_id": run_id, "state": "running", "note": "等待执行线程启动", "async_continuation": _async_continuation("running", run_id, terminal=False)}
        raise ValueError(f"Unknown run id: {run_id}")
    base = {key: found.get(key) for key in ("run_id", "kind", "target_id", "target_name", "elapsed_seconds", "step_index", "total_steps", "paused") if key in found}
    outcome, asking = str(found.get("outcome")), str(found.get("needs_help") or "")
    if outcome == "running":
        state = "needs_help" if asking else "running"
        return {
            **base,
            "state": state,
            "note": ("脚本停着等人处理。" if asking else "") + _TEXT_ONLY_NOTE,
            "async_continuation": _async_continuation(
                state, run_id, terminal=False, assist=bool(found.get("assist_enabled")), attention_id=asking
            ),
        }
    state = {"failed": "failed", "cancelled": "stopped"}.get(outcome, "completed")
    return {
        **base,
        "state": state,
        "outcome": outcome,
        "success": outcome == "succeeded",
        "note": _TEXT_ONLY_NOTE,
        "async_continuation": _async_continuation(state, run_id, terminal=True),
    }


def _fetch_report(run_id: str, backend: str, *, wait_finished: bool = False) -> dict[str, object] | None:
    """这次运行的报告；旧版 WebUI、旧运行没有，返回 None。"""
    for attempt in range(8):
        try:
            if backend == "web":
                report = _web_json("GET", f"/api/runs/{quote(run_id, safe='')}")
            else:
                report = script_runner.live_report(run_id) or run_reports.get(run_id)
        except Exception:
            return None
        if not isinstance(report, dict) or report.get("run_id") != run_id:
            return None
        # 状态先变成结束，执行线程随后才给报告收尾，中间隔着归还焦点之类的一两秒
        if not wait_finished or report.get("outcome") != "running" or attempt == 7:
            return report
        time.sleep(0.4)
    return None


def _result_from_report(run_id: str) -> dict[str, object] | None:
    """不是从这里启动的运行：只要有报告就能查。"""
    backend = _preferred_backend()
    report = _fetch_report(run_id, backend)
    if report is None:
        return None
    if not _may_read(str(report.get("source") or "")):
        return _text_only(run_id)
    meta: dict[str, object] = {
        "source": report.get("source") or "",
        "kind": report.get("target_type"),
        "target_id": report.get("target_id"),
        "target_name": report.get("target_name"),
        "queued_at": float(report.get("started_at") or 0.0),  # type: ignore[arg-type]
        "backend": backend,
    }
    if report.get("outcome") != "running":
        return _build_terminal_result(run_id, meta, _status_from_report(report), report)
    status = _backend_status(backend)
    base = {"run_id": run_id, "kind": meta["kind"], "target_id": meta["target_id"], "target_name": meta["target_name"]}
    if status.run_id == run_id and status.assist:
        return _needs_help(run_id, base, status)
    return {
        **base,
        "state": "running",
        "elapsed_seconds": report.get("duration_seconds"),
        "async_continuation": _async_continuation(
            "running", run_id, terminal=False, assist=status.run_id == run_id and status.assist_enabled
        ),
    }


def _status_from_report(report: dict[str, object]) -> ExecutionStatus:
    outcome = str(report.get("outcome"))
    names = {"succeeded": "completed", "cancelled": "stopped"}
    scripts = [
        {
            "script_id": item.get("script_id"),
            "name": item.get("name"),
            "outcome": names.get(str(item.get("status")), item.get("status")),
            **({"reason": item["reason"]} if item.get("reason") else {}),
        }
        for item in report.get("scripts") or []  # type: ignore[union-attr]
        if isinstance(item, dict)
    ]
    return ExecutionStatus(
        runner_type=str(report.get("target_type")),
        target_id=str(report.get("target_id")),
        target_name=str(report.get("target_name")),
        status={"failed": "failed", "cancelled": "stopped"}.get(outcome, "completed"),
        error_message=str(report.get("outcome_reason") or "") or None if outcome in {"failed", "cancelled"} else None,
        started_at=float(report.get("started_at") or 0.0),  # type: ignore[arg-type]
        elapsed_seconds=float(report.get("duration_seconds") or 0.0),  # type: ignore[arg-type]
        script_outcomes=scripts,
        run_id=str(report.get("run_id")),
    )


_ASSIST_NEXT = (
    "脚本停在原地等处理。先看截图判断卡在哪：对照失败的那一步，想清楚它要的是哪个画面、从现在这里怎么过去。"
    "能处理就用 assist_act 点几下把画面弄好（有字的点文字，没字的图标点截图上的编号；"
    "翻页签、开关菜单这类能退回来的，不确定也可以试几次，页签常常只有图标没有字），"
    "再用 assist_finish 说接下来怎么办：retry 重试这一步，continue 这一步已经完成、接着往下走，skip_script 跳过这个脚本，abort 中断。"
    "付费、抽卡、分解丢弃、账号设置、登录验证的界面不要点，abort 或 skip_script 后告诉用户。之后接着用 get_run_result 等结果。"
)


_CHOICE_NEXT = (
    "脚本没有卡住，是拿不准选哪个，请你定。按 assist.reason 里的阵容、金币和各选项的效果选一个，"
    "只调用一次 assist_finish：resolution 写 continue，choice 写选项编号（从 1 开始），note 写一句理由。"
    "不用点画面，脚本自己会点。过了 expires_at 没回，脚本就按本地规则选。之后接着用 get_run_result 等结果。"
)


def _needs_help(run_id: str, base: dict[str, object], status: ExecutionStatus) -> dict[str, object]:
    assist = _absolute_assist(status.assist)
    return {
        **base,
        "state": "needs_help",
        "paused": status.is_paused,
        "total_steps": status.total_steps,
        "step_index": status.current_step_index,
        "elapsed_seconds": status.elapsed_seconds,
        "assist": assist,
        "next": _CHOICE_NEXT if assist.get("options") else _ASSIST_NEXT,
        "async_continuation": _async_continuation(
            "needs_help", run_id, terminal=False, attention_id=str(assist.get("id", "")), choice=bool(assist.get("options"))
        ),
    }


def _absolute_assist(assist: dict[str, Any] | None) -> dict[str, Any]:
    result = dict(assist or {})
    if str(result.get("screenshot_url") or "").startswith("/"):
        result["screenshot_url"] = f"{_WEB_API_BASE}{result['screenshot_url']}"
    return result


def _assist_view(assist_id: str) -> bytes:
    """求助现场的截图，图标标了编号；拿不到就不附图。"""
    try:
        import cv2
        import numpy as np

        from gamesight.vision.icon_marks import ASSIST_MAX_SIDE

        if _preferred_backend() == "web":
            raw = _web_bytes(f"/api/execution/assist/{quote(assist_id, safe='')}/screenshot?marked=1")
        else:
            _require_agent_access()
            raw = script_runner.assist_screenshot(assist_id, marked=True)
        frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR) if raw else None
        return _view_image(frame, grid=False, max_side=ASSIST_MAX_SIDE)[0] if frame is not None else b""
    except Exception:
        return b""


# 服务端最多等约 47 秒（等动作开始 + 等新画面），再留一点余量；调用方对单次请求一般 60 秒超时
_ASSIST_HTTP_SECONDS = 52.0


def _assist_request(assist_id: str, verb: str, payload: dict[str, object]) -> dict[str, object]:
    try:
        return _web_json(
            "POST", f"/api/execution/assist/{quote(assist_id, safe='')}/{verb}", payload, timeout=_ASSIST_HTTP_SECONDS
        )
    except RuntimeError as error:
        if "(404)" in str(error) and "Not Found" in str(error) or "(405)" in str(error):
            raise RuntimeError(_OLD_WEB_MESSAGE) from error
        raise


def assist_act(
    run_id: str,
    assist_id: str,
    action: str,
    note: str = "",
    x: float | None = None,
    y: float | None = None,
    text: str = "",
    key: str = "",
    dx: float = 0,
    dy: float = 0,
    seconds: float = 0,
    mark: int = 0,
) -> dict[str, object]:
    """Perform one bounded input action while that run is waiting for help."""

    _require_agent_access()
    if not run_id.strip() or not assist_id.strip():
        raise ValueError("run_id 和 assist_id 都要填，从 get_run_result 的 run_id 和 assist.id 拿")
    params: dict[str, Any] = {"x": x, "y": y, "text": text, "key": key, "dx": dx, "dy": dy, "seconds": seconds, "mark": mark}
    _audit("assist_act", run_id=run_id, assist_id=assist_id, input=action, note=note, **{k: v for k, v in params.items() if v})
    if _preferred_backend() == "web":
        result = _assist_request(assist_id.strip(), "act", {"run_id": run_id.strip(), "action": action, "note": note, **params})
    else:
        try:
            result = script_runner.assist_act(run_id.strip(), assist_id.strip(), action, note=note, **params)
        except AssistError as error:
            raise RuntimeError(str(error)) from error
    result = {**result, "run_id": run_id, "assist_id": assist_id}
    if isinstance(result.get("assist"), dict):
        # 识别文字外层已经有一份
        result["assist"] = {k: v for k, v in _absolute_assist(result["assist"]).items() if k != "seen_text"}
    return result


def assist_finish(run_id: str, assist_id: str, resolution: str, note: str = "", choice: int = 0) -> dict[str, object]:
    """Tell a waiting run how to go on."""

    _require_agent_access()
    if not run_id.strip() or not assist_id.strip():
        raise ValueError("run_id 和 assist_id 都要填，从 get_run_result 的 run_id 和 assist.id 拿")
    _audit("assist_finish", run_id=run_id, assist_id=assist_id, resolution=resolution, note=note, choice=choice)
    if _preferred_backend() == "web":
        payload: dict[str, object] = {"resolution": resolution, "note": note, "run_id": run_id.strip(), "by": "agent"}
        if choice:
            payload["choice"] = choice
        result = _assist_request(assist_id.strip(), "finish", payload)
    else:
        try:
            result = script_runner.assist_finish(assist_id.strip(), resolution, note=note, run_id=run_id.strip(), choice=choice)
        except AssistError as error:
            raise RuntimeError(str(error)) from error
    # 只靠步骤里写了 ask_agent 才求助的运行，assist_enabled 是 False
    enabled = bool(result.pop("assist_enabled", False))
    return {**result, "async_continuation": _async_continuation("running", run_id.strip(), terminal=False, assist=enabled)}


def list_runs(game_id: str = "", limit: int = 10, before: float = 0, stats_days: float = 0) -> dict[str, object]:
    """Recent run reports, newest first, optionally with totals."""
    listing = _list_runs(game_id, limit, before, stats_days)
    runs = [{**item, "runs_on": _where(str(item.get("source") or ""))} for item in listing.get("runs") or []]
    return {**listing, "runs": runs}


def _list_runs(game_id: str, limit: int, before: float, stats_days: float) -> dict[str, object]:
    limit = max(1, min(50, int(limit)))
    if _preferred_backend() != "web":
        listing = run_reports.list(game_id=game_id, limit=limit, before=before)
        return {**listing, **({"stats": run_reports.stats(game_id=game_id, days=stats_days)} if stats_days > 0 else {})}
    try:
        query = urlencode({"game_id": game_id, "limit": limit, "before": before})
        listing = _web_json("GET", f"/api/runs?{query}", timeout=15.0)
        if stats_days > 0:
            query = urlencode({"game_id": game_id, "days": stats_days})
            listing["stats"] = _web_json("GET", f"/api/runs/stats?{query}", timeout=15.0)
        return listing
    except RuntimeError as error:
        if "(404)" in str(error):
            raise RuntimeError(_OLD_WEB_MESSAGE) from error
        raise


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
        reason = status.error_message or ""
        return "cancelled", reason if reason and "手动" not in reason else "运行被手动停止。"
    if status.status != "completed":
        return "failed", f"运行中断：{status.error_message or '未知错误'}"
    skipped = [item for item in scripts if item.get("outcome") == "skipped"]
    if skipped:
        names = "、".join(str(item.get("name") or item.get("script_id")) for item in skipped)
        return "partial", f"跑完了，但 {len(skipped)} 个脚本中途跳过没做成：{names}。不能说全部完成。"
    step_skipped = [item for item in scripts if int(item.get("skipped_steps") or 0) > 0]
    if step_skipped:
        total_skips = sum(int(item.get("skipped_steps") or 0) for item in step_skipped)
        names = "、".join(str(item.get("name") or item.get("script_id")) for item in step_skipped)
        return "succeeded", f"全部脚本执行到了最后一步，但 {names} 中间有 {total_skips} 步未命中被 skip，请核查实际效果。"
    return "succeeded", "全部脚本都执行到了最后一步。"


def _rescue_hint(meta: dict[str, object], status: ExecutionStatus, scripts: list[dict[str, object]]) -> dict[str, object]:
    """中断时告诉调用方停在哪、怎么把画面处理好、从哪里接着跑。"""
    hint: dict[str, object] = {}
    if status.stuck_at:
        hint["stuck_at"] = status.stuck_at
    failed = next((str(item.get("script_id")) for item in reversed(scripts) if item.get("outcome") == "failed"), "")
    args: dict[str, object] = {"target_id": meta["target_id"]}
    if meta.get("kind") == "task" and failed:
        args["from_script"] = failed
    if status.params:
        args["params"] = dict(status.params)
    hint["resume"] = meta.get("resume") or {"tool": "start_run", "args": args}
    hint["next"] = (
        "看 stuck_at 和截图判断卡在哪。画面能处理的，用 probe_step 一步步退回正常画面"
        "（先试 ensure_screen(screen=\"world\")），再按 resume 从中断处接着跑；"
        "登录、验证码、付费、抽卡、删除这类画面不要动，告诉用户来处理。同一处接着跑两次还失败就停下汇报。"
    )
    if status.game_hung:
        _restart_hint(hint, meta, status, failed)
    return hint


def _restart_hint(hint: dict[str, object], meta: dict[str, object], status: ExecutionStatus, failed: str) -> None:
    """游戏卡死：画面点不动，只能关掉重开，再从能打开游戏的地方接着跑。"""
    listed = profile_registry.scripts() if meta.get("kind") == "script" else profile_registry.tasks()
    target = next((item for item in listed if item.id == meta["target_id"]), None)
    game = _game_for_id(str(getattr(target, "game_id", "") or ""))
    if game is None:
        hint["next"] = "游戏卡死了，点什么都没有反应：先用 close_game 关掉游戏，重新打开后再按 resume 接着跑。"
        return
    again = "启动时已经自动关掉重开过一次，还是卡死；先告诉用户，用户要再试才继续。" if status.relaunches else ""
    if failed in launch_phase(profile_registry, game) or meta["target_id"] == game.launch_script:
        resume = hint["resume"]
        if isinstance(resume, dict) and isinstance(resume.get("args"), dict):
            resume["args"].pop("from_script", None)
        steps = f'close_game(game_id="{game.id}") 关掉游戏，再按 resume 从头跑（会重新打开游戏）'
    else:
        steps = (
            f'close_game(game_id="{game.id}") 关掉游戏，launch_game(game_id="{game.id}") 重新打开、等它成功，'
            "再按 resume 从中断处接着跑"
        )
    hint["next"] = f"游戏卡死了，点什么都没有反应，不用再看画面。{again}处理办法：{steps}。"


class _NotKept(Exception):
    pass


def _build_terminal_result(
    run_id: str, meta: dict[str, object], status: ExecutionStatus, report: dict[str, object] | None = None
) -> dict[str, object]:
    """report：执行器里已经不是这次运行时传进来，警告和错误也从里面拿，日志里混着后来的运行。"""
    from_report = report is not None
    if report is None and status.run_id == run_id:
        report = _fetch_report(run_id, str(meta.get("backend", "local")), wait_finished=True)
        # 对着远程跑的，日志里混着别的；警告和错误从报告里拿
        from_report = report is not None and bool(meta.get("source"))
    if from_report:
        found = [item for item in report.get("issues") or [] if isinstance(item, dict)]  # type: ignore[union-attr]
        records = [(str(item.get("level", "")).upper(), str(item.get("message", ""))) for item in found]
        lines = [f"[{level}] {message}" for level, message in records]
    elif meta.get("source"):
        records, lines = [], []
    elif meta.get("backend") == "web":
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
    if status.relaunches:
        summary = f"启动时游戏卡死过，已自动关掉重开 {status.relaunches} 次。{summary}"
    if status.recoveries:
        reasons = "、".join(dict.fromkeys(str(item.get("reason")) for item in status.recoveries))
        summary = f"途中游戏断过，已自动恢复 {len(status.recoveries)} 次（{reasons}）。{summary}"
    issues = [
        message[:_LOG_MESSAGE_CHARS]
        for level, message in records
        if level in {"WARN", "WARNING", "ERROR"} and message
    ][:_MAX_ISSUES]
    snapshot: str | None = None
    try:
        snapshot = status.error_screenshot or (
            None if from_report or meta.get("backend") == "web" else _capture_error_snapshot(capture_manager)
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
        **({"report": brief_report(report)} if report is not None else {}),
    }
    if outcome == "failed":
        payload.update(_rescue_hint(meta, status, scripts))
    try:
        if meta.get("source"):  # 别人屏幕上的字不另外存文件
            raise _NotKept
        saved = mcp_artifacts.save_run_artifacts(run_id, result=payload, log_lines=lines, screenshot_data_uri=snapshot)
        files = saved["files"]
        base_url = mcp_artifacts.artifact_base_url() + mcp_artifacts.artifact_path(run_id)
        payload.update(
            {
                "result_url": f"{base_url}/{files['result']}",
                "log_url": f"{base_url}/{files['report']}",
                "screenshot_url": (
                    f"{base_url}/{files['screenshot']}" if "screenshot" in files else None
                ),
                "artifact_dir": saved["directory"],
            }
        )
        if "screenshot" in files:
            payload["screenshot_path"] = str(Path(saved["directory"]) / files["screenshot"])
    except _NotKept:
        pass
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
    description="列出所有游戏、脚本和任务（id、名称、步骤数、是否启用、可调参数 params）。start_run / inspect_script 等用的 id 都从这里拿。",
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
        "params 声明启动时可调的参数（写法见 step_reference），不传就保持原样。"
    ),
)
async def _mcp_update_script(
    script_id: str,
    steps: list[str],
    expected_revision: str = "",
    name: str = "",
    description: str | None = None,
    params: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: update_script(script_id, steps, expected_revision, name, description, params)
    )


@mcp.tool(
    name="create_script",
    description="为某个游戏新建一个脚本（校验通过才创建，默认启用）。script_id 可不填自动生成。新建后可用 create_task / update_task 排进任务。",
)
async def _mcp_create_script(
    game_id: str,
    name: str,
    steps: list[str],
    description: str = "",
    script_id: str = "",
    params: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: create_script(game_id, name, steps, description, script_id, params))


@mcp.tool(
    name="create_task",
    description="为某个游戏新建一个任务：按顺序跑它的几个脚本（script_ids 要已经存在）。拼成「每日」这类一整套时用，以后用 update_task 改。",
)
async def _mcp_create_task(game_id: str, name: str, script_ids: list[str], description: str = "") -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: create_task(game_id, name, script_ids, description))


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


@mcp.tool(name="list_assets", description="列出某个游戏的模板素材（支持按 category=ui|character|hud 筛选，返回 asset://id、人物元数据等）。")
async def _mcp_list_assets(game_id: str, category: str = "") -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_assets(game_id, category=category))


@mcp.tool(name="get_asset_image", description="看一张模板素材的图片（返回图片内容）和尺寸。")
async def _mcp_get_asset_image(game_id: str, asset_ref: str) -> CallToolResult:
    metadata, path = await anyio.to_thread.run_sync(lambda: get_asset_image(game_id, asset_ref))
    return CallToolResult(content=[_json_text(metadata), Image(path=path).to_image_content()])


@mcp.tool(
    name="crop_asset",
    description="从已有模板图里再裁一块并注册成素材（坐标是那张模板图内的像素），会直接返回裁出的实图和上下文红框供确认。",
)
async def _mcp_crop_asset(
    game_id: str,
    asset_ref: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
    overwrite: bool = False,
    category: str = "ui",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(
        lambda: crop_asset(
            game_id,
            asset_ref,
            x,
            y,
            width,
            height,
            output_name,
            overwrite=overwrite,
            category=category,
            character_id=character_id,
            character_name=character_name,
            role=role,
            variant=variant,
        )
    )
    preview = result.pop("preview_jpeg", b"")
    context = result.pop("context_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if preview:
        content.append(_jpeg_content(preview))
    if context:
        content.append(_jpeg_content(context))
    return CallToolResult(content=content)


@mcp.tool(
    name="capture_crop_asset",
    description=(
        "从当前游戏画面（原始分辨率）裁一块注册成模板素材。"
        "会返回【裁出实图】+【带红框/青色建议框和25px精细网格的上下文图】供一眼核对是否切准；"
        "传 auto_tighten=true 可自动吸附到区域内的独立前景图标框；发现切偏可用 overwrite=true 直接同名重裁覆盖。"
        "强烈建议先用 capture_snapshot(x, y, width=400, height=300) 局部放大数清 25px 网格后再裁。"
    ),
)
async def _mcp_capture_crop_asset(
    game_id: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_name: str,
    auto_tighten: bool = False,
    overwrite: bool = False,
    category: str = "ui",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(
        lambda: capture_crop_asset(
            game_id,
            x,
            y,
            width,
            height,
            output_name,
            auto_tighten=auto_tighten,
            overwrite=overwrite,
            category=category,
            character_id=character_id,
            character_name=character_name,
            role=role,
            variant=variant,
        )
    )
    preview = result.pop("preview_jpeg", b"")
    context = result.pop("context_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if preview:
        content.append(_jpeg_content(preview))
    if context:
        content.append(_jpeg_content(context))
    return CallToolResult(content=content)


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
    name="detect_ui_objects",
    description=(
        "【PS 式对象选择器第一步】扫描当前画面（或指定 region/坐标区域）上的独立图标、按钮和文字块，"
        "沿前景轮廓贴边框出并标上从左到右的 [1], [2], [3]... 编号。"
        "比目测数像素网格精准得多：看到编号后直接调 pick_ui_object(object_id=...) 即可一像素不差地切图或点击。"
        "region 为画面比例「x y 宽 高」（如右上角 '0.65 0 0.35 0.2'），局部扫描能把小图标放大看得更清楚。"
    ),
)
async def _mcp_detect_ui_objects(
    game_id: str = "",
    region: str = "",
    x: int = 0,
    y: int = 0,
    width: int = 0,
    height: int = 0,
    include_ocr: bool = False,
    max_objects: int = 45,
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(
        lambda: detect_ui_objects(
            game_id=game_id,
            region=region,
            x=x,
            y=y,
            width=width,
            height=height,
            include_ocr=include_ocr,
            max_objects=max_objects,
        )
    )
    view = result.pop("view_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if view:
        content.append(_jpeg_content(view))
    return CallToolResult(content=content)


@mcp.tool(
    name="pick_ui_object",
    description=(
        "【PS 式对象选择器第二步】支持两种方式精准选取图标/按钮：\n"
        "1) 传 object_id（来自 detect_ui_objects 图上的 [编号]），复用同一原帧零误差贴边裁剪或点击；\n"
        "2) 直接传大概点坐标 (x, y) 使用 PS 点选吸附模式（GrabCut+轮廓生长），点击到图标附近即可自动锁定完整外接框。\n"
        "action='crop' 直接注册成 asset:// 素材并返回裁出预览图+红框对照图；action='click' 用对象中心调 probe_step 试点击；"
        "action='inspect' 只查精确坐标。"
    ),
)
async def _mcp_pick_ui_object(
    object_id: int = 0,
    action: str = "crop",
    game_id: str = "",
    output_name: str = "",
    x: int = -1,
    y: int = -1,
    pad: int = 2,
    overwrite: bool = False,
    session_id: str = "latest",
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(
        lambda: pick_ui_object(
            object_id=object_id,
            action=action,
            game_id=game_id,
            output_name=output_name,
            x=x,
            y=y,
            pad=pad,
            overwrite=overwrite,
            session_id=session_id,
        )
    )
    preview = result.pop("preview_jpeg", b"")
    context = result.pop("context_jpeg", b"")
    view = result.pop("view_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if preview:
        content.append(_jpeg_content(preview))
    if context:
        content.append(_jpeg_content(context))
    if view:
        content.append(_jpeg_content(view))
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
        "在 GameSight 所在的这台服务器上启动游戏（用游戏档案里配置的程序路径），并等窗口出来后绑定为捕获源；开不了远程协助的电脑上的游戏。"
        "游戏已经开着就直接绑定。要先过启动器的游戏会改跑它的启动脚本并返回 run_id。game_id 来自 list_runnables 的 games[]。截图、找图、跑脚本前游戏没开就先调它。"
    ),
)
async def _mcp_launch_game(game_id: str, wait_seconds: float = _LAUNCH_BIND_WAIT_SECONDS) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: launch_game(game_id, wait_seconds))


@mcp.tool(
    name="close_game",
    description=(
        "关闭（退出）正在运行的游戏，连同为它打开的启动器一起关，并撤掉虚拟屏、把焦点还给主屏。"
        "直接结束进程，不做游戏内的保存退出。game_id 来自 list_runnables 的 games[]。"
    ),
)
async def _mcp_close_game(game_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: close_game(game_id))


@mcp.tool(name="list_capture_sources", description="列出已添加游戏的可见窗口（捕获源），还有这个人能用的远程电脑（kind=remote，may_operate 是能不能申请操作）。本机游戏一般不用查，auto_bind_capture 会按游戏自动找窗口。")
async def _mcp_list_capture_sources() -> dict[str, object]:
    return await anyio.to_thread.run_sync(list_capture_sources)


@mcp.tool(name="get_capture_status", description="当前绑定的捕获窗口（selected 为空表示还没绑）和帧率。")
async def _mcp_get_capture_status() -> dict[str, object]:
    return await anyio.to_thread.run_sync(get_capture_status)


@mcp.tool(
    name="auto_bind_capture",
    description="按游戏（game_id）或进程名 / 窗口标题等待并绑定游戏窗口为捕获源，只能绑已添加的游戏。截图、找图前必须先绑上。"
    "看远程画面时只传 source_id（list_capture_sources 里 remote: 开头的），对方可能会看到弹窗，停了要重新绑。",
)
async def _mcp_auto_bind_capture(
    game_id: str = "",
    process_name: str = "",
    window_title: str = "",
    wait_seconds: float = 8.0,
    source_id: str = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: auto_bind_capture(game_id, process_name, window_title, wait_seconds, source_id)
    )


@mcp.tool(
    name="list_remote_windows",
    description="跑游戏脚本前，看对方电脑上开着哪些游戏窗口（只是看看、修电脑不用这个，用远程协助自己的工具）。只连着一台时 source_id 不用写；对方可能要先点同意给看屏幕。",
)
async def _mcp_list_remote_windows(source_id: str = "") -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_remote_windows(source_id))


@mcp.tool(
    name="add_remote_game",
    description="用户电脑上开着、GameSight 里还没有的游戏（list_remote_windows 里 game_id 是空的），把那个窗口登记成游戏，之后就能申请操作、给它写脚本。只在远程电脑上跑，不影响这台服务器；别拿来登记不是游戏的窗口。",
)
async def _mcp_add_remote_game(
    window: Annotated[str, Field(description="list_remote_windows 里那个窗口的 id")],
    name: Annotated[str, Field(description="游戏名，比如 鸣潮；不写就用窗口标题")] = "",
    source_id: Annotated[str, Field(description="连着不止一台远程电脑时才写")] = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: add_remote_game(window, name, source_id))


@mcp.tool(
    name="request_remote_control",
    description="为了跑游戏脚本，申请操作对方的一个游戏窗口。一般只写 game_id，会自己找到那台电脑和那个窗口；游戏要先在他电脑上开着。不是用来发起远程协助或操作普通窗口的。马上返回，对方要在自己电脑上点同意；同意后用 start_run 跑这个游戏的脚本。",
)
async def _mcp_request_remote_control(
    game_id: Annotated[str, Field(description="list_runnables 里 games[] 的 id")],
    window: Annotated[str, Field(description="这个游戏开着不止一个窗口时才写，list_remote_windows 里的窗口 id")] = "",
    source_id: Annotated[str, Field(description="连着不止一台远程电脑时才写，list_capture_sources 里 remote: 开头的")] = "",
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: request_remote_control(game_id, window, source_id))


@mcp.tool(
    name="remote_control_status",
    description="看 request_remote_control 申请的那个游戏窗口到哪一步了，不是看远程协助连没连上：waiting 等对方同意，ready 能操作，paused 对方在用电脑，ended 停了。waiting、paused 时会等最多 wait_seconds 秒（默认 20，最多 50），一有变化就返回，不用反复查。stop=true 就停下，用完了要停。",
)
async def _mcp_remote_control_status(stop: bool = False, wait_seconds: float = _REMOTE_WAIT_SECONDS) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: remote_control_status(stop, wait_seconds))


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
    name="get_game_guide",
    description="读取某个游戏的持久交互知识卡（guide.md：全局快捷键、常见按钮 region、安全退回主界面方法与已知坑点）。写或修脚本前先读一次。",
)
async def _mcp_get_game_guide(game_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: get_game_guide(game_id))


@mcp.tool(
    name="update_game_guide",
    description="更新某个游戏的持久交互知识卡（guide.md），把验证有效的快捷键、按钮 region 和状态流转规律沉淀下来，避免下次重复踩坑。",
)
async def _mcp_update_game_guide(game_id: str, content: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: update_game_guide(game_id, content))


@mcp.tool(
    name="probe_step",
    description=(
        "无盘单步探针：不创建临时脚本，直接试跑一条原子步骤（如 press_scan_codes、find_text、find_any、retry_until），"
        "默认开启 snap_back=true（执行后立即解除锁鼠并把焦点归还主屏工作窗口，适合虚拟屏后台测试）；"
        "等待界面稳定后返回画面变化率 screen_changed、新出现/消失的 OCR 文字（appeared_texts / disappeared_texts）和动作后带网格截图。"
        "调试交互跳转时优先用它，别建一堆 tmp 脚本。"
    ),
)
async def _mcp_probe_step(
    step: str,
    game_id: str = "",
    settle_seconds: float = 0.8,
    snap_back: bool = True,
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(lambda: probe_step(step, game_id, settle_seconds, snap_back))
    view = result.pop("view_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if view:
        content.append(_jpeg_content(view))
    return CallToolResult(content=content)


@mcp.tool(
    name="start_run",
    description=(
        "启动一个脚本或任务（target_id 必须是 list_runnables 里 scripts[] / tasks[] 的 id）。"
        "没选远程电脑时跑在 GameSight 所在的这台服务器上；要跑在正在远程协助的电脑上，先用 request_remote_control 申请到操作。"
        "立即返回 run_id，之后按 async_continuation 用 get_run_result 轮询。修脚本时只跑改过的那个脚本验证。"
        "默认 assist=true：步骤失败时脚本先停在原地求助（get_run_result 返回 state=needs_help），你处理完它接着跑；"
        "没人能盯着时传 false，失败就直接按脚本的失败策略走。"
    ),
)
async def _mcp_start_run(
    target_id: Annotated[
        str,
        Field(description="Exact scripts[].id or tasks[].id returned by list_runnables (for example starrail_task_01)."),
    ],
    from_script: Annotated[
        str,
        Field(description="只对任务有效：从任务里的这个脚本开始跑，前面的不再执行。中断处理好后接着跑时填，按结果里的 resume.args 来。"),
    ] = "",
    params: Annotated[
        dict[str, Any] | None,
        Field(description="这个脚本或任务在 list_runnables 里列出的 params 取值，{参数名: 值}，只对这一次运行有效；不填的用默认。用户说这次留多少、刷哪里时填这里。"),
    ] = None,
    assist: Annotated[bool, Field(description="步骤失败时先停下来求助。")] = True,
    assist_timeout_seconds: Annotated[
        float, Field(description="每次求助最多等多久（10~1800 秒），没人处理就按步骤原来的失败策略继续。", ge=10, le=1800)
    ] = 180.0,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: start_run(target_id, from_script, params, assist, assist_timeout_seconds))


@mcp.tool(name="stop_run", description="停止正在执行的脚本或任务，游戏不会关；要退出游戏用 close_game。")
async def _mcp_stop_run() -> dict[str, object]:
    return await anyio.to_thread.run_sync(stop_run)


@mcp.tool(
    name="get_run_result",
    description=(
        "查一次运行的进度或结果（run_id 不填为最近一次）。wait_seconds 最多 40，运行中会等到结束或超时。"
        "结束后看 outcome：succeeded=全做完，partial=有脚本跳过没做成，failed=中断，cancelled=被停；"
        "scripts[] 是每个脚本的结局和原因，issues[] 是警告/错误原文，失败现场截图作为图片附上。"
        "report 是这次的真实数据：用时、metrics、stamina（spent 是按实际打完或领奖的场次算的消耗，null 表示说不准；"
        "before/after 是画面上读到的数，会受自然恢复和道具影响，别拿它们相减当消耗）、等待和求助。汇报只用里面有的数。"
        "state=needs_help 时脚本停着等你：看附上的截图和 assist，用 assist_act 处理，再用 assist_finish 让它继续。"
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
    if payload.get("state") == "needs_help" and isinstance(payload.get("assist"), dict):
        assist_id = str(payload["assist"].get("id", ""))  # type: ignore[union-attr]
        view = await anyio.to_thread.run_sync(lambda: _assist_view(assist_id))
        if view:
            content.append(_jpeg_content(view))
    return CallToolResult(content=content)


@mcp.tool(
    name="assist_act",
    description=(
        "脚本求助时帮它操作一下游戏。只有 get_run_result 返回 state=needs_help、并且 run_id 和 assist.id 都对得上时才会执行；"
        "平时想试一个动作用 probe_step。每次求助最多 20 个动作，一次一个，返回做完后的截图和画面文字，看过结果再决定下一个。\n"
        "action：click_text 点画面上的文字 text，有字的地方优先用它（有好几处时再给 x、y，点最近的）；"
        "click 点没有字的图标，mark 填截图上绿框的编号，不用自己估坐标；没编到号的才给 (x, y)；key 按一下 key（如 Esc、F1、W），"
        "给 seconds 就按住这么久（最多 5 秒）；drag 从 mark 或 (x, y) 拖动 dx、dy 像素；scroll 滚动 dy 格（负数往下），可给 mark 或 x、y 指定位置；"
        "wait 等 seconds 秒（最多 10）。坐标按游戏原画面的像素，画面多大看 assist.frame_size；附的截图比它小时先按比例换算。\n"
        "只按你确定用途的键，别拿快捷键试；进错了地方按 Esc 退回来。绝不在聊天窗口里打字或发送。\n"
        "不能点：充值、购买、用付费货币或抽卡、分解、丢弃、出售、删除、登录验证、账号和绑定设置，以及任何花钱或不能撤销的确认按钮；"
        "碰到就停手，用 assist_finish 选 skip_script 或 abort，再告诉用户。标记为禁止操作的画面会直接拒绝。\n"
        "把画面弄回脚本要的样子就够了，然后必须用 assist_finish 收尾，不要自己把整个任务点完。"
    ),
)
async def _mcp_assist_act(
    run_id: str,
    assist_id: str,
    action: Annotated[str, Field(description="click | click_text | key | drag | scroll | wait")],
    note: Annotated[str, Field(description="为什么做这一步，一句话，会写进运行报告。")] = "",
    mark: Annotated[int, Field(description="截图上绿框的编号")] = 0,
    x: float | None = None,
    y: float | None = None,
    text: str = "",
    key: str = "",
    dx: float = 0,
    dy: float = 0,
    seconds: float = 0,
) -> CallToolResult:
    result = await anyio.to_thread.run_sync(
        lambda: assist_act(run_id, assist_id, action, note, x, y, text, key, dx, dy, seconds, mark)
    )
    content: list[object] = [_json_text(result)]
    view = await anyio.to_thread.run_sync(lambda: _assist_view(assist_id))
    if view:
        content.append(_jpeg_content(view))
    return CallToolResult(content=content)


@mcp.tool(
    name="assist_finish",
    description=(
        "求助处理完，告诉脚本接下来怎么办；不调用它脚本会一直等到超时。resolution："
        "retry 重做失败的那一步（画面已经弄好时用，最常用）；continue 这一步的目的已经达到，直接做下一步（要在截图上确认过，别用来掩盖没做成）；"
        "skip_script 跳过任务里的当前脚本，结果算没做成；abort 中断整个运行。note 写清你做了什么、看到什么，会写进运行报告。"
        "assist 里带 options 时是请你几选一：resolution 写 continue，choice 写选项编号，note 写一句理由。"
        "子脚本或循环里失败时，retry / continue 只针对里面失败的那一步，不会从头重来。之后接着用 get_run_result 等结果。"
    ),
)
async def _mcp_assist_finish(
    run_id: str,
    assist_id: str,
    resolution: Annotated[str, Field(description="retry | continue | skip_script | abort；填了 choice 时可以不写")] = "",
    note: str = "",
    choice: Annotated[int, Field(description="只在 assist 带 options（请你几选一）时填：选第几个，从 1 开始")] = 0,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: assist_finish(run_id, assist_id, resolution, note, choice))


@mcp.tool(
    name="list_runs",
    description=(
        "查以前的运行报告，从新到旧，不管是从 WebUI、这里还是定时启动的：结局、用时、消耗体力、脚本记下的数据和一句总结。"
        "用户问「今天跑了什么」「这周花了多少体力」时用。stats_days 大于 0 时附上最近这些天的合计；"
        "翻页把 next_before 传给 before。单次运行的细节用 get_run_result(run_id)。旧版本跑的运行没有报告，不会出现在这里。"
    ),
)
async def _mcp_list_runs(game_id: str = "", limit: int = 10, before: float = 0, stats_days: float = 0) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_runs(game_id, limit, before, stats_days))


def _format_user_prompt_result(prompt: dict[str, object]) -> dict[str, object]:
    prompt_id = str(prompt.get("prompt_id", ""))
    state = str(prompt.get("state", "pending"))
    terminal = bool(prompt.get("terminal", False))
    result: dict[str, object] = {
        **prompt,
        "answered": state == "answered",
        "async_continuation": (
            {
                "state": state,
                "terminal": True,
                "poll_key": f"gamesight-prompt:{prompt_id}",
            }
            if terminal
            else {
                "state": "pending",
                "terminal": False,
                "poll_key": f"gamesight-prompt:{prompt_id}",
                "poll_tool": "get_user_answer",
                "poll_args": {"prompt_id": prompt_id, "wait_seconds": 25.0},
                "retry_after": 1.0,
            }
        ),
    }
    return result


def _require_web_for_user_prompt() -> None:
    if _capture_backend() != "web":
        raise RuntimeError(
            "当前未连接到 GameSight WebUI 服务 (http://127.0.0.1:8787)，"
            "无法在网页端弹出交互询问窗口。请先启动 WebUI 控制台后重试。"
        )


def ask_user(
    question: str,
    options: list[str] | None = None,
    title: str = "Agent 需要您的确认",
    multi_select: bool = False,
    allow_custom: bool = True,
    default_option: str = "",
    game_id: str = "",
    context: str = "",
    timeout_seconds: float = 300.0,
    wait_seconds: float = 25.0,
) -> dict[str, object]:
    """Raise an interactive question in GameSight WebUI and wait up to 40s for the user's answer."""

    _require_web_for_user_prompt()
    wait = max(0.0, min(float(wait_seconds), _MAX_WAIT_SECONDS))
    payload = {
        "question": question,
        "title": title,
        "options": list(options or []),
        "multi_select": bool(multi_select),
        "allow_custom": bool(allow_custom),
        "default_option": default_option,
        "game_id": game_id,
        "context": context,
        "timeout_seconds": float(timeout_seconds),
        "wait_seconds": wait,
    }
    resp = _web_json("POST", "/api/agent/prompts", payload, timeout=wait + 10.0)
    prompt = resp.get("prompt")
    if not isinstance(prompt, dict):
        raise RuntimeError(f"WebUI 返回提问结果异常: {resp}")
    _audit("ask_user", prompt_id=prompt.get("prompt_id"), state=prompt.get("state"))
    return _format_user_prompt_result(prompt)


def get_user_answer(prompt_id: str = "", wait_seconds: float = 25.0) -> dict[str, object]:
    """Poll or wait for the user's answer to a previously created WebUI prompt."""

    _require_web_for_user_prompt()
    wait = max(0.0, min(float(wait_seconds), _MAX_WAIT_SECONDS))
    target = quote((prompt_id or "").strip() or "latest", safe="")
    query = urlencode({"wait_seconds": f"{wait:.2f}"})
    resp = _web_json("GET", f"/api/agent/prompts/{target}?{query}", timeout=wait + 10.0)
    prompt = resp.get("prompt")
    if not isinstance(prompt, dict):
        raise RuntimeError(f"WebUI 返回提问状态异常: {resp}")
    return _format_user_prompt_result(prompt)


def cancel_user_prompt(prompt_id: str = "", reason: str = "Agent 取消了本次询问") -> dict[str, object]:
    """Cancel a pending user prompt in WebUI."""

    _require_web_for_user_prompt()
    target = quote((prompt_id or "").strip() or "latest", safe="")
    resp = _web_json("POST", f"/api/agent/prompts/{target}/cancel", {"reason": reason})
    prompt = resp.get("prompt")
    if not isinstance(prompt, dict):
        raise RuntimeError(f"WebUI 返回取消结果异常: {resp}")
    _audit("cancel_user_prompt", prompt_id=prompt.get("prompt_id"))
    return _format_user_prompt_result(prompt)


@mcp.tool(
    name="ask_user",
    description=(
        "在 GameSight WebUI 中向人类用户弹出交互式询问卡片（支持单选/多选快捷选项与自由文本回复），并等待回答。"
        "适用场景：不确定用户要刷哪类材料、理智不足是否喝药、或画面遇到需要用户确认/人工接管的状况。"
        "单次最长阻塞 wait_seconds（最多 40s，默认 25s）：若用户提前回复立刻返回 selected_options / answer_text；"
        "若超时仍为 state=\"pending\"，请按 async_continuation 继续调用 get_user_answer 等待回答。"
    ),
)
async def _mcp_ask_user(
    question: str,
    options: list[str] | None = None,
    title: str = "Agent 需要您的确认",
    multi_select: bool = False,
    allow_custom: bool = True,
    default_option: str = "",
    game_id: str = "",
    context: str = "",
    timeout_seconds: float = 300.0,
    wait_seconds: float = 25.0,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: ask_user(
            question=question,
            options=options,
            title=title,
            multi_select=multi_select,
            allow_custom=allow_custom,
            default_option=default_option,
            game_id=game_id,
            context=context,
            timeout_seconds=timeout_seconds,
            wait_seconds=wait_seconds,
        )
    )


@mcp.tool(
    name="get_user_answer",
    description=(
        "查询并等待用户在 GameSight WebUI 中对 ask_user 提问的回答（wait_seconds 最多 40s）。"
        "返回 terminal=true 且 state=\"answered\" 时可读取 selected_options 与 answer_text；"
        "state=\"cancelled\" 或 \"expired\" 表示用户跳过或提问已超时过期。"
    ),
)
async def _mcp_get_user_answer(prompt_id: str = "", wait_seconds: float = 25.0) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: get_user_answer(prompt_id=prompt_id, wait_seconds=wait_seconds))


@mcp.tool(
    name="cancel_user_prompt",
    description="主动取消正在 GameSight WebUI 挂起的 Agent 提问卡片（例如任务已改道或不再需要用户输入）。",
)
async def _mcp_cancel_user_prompt(prompt_id: str = "", reason: str = "Agent 取消了本次询问") -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: cancel_user_prompt(prompt_id=prompt_id, reason=reason))


@mcp.tool(
    name="organize_asset",
    description="将已有素材归类整理到 ui/character/hud，并绑定人物 ID/名称、定位(main_dps|sub_dps|breaker|support)与部位(avatar|portrait|skill|ultimate|nameplate)，自动归档到对应子目录。",
)
async def _mcp_organize_asset(
    game_id: str,
    asset_ref: str,
    category: str = "",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
    move_to_category_dir: bool = True,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: organize_asset(
            game_id,
            asset_ref,
            category=category,
            character_id=character_id,
            character_name=character_name,
            role=role,
            variant=variant,
            move_to_category_dir=move_to_category_dir,
        )
    )


@mcp.tool(name="list_characters", description="查看某游戏已归类整理的人物识别素材目录及角色定位。")
async def _mcp_list_characters(game_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_characters(game_id))


@mcp.tool(name="identify_characters", description="在当前捕获的游戏画面（或指定的 slot_regions/region）中匹配识别当前出战/编队人物。")
async def _mcp_identify_characters(
    game_id: str,
    region: str = "",
    slot_regions: list[str] | None = None,
    threshold: float = 0.80,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: identify_characters(game_id, region=region, slot_regions=slot_regions, threshold=threshold)
    )


@mcp.tool(name="list_combat_profiles", description="查看某游戏已配置的战斗配队与战斗轴档案，以及可用的单游戏适配器列表。")
async def _mcp_list_combat_profiles(game_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: list_combat_profiles(game_id))


@mcp.tool(name="save_combat_profile", description="创建或更新某游戏的配队与战斗轴档案（供 run_combat 步骤调用）。")
async def _mcp_save_combat_profile(game_id: str, profile: dict[str, object]) -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: save_combat_profile(game_id, profile))


@mcp.tool(
    name="inspect_combat_perception",
    description="在当前游戏画面上试跑一次指定战斗档案的 HUD 微区感知指标（亮度/HSV色块/模板/节流OCR），返回数值详情和带标注框的图片。",
)
async def _mcp_inspect_combat_perception(game_id: str, profile_id: str) -> CallToolResult:
    result = await anyio.to_thread.run_sync(lambda: inspect_combat_perception(game_id, profile_id))
    preview = result.pop("preview_jpeg", b"")
    content: list[object] = [_json_text(result)]
    if preview:
        content.append(_jpeg_content(preview))
    return CallToolResult(content=content)


def get_stamina_status(game_id: str = "") -> dict[str, object]:
    return {"runs_on": _HERE, **_stamina_status(game_id)}


def _stamina_status(game_id: str) -> dict[str, object]:
    """查询指定游戏或全部游戏的实时推算体力、已选去向选项、回复倒计时及自动定时策略。"""
    clean_gid = (game_id or "").strip()
    if _only_remote():  # 只给看自己从远程电脑上登记的那个，直接读文件
        game = _game_for_id(clean_gid)
        if game is None:
            raise ValueError("要写 game_id，是从远程电脑上登记的那个游戏。")
        _require_edit(game)
    elif _capture_backend() == "web":
        if clean_gid:
            return _web_json("GET", f"/api/games/{quote(clean_gid, safe='')}/stamina")
        return _web_json("GET", "/api/stamina/status")
    from gamesight.stamina import StaminaManager

    mgr = StaminaManager(paths=app_paths)
    if clean_gid:
        return {"stamina": mgr.telemetry(clean_gid)}
    game_ids = [g.id for g in _registry_read().games()]
    return {"games": [mgr.telemetry(gid) for gid in game_ids], "scheduler_running": False}


def configure_stamina(
    game_id: str,
    selected_target_id: str = "",
    schedule_enabled: bool | None = None,
    schedule_mode: str = "",
    trigger_stamina: int | None = None,
    daily_time: str = "",
    quiet_hours: str = "",
    current_stamina: int | None = None,
) -> dict[str, object]:
    """配置某游戏的清体力材料去向、体力回复触发阈值/每日时间与手动校准读数。"""
    clean_gid = (game_id or "").strip()
    if not clean_gid:
        raise ValueError("game_id 不能为空")
    updates: dict[str, object] = {}
    if selected_target_id.strip():
        updates["selected_target_id"] = selected_target_id.strip()
    if schedule_enabled is not None:
        updates["schedule_enabled"] = bool(schedule_enabled)
    if schedule_mode.strip():
        updates["schedule_mode"] = schedule_mode.strip().lower()
    if trigger_stamina is not None:
        updates["trigger_stamina"] = int(trigger_stamina)
    if daily_time.strip():
        updates["daily_time"] = daily_time.strip()
    if quiet_hours != "":
        updates["quiet_hours"] = quiet_hours.strip()

    if _capture_backend() == "web":
        result: dict[str, object] = {}
        if updates:
            result = _web_json("PUT", f"/api/games/{quote(clean_gid, safe='')}/stamina", updates)
        if current_stamina is not None:
            result = _web_json(
                "POST",
                f"/api/games/{quote(clean_gid, safe='')}/stamina/calibrate",
                {"current_stamina": int(current_stamina)},
            )
        if not result:
            result = _web_json("GET", f"/api/games/{quote(clean_gid, safe='')}/stamina")
        _audit("configure_stamina", game_id=clean_gid, updates=list(updates.keys()), calibrated=current_stamina)
        return result

    from gamesight.stamina import GameStaminaConfig, StaminaManager

    mgr = StaminaManager(paths=app_paths)
    if updates:
        raw = mgr.get(clean_gid).json()
        raw.update(updates)
        mgr.upsert(GameStaminaConfig.from_dict(raw, game_id=clean_gid))
    if current_stamina is not None:
        mgr.calibrate(clean_gid, int(current_stamina))
    _audit("configure_stamina", game_id=clean_gid, updates=list(updates.keys()), calibrated=current_stamina)
    return {"stamina": mgr.telemetry(clean_gid)}


@mcp.tool(
    name="get_stamina_status",
    description="查看游戏当前推算体力、可选副本/材料去向列表、回满/触发倒计时与定时清体力开关状态。",
)
async def _mcp_get_stamina_status(game_id: str = "") -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: get_stamina_status(game_id=game_id))


@mcp.tool(
    name="configure_stamina",
    description="改的是长期设置，以后每次都生效，用户明确要长期改才用；只说这一次怎么刷、留多少时，用 run_stamina_clear 的 target_id / reserve_stamina。可以切换清体力材料去向（selected_target_id）、设置根据体力回复自动执行（trigger_stamina / schedule_enabled / schedule_mode=stamina_threshold|daily_time|hybrid），或校准当前体力数值。",
)
async def _mcp_configure_stamina(
    game_id: str,
    selected_target_id: str = "",
    schedule_enabled: bool | None = None,
    schedule_mode: str = "",
    trigger_stamina: int | None = None,
    daily_time: str = "",
    quiet_hours: str = "",
    current_stamina: int | None = None,
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: configure_stamina(
            game_id=game_id,
            selected_target_id=selected_target_id,
            schedule_enabled=schedule_enabled,
            schedule_mode=schedule_mode,
            trigger_stamina=trigger_stamina,
            daily_time=daily_time,
            quiet_hours=quiet_hours,
            current_stamina=current_stamina,
        )
    )


def _last_known_stamina(game_id: str) -> dict[str, object] | None:
    """上次读到的体力和按恢复速度推算的现值；从没读到过返回 None。"""
    try:
        stamina = _web_json("GET", f"/api/games/{quote(game_id, safe='')}/stamina").get("stamina")
    except RuntimeError:
        return None
    if not isinstance(stamina, dict) or not stamina.get("last_calibrated_at"):
        return None
    read_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(stamina["last_calibrated_at"])))
    return {
        "name": stamina.get("stamina_name"),
        "read": stamina.get("last_known_stamina"),
        "read_at": read_at,
        "estimated_now": stamina.get("estimated_stamina"),
        "max": stamina.get("max_stamina"),
    }


def sync_stamina(game_id: str, mode: str = "auto") -> dict[str, object]:
    """同步并锁相校准指定游戏的体力读数。

    mode:
    - "capture": 仅从当前已捕获画面做一次 OCR 校准
    - "script": 启动游戏档案里配置的体力同步脚本（不消耗体力）
    - "auto": 优先尝试 OCR 现帧，无捕获帧或识别失败时提示/回退触发 sync 脚本
    """
    clean_gid = (game_id or "").strip()
    if not clean_gid:
        raise ValueError("game_id 不能为空")
    clean_mode = (mode or "auto").strip().lower()
    if clean_mode not in {"auto", "capture", "script"}:
        raise ValueError("mode 仅支持 auto / capture / script")

    game = _game_for_id(clean_gid)
    sync_script_id = getattr(game, "stamina_sync_script", "")
    if _capture_backend() == "web":
        # 没开游戏时读画面可能读到别的窗口，跑同步脚本也只会卡住
        if game is not None and not _process_is_running(game_process_name(game)):
            _audit("sync_stamina", game_id=clean_gid, mode=clean_mode, ok=False, reason="game_not_running")
            return {
                "ok": False,
                "synced": False,
                "reason": f"「{game.name}」没开着，没有同步，也没有启动脚本。",
                "last_known": _last_known_stamina(clean_gid),
                "next": (
                    "last_known 是按上次读数推算的，不是现在的实际值。用户只想知道大概就照这个说明白；"
                    f"要实际读数，先 launch_game(game_id={clean_gid}) 等它进到游戏，再调一次 sync_stamina。"
                ),
            }
        if clean_mode in {"auto", "capture"}:
            try:
                res = _web_json("POST", f"/api/games/{quote(clean_gid, safe='')}/stamina/calibrate", {"from_capture": True})
                _audit("sync_stamina", game_id=clean_gid, mode="capture", ok=True)
                return res
            except Exception as err:
                if clean_mode == "capture":
                    raise
                if not sync_script_id:
                    raise RuntimeError(f"OCR 现帧校准失败，游戏 {clean_gid} 的档案里也没有设体力同步脚本: {err}") from err
        if not sync_script_id:
            raise ValueError(f"游戏 {clean_gid} 的档案里没有设体力同步脚本")
        run_res = start_run(sync_script_id)
        _audit("sync_stamina", game_id=clean_gid, mode="script", script_id=sync_script_id)
        return {
            "source": "script",
            "script_id": sync_script_id,
            **run_res,
            "next": "同步脚本刚开始跑，还没有读数；用 get_run_result(run_id, wait_seconds) 等它结束，succeeded 才算同步成功，再用 get_stamina_status 看数值。",
        }

    return {"ok": False, "reason": "当前未连接 WebUI 服务，无法执行实时画面 OCR 或同步脚本"}


def run_stamina_clear(
    game_id: str, target_id: str = "", dry_run: bool = False, reserve_stamina: int | None = None
) -> dict[str, object]:
    """按当前/指定材料去向立即执行一次智能清体力（支持 dry_run 仅规划波次不消耗体力）。"""
    clean_gid = (game_id or "").strip()
    if not clean_gid:
        raise ValueError("game_id 不能为空")
    if _capture_backend() != "web":
        raise RuntimeError("当前未连接到 GameSight WebUI 服务 (http://127.0.0.1:8787)，无法触发清体力执行。")
    if reserve_stamina is not None and reserve_stamina < 0:
        raise ValueError("reserve_stamina 不能小于 0")
    payload: dict[str, object] = {"target_id": (target_id or "").strip(), "dry_run": bool(dry_run)}
    if reserve_stamina is not None:
        payload["reserve_stamina"] = int(reserve_stamina)
    asked = dict(payload)
    payload = {**payload, **_launch_options(_new_run_id(f"stamina-{clean_gid}"), True, 180.0)}
    previous = _backend_status("web")
    log_since_id = _web_log_cursor()
    queued_at = time.time()
    res = _web_json("POST", f"/api/games/{quote(clean_gid, safe='')}/stamina/run-now", payload)
    _audit("run_stamina_clear", game_id=clean_gid, **asked)
    run = res.pop("run", None)
    if not res.get("ok") or not isinstance(run, dict):
        return res
    notes = _old_web_note(run)
    run_id = str(run.pop("run_id", "") or "") or _new_run_id(str(run["target_id"]))
    _remember_run(
        run_id,
        {
            "kind": run["kind"],
            "target_id": run["target_id"],
            "target_name": run["target_name"],
            "queued_at": queued_at,
            "prev_started_at": float(previous.started_at or 0.0),
            "log_since_id": log_since_id,
            "backend": "web",
            "result": None,
            "assist": not notes,
            # 只刷一个副本时跑的是临时脚本，start_run 找不到它，要用同样的参数重新触发
            "resume": (
                {"tool": "run_stamina_clear", "args": {"game_id": clean_gid, **asked}} if run["kind"] == "script" else None
            ),
        },
    )
    return {
        **res,
        "started": True,
        "run_id": run_id,
        **run,
        **notes,
        "state": "submitted",
        "next": "刚开始跑，还没有结果。按 async_continuation 用 get_run_result(run_id) 等它结束再汇报；别重复触发。",
        "async_continuation": _async_continuation("submitted", run_id, terminal=False, assist=not notes),
    }


@mcp.tool(
    name="sync_stamina",
    description="读取并校准一个游戏的实时体力与回复时间（不消耗体力）。mode=auto|capture|script：capture 只读当前画面，script 跑游戏档案里配置的同步脚本，auto 先读画面、读不到再跑脚本。游戏没开时不会同步，只给上次读数的推算值。",
)
async def _mcp_sync_stamina(game_id: str, mode: str = "auto") -> dict[str, object]:
    return await anyio.to_thread.run_sync(lambda: sync_stamina(game_id=game_id, mode=mode))


@mcp.tool(
    name="run_stamina_clear",
    description=(
        "给一个游戏清体力的快捷方式，立即返回 run_id，之后用 get_run_result 等结果。"
        "不填 target_id 时跑该游戏绑定的整套每日任务（steps 列出包含哪些，通常已含每日活跃，不用另外再跑）；"
        "填 target_id 只刷那一个副本。reserve_stamina 是这一次要留下的体力，不改长期设置；"
        "dry_run=true 只规划，不进战不扣体力。既要限定副本又要跑整套任务时，用 start_run 启动任务并传 params。"
    ),
)
async def _mcp_run_stamina_clear(
    game_id: str, target_id: str = "", dry_run: bool = False, reserve_stamina: int | None = None
) -> dict[str, object]:
    return await anyio.to_thread.run_sync(
        lambda: run_stamina_clear(
            game_id=game_id, target_id=target_id, dry_run=dry_run, reserve_stamina=reserve_stamina
        )
    )


def _web_build() -> str | None:
    """WebUI 正在跑的代码版本；没开、或是不报版本的旧版返回 None。"""
    try:
        build = _web_json("GET", "/api/health").get("build")
    except RuntimeError:
        return None
    return build if isinstance(build, str) and build else None


def _exit_for_new_code() -> None:
    try:
        capture_manager.close()
    finally:
        mcp_follow.exit_process()


def main() -> None:
    """Run as an MCP stdio server. Keep stdout reserved for MCP protocol frames."""
    # Mark module-based and wrapper-based launches so tool calls use the
    # elevated WebUI broker when one is running. Without this marker, a
    # launcher such as ``python -c 'from gamesight.mcp_server import main; main()'``
    # looks like a normal library caller and may try to inject input locally.
    os.environ["GAMESIGHT_MCP_SERVER"] = "1"
    enable_per_monitor_dpi_awareness()
    threading.Thread(
        target=mcp_follow.follow_web_build,
        kwargs={
            "get_web_build": _web_build,
            # WebUI 没开时脚本在本进程里跑，跑完才能退
            "is_busy": lambda: script_runner.get_status().is_running,
            "on_exit": _exit_for_new_code,
            "calls": _calls,
        },
        name="mcp-follow-webui",
        daemon=True,
    ).start()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
