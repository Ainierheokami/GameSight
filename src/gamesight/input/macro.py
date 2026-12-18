"""Portable JSON macro timeline and safe, cancellable playback."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Any, Callable

from gamesight.input.contracts import InputController

# 常见扫描码到可读按键名的反向映射（用于语义脚本导出）
_SCANCODE_TO_KEY_NAME: dict[int, str] = {
    1: "Esc", 2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0",
    14: "Backspace", 15: "Tab",
    16: "Q", 17: "W", 18: "E", 19: "R", 20: "T", 21: "Y", 22: "U", 23: "I", 24: "O", 25: "P",
    28: "Enter", 29: "Ctrl",
    30: "A", 31: "S", 32: "D", 33: "F", 34: "G", 35: "H", 36: "J", 37: "K", 38: "L",
    42: "Shift", 44: "Z", 45: "X", 46: "C", 47: "V", 48: "B", 49: "N", 50: "M",
    54: "Shift", 56: "Alt", 57: "Space",
    59: "F1", 60: "F2", 61: "F3", 62: "F4", 63: "F5", 64: "F6",
    65: "F7", 66: "F8", 67: "F9", 68: "F10", 87: "F11", 88: "F12",
    0xE048: "Up", 0xE050: "Down", 0xE04B: "Left", 0xE04D: "Right",
}
_MODIFIER_NAMES = {"Ctrl", "Shift", "Alt"}


@dataclass(frozen=True, slots=True)
class ClickSnapshot:
    """录制鼠标点击瞬间的画面快照与帧内坐标。"""

    t_ms: int
    screen_pos: tuple[int, int]
    frame_pos: tuple[int, int]
    frame: Any = None
    button: str = "left"

@dataclass(frozen=True, slots=True)
class MacroEvent:
    t_ms: int
    kind: str
    value: int | str | tuple[int, int]
@dataclass(frozen=True, slots=True)
class Macro:
    events: tuple[MacroEvent, ...]

    @property
    def duration_ms(self) -> int:
        return self.events[-1].t_ms if self.events else 0

    def save(self, path: str | Path) -> Path:
        target = Path(path); target.write_text(json.dumps({"version": 1, "events": [asdict(e) for e in self.events]}, ensure_ascii=False, indent=2), encoding="utf-8"); return target
    @classmethod
    def load(cls, path: str | Path) -> "Macro":
        data = json.loads(Path(path).read_text(encoding="utf-8")); return cls(tuple(MacroEvent(**e) for e in data["events"]))
class MacroRecorder:
    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._start = self._clock()
        self._events: list[MacroEvent] = []
        self._lock = Lock()

    def elapsed_ms(self) -> int:
        return max(0, round((self._clock() - self._start) * 1000))

    def record(self, kind: str, value: int | str | tuple[int, int], *, t_ms: int | None = None) -> MacroEvent:
        event = MacroEvent(self.elapsed_ms() if t_ms is None else max(0, t_ms), kind, value)
        with self._lock:
            self._events.append(event)
        return event

    def finish(self) -> Macro:
        with self._lock:
            return Macro(tuple(self._events))

def macro_to_task_steps(macro: Macro) -> list[str]:
    """Convert an absolute macro timeline into editable task-step expressions."""

    steps: list[str] = []
    previous_time = 0
    for event in macro.events:
        delay_ms = max(0, event.t_ms - previous_time)
        previous_time = event.t_ms
        if delay_ms:
            seconds = f"{delay_ms / 1000:.3f}".rstrip("0").rstrip(".")
            steps.append(f"sleep(seconds={seconds})")
        if event.kind == "move":
            x, y = event.value
            steps.append(f"input_move(x={x}, y={y})")
        elif event.kind in {"mouse_down", "mouse_up"}:
            steps.append(f'input_{event.kind}(button="{event.value}")')
        elif event.kind == "scroll":
            dx, dy = event.value
            steps.append(f"input_scroll(dx={dx}, dy={dy})")
        elif event.kind in {"key_down", "key_up"}:
            steps.append(f"input_{event.kind}(scan_code={event.value})")
    return steps


def _key_label(scan_code: int) -> str:
    return _SCANCODE_TO_KEY_NAME.get(int(scan_code), str(int(scan_code)))


def _format_sleep(delay_ms: int) -> str:
    seconds = f"{delay_ms / 1000:.2f}".rstrip("0").rstrip(".")
    return f"sleep(seconds={seconds})"


def _pick_clicked_text(lines: list[Any], fx: int, fy: int) -> Any | None:
    """在局部 OCR 行中找出包含点击点或距离点击点最近的文字框。"""
    best_line = None
    best_dist = float("inf")
    for line in lines:
        box = getattr(line, "box", None)
        text = str(getattr(line, "text", "") or "").strip()
        if box is None or not text:
            continue
        # 包含点击点（附带 10px 容差）直接优先匹配
        if (box.x - 10) <= fx <= (box.x + box.width + 10) and (box.y - 10) <= fy <= (box.y + box.height + 10):
            return line
        cx = box.x + box.width / 2.0
        cy = box.y + box.height / 2.0
        dist = ((cx - fx) ** 2 + (cy - fy) ** 2) ** 0.5
        if dist <= 48.0 and dist < best_dist:
            best_dist = dist
            best_line = line
    return best_line


def _normalized_region_for_box(box: Any, frame_w: int, frame_h: int) -> str:
    """按文字命中框计算带安全边距的归一化区域字符串（x y 宽 高）。"""
    pad_x = max(24, int(round(frame_w * 0.04)))
    pad_y = max(16, int(round(frame_h * 0.04)))
    left = max(0, box.x - pad_x)
    top = max(0, box.y - pad_y)
    right = min(frame_w, box.x + box.width + pad_x)
    bottom = min(frame_h, box.y + box.height + pad_y)
    rx = round(left / frame_w, 3)
    ry = round(top / frame_h, 3)
    rw = round(max(1, right - left) / frame_w, 3)
    rh = round(max(1, bottom - top) / frame_h, 3)
    return f"{rx:.3f} {ry:.3f} {min(1.0 - rx, rw):.3f} {min(1.0 - ry, rh):.3f}"


def _click_step_from_snapshot(
    snapshot: ClickSnapshot | None,
    fallback_pos: tuple[int, int] | None,
    button: str,
    *,
    click_index: int,
    ocr_reader: Any | None,
    asset_registrar: Callable[[Any, tuple[int, int], int], str | None] | None,
    lang: str,
) -> str:
    """将单次鼠标点击转化为语义定位步骤（优先 find_text，其次模板，最后裸坐标）。"""
    from gamesight.core.contracts import Rect

    action = "right_click" if button == "right" else "click"
    if snapshot is not None and snapshot.frame is not None:
        frame = snapshot.frame
        frame_h, frame_w = frame.shape[:2]
        fx, fy = snapshot.frame_pos
        if 0 <= fx < frame_w and 0 <= fy < frame_h:
            if ocr_reader is not None:
                try:
                    roi_w = min(frame_w, max(240, int(frame_w * 0.25)))
                    roi_h = min(frame_h, max(120, int(frame_h * 0.16)))
                    rx = max(0, min(frame_w - roi_w, fx - roi_w // 2))
                    ry = max(0, min(frame_h - roi_h, fy - roi_h // 2))
                    lines = ocr_reader.read(frame, region=Rect(rx, ry, roi_w, roi_h), lang=lang)
                    matched = _pick_clicked_text(lines, fx, fy)
                    if matched is not None:
                        clean_text = str(matched.text).replace('"', "").replace(",", " ").strip()
                        if clean_text:
                            region_str = _normalized_region_for_box(matched.box, frame_w, frame_h)
                            return (
                                f'find_text(text="{clean_text}", region="{region_str}", '
                                f'action="{action}", timeout_seconds=10)'
                            )
                except Exception:
                    pass
            if asset_registrar is not None:
                try:
                    asset_ref = asset_registrar(frame, (fx, fy), click_index)
                    if asset_ref:
                        return f'find_template(path="{asset_ref}", confidence=0.85, action="{action}", timeout_seconds=10)'
                except Exception:
                    pass
            return f'click(x={fx}, y={fy}, button="{button}")'
    pos = fallback_pos or (0, 0)
    return f'click(x={pos[0]}, y={pos[1]}, button="{button}")'


def macro_to_semantic_steps(
    macro: Macro,
    *,
    snapshots: list[ClickSnapshot] | tuple[ClickSnapshot, ...] = (),
    ocr_reader: Any | None = None,
    asset_registrar: Callable[[Any, tuple[int, int], int], str | None] | None = None,
    min_sleep_seconds: float = 0.35,
    lang: str = "",
) -> list[str]:
    """把人类录制的操作流转换为语义化脚本步骤（合并按键、过滤鼠标轨迹、结合点击截图生成 OCR/模板步骤）。"""
    if ocr_reader is None and any(snap.frame is not None for snap in snapshots):
        try:
            from gamesight.vision.ocr import text_reader

            ocr_reader = text_reader
        except Exception:
            ocr_reader = None

    steps: list[str] = []
    min_sleep_ms = max(0, round(min_sleep_seconds * 1000))
    last_action_ms = 0
    cursor_pos: tuple[int, int] | None = None
    held_modifiers: list[int] = []
    open_keys: dict[int, int] = {}
    open_mouse: dict[str, tuple[int, tuple[int, int] | None]] = {}
    snap_used = [False] * len(snapshots)
    click_counter = 0

    def maybe_sleep(at_ms: int) -> None:
        nonlocal last_action_ms
        delta = at_ms - last_action_ms
        if steps and delta >= min_sleep_ms:
            steps.append(_format_sleep(delta))
        last_action_ms = at_ms

    def pop_snapshot(at_ms: int, button: str) -> ClickSnapshot | None:
        best_idx = -1
        best_diff = 350
        for idx, snap in enumerate(snapshots):
            if snap_used[idx] or snap.button != button:
                continue
            diff = abs(snap.t_ms - at_ms)
            if diff <= best_diff:
                best_diff = diff
                best_idx = idx
        if best_idx >= 0:
            snap_used[best_idx] = True
            return snapshots[best_idx]
        return None

    events = macro.events
    idx = 0
    while idx < len(events):
        event = events[idx]
        if event.kind == "move":
            if isinstance(event.value, tuple) and len(event.value) == 2:
                cursor_pos = (int(event.value[0]), int(event.value[1]))
            idx += 1
            continue

        if event.kind == "key_down":
            sc = int(event.value)
            label = _key_label(sc)
            # 若紧接着就是该键的 key_up（中间无鼠标点击/其他非 move 键），合并为一次敲击
            next_idx = idx + 1
            while next_idx < len(events) and events[next_idx].kind == "move":
                next_idx += 1
            if next_idx < len(events) and events[next_idx].kind == "key_up" and int(events[next_idx].value) == sc:
                maybe_sleep(event.t_ms)
                if held_modifiers and label not in _MODIFIER_NAMES:
                    chord = "+".join([_key_label(m) for m in held_modifiers] + [label])
                    steps.append(f'press_chord(keys="{chord}")')
                else:
                    steps.append(f'press_scan_codes(scan_code="{label}")')
                last_action_ms = events[next_idx].t_ms
                idx = next_idx + 1
                continue
            if label in _MODIFIER_NAMES:
                if sc not in held_modifiers:
                    held_modifiers.append(sc)
                maybe_sleep(event.t_ms)
                steps.append(f'input_key_down(scan_code="{label}")')
                open_keys[sc] = event.t_ms
            else:
                maybe_sleep(event.t_ms)
                steps.append(f'input_key_down(scan_code="{label}")')
                open_keys[sc] = event.t_ms
            idx += 1
            continue

        if event.kind == "key_up":
            sc = int(event.value)
            label = _key_label(sc)
            if sc in held_modifiers:
                held_modifiers.remove(sc)
            if sc in open_keys:
                open_keys.pop(sc, None)
                maybe_sleep(event.t_ms)
                steps.append(f'input_key_up(scan_code="{label}")')
            idx += 1
            continue

        if event.kind == "mouse_down":
            button = str(event.value)
            open_mouse[button] = (event.t_ms, cursor_pos)
            idx += 1
            continue

        if event.kind == "mouse_up":
            button = str(event.value)
            down_info = open_mouse.pop(button, None)
            if down_info is not None:
                down_ms, down_pos = down_info
                snap = pop_snapshot(down_ms, button)
                click_counter += 1
                maybe_sleep(down_ms)
                steps.append(
                    _click_step_from_snapshot(
                        snap,
                        down_pos or cursor_pos,
                        button,
                        click_index=click_counter,
                        ocr_reader=ocr_reader,
                        asset_registrar=asset_registrar,
                        lang=lang,
                    )
                )
                last_action_ms = event.t_ms
            idx += 1
            continue

        if event.kind == "scroll":
            dx, dy = event.value  # type: ignore[misc]
            maybe_sleep(event.t_ms)
            steps.append(f"input_scroll(dx={int(dx)}, dy={int(dy)})")
            idx += 1
            continue

        idx += 1

    # 收尾清理未释放的修饰键
    for sc in reversed(held_modifiers):
        steps.append(f'input_key_up(scan_code="{_key_label(sc)}")')
    return steps


class MacroReplayer:
    def play(self, macro: Macro, controller: InputController, stop: Event | None = None) -> bool:
        stop = stop or Event(); start = time.monotonic(); keys: set[int] = set(); buttons: set[str] = set()
        try:
            for event in macro.events:
                while not stop.is_set() and time.monotonic() - start < event.t_ms / 1000: time.sleep(.001)
                if stop.is_set(): return False
                if event.kind == "key_down": controller.key_down(int(event.value)); keys.add(int(event.value))
                elif event.kind == "key_up": controller.key_up(int(event.value)); keys.discard(int(event.value))
                elif event.kind == "move": controller.move_to(*event.value)  # type: ignore[arg-type]
                elif event.kind == "mouse_down": controller.mouse_down(str(event.value)); buttons.add(str(event.value))
                elif event.kind == "mouse_up": controller.mouse_up(str(event.value)); buttons.discard(str(event.value))
                elif event.kind == "scroll": controller.scroll(*event.value)  # type: ignore[arg-type]
            return True
        finally:
            for key in keys: controller.key_up(key)
            for button in buttons: controller.mouse_up(button)
