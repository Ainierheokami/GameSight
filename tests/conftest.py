"""测试不碰正式数据：运行历史和日志都写到临时目录。

历史只留最近几条，测试写进去会挤掉真实运行，还会被 agent 当成「最近一次」。
"""

from __future__ import annotations

import pytest

from gamesight import mcp_artifacts, mcp_server
from gamesight.core.logging_service import log_service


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
