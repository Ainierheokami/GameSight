"""Thread-safe logging service with in-memory ring buffer, async disk persistence, and rotation."""

from __future__ import annotations

import atexit
import datetime
import json
import os
import queue
import re
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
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
    date: str | None = None

    def json(self) -> dict[str, object]:
        return asdict(self)


class LogService:
    """Thread-safe in-memory ring buffer with non-blocking async disk persistence and rotation."""

    def __init__(
        self,
        logs_dir: Path | None = None,
        max_entries: int = 1000,
        retention_days: int = 30,
        enable_disk_logging: bool = True,
    ) -> None:
        self._max_entries = max_entries
        self._retention_days = retention_days
        self._enable_disk = enable_disk_logging
        self._entries: list[LogEntry] = []
        self._next_id = 1
        self._lock = threading.RLock()
        self._listeners: list[Callable[[LogEntry], None]] = []

        if logs_dir is None:
            # 默认使用项目根目录下的 var/logs
            proj_root = Path(__file__).resolve().parents[3]
            self.logs_dir = (proj_root / "var" / "logs").resolve()
        else:
            self.logs_dir = Path(logs_dir).resolve()

        if self._enable_disk:
            try:
                self.logs_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

        # 启动时从磁盘温热回填今日（或最新）的日志
        if self._enable_disk:
            self._hydrate_from_disk()

        # 异步落盘队列与后台工作线程
        self._queue: queue.Queue[LogEntry | None] = queue.Queue(maxsize=20000)
        self._running = True
        self._worker_thread: threading.Thread | None = None

        if self._enable_disk:
            self._worker_thread = threading.Thread(
                target=self._persistence_worker,
                name="gamesight-log-writer",
                daemon=True,
            )
            self._worker_thread.start()
            atexit.register(self.close)

    def _hydrate_from_disk(self) -> None:
        """从当天或最近的 jsonl 日志留档文件中恢复最近的日志到内存环形缓冲区。"""
        if not self.logs_dir.is_dir():
            return
        today_str = datetime.date.today().isoformat()
        today_file = self.logs_dir / f"gamesight-events-{today_str}.jsonl"

        target_file = today_file if today_file.is_file() else None
        if not target_file:
            # 查找最近的 jsonl 文件
            jsonl_files = sorted(self.logs_dir.glob("gamesight-events-*.jsonl"), reverse=True)
            if jsonl_files:
                target_file = jsonl_files[0]

        if not target_file or not target_file.is_file():
            return

        hydrated: list[LogEntry] = []
        try:
            with open(target_file, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                # 取末尾最近的条目
                recent_lines = lines[-self._max_entries:]
                for line in recent_lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        entry = LogEntry(
                            id=int(data.get("id", len(hydrated) + 1)),
                            timestamp=str(data.get("timestamp", "")),
                            level=str(data.get("level", "INFO")),  # type: ignore
                            category=str(data.get("category", "SYSTEM")),  # type: ignore
                            message=str(data.get("message", "")),
                            detail=data.get("detail"),
                            date=data.get("date"),
                        )
                        hydrated.append(entry)
                    except Exception:
                        continue
        except Exception:
            pass

        with self._lock:
            if hydrated:
                self._entries = hydrated
                self._next_id = max(e.id for e in hydrated) + 1

    def _persistence_worker(self) -> None:
        """后台异步落盘工作循环，按天滚动写入并定期清理旧日志。"""
        last_clean_date = ""
        while self._running:
            try:
                # 阻塞获取或每 0.5s 检查一次
                item = self._queue.get(timeout=0.5)
                if item is None:
                    break
                batch = [item]
                while len(batch) < 100:
                    try:
                        next_item = self._queue.get_nowait()
                        if next_item is None:
                            self._running = False
                            break
                        batch.append(next_item)
                    except queue.Empty:
                        break

                self._write_batch_to_disk(batch)
                for _ in batch:
                    self._queue.task_done()

                # 每天检查并清理一次过期日志
                today_str = datetime.date.today().isoformat()
                if today_str != last_clean_date:
                    self._cleanup_old_logs()
                    last_clean_date = today_str

            except queue.Empty:
                continue
            except Exception:
                continue

    def _write_batch_to_disk(self, batch: list[LogEntry]) -> None:
        """批量将日志写入文本 .log 与结构化 .jsonl 文件。"""
        if not batch or not self.logs_dir.is_dir():
            return
        by_date: dict[str, list[LogEntry]] = {}
        for entry in batch:
            d_str = entry.date or datetime.date.today().isoformat()
            by_date.setdefault(d_str, []).append(entry)

        for d_str, entries in by_date.items():
            txt_path = self.logs_dir / f"gamesight-{d_str}.log"
            jsonl_path = self.logs_dir / f"gamesight-events-{d_str}.jsonl"

            # 1. 追加纯文本日志
            try:
                with open(txt_path, "a", encoding="utf-8", errors="replace") as f:
                    for e in entries:
                        f.write(f"[{d_str} {e.timestamp}] [{e.level:<5}] [{e.category:<7}] {e.message}\n")
            except Exception:
                pass

            # 2. 追加 JSON-Lines 结构化日志
            try:
                with open(jsonl_path, "a", encoding="utf-8", errors="replace") as f:
                    for e in entries:
                        f.write(json.dumps(e.json(), ensure_ascii=False) + "\n")
            except Exception:
                pass

    def _cleanup_old_logs(self) -> None:
        """清理超过 retention_days 的历史日志文件。"""
        if self._retention_days <= 0 or not self.logs_dir.is_dir():
            return
        cutoff = datetime.date.today() - datetime.timedelta(days=self._retention_days)
        try:
            for p in self.logs_dir.glob("gamesight-*.*"):
                match = re.search(r"gamesight(?:-events)?-(\d{4}-\d{2}-\d{2})\.(?:log|jsonl)", p.name)
                if match:
                    try:
                        file_date = datetime.date.fromisoformat(match.group(1))
                        if file_date < cutoff:
                            p.unlink(missing_ok=True)
                    except Exception:
                        continue
        except Exception:
            pass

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
        now = datetime.datetime.now()
        now_str = now.strftime("%H:%M:%S.%f")[:-3]
        date_str = now.strftime("%Y-%m-%d")

        with self._lock:
            entry = LogEntry(
                id=self._next_id,
                timestamp=now_str,
                level=level,
                category=category,
                message=message,
                detail=detail,
                date=date_str,
            )
            self._next_id += 1
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries.pop(0)
            callbacks = list(self._listeners)

            # 终端控制台彩色输出
            level_colors = {
                "INFO": "\033[92m",  # 亮绿
                "WARN": "\033[93m",  # 亮黄
                "ERROR": "\033[91m",  # 亮红
                "DEBUG": "\033[90m",  # 灰色
            }
            c_lvl = level_colors.get(entry.level, "")
            c_cat = "\033[96m"  # 亮青
            c_time = "\033[90m"  # 灰
            c_rst = "\033[0m"  # 重置
            print(
                f"{c_time}[{entry.timestamp}]{c_rst} [{c_lvl}{entry.level:<5}{c_rst}] [{c_cat}{entry.category}{c_rst}] {entry.message}",
                file=sys.stderr,
                flush=True,
            )

        # 异步非阻塞推送到落盘队列
        if self._enable_disk:
            try:
                self._queue.put_nowait(entry)
            except queue.Full:
                pass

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

    def list_archives(self) -> list[dict[str, object]]:
        """获取所有历史归档日志文件列表。"""
        if not self.logs_dir.is_dir():
            return []
        dates_map: dict[str, dict[str, object]] = {}
        for p in self.logs_dir.glob("gamesight-*.*"):
            match = re.search(r"gamesight(?:-events)?-(\d{4}-\d{2}-\d{2})\.(?:log|jsonl)", p.name)
            if match:
                date_str = match.group(1)
                try:
                    stat = p.stat()
                    if date_str not in dates_map:
                        dates_map[date_str] = {
                            "date": date_str,
                            "has_txt": False,
                            "has_jsonl": False,
                            "size_bytes": 0,
                            "updated_at": stat.st_mtime,
                        }
                    info = dates_map[date_str]
                    info["size_bytes"] = int(info["size_bytes"]) + stat.st_size
                    info["updated_at"] = max(float(info["updated_at"]), stat.st_mtime)
                    if p.name.endswith(".log"):
                        info["has_txt"] = True
                    elif p.name.endswith(".jsonl"):
                        info["has_jsonl"] = True
                except Exception:
                    continue

        results = sorted(dates_map.values(), key=lambda x: str(x["date"]), reverse=True)
        return results

    def get_archive_entries(
        self,
        date_str: str,
        limit: int = 500,
        category: str | None = None,
        level: str | None = None,
        search: str = "",
    ) -> list[dict[str, object]]:
        """读取指定历史日期的归档日志记录。"""
        jsonl_path = self.logs_dir / f"gamesight-events-{date_str}.jsonl"
        txt_path = self.logs_dir / f"gamesight-{date_str}.log"

        entries: list[dict[str, object]] = []

        if jsonl_path.is_file():
            try:
                with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                            entries.append(data)
                        except Exception:
                            continue
            except Exception:
                pass
        elif txt_path.is_file():
            try:
                idx = 1
                with open(txt_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        m = re.match(r"^\[(?:\d{4}-\d{2}-\d{2}\s+)?(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]\s+\[(\w+)\s*\]\s+\[(\w+)\s*\]\s*(.*)$", line)
                        if m:
                            entries.append({
                                "id": idx,
                                "timestamp": m.group(1),
                                "level": m.group(2).strip(),
                                "category": m.group(3).strip(),
                                "message": m.group(4),
                                "date": date_str,
                            })
                            idx += 1
            except Exception:
                pass

        filtered = entries
        if category and category != "ALL":
            filtered = [e for e in filtered if str(e.get("category", "")).upper() == category.upper()]
        if level and level != "ALL":
            filtered = [e for e in filtered if str(e.get("level", "")).upper() == level.upper()]
        if search:
            s_low = search.lower()
            filtered = [e for e in filtered if s_low in str(e.get("message", "")).lower()]

        return filtered[-limit:] if limit > 0 else filtered

    def get_export_file(self, date_str: str) -> Path | None:
        """获取指定日期的纯文本日志文件供下载，若不存在则按需生成。"""
        txt_path = self.logs_dir / f"gamesight-{date_str}.log"
        if txt_path.is_file():
            return txt_path

        jsonl_path = self.logs_dir / f"gamesight-events-{date_str}.jsonl"
        if jsonl_path.is_file():
            try:
                with open(jsonl_path, "r", encoding="utf-8", errors="replace") as rf, open(txt_path, "w", encoding="utf-8") as wf:
                    for line in rf:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            d = json.loads(line)
                            wf.write(f"[{date_str} {d.get('timestamp')}] [{d.get('level'):<5}] [{d.get('category'):<7}] {d.get('message')}\n")
                        except Exception:
                            continue
                return txt_path
            except Exception:
                pass
        return None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def close(self) -> None:
        """安全刷新队列并停止后台落盘线程。"""
        if self._worker_thread and self._worker_thread.is_alive():
            try:
                self._queue.put_nowait(None)
                self._worker_thread.join(timeout=2.0)
            except Exception:
                pass


log_service = LogService()
