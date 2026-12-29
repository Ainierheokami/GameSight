"""Loopback-only artifact store and HTTP server for MCP run results.

Artifacts (result summary, execution log, screenshot) are written under
``var/runs/<run_id>/``. The HTTP server binds ``127.0.0.1`` on an ephemeral
port only, so results are reachable from the local machine exclusively and can
never be exposed to other network interfaces. Each link carries a random part, so
other local programs cannot guess it; links stop working when the process exits.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_DATA_URI_PATTERN = re.compile(r"^data:image/(png|jpeg);base64,(.+)$", re.DOTALL)
_SCREENSHOT_EXTENSIONS = {"png": ".png", "jpeg": ".jpg"}
_CONTENT_TYPES = {
    "result.json": "application/json; charset=utf-8",
    "report.log": "text/plain; charset=utf-8",
    "screenshot.png": "image/png",
    "screenshot.jpg": "image/jpeg",
}


def runs_root(base_dir: str | Path | None = None) -> Path:
    """Return the directory that holds one sub-directory per run."""
    if base_dir is None:
        from gamesight.storage import app_paths

        return app_paths.var_dir / "runs"
    return Path(base_dir)


def validate_run_id(run_id: str) -> str:
    """Reject run ids that could escape the artifacts root."""
    if not _RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("Run id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
    return run_id


def decode_screenshot(data_uri: str) -> tuple[bytes, str]:
    """Decode an inline image data URI into raw bytes and its file name."""
    match = _DATA_URI_PATTERN.fullmatch(data_uri.strip())
    if match is None:
        raise ValueError("Screenshot must be a data:image/png|jpeg;base64 URI")
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except Exception as error:
        raise ValueError("Screenshot payload is not valid base64") from error
    return raw, f"screenshot{_SCREENSHOT_EXTENSIONS[match.group(1)]}"


def save_run_artifacts(
    run_id: str,
    *,
    result: dict[str, object],
    log_lines: list[str],
    screenshot_data_uri: str | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, object]:
    """Persist result summary, execution log, and optional screenshot for one run."""
    validate_run_id(run_id)
    directory = runs_root(base_dir) / run_id
    directory.mkdir(parents=True, exist_ok=True)

    (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (directory / "report.log").write_text("\n".join(log_lines) + ("\n" if log_lines else ""), encoding="utf-8")
    files: dict[str, str] = {"result": "result.json", "report": "report.log"}

    if screenshot_data_uri:
        try:
            raw, name = decode_screenshot(screenshot_data_uri)
            (directory / name).write_bytes(raw)
            files["screenshot"] = name
        except ValueError:
            files["screenshot_error"] = "invalid"

    return {"run_id": run_id, "directory": str(directory), "files": files}


_LINK_SECRET = secrets.token_bytes(32)


def artifact_path(run_id: str) -> str:
    """这次运行的结果在链接里的位置。随机的那段每次运行都不一样，知道一条也推不出别的。"""
    return f"/artifacts/{hmac.new(_LINK_SECRET, run_id.encode(), hashlib.sha256).hexdigest()[:32]}/{run_id}"


def _make_handler(root: Path) -> type[BaseHTTPRequestHandler]:
    class ArtifactHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            folder, _, name = self.path.split("?", 1)[0].rpartition("/")
            run_id = folder.rpartition("/")[2]
            valid = (
                name in _CONTENT_TYPES
                and _RUN_ID_PATTERN.fullmatch(run_id) is not None
                and hmac.compare_digest(folder.encode(), artifact_path(run_id).encode())
            )
            target = root / run_id / name if valid else None
            if target is None or not target.resolve().is_relative_to(root.resolve()) or not target.is_file():
                self.send_error(404)
                return
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", _CONTENT_TYPES[name])
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    return ArtifactHandler


class ArtifactServer:
    """Static file server restricted to saved artifacts, bound to loopback only."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self._root = runs_root(base_dir)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._base_url: str | None = None
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str | None:
        return self._base_url

    def start(self) -> str:
        """Bind 127.0.0.1 on an ephemeral port exactly once and return the base URL."""
        with self._lock:
            if self._base_url is not None:
                return self._base_url
            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self._root))
            thread = threading.Thread(target=server.serve_forever, name="gamesight-mcp-artifacts", daemon=True)
            thread.start()
            self._server = server
            self._thread = thread
            self._base_url = f"http://127.0.0.1:{server.server_address[1]}"
            return self._base_url

    def shutdown(self) -> None:
        with self._lock:
            server, thread, self._server, self._thread, self._base_url = (
                self._server,
                self._thread,
                None,
                None,
                None,
            )
        if server is not None:
            server.shutdown()
            server.server_close()


_SERVER: ArtifactServer | None = None
_SERVER_LOCK = threading.Lock()


def get_artifact_server() -> ArtifactServer:
    """Return the process-wide artifact server, creating it on first use."""
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER is None:
            _SERVER = ArtifactServer()
        return _SERVER


def artifact_base_url() -> str:
    """Start the loopback artifact server on demand and return its base URL."""
    return get_artifact_server().start()
