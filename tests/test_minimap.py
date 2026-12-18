"""小地图视觉里程计与视频路点抽取单元测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from gamesight.core.contracts import Rect
from gamesight.vision.minimap import (
    estimate_minimap_shift,
    extract_minimap_route_from_frames,
    iter_video_frames,
)
from gamesight.vision.ocr import TextLine


def _textured_world(height: int = 400, width: int = 400) -> np.ndarray:
    rng = np.random.default_rng(42)
    world = rng.integers(30, 220, (height, width, 3), dtype=np.uint8)
    # 叠加平滑地形纹理块，保证相位相关峰尖锐稳定
    cv2.GaussianBlur(world, (5, 5), 1.2, dst=world)
    cv2.circle(world, (160, 170), 22, (255, 210, 80), -1)
    cv2.rectangle(world, (220, 120), (265, 190), (60, 180, 255), 3)
    return world


def _crop_minimap_with_arrow(world: np.ndarray, cx: int, cy: int, size: int = 96) -> np.ndarray:
    half = size // 2
    patch = world[cy - half : cy + half, cx - half : cx + half].copy()
    # 在中心叠加固定玩家箭头（两帧位置不变），验证中心抑制不会把位移锁死在 0
    cv2.circle(patch, (half, half), 8, (255, 255, 255), -1)
    return patch


def test_estimate_minimap_shift_recovers_player_motion_with_static_center_arrow() -> None:
    world = _textured_world()
    p1 = _crop_minimap_with_arrow(world, 180, 180)
    # 玩家向右 (+14) 向下 (+9) 移动
    p2 = _crop_minimap_with_arrow(world, 194, 189)

    shift = estimate_minimap_shift(p1, p2)

    assert abs(shift.dx - 14.0) < 1.5
    assert abs(shift.dy - 9.0) < 1.5
    assert shift.response > 0.25


def test_estimate_minimap_shift_handles_flat_or_invalid_patches() -> None:
    black = np.zeros((64, 64, 3), dtype=np.uint8)
    assert estimate_minimap_shift(black, black).response == 0.0
    assert estimate_minimap_shift(black, np.zeros((32, 32, 3), dtype=np.uint8)).response == 0.0


def test_extract_minimap_route_tracks_moves_teleports_and_interacts() -> None:
    world = _textured_world(500, 500)

    def make_frame(px: int, py: int, *, black: bool = False) -> np.ndarray:
        frame = np.zeros((300, 400, 3), dtype=np.uint8)
        if not black:
            patch = _crop_minimap_with_arrow(world, px, py, size=96)
            frame[10:106, 10:106] = patch
        return frame

    frames = [
        (0, make_frame(180, 180)),
        (300, make_frame(192, 180)),
        (600, make_frame(204, 186)),
        (900, make_frame(204, 186, black=True)),
        (1200, make_frame(240, 240)),
    ]

    class FakeOcr:
        def read(self, _frame, *, region=None, lang=""):
            return [TextLine("开启 精致的宝箱", 0.98, Rect(200, 150, 120, 28))]

    calls = 0

    class StepOcr:
        def read(self, frame, *, region=None, lang=""):
            nonlocal calls
            calls += 1
            if calls == 3:
                return FakeOcr().read(frame, region=region, lang=lang)
            return []

    route = extract_minimap_route_from_frames(
        frames,
        minimap_region=Rect(10, 10, 96, 96),
        interact_region="0.5 0.4 0.4 0.3",
        ocr_reader=StepOcr(),
        min_step_px=4.0,
    )

    events = [pt.event for pt in route.waypoints]
    assert events[0] == "move"
    assert "interact" in events
    assert "teleport" in events
    interact_pt = next(pt for pt in route.waypoints if pt.event == "interact")
    assert "宝箱" in interact_pt.label


def test_iter_video_frames_samples_local_video(tmp_path: Path) -> None:
    video_path = tmp_path / "sample.avi"
    writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (64, 48))
    try:
        for i in range(10):
            frame = np.full((48, 64, 3), i * 20, dtype=np.uint8)
            writer.write(frame)
    finally:
        writer.release()

    sampled = list(iter_video_frames(video_path, sample_ms=300))
    assert len(sampled) >= 3
    assert sampled[0][1].shape == (48, 64, 3)
