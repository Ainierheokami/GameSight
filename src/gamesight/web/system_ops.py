"""本地服务检查更新、前端重编译与安全重启管理模块。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

from gamesight import __version__
from gamesight.core.logging_service import log_service
from gamesight.core.script_runner import _process_is_elevated

logger = logging.getLogger(__name__)

RESTART_EXIT_CODE = 75
BOOT_ID = uuid.uuid4().hex[:12]
SERVER_STARTED_AT = time.time()

_STATE_LOCK = threading.Lock()
_UVICORN_SERVER: Any = None
_RESTART_REQUESTED = False
_RESTART_SCHEDULED = False
_DIST_MTIME_AT_BOOT: float | None = None
_SHUTDOWN_HOOKS: list[Callable[[], None]] = []
_WATCHDOG_CANCEL = threading.Event()
_FORCE_EXIT_FN: Callable[[int], None] = os._exit

_SKIP_SCAN_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "workspace", ".pytest_cache"}


def _project_dir() -> Path:
    return Path(__file__).resolve().parents[3]


def _dist_index_path(project_dir: Path | None = None) -> Path:
    root = project_dir or _project_dir()
    return root / "webui" / "dist" / "index.html"


def capture_boot_snapshot(project_dir: Path | None = None) -> None:
    """记录进程启动瞬间的前端构建时间戳，用于判断之后是否重新打包过。"""
    global _DIST_MTIME_AT_BOOT
    dist_index = _dist_index_path(project_dir)
    try:
        _DIST_MTIME_AT_BOOT = dist_index.stat().st_mtime if dist_index.is_file() else None
    except OSError:
        _DIST_MTIME_AT_BOOT = None


capture_boot_snapshot()


def register_uvicorn_server(server: Any) -> None:
    """注册运行中的 Uvicorn Server 实例，以便安全触发优雅退出与重启。"""
    global _UVICORN_SERVER
    with _STATE_LOCK:
        _UVICORN_SERVER = server


def register_shutdown_hook(hook: Callable[[], None]) -> None:
    """注册服务重启/退出前的快速收尾回调，用于提前打断阻塞任务及释放外部设备。"""
    with _STATE_LOCK:
        if hook not in _SHUTDOWN_HOOKS:
            _SHUTDOWN_HOOKS.append(hook)


def is_restart_requested() -> bool:
    """返回当前进程是否因重启请求而退出。"""
    with _STATE_LOCK:
        return _RESTART_REQUESTED


def reset_restart_state_for_tests() -> None:
    """仅供单元测试重置状态。"""
    global _UVICORN_SERVER, _RESTART_REQUESTED, _RESTART_SCHEDULED, _FORCE_EXIT_FN
    _WATCHDOG_CANCEL.set()
    with _STATE_LOCK:
        _UVICORN_SERVER = None
        _RESTART_REQUESTED = False
        _RESTART_SCHEDULED = False
        _SHUTDOWN_HOOKS.clear()
        _FORCE_EXIT_FN = os._exit


def _latest_mtime(paths: list[Path], *, suffixes: tuple[str, ...] | None = None) -> tuple[float, list[tuple[float, Path]]]:
    """扫描指定目录或文件的最新修改时间，返回 (最大 mtime, 变动文件列表)。"""
    max_mtime = 0.0
    entries: list[tuple[float, Path]] = []
    for target in paths:
        if not target.exists():
            continue
        if target.is_file():
            try:
                mt = target.stat().st_mtime
            except OSError:
                continue
            max_mtime = max(max_mtime, mt)
            entries.append((mt, target))
            continue
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_SCAN_DIRS]
            for fname in filenames:
                if suffixes and not fname.lower().endswith(suffixes):
                    continue
                fpath = Path(dirpath) / fname
                try:
                    mt = fpath.stat().st_mtime
                except OSError:
                    continue
                if mt > max_mtime:
                    max_mtime = mt
                entries.append((mt, fpath))
    entries.sort(key=lambda item: item[0], reverse=True)
    return max_mtime, entries


# 和 webui/buildInfo.ts 是同一套算法，改一边要改另一边
_WEBUI_SOURCES = ("src", "public", "index.html", "package.json", "package-lock.json", "vite.config.ts", "buildInfo.ts")


def webui_fingerprint(webui_dir: Path) -> str:
    """前端源码的指纹；Windows 检出的换行不同，不算改动。"""
    files: list[str] = []
    for item in _WEBUI_SOURCES:
        path = webui_dir / item
        found = path.rglob("*") if path.is_dir() else [path]
        files += [entry.relative_to(webui_dir).as_posix() for entry in found if entry.is_file()]
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + (webui_dir / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def _frontend_is_stale(webui_dir: Path, dist_index: Path) -> bool:
    """产物里记着构建时的源码指纹就比指纹；旧产物没记，只能比时间（拉过代码会误报）。"""
    try:
        built_from = json.loads((dist_index.parent / "build-info.json").read_text(encoding="utf-8"))["source"]
        return built_from != webui_fingerprint(webui_dir)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    source_mtime, _ = _latest_mtime(
        [webui_dir / "src", webui_dir / "public", webui_dir / "index.html", webui_dir / "package.json"]
    )
    return source_mtime > dist_index.stat().st_mtime + 0.5


def _run_cmd(args: list[str], *, cwd: Path, timeout: float = 15.0) -> tuple[int, str, str]:
    """以无窗口模式安全执行子进程命令并返回 (退出码, stdout, stderr)。"""
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
        return int(proc.returncode), proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"命令执行超时（>{int(timeout)}s）"
    except FileNotFoundError as exc:
        return 127, "", f"未找到命令：{exc}"
    except Exception as exc:
        logger.exception("执行系统命令失败: %s", args)
        return 1, "", str(exc)


def _git_status_info(project_dir: Path, *, fetch_remote: bool = False) -> dict[str, Any]:
    """检查 Git 仓库版本、工作区修改以及远程更新状态（无 remote 时优雅降级）。"""
    git_dir = project_dir / ".git"
    if not git_dir.exists() or shutil.which("git") is None:
        return {
            "available": False,
            "branch": "",
            "commit": "",
            "commit_subject": "",
            "commit_time": "",
            "dirty_count": 0,
            "remote_configured": False,
            "remote_name": "",
            "upstream": "",
            "fetch_ok": None,
            "fetch_error": "",
            "ahead": 0,
            "behind": 0,
            "remote_commits": [],
        }

    _, branch, _ = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=project_dir, timeout=5.0)
    _, commit_line, _ = _run_cmd(["git", "log", "-1", "--format=%h|%s|%ci"], cwd=project_dir, timeout=5.0)
    commit_parts = commit_line.split("|", 2) if commit_line else []
    commit_hash = commit_parts[0] if len(commit_parts) > 0 else ""
    commit_subject = commit_parts[1] if len(commit_parts) > 1 else ""
    commit_time = commit_parts[2] if len(commit_parts) > 2 else ""

    _, porcelain, _ = _run_cmd(["git", "status", "--porcelain"], cwd=project_dir, timeout=8.0)
    dirty_count = len([line for line in porcelain.splitlines() if line.strip()])

    _, remotes_raw, _ = _run_cmd(["git", "remote"], cwd=project_dir, timeout=5.0)
    remotes = [r.strip() for r in remotes_raw.splitlines() if r.strip()]
    remote_configured = len(remotes) > 0
    remote_name = "origin" if "origin" in remotes else (remotes[0] if remotes else "")

    rc_up, upstream, _ = _run_cmd(["git", "rev-parse", "--abbrev-ref", "@{u}"], cwd=project_dir, timeout=5.0)
    if rc_up != 0:
        upstream = ""

    fetch_ok: bool | None = None
    fetch_error = ""
    ahead = 0
    behind = 0
    remote_commits: list[str] = []

    if fetch_remote and remote_configured:
        rc_fetch, _, err_fetch = _run_cmd(["git", "fetch", "--quiet", remote_name], cwd=project_dir, timeout=20.0)
        fetch_ok = rc_fetch == 0
        if not fetch_ok:
            fetch_error = err_fetch or "git fetch 失败"

    compare_ref = upstream or (f"{remote_name}/{branch}" if remote_name and branch else "")
    if compare_ref:
        rc_cnt, counts_raw, _ = _run_cmd(
            ["git", "rev-list", "--left-right", "--count", f"HEAD...{compare_ref}"],
            cwd=project_dir,
            timeout=5.0,
        )
        if rc_cnt == 0 and counts_raw:
            parts = counts_raw.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                ahead = int(parts[0])
                behind = int(parts[1])
        if behind > 0:
            rc_log, remote_log_raw, _ = _run_cmd(
                ["git", "log", "--oneline", "-n", "5", f"HEAD..{compare_ref}"],
                cwd=project_dir,
                timeout=5.0,
            )
            if rc_log == 0 and remote_log_raw:
                remote_commits = [line.strip() for line in remote_log_raw.splitlines() if line.strip()]

    return {
        "available": True,
        "branch": branch,
        "commit": commit_hash,
        "commit_subject": commit_subject,
        "commit_time": commit_time,
        "dirty_count": dirty_count,
        "remote_configured": remote_configured,
        "remote_name": remote_name,
        "upstream": upstream,
        "fetch_ok": fetch_ok,
        "fetch_error": fetch_error,
        "ahead": ahead,
        "behind": behind,
        "remote_commits": remote_commits,
    }


def get_system_info() -> dict[str, Any]:
    """返回轻量级运行实例标识信息，供重启后的前端热重连判断使用。"""
    now = time.time()
    managed_by_bat = os.environ.get("GAMESIGHT_MANAGED_BY_BAT", "").strip() == "1"
    return {
        "version": __version__,
        "boot_id": BOOT_ID,
        "pid": os.getpid(),
        "started_at": SERVER_STARTED_AT,
        "uptime_seconds": round(max(0.0, now - SERVER_STARTED_AT), 1),
        "elevated": _process_is_elevated(),
        "managed_by_launcher": managed_by_bat,
    }


def check_for_updates(*, fetch_remote: bool = False, project_dir: Path | None = None) -> dict[str, Any]:
    """检测本地源码变更、前端构建一致性以及 Git 远程更新状态。"""
    root = project_dir or _project_dir()
    info = get_system_info()

    backend_mtime, backend_entries = _latest_mtime(
        [root / "src" / "gamesight", root / "pyproject.toml"],
        suffixes=(".py", ".toml"),
    )
    backend_changed_files = [
        str(path.relative_to(root)).replace("\\", "/")
        for mt, path in backend_entries
        if mt > SERVER_STARTED_AT + 0.5
    ][:5]
    backend_needs_restart = backend_mtime > (SERVER_STARTED_AT + 0.5)

    webui_dir = root / "webui"
    dist_index = _dist_index_path(root)
    dist_exists = dist_index.is_file()
    dist_mtime = dist_index.stat().st_mtime if dist_exists else 0.0
    frontend_needs_rebuild = webui_dir.is_dir() and (not dist_exists or _frontend_is_stale(webui_dir, dist_index))
    dist_updated_since_boot = dist_exists and (
        _DIST_MTIME_AT_BOOT is None or dist_mtime > (_DIST_MTIME_AT_BOOT + 0.5)
    )
    frontend_assets_missing_at_boot = dist_exists and _DIST_MTIME_AT_BOOT is None

    git_info = _git_status_info(root, fetch_remote=fetch_remote)

    reasons: list[str] = []
    if git_info.get("behind", 0) > 0:
        reasons.append(f"Git 远程有 {git_info['behind']} 个新提交可拉取")
    if backend_needs_restart:
        reasons.append("后端源码自服务启动后有更新，需要重启服务生效")
    if frontend_needs_rebuild:
        reasons.append("前端源码有改动，尚未重新构建静态资源")
    elif frontend_assets_missing_at_boot:
        reasons.append("前端资源为服务启动后首次构建，需要重启服务以挂载 /assets")
    elif dist_updated_since_boot:
        reasons.append("前端资源已重新构建，刷新页面或重启后生效")

    has_remote_update = int(git_info.get("behind", 0) or 0) > 0
    needs_restart = backend_needs_restart or frontend_assets_missing_at_boot
    has_any_update = has_remote_update or backend_needs_restart or frontend_needs_rebuild or dist_updated_since_boot

    if fetch_remote:
        log_service.info(
            "SYSTEM",
            f"执行更新检查：远程领先={git_info.get('behind', 0)}，后端待重启={backend_needs_restart}，前端待构建={frontend_needs_rebuild}",
        )

    return {
        **info,
        "checked_at": time.time(),
        "fetch_remote": fetch_remote,
        "has_any_update": has_any_update,
        "has_remote_update": has_remote_update,
        "needs_restart": needs_restart,
        "backend_needs_restart": backend_needs_restart,
        "backend_changed_files": backend_changed_files,
        "frontend_exists": webui_dir.is_dir(),
        "frontend_dist_exists": dist_exists,
        "frontend_needs_rebuild": frontend_needs_rebuild,
        "dist_updated_since_boot": dist_updated_since_boot,
        "npm_available": (shutil.which("npm.cmd") or shutil.which("npm")) is not None,
        "git": git_info,
        "summary": "；".join(reasons) if reasons else "当前服务与本地前后端代码均为最新状态",
    }


def apply_updates(
    *,
    pull_git: bool = False,
    rebuild_frontend: bool = True,
    project_dir: Path | None = None,
) -> dict[str, Any]:
    """执行可选的 Git 快进拉取与前端静态资源打包（npm run build）。"""
    root = project_dir or _project_dir()
    steps: list[dict[str, Any]] = []

    if pull_git:
        git_before = _git_status_info(root, fetch_remote=False)
        if not git_before["available"] or not git_before["remote_configured"]:
            raise ValueError("当前目录未配置 Git 远程仓库，无法拉取更新")
        rc, out, err = _run_cmd(["git", "pull", "--ff-only"], cwd=root, timeout=30.0)
        steps.append({"step": "git_pull", "ok": rc == 0, "output": out or err})
        if rc != 0:
            raise RuntimeError(f"git pull --ff-only 失败：{err or out or '存在本地冲突或非快进历史'}")
        log_service.info("SYSTEM", f"Git 拉取更新成功：{out or 'Already up to date'}")

    if rebuild_frontend:
        webui_dir = root / "webui"
        if not webui_dir.is_dir():
            raise ValueError("未找到 webui 目录，无法构建前端资源")
        npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm_bin:
            raise RuntimeError("系统中未找到 npm，请先安装 Node.js 或手动运行 npm run build")
        log_service.info("SYSTEM", "正在执行 WebUI 前端打包 (npm run build)...")
        rc, out, err = _run_cmd([npm_bin, "run", "build"], cwd=webui_dir, timeout=180.0)
        steps.append({"step": "npm_build", "ok": rc == 0, "output": (out or err)[-1200:]})
        if rc != 0:
            raise RuntimeError(f"前端构建失败：{(err or out)[-600:]}")
        log_service.info("SYSTEM", "WebUI 前端静态资源已重新构建完成。")

    status = check_for_updates(fetch_remote=False, project_dir=root)
    return {
        "updated": True,
        "steps": steps,
        "status": status,
    }


def _spawn_detached_fallback_restarter(*, target_pid: int, project_dir: Path) -> None:
    """当服务不是从 start_webui.bat 循环拉起时，启动独立守护进程等待旧 PID 退出后拉起新实例。"""
    py_exe = sys.executable
    src_dir = str(project_dir / "src")
    wait_and_launch_code = (
        "import os, subprocess, sys, time\n"
        "try:\n"
        "    import psutil\n"
        "except Exception:\n"
        "    psutil = None\n"
        f"old_pid = {int(target_pid)}\n"
        "deadline = time.monotonic() + 18.0\n"
        "while time.monotonic() < deadline:\n"
        "    alive = False\n"
        "    if psutil is not None:\n"
        "        try:\n"
        "            alive = psutil.pid_exists(old_pid) and psutil.Process(old_pid).is_running()\n"
        "        except Exception:\n"
        "            alive = False\n"
        "    if not alive:\n"
        "        break\n"
        "    time.sleep(0.2)\n"
        "time.sleep(0.35)\n"
        "env = os.environ.copy()\n"
        "env['GAMESIGHT_OPEN_BROWSER'] = '0'\n"
        f"src_dir = {src_dir!r}\n"
        "prev_pp = env.get('PYTHONPATH', '')\n"
        "env['PYTHONPATH'] = src_dir + (os.pathsep + prev_pp if prev_pp else '')\n"
        f"cmd = [{py_exe!r}, '-c', 'from gamesight.web.app import run; run()']\n"
        "flags = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0)\n"
        f"subprocess.Popen(cmd, cwd={str(project_dir)!r}, env=env, creationflags=flags)\n"
    )
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [py_exe, "-c", wait_and_launch_code],
        cwd=str(project_dir),
        creationflags=creationflags,
        close_fds=True,
    )


def schedule_service_restart(
    *,
    delay_seconds: float = 0.45,
    force_exit_timeout_seconds: float = 3.5,
) -> dict[str, Any]:
    """标记当前服务进入优雅退出流程，并安排以原权限无缝拉起新实例。"""
    global _RESTART_REQUESTED, _RESTART_SCHEDULED
    with _STATE_LOCK:
        already = _RESTART_SCHEDULED
        _RESTART_REQUESTED = True
        _RESTART_SCHEDULED = True
        server = _UVICORN_SERVER
        hooks = list(_SHUTDOWN_HOOKS)
        force_exit_fn = _FORCE_EXIT_FN

    managed_by_bat = os.environ.get("GAMESIGHT_MANAGED_BY_BAT", "").strip() == "1"
    mode = "launcher_loop" if managed_by_bat else "detached_spawner"
    log_service.info("SYSTEM", f"收到 WebUI 重启请求（模式={mode}，当前 boot_id={BOOT_ID}），即将优雅重启服务...")

    if not already:
        _WATCHDOG_CANCEL.clear()
        if not managed_by_bat:
            try:
                _spawn_detached_fallback_restarter(target_pid=os.getpid(), project_dir=_project_dir())
            except Exception as exc:
                with _STATE_LOCK:
                    _RESTART_REQUESTED = False
                    _RESTART_SCHEDULED = False
                raise RuntimeError(f"无法拉起独立重启守护进程：{exc}") from exc

        def _run_hooks() -> None:
            for hook in hooks:
                try:
                    hook()
                except Exception:
                    pass

        def _trigger_shutdown() -> None:
            time.sleep(max(0.1, float(delay_seconds)))
            _run_hooks()
            target_exit_code = RESTART_EXIT_CODE if managed_by_bat else 0
            if server is not None:
                try:
                    server.should_exit = True
                except Exception:
                    try:
                        signal.raise_signal(signal.SIGTERM)
                    except Exception:
                        force_exit_fn(target_exit_code)
                        return

                # 看门狗兜底：若优雅停机超时仍卡在连接或后台线程上，先强制标 force_exit 再直接退出交还给守护循环
                timeout = max(0.2, float(force_exit_timeout_seconds))
                if _WATCHDOG_CANCEL.wait(timeout=timeout):
                    return
                try:
                    server.force_exit = True
                except Exception:
                    pass
                log_service.warn(
                    "SYSTEM",
                    f"优雅停机超过 {timeout:.1f}s 仍未结束（可能存在挂起连接或长任务），执行快速兜底退出以便立即重启...",
                )
                _run_hooks()
                time.sleep(0.25)
                if not _WATCHDOG_CANCEL.is_set():
                    force_exit_fn(target_exit_code)
                return

            try:
                signal.raise_signal(signal.SIGTERM)
            except Exception:
                force_exit_fn(target_exit_code)

        threading.Thread(target=_trigger_shutdown, name="gamesight-restart-trigger", daemon=True).start()

    return {
        "restarting": True,
        "mode": mode,
        "previous_boot_id": BOOT_ID,
        "pid": os.getpid(),
    }
