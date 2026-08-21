"""In-memory circular log buffer and system event hub for WebUI and MCP."""

from __future__ import annotations

import datetime
from dataclasses import asdict, dataclass
from threading import RLock
from typing import Callable, Literal

LogLevel = Literal["INFO", "WARN", "ERROR", "DEBUG"]
LogCategory = Literal["SYSTEM", "SCRIPT", "TASK", "INPUT", "MCP", "CAPTURE"]


@dataclass(frozen=True, slots=True)
class LogEntry:
    id: int
    timestamp: str
    level: LogLevel
    category: LogCategory
    message: str
    detail: dict[str, object] | None = None

    def json(self) -> dict[str, object]:
        return asdict(self)


class LogService:
    """Thread-safe in-memory ring buffer holding recent runtime events."""

    def __init__(self, max_entries: int = 1000) -> None:
        self._max_entries = max_entries
        self._entries: list[LogEntry] = []
        self._next_id = 1
        self._lock = RLock()
        self._listeners: list[Callable[[LogEntry], None]] = []

    def add_listener(self, listener: Callable[[LogEntry], None]) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[LogEntry], None]) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def append(
        self,
        level: LogLevel,
        category: LogCategory,
        message: str,
        detail: dict[str, object] | None = None,
    ) -> LogEntry:
        now_str = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        with self._lock:
            entry = LogEntry(
                id=self._next_id,
                timestamp=now_str,
                level=level,
                category=category,
                message=message,
                detail=detail,
            )
            self._next_id += 1
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries.pop(0)
            callbacks = list(self._listeners)
            
            # 终端控制台彩色输出
            level_colors = {
                "INFO": "\033[92m",   # 亮绿
                "WARN": "\033[93m",   # 亮黄
                "ERROR": "\033[91m",  # 亮红
                "DEBUG": "\033[90m",  # 灰色
            }
            c_lvl = level_colors.get(entry.level, "")
            c_cat = "\033[96m"  # 亮青
            c_time = "\033[90m" # 灰
            c_rst = "\033[0m"   # 重置
            print(f"{c_time}[{entry.timestamp}]{c_rst} [{c_lvl}{entry.level:<5}{c_rst}] [{c_cat}{entry.category}{c_rst}] {entry.message}", flush=True)

        for cb in callbacks:
            try:
                cb(entry)
            except Exception:
                pass
        return entry

    def info(self, category: LogCategory, message: str, detail: dict[str, object] | None = None) -> LogEntry:
        return self.append("INFO", category, message, detail)

    def warn(self, category: LogCategory, message: str, detail: dict[str, object] | None = None) -> LogEntry:
        return self.append("WARN", category, message, detail)

    def error(self, category: LogCategory, message: str, detail: dict[str, object] | None = None) -> LogEntry:
        return self.append("ERROR", category, message, detail)

    def debug(self, category: LogCategory, message: str, detail: dict[str, object] | None = None) -> LogEntry:
        return self.append("DEBUG", category, message, detail)

    def list(
        self,
        since_id: int = 0,
        limit: int = 200,
        category: str | None = None,
        level: str | None = None,
    ) -> list[LogEntry]:
        with self._lock:
            items = [e for e in self._entries if e.id > since_id]
            if category and category != "ALL":
                items = [e for e in items if e.category.upper() == category.upper()]
            if level and level != "ALL":
                items = [e for e in items if e.level.upper() == level.upper()]
            return items[-limit:] if limit > 0 else items

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


log_service = LogService()