"""每次运行一份报告：``var/runs/<run_id>/report.json``。

脚本跑的过程中由 :class:`RunRecorder` 随手记（每个脚本的结局、数据、体力、等待、求助），结束时收尾；
:class:`RunReportStore` 负责读写、列表和统计。报告只是记录：写失败、文件坏了都不影响脚本。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
TRIGGERS = ("web", "mcp", "schedule")
OUTCOMES = ("succeeded", "partial", "failed", "cancelled")
INTERRUPTED_REASON = "GameSight 在运行途中退出或重启，运行被打断。"

_REPORT_FILE = "report.json"
_MAX_METRICS = 100
_MAX_ISSUES = 50
_MAX_TEXT = 500
# 跑很久的脚本中途没有事情可记时，隔这么久也写一次，被打断时才知道大概跑到什么时候
_HEARTBEAT_SECONDS = 30.0
# 只给程序自己看的字段，对外不返回
_PRIVATE_KEYS = ("owner",)
_DETAIL_KEYS = ("scripts", "assists", "issues")


@dataclass(frozen=True)
class RunOptions:
    """一次运行从哪里启动、要不要在失败时求助；只对这一次有效。"""

    run_id: str = ""
    trigger: str = "web"
    assist: bool = False
    assist_timeout_seconds: float = 180.0
    assist_limit: int = 5
    quiet: bool | None = None  # 这次要不要安静模式，不填按设置
    # 说好对着哪台电脑跑：远程是 remote:<协助编号>，本机是空字符串。开始时不是它就不跑；None 不核对
    source: str | None = None


def new_run_id(target_id: str, root: Path | None = None) -> str:
    """``目标-日期-时间``；同一秒里撞名时加编号。"""
    clean = re.sub(r"[^A-Za-z0-9_.-]", "-", target_id.strip())[:40].strip("-._") or "run"
    base = f"{clean}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    if root is None:
        return base
    number, candidate = 1, base
    while (root / candidate / _REPORT_FILE).exists():
        number += 1
        candidate = f"{base}-{number}"
    return candidate


def _runs_root() -> Path:
    from gamesight import mcp_artifacts

    return mcp_artifacts.runs_root()


def _clip(value: object, limit: int = _MAX_TEXT) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _duration_text(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours} 小时" if hours else "", f"{minutes} 分" if minutes else "", f"{secs} 秒" if secs or total < 60 else ""]
    return " ".join(part for part in parts if part)


def clean_value(value: Any) -> Any:
    """能当数字用的转成数字，其余当文字。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        return int(value) if value.is_integer() else value
    text = _clip(value, 200)
    plain = re.sub(r"(?<=\d)[,，](?=\d{3}(?:\D|$))", "", text)
    if re.fullmatch(r"[+-]?(?:0|[1-9]\d{0,14})", plain):
        return int(plain)
    if re.fullmatch(r"[+-]?\d{1,15}\.\d+", plain):
        return float(plain)
    return text


def _process_identity() -> dict[str, Any]:
    try:
        import psutil

        return {"pid": os.getpid(), "created": round(psutil.Process().create_time(), 2)}
    except Exception:
        return {"pid": os.getpid(), "created": 0.0}


def _owner_alive(owner: Any) -> bool:
    """写这份报告的进程还在不在；进程号会被别的程序重用，所以还要对启动时间。"""
    if not isinstance(owner, dict) or not owner.get("pid"):
        return False
    try:
        import psutil

        process = psutil.Process(int(owner["pid"]))
        created = float(owner.get("created") or 0.0)
        return not created or abs(process.create_time() - created) < 2.0
    except Exception:
        return False


def compose_summary(report: dict[str, Any]) -> str:
    """一句话说清这次跑成什么样，只用报告里真实有的数据。"""
    name = report.get("target_name") or report.get("target_id") or "这次运行"
    used = _duration_text(float(report.get("duration_seconds") or 0))
    outcome = report.get("outcome")
    skipped = [str(item.get("name") or item.get("script_id")) for item in report.get("scripts") or [] if item.get("status") == "skipped"]
    head = {
        "running": f"「{name}」正在运行，已用 {used}",
        "succeeded": f"「{name}」全部跑完，用时 {used}",
        "partial": f"「{name}」跑完了但没全做成，用时 {used}",
        "failed": f"「{name}」中断，用时 {used}",
        "cancelled": f"「{name}」被停止，用时 {used}",
    }.get(str(outcome), f"「{name}」用时 {used}")
    parts = [head]
    stamina = report.get("stamina") or {}
    if stamina.get("spent") is not None:
        parts.append(f"消耗{stamina.get('name') or '体力'} {stamina['spent']}")
    latest = stamina.get("after") if stamina.get("after") is not None else stamina.get("before")
    if latest is not None and outcome != "running":
        limit = f"/{stamina['limit']}" if stamina.get("limit") else ""
        when = "" if stamina.get("after") is not None or stamina.get("spent") is None else "开始时"
        parts.append(f"{when}{stamina.get('name') or '体力'} {latest}{limit}")
    if skipped:
        parts.append(f"{len(skipped)} 个脚本中途跳过：{'、'.join(skipped)}")
    if report.get("recoveries"):
        reasons = list(dict.fromkeys(_clip(item.get("reason"), 80) for item in report["recoveries"] if isinstance(item, dict)))
        parts.append(f"游戏中途断过，自动恢复 {len(report['recoveries'])} 次（{'、'.join(reasons)}）")
    if report.get("assists"):
        parts.append(f"求助 {len(report['assists'])} 次")
    if outcome == "failed" and report.get("outcome_reason"):
        parts.append(f"原因：{_clip(report['outcome_reason'], 160)}")
    return "；".join(parts).rstrip("。") + "。"


class RunReportStore:
    """读写 ``var/runs`` 下的报告。

    已经结束的报告不会再变，读过一次就把摘要留在内存里，之后列表只看目录名；
    坏文件跳过，文件有变化时再试。
    """

    def __init__(self, root: Path | None = None) -> None:
        self._fixed_root = root
        self._lock = threading.Lock()
        self._cached_root: Path | None = None
        # run_id -> (文件修改时刻, 摘要；坏文件为 None)
        self._cache: dict[str, tuple[int, dict[str, Any] | None]] = {}

    @property
    def root(self) -> Path:
        return self._fixed_root or _runs_root()

    def path(self, run_id: str) -> Path:
        from gamesight.mcp_artifacts import validate_run_id

        return self.root / validate_run_id(run_id) / _REPORT_FILE

    def write(self, report: dict[str, Any]) -> None:
        """整份原子替换：读的人要么看到旧的，要么看到新的。"""
        path = self.path(str(report["run_id"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{_REPORT_FILE}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
        try:
            temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
            for attempt in range(6):
                try:
                    temporary.replace(path)
                    return
                except PermissionError:
                    # Windows 上有人正在读这个文件时替换会失败，稍等再试
                    if attempt == 5:
                        raise
                    time.sleep(0.05)
        finally:
            temporary.unlink(missing_ok=True)

    def _load(self, path: Path) -> dict[str, Any] | None:
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(report, dict) or report.get("run_id") != path.parent.name:
                return None
            report["started_at"] = float(report["started_at"])
            report["duration_seconds"] = float(report.get("duration_seconds") or 0.0)
            if report.get("outcome") not in (*OUTCOMES, "running"):
                return None
            for key in ("scripts", "metrics", "assists", "issues", "recoveries"):
                if not isinstance(report.get(key), list):
                    report[key] = []
            if not isinstance(report.get("stamina"), dict):
                report["stamina"] = None
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if report["outcome"] == "running" and not _owner_alive(report.get("owner")):
            report = self._close_interrupted(path, report)
        return report

    def _close_interrupted(self, path: Path, report: dict[str, Any]) -> dict[str, Any]:
        """写到一半进程就没了：按最后一次写入的时间收尾。"""
        try:
            last_seen = path.stat().st_mtime
        except OSError:
            last_seen = report["started_at"]
        report["finished_at"] = round(max(report["started_at"], last_seen), 3)
        report["duration_seconds"] = round(report["finished_at"] - report["started_at"], 1)
        report["outcome"] = "failed"
        report["outcome_reason"] = INTERRUPTED_REASON
        for item in report["assists"]:
            if isinstance(item, dict) and not item.get("closed_at"):
                item.update(closed_at=report["finished_at"], resolution="interrupted", by="timeout")
        report["issues"].append({"level": "ERROR", "message": f"{INTERRUPTED_REASON}结束时间按最后一次记录算。"})
        report["summary"] = compose_summary(report)
        try:
            self.write(report)
        except OSError:
            pass
        return report

    def get(self, run_id: str) -> dict[str, Any] | None:
        report = self._load(self.path(run_id))
        return public_report(report) if report is not None else None

    def _summaries(self) -> list[dict[str, Any]]:
        root = self.root
        with self._lock:
            if root != self._cached_root:
                self._cached_root, self._cache = root, {}
            try:
                names = [entry.name for entry in os.scandir(root) if entry.is_dir()]
            except OSError:
                names = []
            for gone in self._cache.keys() - set(names):
                del self._cache[gone]
            for name in names:
                cached = self._cache.get(name)
                if cached and cached[1] is not None and cached[1]["outcome"] != "running":
                    continue
                path = root / name / _REPORT_FILE
                try:
                    changed = path.stat().st_mtime_ns
                except OSError:  # 老的运行没有报告
                    continue
                if cached and cached[1] is None and cached[0] == changed:
                    continue
                report = self._load(path)
                summary = None
                if report is not None:
                    summary = {key: value for key, value in public_report(report).items() if key not in _DETAIL_KEYS}
                    summary["script_count"] = len(report["scripts"])
                    summary["assist_count"] = len(report["assists"])
                self._cache[name] = (changed, summary)
            found = [item for _changed, item in self._cache.values() if item is not None]
        return sorted(found, key=lambda item: (item["started_at"], item["run_id"]), reverse=True)

    def list(self, *, game_id: str = "", limit: int = 50, before: float = 0.0) -> dict[str, Any]:
        """从新到旧；``before`` 传上一页返回的 ``next_before``。"""
        limit = max(1, min(200, int(limit)))
        rows = [
            item
            for item in self._summaries()
            if (not game_id or item.get("game_id") == game_id) and (not before or item["started_at"] < before)
        ]
        page = rows[:limit]
        shown = copy.deepcopy(page)
        for item in shown:
            if item["outcome"] == "running":
                item["duration_seconds"] = round(max(0.0, time.time() - item["started_at"]), 1)
                item["summary"] = compose_summary(item)
        return {
            "runs": shown,
            "next_before": page[-1]["started_at"] if len(rows) > limit else None,
        }

    def stats(self, *, game_id: str = "", days: float = 7) -> dict[str, Any]:
        """最近几天已经结束的运行；正在跑的不算进来。"""
        since = time.time() - max(0.0, float(days)) * 86400
        rows = [
            item
            for item in self._summaries()
            if item["started_at"] >= since and item["outcome"] != "running" and (not game_id or item.get("game_id") == game_id)
        ]
        result: dict[str, Any] = {"runs": len(rows), **{name: 0 for name in OUTCOMES}, "total_seconds": 0.0, "stamina_spent": 0}
        targets: dict[str, dict[str, Any]] = {}
        for item in rows:
            result[item["outcome"]] += 1
            result["total_seconds"] += item["duration_seconds"]
            spent = (item.get("stamina") or {}).get("spent")
            if isinstance(spent, (int, float)):
                result["stamina_spent"] += spent
            entry = targets.setdefault(
                str(item.get("target_id")),
                {"target_id": item.get("target_id"), "target_name": item.get("target_name"), "runs": 0, "succeeded": 0, "avg_seconds": 0.0},
            )
            entry["runs"] += 1
            entry["succeeded"] += item["outcome"] == "succeeded"
            entry["avg_seconds"] += item["duration_seconds"]
        for entry in targets.values():
            entry["avg_seconds"] = round(entry["avg_seconds"] / entry["runs"], 1)
        result["total_seconds"] = round(result["total_seconds"], 1)
        result["by_target"] = sorted(targets.values(), key=lambda item: item["runs"], reverse=True)
        return result


def public_report(report: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in report.items() if key not in _PRIVATE_KEYS}


def brief_report(report: dict[str, Any]) -> dict[str, Any]:
    """给 agent 汇报用的精简版：每个脚本的结局和警告原文在 get_run_result 别的字段里已经有了。"""
    brief = {
        key: report.get(key)
        for key in ("run_id", "outcome", "outcome_reason", "summary", "started_at", "finished_at", "duration_seconds", "metrics", "stamina", "waits", "recoveries")
    }
    brief["assists"] = [
        {
            "reason": item.get("reason"),
            "step": item.get("step"),
            "resolution": item.get("resolution"),
            "by": item.get("by"),
            "actions": len(item.get("actions") or []),
        }
        for item in report.get("assists") or []
    ]
    return brief


class RunRecorder:
    """一次运行的记录员。所有方法都不抛错，也可以从别的线程调用。"""

    def __init__(
        self,
        store: RunReportStore,
        *,
        run_id: str,
        target_type: str,
        target_id: str,
        target_name: str,
        game_id: str = "",
        game_name: str = "",
        trigger: str = "web",
        source: str = "",
    ) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._started_mono = time.monotonic()
        self._last_write = 0.0
        self._spent_unknown = False
        self.run_id, self.source = run_id, source
        self._report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "target_type": target_type,
            "target_id": target_id,
            "target_name": target_name,
            "game_id": game_id,
            "game_name": game_name,
            "trigger": trigger if trigger in TRIGGERS else "web",
            "source": source,
            "started_at": round(time.time(), 3),
            "finished_at": None,
            "duration_seconds": 0.0,
            "outcome": "running",
            "outcome_reason": "",
            "scripts": [],
            "metrics": [],
            "stamina": None,
            "waits": {"user_seconds": 0.0, "assist_seconds": 0.0, "paused_seconds": 0.0},
            "assists": [],
            "recoveries": [],
            "issues": [],
            "summary": "",
            "owner": _process_identity(),
        }
        self.flush()

    @property
    def finished(self) -> bool:
        with self._lock:
            return self._report["outcome"] != "running"

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            return copy.deepcopy(public_report(self._report))

    def _refresh(self) -> None:
        if self._report["finished_at"] is None:
            self._report["duration_seconds"] = round(time.monotonic() - self._started_mono, 1)
        self._report["summary"] = compose_summary(self._report)

    def flush(self) -> None:
        with self._lock:
            self._last_write = time.monotonic()
            try:
                self._refresh()
                self._store.write(self._report)
            except Exception as error:
                from gamesight.core.logging_service import log_service

                log_service.debug("SYSTEM", f"运行报告没写成，不影响脚本: {error}")

    def heartbeat(self) -> None:
        if time.monotonic() - self._last_write >= _HEARTBEAT_SECONDS:
            self.flush()

    def script(self, script_id: str, name: str, status: str, duration_seconds: float, reason: str = "") -> None:
        with self._lock:
            self._report["scripts"].append(
                {
                    "script_id": script_id,
                    "name": name,
                    "status": status,
                    "duration_seconds": round(max(0.0, duration_seconds), 1),
                    "reason": _clip(reason),
                }
            )
            self.flush()

    def restart_scripts(self) -> None:
        """启动卡死后从头重来：前面记的脚本不算数。"""
        with self._lock:
            self._report["scripts"].clear()

    def metric(self, key: str, label: str, value: Any, unit: str = "", group: str = "") -> bool:
        key = _clip(key or label, 80)
        cleaned = clean_value(value)
        if not key or cleaned == "":
            return False
        entry = {"key": key, "label": _clip(label or key, 80), "value": cleaned, "unit": _clip(unit, 20), "group": _clip(group, 40)}
        with self._lock:
            metrics = self._report["metrics"]
            position = next((index for index, item in enumerate(metrics) if item["key"] == key), None)
            if position is not None:
                metrics[position] = entry
            elif len(metrics) < _MAX_METRICS:
                metrics.append(entry)
            else:
                return False
        return True

    def stamina(
        self,
        *,
        reading: int | None = None,
        limit: int | None = None,
        name: str = "",
        spent: int | None = None,
        spent_unknown: bool = False,
    ) -> None:
        """reading 是画面上真读到的数，第一次当 before，之后都更新 after。

        spent 是这次新消耗的（按实际领奖或结算的场次算），会累加；有一段说不清消耗了多少时传
        spent_unknown，整次运行的 spent 就记为 null，不拿不完整的数当总数。
        """
        with self._lock:
            entry = self._report["stamina"] or {"before": None, "after": None, "spent": None, "limit": None, "name": ""}
            self._report["stamina"] = entry
            if name:
                entry["name"] = name
            if limit:
                entry["limit"] = int(limit)
            if reading is not None:
                entry["before" if entry["before"] is None else "after"] = int(reading)
            if spent or spent_unknown:
                entry["after"] = None  # 之前读到的数已经过时，等下一次真读到再填
            if spent is not None:
                entry["spent"] = (entry["spent"] or 0) + int(spent)
            self._spent_unknown = self._spent_unknown or spent_unknown
            if self._spent_unknown:
                entry["spent"] = None
                self._report["metrics"] = [item for item in self._report["metrics"] if item["key"] != "stamina_spent"]
            elif entry["spent"] is not None:
                self.metric("stamina_spent", f"消耗{entry['name'] or '体力'}", entry["spent"], "点", "体力")

    def issue(self, level: str, message: str) -> None:
        with self._lock:
            issues = self._report["issues"]
            if len(issues) < _MAX_ISSUES:
                issues.append({"level": str(level), "message": _clip(message)})

    def wait(self, kind: str, seconds: float) -> None:
        with self._lock:
            waits = self._report["waits"]
            waits[f"{kind}_seconds"] = round(waits.get(f"{kind}_seconds", 0.0) + max(0.0, seconds), 1)

    def recovery(self, entry: dict[str, Any]) -> None:
        """任务跑到一半游戏断了，自动恢复了一次。"""
        with self._lock:
            self._report["recoveries"].append({**entry, "reason": _clip(entry.get("reason"))})
            self.flush()

    def assist_opened(self, assist_id: str, reason: str, step: str, opened_at: float) -> None:
        with self._lock:
            self._report["assists"].append(
                {
                    "id": assist_id,
                    "reason": _clip(reason),
                    "step": _clip(step),
                    "opened_at": opened_at,
                    "closed_at": None,
                    "resolution": "",
                    "by": "",
                    "actions": [],
                }
            )
            self.flush()

    def assist_action(self, assist_id: str, action: dict[str, Any]) -> None:
        with self._lock:
            for item in self._report["assists"]:
                if item["id"] == assist_id:
                    item["actions"].append(action)

    def assist_closed(self, assist_id: str, resolution: str, by: str, note: str = "") -> None:
        with self._lock:
            for item in self._report["assists"]:
                if item["id"] == assist_id:
                    item.update(closed_at=round(time.time(), 3), resolution=resolution, by=by)
                    if note:
                        item["note"] = _clip(note)
            self.flush()

    def finish(self, outcome: str, reason: str = "") -> None:
        """第一次说的结局算数（例如先点了停止）；之后再调用只补齐最后几条记录。"""
        with self._lock:
            if self._report["outcome"] == "running":
                self._report["finished_at"] = round(time.time(), 3)
                self._report["duration_seconds"] = round(time.monotonic() - self._started_mono, 1)
                self._report["outcome"] = outcome if outcome in OUTCOMES else "failed"
                self._report["outcome_reason"] = _clip(reason)
            self.flush()


run_reports = RunReportStore()
