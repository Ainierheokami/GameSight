"""认清现在停在哪个画面，一步步走到指定的画面。

画面规则在 ``screens.json``（见 vision/screens.py）：``go`` 写从这里能直接去哪，``leave`` 写怎么退一步。
每走一步都重新认画面：先在 ``go`` 连成的图上找最短的路，没有路就退一步再找。
"""

from __future__ import annotations

import heapq
import re
import time
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from threading import Event
from typing import Any

from gamesight.core.logging_service import log_service

# 同一条路走了没到的次数；到了就不再走它
_MAX_MISSES = 3
# 同一条路总共能走几次，防止在几个画面之间打转
_MAX_USES = 5
_MAX_LEAVES = 4
_MAX_MOVES = 40
_MISS_COST = 10
# 下载、更新的进度还在动时，从上次有变化起再等这么久；总共不超过后一个数
_PROGRESS_GRACE_SECONDS = 300.0
_PROGRESS_MAX_SECONDS = 3 * 3600.0


def split_targets(text: str) -> list[str]:
    return [item.strip() for item in (text or "").split("|") if item.strip()] or ["world"]


def destinations(rules: Iterable[Any]) -> list[Any]:
    """能当目标的画面：大世界，和从别的画面走得到的。"""
    rules = list(rules)
    reached = {"world"}.union(*(rule.go for rule in rules)) if rules else set()
    return [rule for rule in rules if rule.id in reached and rule.kind == "page" and not rule.forbidden]


def progress_text(seen: Iterable[str]) -> str:
    """画面上的百分比和已下载大小；下载速度不算，卡住时它也会跳。"""
    return " ".join(re.findall(r"\d+(?:\.\d+)?\s*(?:%|％|[KMG]i?B(?!\s*/\s*[sS秒]))", " ".join(seen)))


class Route:
    """一次导航走过的路：选下一步，记住哪条路走不通。"""

    def __init__(self, rules: Iterable[Any], targets: Iterable[str]) -> None:
        self.rules = {rule.id: rule for rule in rules}
        self.targets = set(targets)
        self.misses: Counter[tuple[str, str]] = Counter()
        self.uses: Counter[tuple[str, str]] = Counter()
        self.leaves: Counter[str] = Counter()
        self.trail: list[str] = []
        self.stuck = ""

    def _open(self, edge: tuple[str, str]) -> bool:
        rule = self.rules.get(edge[1])
        usable = rule is not None and rule.kind == "page" and not rule.forbidden
        return usable and self.misses[edge] < _MAX_MISSES and self.uses[edge] < _MAX_USES

    def next_hop(self, start: str) -> str | None:
        """去最近的目标，下一步该去哪个画面；没有路返回 None。没走通过的路排到后面。"""
        queue: list[tuple[int, int, str, str]] = [(0, 0, start, "")]
        done: set[str] = set()
        order = 0
        while queue:
            cost, _order, here, first = heapq.heappop(queue)
            if here in done:
                continue
            done.add(here)
            if here in self.targets and first:
                return first
            for there in self.rules[here].go if here in self.rules else ():
                if there not in done and self._open((here, there)):
                    order += 1
                    heapq.heappush(queue, (cost + 1 + _MISS_COST * self.misses[here, there], order, there, first or there))
        return None

    def visit(self, name: str) -> None:
        if not self.trail or self.trail[-1] != name:
            self.trail.append(name)

    def missed(self, edge: tuple[str, str]) -> None:
        self.misses[edge] += 1
        self.stuck = f"从「{self.name(edge[0])}」去「{self.name(edge[1])}」试了 {self.misses[edge]} 次没到"

    def name(self, screen: str) -> str:
        return self.rules[screen].name if screen in self.rules else screen

    def story(self) -> str:
        shown = self.trail if len(self.trail) <= 12 else [*self.trail[:4], "…", *self.trail[-7:]]
        parts = [f"走过：{' → '.join(shown)}"] if len(self.trail) > 1 else []
        if self.stuck:
            parts.append(f"卡在：{self.stuck}")
        return "；".join(parts)


class ScreenNavMixin:
    """依赖 ScriptRunner 的取画面、执行步骤、失败策略等成员。"""

    def _screen_rules(self, game: Any | None) -> list[Any]:
        from gamesight.vision.screens import load_rules

        game_id = str(getattr(game, "id", "") or "")
        paths = getattr(self._profile_registry, "paths", None)
        workspace = getattr(paths, "workspace_dir", None)
        if not game_id or not workspace:
            return []
        return load_rules(Path(workspace), game_id)

    def _recognize_screen(self, rules: list[Any], game: Any | None) -> tuple[Any | None, list[str]]:
        """看一眼整个画面，返回（认出的画面, 画面上的文字）。"""
        from gamesight.vision.ocr import text_reader
        from gamesight.vision.screens import recognize

        frame, _, _ = self._latest_match_frame()
        lines = text_reader.read(frame, lang=str(getattr(game, "ocr_lang", "") or ""))
        height, width = frame.shape[:2]
        return recognize(rules, lines, (width, height)), [line.text for line in lines]

    def _clear_popup(self, game: Any | None, stop_event: Event, depth: int, max_depth: int) -> bool:
        """要找的东西没出现时，看看是不是被弹窗挡住了；关掉了弹窗返回 True。"""
        if self._handling_screen or (self.watching_remote() and self.remote_input() is None) or not (rules := self._screen_rules(game)):
            return False
        rule, _seen = self._recognize_screen(rules, game)
        if rule is None:
            return False
        if rule.kind == "stop":
            raise RuntimeError(f"停在「{rule.name}」：{rule.reason or '需要人来处理'}")
        if rule.kind != "popup" or not rule.calibrated:  # 没核对过的弹窗，脚本中途不顺手去关
            return False
        log_service.info("SCRIPT", f"🪟 被弹窗「{rule.name}」挡住了，先关掉再继续。")
        return self._leave_screen(rule, game, stop_event, depth, max_depth)

    def _leave_screen(self, rule: Any, game: Any | None, stop_event: Event, depth: int, max_depth: int) -> bool:
        return self._screen_steps(rule.leave, f"离开「{rule.name}」", game, stop_event, depth, max_depth)

    def _screen_steps(
        self, steps: Iterable[str], what: str, game: Any | None, stop_event: Event, depth: int, max_depth: int
    ) -> bool:
        """做一组换画面的步骤；没按预期完成也不报错，由调用方重新认画面。返回 False 是被停止了。"""
        from gamesight.core.script_runner import SkipScriptException

        previous, self._handling_screen = self._handling_screen, True
        try:
            for step in steps:
                if not self.execute_step(step, game=game, stop_event=stop_event, depth=depth + 1, max_depth=max_depth):
                    return False
            return True
        except (SkipScriptException, TimeoutError) as error:
            # 画面可能已经自己变了，交给下一轮重新认
            log_service.debug("SCRIPT", f"{what}时没按预期完成: {getattr(error, 'reason', '') or error}")
            return True
        finally:
            self._handling_screen = previous

    def _execute_ensure_screen(
        self, params: dict[str, str], *, game: Any | None, stop_event: Event, depth: int, max_depth: int
    ) -> bool:
        """走到目标画面；``screen`` 用 | 隔开时到其中任意一个就算到。"""
        rules = self._screen_rules(game)
        wanted = split_targets(params.get("screen", "world"))
        known = {rule.id: rule for rule in rules}
        missing = [item for item in wanted if item not in known]
        if missing:
            raise ValueError(f"screens.json 里没有画面「{'、'.join(missing)}」，可选: {', '.join(known) or '（这个游戏还没有画面规则）'}")
        goal = "或".join(f"「{known[item].name}」" for item in wanted)
        route = Route(rules, wanted)
        started = self._active_clock()
        deadline = started + max(5.0, float(params.get("timeout_seconds", "90")))
        # 不认识的画面先等动画过去，再依次试这几种通用退法
        fallback = [None, None, 'press_scan_codes(scan_code="Esc")', None, 'press_scan_codes(scan_code="Esc")', None]
        unknown = blank = confirmed = moves = 0
        pending: tuple[str, str] | None = None  # 刚走的那条路，还不知道到没到
        looked_again = False
        progress = ""
        waiting: tuple[str, float] = ("", 0.0)
        last_name = ""
        seen: list[str] = []
        reason = ""
        for_user = False
        while self._active_clock() < deadline:
            if stop_event.is_set():
                return False
            rule, seen = self._recognize_screen(rules, game)
            name = rule.name if rule else "不认识的画面"
            if name != last_name:
                log_service.info("SCRIPT", f"🧭 现在停在：{name}", {"seen_text": seen[:40]})
                last_name = name
            if rule is not None or seen:
                route.visit(name)
            if rule is not None and rule.id in route.targets:
                confirmed += 1
                if confirmed >= 2:  # 过场中途可能闪过一下，连着两次都是才算到了
                    return True
                time.sleep(0.4)
                continue
            confirmed = 0
            if not seen and blank < 8:  # 黑屏或过场，一个字都没有，等它过去
                blank += 1
                time.sleep(1.5)
                continue
            if rule is None:
                if unknown >= len(fallback):
                    reason = "停在不认识的画面，试过等待和 Esc 都退不出来"
                    break
                step = fallback[unknown]
                unknown += 1
                if step:
                    self.execute_step(step, game=game, stop_event=stop_event, depth=depth + 1, max_depth=max_depth)
                time.sleep(1.5)
                continue
            unknown = blank = 0
            if rule.kind == "stop":
                reason = f"停在「{rule.name}」：{rule.reason or '需要人来处理'}"
                for_user = rule.forbidden  # 登录、顶号这类只能用户自己处理，不求助，免得被点掉
                break
            if rule.kind == "wait":
                now = self._active_clock()
                moved = progress_text(seen) if rule.progress else ""
                changed = bool(moved) and moved != progress
                if waiting[0] != rule.id or changed:
                    waiting = (rule.id, now)
                if changed:
                    if progress:  # 进度还在往前走，不按原来的时限算超时
                        deadline = max(deadline, min(now + _PROGRESS_GRACE_SECONDS, started + _PROGRESS_MAX_SECONDS))
                    progress = moved
                if rule.wait_seconds and now - waiting[1] >= rule.wait_seconds:
                    reason = f"在「{rule.name}」等了 {rule.wait_seconds:.0f} 秒还没过去：{rule.reason or '需要人来处理'}"
                    break
                time.sleep(1.5)
                continue
            waiting = ("", 0.0)
            if pending is not None and rule.id not in pending and rule.kind == "popup":
                pass  # 半路插进来的弹窗，先关掉，再看到没到
            elif pending is not None:
                if rule.id == pending[0] and not looked_again:  # 换画面有动画，多看一眼再说没走成
                    looked_again = True
                    time.sleep(1.0)
                    continue
                if rule.id != pending[1]:
                    route.missed(pending)
                pending = None
            moves += 1
            if moves > _MAX_MOVES:
                reason = f"走了 {_MAX_MOVES} 步还没到{goal}"
                break
            there, begun = route.next_hop(rule.id), self._active_clock()
            if there is not None:
                pending, looked_again = (rule.id, there), False
                route.uses[pending] += 1
                log_service.info("SCRIPT", f"🧭 从「{rule.name}」去「{route.name(there)}」")
                done = self._screen_steps(
                    rule.go[there], f"去「{route.name(there)}」", game, stop_event, depth, max_depth
                )
            elif rule.leave or not rule.go:
                route.leaves[rule.id] += 1
                if route.leaves[rule.id] > _MAX_LEAVES:
                    reason = f"反复退不出「{rule.name}」"
                    break
                done = self._leave_screen(rule, game, stop_event, depth, max_depth)
            else:
                reason = f"从「{rule.name}」没有路能到{goal}"
                break
            if not done:
                return False
            if any(step.startswith("auto_chess") for step in rule.leave):  # 存进度退出对局可能要等几分钟
                deadline += self._active_clock() - begun
            time.sleep(1.0)
        reason = reason or f"没能到{goal}，最后停在「{last_name}」"
        if story := route.story():
            reason = f"{reason}。{story}"
        detail = {
            "screen": last_name,
            "trail": list(route.trail),
            "stuck_at_edge": route.stuck,
            "seen_text": seen[:40],
            "error_screenshot": self._capture_error_snapshot(),
        }
        return self._handle_step_failure(params.get("on_failure", "abort"), reason, detail, expected=for_user)

    def _describe_stuck_screen(self, game: Any | None) -> dict[str, Any] | None:
        try:
            rules = self._screen_rules(game)
            rule, seen = self._recognize_screen(rules, game)
            return {"screen": rule.name if rule else "不认识的画面", "seen_text": seen[:40]}
        except Exception as error:
            log_service.debug("SCRIPT", f"中断时没能看清画面: {error}")
            return None
