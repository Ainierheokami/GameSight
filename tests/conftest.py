"""测试不碰正式数据：运行历史和日志都写到临时目录。

历史只留最近几条，测试写进去会挤掉真实运行，还会被 agent 当成「最近一次」。
"""

from __future__ import annotations

from pathlib import Path
import tempfile

import pytest

from gamesight import mcp_artifacts, mcp_server
from gamesight.core.logging_service import log_service
from gamesight.web.app import remote_settings
from gamesight.web.web_user import web_key

# 口令和令牌设置也用临时的：开发机上填过令牌的话，没带身份的测试请求会全被挡住
_LOCAL = tempfile.TemporaryDirectory(prefix="gamesight-tests-")
web_key.path = Path(_LOCAL.name) / "web_key.json"
remote_settings.path = Path(_LOCAL.name) / "remote_source.json"


@pytest.fixture(autouse=True, scope="session")
def _logs_in_tmp(tmp_path_factory: pytest.TempPathFactory):
    original, log_service.logs_dir = log_service.logs_dir, tmp_path_factory.mktemp("logs")
    yield
    log_service.flush() if hasattr(log_service, "flush") else None
    log_service.logs_dir = original


@pytest.fixture(autouse=True)
def _no_quiet_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """在 Windows 上跑测试时不动真正的虚拟屏和焦点；要测安静模式的自己换上假桌面。"""
    monkeypatch.setattr(mcp_server.script_runner, "_quiet_mode", None)


@pytest.fixture(autouse=True)
def _runs_in_tmp(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = mcp_artifacts.runs_root
    monkeypatch.setattr(mcp_artifacts, "runs_root", lambda base_dir=None: real(base_dir or tmp_path / "gamesight-runs"))
    # 有的测试把整个 mcp_artifacts 换成替身，路径判断会退回正式目录，所以这里也要改
    monkeypatch.setattr(mcp_server, "_runs_root_path", lambda: mcp_artifacts.runs_root())
    monkeypatch.setattr(mcp_server, "_RUN_HISTORY", {})
    monkeypatch.setattr(mcp_server, "_RUN_ORDER", [])
