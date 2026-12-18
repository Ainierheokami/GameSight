"""通用小地图视觉里程计（Visual Minimap Odometry）与视频路点抽取基础能力。

不依赖特定游戏坐标或底图：通过相位相关（Phase Correlation）估算相邻帧间
小地图背景的平移向量，从而在无需任何游戏内部 API 的前提下重建局部移动轨迹，
并结合交互区 OCR 识别标记潜在的宝箱/收集点与传送跳变点。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from pathlib import Path
from typing import Any, Iterable, Iterator

import cv2
import numpy as np

from gamesight.core.contracts import Rect
from gamesight.vision.ocr import normalize_text, parse_region

DEFAULT_INTERACT_KEYWORDS: tuple[str, ...] = (
    "开启",
    "战利品",
    "宝箱",
    "调查",
    "拾取",
    "交互",
    "Interact",
    "Open",
    "Chest",
)


@dataclass(frozen=True, slots=True)
class MinimapShift:
    """相邻两帧间角色在小地图像素坐标系下的移动估算结果。"""

    dx: float
    dy: float
    response: float

    @property
    def distance(self) -> float:
        return math.hypot(self.dx, self.dy)


@dataclass(frozen=True, slots=True)
class MinimapWaypoint:
    """轨迹中的单个路点（移动采样点、交互点或传送跳变点）。"""

    index: int
    t_ms: int
    x: float
    y: float
    event: str  # "move" | "interact" | "teleport"
    label: str = ""
    confidence: float = 1.0

    def json(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class MinimapRoute:
    """从视频或实时帧流中抽取出的结构化跑图路线。"""

    minimap_region: str
    frame_size: tuple[int, int]
    waypoints: tuple[MinimapWaypoint, ...]

    def json(self) -> dict[str, object]:
        return {
            "minimap_region": self.minimap_region,
            "frame_size": {"width": self.frame_size[0], "height": self.frame_size[1]},
            "waypoint_count": len(self.waypoints),
            "waypoints": [point.json() for point in self.waypoints],
        }


def _to_masked_gray(patch: np.ndarray, mask_center_ratio: float) -> np.ndarray:
    """转为 float32 灰度并衰减中心玩家箭头区域，避免固定箭头把相位相关拉回 (0, 0)。"""
    gray = patch if patch.ndim == 2 else cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    arr = gray.astype(np.float32)
    arr = arr - float(arr.mean())
    if mask_center_ratio > 0:
        h, w = arr.shape[:2]
        cy, cx = h // 2, w // 2
        ry = max(1, int(round(h * mask_center_ratio * 0.5)))
        rx = max(1, int(round(w * mask_center_ratio * 0.5)))
        y0, y1 = max(0, cy - ry), min(h, cy + ry)
        x0, x1 = max(0, cx - rx), min(w, cx + rx)
        arr[y0:y1, x0:x1] *= 0.1
    return arr


def estimate_minimap_shift(
    prev_patch: np.ndarray,
    curr_patch: np.ndarray,
    *,
    mask_center_ratio: float = 0.25,
) -> MinimapShift:
    """估算角色从 ``prev_patch`` 到 ``curr_patch`` 的小地图像素位移。"""
    if prev_patch is None or curr_patch is None:
        return MinimapShift(0.0, 0.0, 0.0)
    if prev_patch.shape[:2] != curr_patch.shape[:2]:
        return MinimapShift(0.0, 0.0, 0.0)
    h, w = prev_patch.shape[:2]
    if h < 16 or w < 16:
        return MinimapShift(0.0, 0.0, 0.0)

    src1 = _to_masked_gray(prev_patch, mask_center_ratio)
    src2 = _to_masked_gray(curr_patch, mask_center_ratio)
    if float(src1.std()) < 1.0 or float(src2.std()) < 1.0:
        return MinimapShift(0.0, 0.0, 0.0)

    window = cv2.createHanningWindow((w, h), cv2.CV_32F)
    (shift_x, shift_y), response = cv2.phaseCorrelate(src1, src2, window)
    if not (math.isfinite(shift_x) and math.isfinite(shift_y) and math.isfinite(response)):
        return MinimapShift(0.0, 0.0, 0.0)
    # 角色往 +X 走时小地图背景往 -X 滚动，因此角色位移是背景滚动量的相反数
    return MinimapShift(dx=round(float(-shift_x), 3), dy=round(float(-shift_y), 3), response=round(float(response), 4))


def iter_video_frames(
    video_path: str | Path,
    *,
    sample_ms: int = 300,
    crop_rect: Rect | None = None,
) -> Iterator[tuple[int, np.ndarray]]:
    """按固定毫秒间隔流式采样本地视频帧，避免整段视频载入内存。"""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"视频文件不存在: {path}")
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        cap.release()
        raise RuntimeError(f"无法打开视频文件: {path}")
    step_ms = max(50, int(sample_ms))
    next_due_ms = 0
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if fps <= 0:
            fps = 30.0
        frame_index = 0
        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            pos_ms = cap.get(cv2.CAP_PROP_POS_MSEC)
            t_ms = int(round(pos_ms)) if pos_ms and pos_ms > 0 else int(round(frame_index * 1000.0 / fps))
            frame_index += 1
            if t_ms < next_due_ms:
                continue
            next_due_ms = t_ms + step_ms
            if crop_rect is not None:
                h, w = frame.shape[:2]
                x0 = max(0, crop_rect.x)
                y0 = max(0, crop_rect.y)
                x1 = min(w, crop_rect.x + crop_rect.width)
                y1 = min(h, crop_rect.y + crop_rect.height)
                if x1 <= x0 or y1 <= y0:
                    continue
                frame = frame[y0:y1, x0:x1]
            yield t_ms, frame
    finally:
        cap.release()


def _detect_interact_label(
    frame: np.ndarray,
    area: Rect,
    keywords: tuple[str, ...],
    ocr_reader: Any,
    lang: str,
) -> str:
    try:
        lines = ocr_reader.read(frame, region=area, lang=lang)
    except Exception:
        return ""
    norm_keys = [(kw, normalize_text(kw)) for kw in keywords if normalize_text(kw)]
    for line in lines:
        norm_line = normalize_text(getattr(line, "text", ""))
        if not norm_line:
            continue
        for raw_kw, norm_kw in norm_keys:
            if norm_kw in norm_line:
                return str(line.text).strip() or raw_kw
    return ""


def extract_minimap_route_from_frames(
    frames: Iterable[tuple[int, np.ndarray]],
    *,
    minimap_region: str | Rect,
    interact_region: str | Rect | None = None,
    interact_keywords: tuple[str, ...] = DEFAULT_INTERACT_KEYWORDS,
    ocr_reader: Any | None = None,
    lang: str = "",
    min_step_px: float = 4.0,
    min_response: float = 0.15,
    mask_center_ratio: float = 0.25,
) -> MinimapRoute:
    """从有序 ``(t_ms, frame)`` 流抽取小地图局部路点、传送跳变与交互事件点。"""
    waypoints: list[MinimapWaypoint] = []
    frame_size = (0, 0)
    map_rect: Rect | None = None
    act_rect: Rect | None = None
    prev_patch: np.ndarray | None = None
    cur_x = 0.0
    cur_y = 0.0
    last_emit_x = 0.0
    last_emit_y = 0.0
    last_interact_label = ""
    last_interact_pos: tuple[float, float] | None = None

    for t_ms, frame in frames:
        if frame is None:
            continue
        fh, fw = frame.shape[:2]
        if frame_size == (0, 0):
            frame_size = (fw, fh)
            map_rect = minimap_region if isinstance(minimap_region, Rect) else parse_region(minimap_region, frame_size)
            if map_rect is None:
                raise ValueError("minimap_region 不能为空")
            if isinstance(interact_region, Rect):
                act_rect = interact_region
            elif isinstance(interact_region, str) and interact_region.strip():
                act_rect = parse_region(interact_region, frame_size)
        assert map_rect is not None
        patch = frame[map_rect.y : map_rect.y + map_rect.height, map_rect.x : map_rect.x + map_rect.width]

        if prev_patch is None:
            prev_patch = patch
            waypoints.append(MinimapWaypoint(len(waypoints), int(t_ms), 0.0, 0.0, "move"))
        else:
            shift = estimate_minimap_shift(prev_patch, patch, mask_center_ratio=mask_center_ratio)
            if shift.response < min_response:
                # 相关性崩溃通常意味着过图读条/传送/弹窗整屏遮挡，重置局部参考并打标
                waypoints.append(
                    MinimapWaypoint(
                        len(waypoints),
                        int(t_ms),
                        round(cur_x, 2),
                        round(cur_y, 2),
                        "teleport",
                        confidence=shift.response,
                    )
                )
                prev_patch = patch
                continue

            cur_x += shift.dx
            cur_y += shift.dy
            prev_patch = patch
            if math.hypot(cur_x - last_emit_x, cur_y - last_emit_y) >= min_step_px:
                waypoints.append(
                    MinimapWaypoint(
                        len(waypoints),
                        int(t_ms),
                        round(cur_x, 2),
                        round(cur_y, 2),
                        "move",
                        confidence=shift.response,
                    )
                )
                last_emit_x, last_emit_y = cur_x, cur_y

        if ocr_reader is not None and act_rect is not None:
            label = _detect_interact_label(frame, act_rect, interact_keywords, ocr_reader, lang)
            if label and (
                label != last_interact_label
                or last_interact_pos is None
                or math.hypot(cur_x - last_interact_pos[0], cur_y - last_interact_pos[1]) >= min_step_px
            ):
                waypoints.append(
                    MinimapWaypoint(
                        len(waypoints),
                        int(t_ms),
                        round(cur_x, 2),
                        round(cur_y, 2),
                        "interact",
                        label=label,
                    )
                )
                last_interact_label = label
                last_interact_pos = (cur_x, cur_y)

    region_desc = (
        f"{map_rect.x} {map_rect.y} {map_rect.width} {map_rect.height}"
        if isinstance(minimap_region, Rect) and map_rect is not None
        else str(minimap_region)
    )
    return MinimapRoute(minimap_region=region_desc, frame_size=frame_size, waypoints=tuple(waypoints))
