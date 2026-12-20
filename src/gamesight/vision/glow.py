"""在 3D 场景里找「一团在动的、某种颜色的光」，例如清场后出现的领奖裂隙。

同色的静物（警示带、灯箱）靠“会不会动”排除，会动的角色靠“只看画面上半部、只认这种颜色”排除。
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

_WORK_WIDTH = 960
_WINDOW = 50  # 按 960 宽计：一团光按这么宽的竖条累计
_MIN_FLICKER = 6.0


@dataclass(frozen=True)
class GlowHit:
    x: float  # 光团中心的横向位置，0~1
    score: float  # 竖条内符合条件的像素数，越近越大


def find_moving_glow(
    frames: list[np.ndarray],
    *,
    hue: tuple[int, int] = (12, 27),
    region: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 0.36),
) -> GlowHit:
    """frames 是镜头不动时连续截的几帧；region 是相对坐标 (x, y, w, h)。"""
    if len(frames) < 3:
        raise ValueError("找光团至少需要 3 帧画面")
    height, width = frames[0].shape[:2]
    size = (_WORK_WIDTH, max(1, round(height * _WORK_WIDTH / width)))
    stack = np.stack([cv2.resize(frame[:, :, :3], size, interpolation=cv2.INTER_AREA) for frame in frames]).astype(np.float32)
    flicker = stack.std(axis=0).max(axis=2)
    hue_map, sat, val = cv2.split(cv2.cvtColor(np.median(stack, axis=0).astype(np.uint8), cv2.COLOR_BGR2HSV))
    mask = (hue_map >= hue[0]) & (hue_map <= hue[1]) & (sat >= 90) & (val >= 35) & (val <= 230) & (flicker > _MIN_FLICKER)

    left, top = int(region[0] * size[0]), int(region[1] * size[1])
    right, bottom = int((region[0] + region[2]) * size[0]), int((region[1] + region[3]) * size[1])
    allowed = np.zeros_like(mask)
    allowed[top:bottom, left:right] = True
    columns = (mask & allowed).sum(axis=0).astype(np.float32)
    totals = np.convolve(columns, np.ones(_WINDOW, dtype=np.float32), "same")
    best = int(totals.argmax())
    return GlowHit(x=best / size[0], score=float(totals[best]))
