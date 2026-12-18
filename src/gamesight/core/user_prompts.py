"""Thread-safe human-in-the-loop prompt broker between MCP agents and the WebUI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import threading
import time
import uuid

from gamesight.core.logging_service import log_service

_TERMINAL_STATES = {"answered", "cancelled", "expired"}
_MAX_HISTORY = 50
_MAX_OPTIONS = 20
_MAX_WAIT_SECONDS = 40.0


@dataclass(slots=True)
class UserPromptRecord:
    """One interactive question raised by an MCP agent for the user in WebUI."""

    prompt_id: str
    title: str
    question: str
    options: tuple[str, ...] = ()
    multi_select: bool = False
    allow_custom: bool = True
    default_option: str = ""
    game_id: str = ""
    context: str = ""
    timeout_seconds: float = 300.0
    created_at_mono: float = field(default_factory=time.monotonic)
    created_at_iso: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    expires_at_mono: float = 0.0
    state: str = "pending"  # pending | answered | cancelled | expired
    selected_options: tuple[str, ...] = ()
    answer_text: str = ""
    answered_at_iso: str = ""
    cancel_reason: str = ""

    def __post_init__(self) -> None:
        if self.expires_at_mono <= 0:
            self.expires_at_mono = self.created_at_mono + max(5.0, float(self.timeout_seconds))

    def refresh_expiry(self, now: float | None = None) -> None:
        """Transition pending prompts past deadline to expired once."""
        current = time.monotonic() if now is None else now
        if self.state == "pending" and current >= self.expires_at_mono:
            self.state = "expired"
            self.answered_at_iso = datetime.now().isoformat(timespec="seconds")

    def remaining_seconds(self, now: float | None = None) -> float:
        current = time.monotonic() if now is None else now
        if self.state != "pending":
            return 0.0
        return round(max(0.0, self.expires_at_mono - current), 1)

    def json(self, now: float | None = None) -> dict[str, object]:
        current = time.monotonic() if now is None else now
        self.refresh_expiry(current)
        return {
            "prompt_id": self.prompt_id,
            "title": self.title,
            "question": self.question,
            "options": list(self.options),
            "multi_select": self.multi_select,
            "allow_custom": self.allow_custom,
            "default_option": self.default_option,
            "game_id": self.game_id,
            "context": self.context,
            "timeout_seconds": self.timeout_seconds,
            "remaining_seconds": self.remaining_seconds(current),
            "created_at": self.created_at_iso,
            "state": self.state,
            "terminal": self.state in _TERMINAL_STATES,
            "selected_options": list(self.selected_options),
            "answer_text": self.answer_text,
            "answered_at": self.answered_at_iso,
            "cancel_reason": self.cancel_reason,
        }


class UserPromptBroker:
    """In-memory broker coordinating agent questions and WebUI answers."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._prompts: dict[str, UserPromptRecord] = {}
        self._order: list[str] = []
        self._shutting_down = False

    def _prune_locked(self) -> None:
        now = time.monotonic()
        for record in self._prompts.values():
            record.refresh_expiry(now)
        while len(self._order) > _MAX_HISTORY:
            oldest = self._order[0]
            rec = self._prompts.get(oldest)
            if rec is not None and rec.state == "pending":
                # 尽量先清理已终结的旧记录，避免误删仍在等待的提问
                removable = next(
                    (pid for pid in self._order if self._prompts.get(pid) and self._prompts[pid].state in _TERMINAL_STATES),
                    None,
                )
                target = removable or oldest
            else:
                target = oldest
            self._order.remove(target)
            self._prompts.pop(target, None)

    def create_prompt(
        self,
        *,
        question: str,
        title: str = "Agent 需要您的确认",
        options: list[str] | tuple[str, ...] = (),
        multi_select: bool = False,
        allow_custom: bool = True,
        default_option: str = "",
        game_id: str = "",
        context: str = "",
        timeout_seconds: float = 300.0,
    ) -> dict[str, object]:
        clean_question = (question or "").strip()
        if not clean_question:
            raise ValueError("提问内容 question 不能为空。")
        clean_title = (title or "").strip() or "Agent 需要您的确认"

        seen: set[str] = set()
        clean_options: list[str] = []
        for raw in options or ():
            opt = str(raw).strip()
            if opt and opt not in seen:
                seen.add(opt)
                clean_options.append(opt)
                if len(clean_options) >= _MAX_OPTIONS:
                    break

        if not clean_options and not allow_custom:
            raise ValueError("未提供候选项时必须允许自定义回复 (allow_custom=True)。")

        clean_default = (default_option or "").strip()
        clean_timeout = max(10.0, min(float(timeout_seconds), 1800.0))
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        prompt_id = f"prompt-{stamp}-{uuid.uuid4().hex[:6]}"

        record = UserPromptRecord(
            prompt_id=prompt_id,
            title=clean_title,
            question=clean_question,
            options=tuple(clean_options),
            multi_select=bool(multi_select),
            allow_custom=bool(allow_custom),
            default_option=clean_default,
            game_id=(game_id or "").strip(),
            context=(context or "").strip(),
            timeout_seconds=clean_timeout,
        )

        with self._cond:
            self._prompts[prompt_id] = record
            self._order.append(prompt_id)
            self._prune_locked()
            self._cond.notify_all()
            snapshot = record.json()

        log_service.info("MCP", f"💬 Agent 发起用户提问 [{prompt_id}]: {clean_question[:60]}")
        return snapshot

    def _resolve_id_locked(self, prompt_id: str) -> UserPromptRecord:
        clean_id = (prompt_id or "").strip()
        if clean_id:
            record = self._prompts.get(clean_id)
            if record is None:
                raise KeyError(f"未找到提问记录: {clean_id}")
            return record
        # 不传 prompt_id 时优先返回最近一条仍处于等待状态的提问，否则返回最新一条记录
        for pid in reversed(self._order):
            rec = self._prompts.get(pid)
            if rec is not None:
                rec.refresh_expiry()
                if rec.state == "pending":
                    return rec
        if self._order:
            rec = self._prompts.get(self._order[-1])
            if rec is not None:
                return rec
        raise KeyError("当前没有任何 Agent 提问记录。")

    def get_prompt(self, prompt_id: str = "", *, wait_seconds: float = 0.0) -> dict[str, object]:
        wait = max(0.0, min(float(wait_seconds or 0.0), _MAX_WAIT_SECONDS))
        deadline = time.monotonic() + wait
        with self._cond:
            record = self._resolve_id_locked(prompt_id)
            while True:
                now = time.monotonic()
                record.refresh_expiry(now)
                if record.state in _TERMINAL_STATES or now >= deadline or self._shutting_down:
                    return record.json(now)
                # 以较短间隔兼顾超时到期唤醒与响应即时唤醒
                slice_wait = min(deadline - now, max(0.05, record.expires_at_mono - now), 1.0)
                self._cond.wait(timeout=slice_wait)

    def respond(
        self,
        prompt_id: str,
        *,
        selected_options: list[str] | tuple[str, ...] = (),
        answer_text: str = "",
    ) -> dict[str, object]:
        clean_text = (answer_text or "").strip()
        clean_selected: list[str] = []
        seen: set[str] = set()
        for raw in selected_options or ():
            val = str(raw).strip()
            if val and val not in seen:
                seen.add(val)
                clean_selected.append(val)

        with self._cond:
            record = self._resolve_id_locked(prompt_id)
            record.refresh_expiry()
            if record.state != "pending":
                raise RuntimeError(f"该提问已处于「{record.state}」状态，无法重复提交。")

            if record.options:
                invalid = [opt for opt in clean_selected if opt not in record.options]
                if invalid:
                    raise ValueError(f"包含无效选项: {', '.join(invalid)}")
                if not record.multi_select and len(clean_selected) > 1:
                    raise ValueError("该提问为单选模式，不能提交多个选项。")

            if not clean_selected and not clean_text:
                raise ValueError("请至少选择一个选项或填写回复内容。")
            if not record.allow_custom and not clean_selected and clean_text:
                raise ValueError("该提问仅允许从预设选项中选择。")

            record.selected_options = tuple(clean_selected)
            record.answer_text = clean_text
            record.state = "answered"
            record.answered_at_iso = datetime.now().isoformat(timespec="seconds")
            snapshot = record.json()
            self._cond.notify_all()

        summary = ", ".join(clean_selected) if clean_selected else clean_text[:40]
        log_service.info("MCP", f"✅ 用户已回复提问 [{record.prompt_id}]: {summary}")
        return snapshot

    def cancel(self, prompt_id: str = "", *, reason: str = "用户或 Agent 取消了本次询问") -> dict[str, object]:
        with self._cond:
            record = self._resolve_id_locked(prompt_id)
            record.refresh_expiry()
            if record.state == "pending":
                record.state = "cancelled"
                record.cancel_reason = (reason or "").strip() or "已取消"
                record.answered_at_iso = datetime.now().isoformat(timespec="seconds")
                self._cond.notify_all()
            snapshot = record.json()

        log_service.info("MCP", f"🚫 提问已取消 [{record.prompt_id}]: {snapshot.get('cancel_reason')}")
        return snapshot

    def shutdown_waiters(self) -> None:
        """服务关闭或重启前立即唤醒所有长轮询等待线程，避免阻塞 Uvicorn 退出。"""
        with self._cond:
            self._shutting_down = True
            self._cond.notify_all()

    def list_prompts(self, status: str = "") -> list[dict[str, object]]:
        clean_status = (status or "").strip().lower()
        with self._cond:
            self._prune_locked()
            now = time.monotonic()
            items = [self._prompts[pid].json(now) for pid in self._order if pid in self._prompts]
        if clean_status:
            return [item for item in items if str(item.get("state", "")).lower() == clean_status]
        return items

    def pending_snapshots(self) -> list[dict[str, object]]:
        return self.list_prompts(status="pending")


user_prompt_broker = UserPromptBroker()
