"""给画面上没有字的图标编号，让看图的模型报编号而不是报坐标。

小一些的视觉模型认得出「第三个页签」，但报出来的坐标常常偏几十像素，还可能换了一套单位；
有字的地方用文字点就行，这里只管图标：先抹掉文字和长边框线，剩下图标大小的团块就是候选。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

import cv2
import numpy as np

from gamesight.vision.ocr import Rect

_REFERENCE_HEIGHT = 1080
_MIN_SIDE, _MAX_SIDE = 26, 130
_COLOR = (80, 255, 80)


@dataclass(frozen=True)
class IconMark:
    id: int
    box: Rect

    @property
    def center(self) -> tuple[int, int]:
        return self.box.x + self.box.width // 2, self.box.y + self.box.height // 2


# 1080p 的画面原样给：缩小了发出去，看图的模型常按缩小后的像素给坐标，点下去就偏了
ASSIST_MAX_SIDE = 1920


def find_icons(frame: np.ndarray, text_boxes: Iterable[Rect] = (), *, limit: int = 40) -> list[IconMark]:
    """按从上到下、从左到右编号；坐标是原画面像素。"""
    height, width = frame.shape[:2]
    scale = _REFERENCE_HEIGHT / height
    small = cv2.resize(frame[:, :, :3], (max(1, round(width * scale)), _REFERENCE_HEIGHT), interpolation=cv2.INTER_AREA)
    edges = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 60, 160)
    for box in text_boxes:
        left, top = round(box.x * scale) - 4, round(box.y * scale) - 4
        right, bottom = round((box.x + box.width) * scale) + 4, round((box.y + box.height) * scale) + 4
        edges[max(0, top) : max(0, bottom), max(0, left) : max(0, right)] = 0
    # 卡片和页签的边框会把几个图标连成一大块
    for kernel in ((70, 1), (1, 70)):
        lines = cv2.morphologyEx(cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8)),
                                 cv2.MORPH_OPEN, np.ones((kernel[1], kernel[0]), np.uint8))
        edges[cv2.dilate(lines, np.ones((5, 5), np.uint8)) > 0] = 0
    blobs = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((11, 11), np.uint8))
    count, _labels, stats, _centers = cv2.connectedComponentsWithStats(blobs, connectivity=8)
    found: list[tuple[float, tuple[int, int, int, int]]] = []
    for index in range(1, count):
        x, y, w, h, area = (int(value) for value in stats[index])
        if not (_MIN_SIDE <= max(w, h) <= _MAX_SIDE and min(w, h) >= 18 and 0.35 <= w / h <= 2.8):
            continue
        filled = area / (w * h)
        contrast = float(cv2.cvtColor(small[y : y + h, x : x + w], cv2.COLOR_BGR2GRAY).std())
        if filled < 0.3 or contrast < 18:
            continue
        found.append((contrast * filled, (x, y, w, h)))
    found.sort(key=lambda item: item[0], reverse=True)
    boxes = sorted((box for _score, box in found[:limit]), key=lambda box: (box[1] // 40, box[0]))
    return [
        IconMark(number, Rect(round(x / scale), round(y / scale), round(w / scale), round(h / scale)))
        for number, (x, y, w, h) in enumerate(boxes, start=1)
    ]


def draw_marks(frame: np.ndarray, marks: Iterable[IconMark], *, max_side: int = ASSIST_MAX_SIDE) -> np.ndarray:
    """缩到 ``max_side`` 以内再画，编号写在图标左上角外侧，不盖住图标。"""
    height, width = frame.shape[:2]
    scale = min(1.0, max_side / max(width, height))
    view: Any = frame[:, :, :3].copy()
    if scale < 1.0:
        view = cv2.resize(view, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
    for mark in marks:
        left, top = round(mark.box.x * scale) - 3, round(mark.box.y * scale) - 3
        right = round((mark.box.x + mark.box.width) * scale) + 3
        bottom = round((mark.box.y + mark.box.height) * scale) + 3
        cv2.rectangle(view, (left, top), (right, bottom), _COLOR, 2)
        label = str(mark.id)
        (text_w, text_h), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
        x = min(max(0, left), view.shape[1] - text_w - 6)
        y = top if top - text_h - 8 >= 0 else bottom + text_h + 8
        cv2.rectangle(view, (x, y - text_h - 8), (x + text_w + 6, y), (0, 0, 0), -1)
        cv2.putText(view, label, (x + 3, y - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.6, _COLOR, 2, cv2.LINE_AA)
    return view
