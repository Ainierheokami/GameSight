"""Template matching built on OpenCV's normalized correlation matcher.

Templates are cut at one capture resolution but the game may later run at
another (a resized window, a different monitor). Matching therefore works in
three tiers, all scored with the same colour TM_CCOEFF_NORMED so thresholds keep
their meaning:

1. the scales the resolution facts predict (crop size -> current frame), plus
   1.0 and the last scale that worked for this template at this frame size;
2. if none clears the threshold, a coarse multi-scale sweep on a downsampled
   frame, refined at full resolution around the best candidates;
3. the sweep is throttled per template and frame size, so a ``find_template``
   that is waiting for a screen to appear does not redo it every frame.

Upscaled content is matched by shrinking the frame rather than enlarging the
template, so both sides are always downsampled (no blurry upscaled templates).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Lock
import time

import cv2
import numpy as np

from gamesight.core.contracts import Rect
from gamesight.vision.contracts import Match

SCALE_MODES = {"auto", "off", "wide"}
# wide: any plausible window size; auto without resolution facts: moderate changes only.
_WIDE_RANGE = (0.4, 2.5)
_AUTO_RANGE = (0.6, 1.8)
_SWEEP_STEP_RATIO = 1.066
# Colour sanity check on a correlation hit (see _looks_alike).
_FLAT_TEMPLATE_STD = 12.0
_FLAT_MAX_COLOUR_DIFF = 0.15
_MAX_COLOUR_DIFF = 0.40
_CONTRAST_RATIO_RANGE = (0.4, 2.5)
_PEAKS_TO_VERIFY = 5
_PEAK_FLOOR = 0.5
_SWEEP_RETRY_SECONDS = 2.0
_COARSE_MAX_HEIGHT = 400
_MIN_TEMPLATE_SIDE = 10


@dataclass(frozen=True, slots=True)
class MatchResult:
    matched: bool
    score: float
    box: Rect | None
    center: tuple[int, int]
    scale: float = 1.0
    method: str = "direct"  # direct | predicted | sweep


# (template key, frame w, frame h) -> last scale that cleared a threshold
_GOOD_SCALES: dict[tuple[str, int, int], float] = {}
# (template key, frame w, frame h) -> (monotonic time of last sweep, best scale it saw)
_SWEEPS: dict[tuple[str, int, int], tuple[float, float]] = {}
_CACHE_LOCK = Lock()


def predicted_scales(template_meta: dict, frame_size: tuple[int, int]) -> list[float]:
    """Scales implied by where the template was cut versus the current frame.

    Games usually scale UI with the window height (width-based scaling is the
    other common rule), so both ratios are candidates when the aspect changed.
    """

    source = template_meta.get("source_size") or template_meta.get("reference_resolution")
    if not source:
        return []
    frame_w, frame_h = frame_size
    src_w, src_h = source
    if (src_w, src_h) == (frame_w, frame_h):
        return []
    scales = [frame_h / src_h, frame_w / src_w, min(frame_w / src_w, frame_h / src_h)]
    unique: list[float] = []
    for value in scales:
        if value > 0 and all(abs(value - seen) > 0.01 for seen in unique):
            unique.append(value)
    return unique


def _looks_alike(patch: np.ndarray, needle: np.ndarray) -> bool:
    """Reject correlation hits whose colours or contrast say it is something else.

    TM_CCOEFF_NORMED removes brightness and contrast, so a near-flat template
    (a plain white button) "matches" any smooth area, even a black one, at
    0.9+. A real hit also has roughly the same colours (near-flat templates)
    or at least comparable contrast (textured ones, whose background may be
    translucent and differ).
    """

    a = patch.astype(np.float32)
    b = needle.astype(np.float32)
    colour_diff = float(np.mean(np.abs(a - b))) / 255.0
    template_std = float(b.std())
    if template_std < _FLAT_TEMPLATE_STD:
        return colour_diff <= _FLAT_MAX_COLOUR_DIFF
    if colour_diff > _MAX_COLOUR_DIFF:
        return False
    ratio = (float(a.std()) + 1.0) / (template_std + 1.0)
    return _CONTRAST_RATIO_RANGE[0] <= ratio <= _CONTRAST_RATIO_RANGE[1]


def template_quality_warning(template: np.ndarray) -> str | None:
    """A warning when a template has too little detail to identify one spot.

    Plain patches and crops that are just one straight edge correlate with
    countless places on screen, at any scale. Conservative on purpose: icons
    and text pass.
    """

    gray = template if template.ndim == 2 else cv2.cvtColor(_to_bgr(template), cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 50, 150) > 0
    edge_fraction = float(edges.mean())
    if edge_fraction < 0.02:
        return "模板几乎是纯色、没有细节，容易认到别处（或完全认不出）：重裁时把按钮上的文字或图标框进去。"
    rows = float((edges.sum(axis=1) > 0).mean())
    cols = float((edges.sum(axis=0) > 0).mean())
    if edge_fraction < 0.04 and ((rows < 0.45 and cols >= 0.95) or (cols < 0.45 and rows >= 0.95)):
        return "模板基本只有一条直边，画面上类似的边都会被认成它：重裁时把有辨识度的图标或文字框进去。"
    return None


def _to_bgr(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    return image if image.shape[2] == 3 else cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)


def _match_at_scale(
    source: np.ndarray,
    template: np.ndarray,
    scale: float,
    roi: tuple[int, int, int, int] | None = None,
    *,
    verify: bool = True,
) -> tuple[float, Rect | None]:
    """Best plausible score of ``template`` resized by ``scale`` inside ``source`` (frame pixels).

    With ``verify`` the top few correlation peaks are checked in order and the
    first whose colours/contrast agree wins; peaks that only correlate are
    skipped (score 0 when none qualifies).
    """

    tmpl_h, tmpl_w = template.shape[:2]
    if roi is not None:
        rx, ry, rw, rh = roi
        rx, ry = max(0, rx), max(0, ry)
        rw, rh = min(source.shape[1] - rx, rw), min(source.shape[0] - ry, rh)
        if rw <= 0 or rh <= 0:
            return 0.0, None
        area = source[ry : ry + rh, rx : rx + rw]
    else:
        rx = ry = 0
        area = source
    box_w, box_h = max(1, round(tmpl_w * scale)), max(1, round(tmpl_h * scale))
    if box_w > area.shape[1] or box_h > area.shape[0]:
        return 0.0, None
    if abs(scale - 1.0) < 1e-3:
        haystack, needle, back = area, template, 1.0
    elif scale < 1.0:
        if box_w < _MIN_TEMPLATE_SIDE or box_h < _MIN_TEMPLATE_SIDE:
            return 0.0, None
        haystack, needle, back = area, cv2.resize(template, (box_w, box_h), interpolation=cv2.INTER_AREA), 1.0
    else:
        # Content is bigger than the template: shrink the frame instead.
        new_w, new_h = max(1, round(area.shape[1] / scale)), max(1, round(area.shape[0] / scale))
        if tmpl_w > new_w or tmpl_h > new_h:
            return 0.0, None
        haystack, needle, back = cv2.resize(area, (new_w, new_h), interpolation=cv2.INTER_AREA), template, scale
    result = cv2.matchTemplate(haystack, needle, cv2.TM_CCOEFF_NORMED)
    result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
    need_h, need_w = needle.shape[:2]
    for attempt in range(_PEAKS_TO_VERIFY if verify else 1):
        _, score, _, point = cv2.minMaxLoc(result)
        if attempt and score < _PEAK_FLOOR:
            break
        px, py = point
        if not verify or _looks_alike(haystack[py : py + need_h, px : px + need_w], needle):
            x, y = round(px * back) + rx, round(py * back) + ry
            return float(score), Rect(x, y, box_w, box_h)
        # Blank out this peak and its neighbourhood, then try the next best spot.
        result[max(0, py - need_h // 2) : py + need_h // 2 + 1, max(0, px - need_w // 2) : px + need_w // 2 + 1] = -1.0
    return 0.0, None


class TemplateMatcher:
    """Locate a single template in a screenshot.

    Templates should be tight PNG crops of stable UI elements. Keep game-specific
    files inside that game's adapter; this class contains no game knowledge.
    """

    def __init__(self) -> None:
        # A find_template step can inspect the same asset hundreds of times
        # while waiting. Cache decoded pixels and invalidate when the file
        # changes so repeated recognition does not perform disk I/O per frame.
        self._template_cache: dict[str, tuple[int, int, np.ndarray]] = {}

    def _load_template(self, template: str | Path) -> np.ndarray:
        path = Path(template)
        try:
            stat = path.stat()
        except OSError as error:
            raise FileNotFoundError(f"Template image not found or unreadable: {template}") from error

        key = str(path.resolve())
        signature = (stat.st_mtime_ns, stat.st_size)
        cached = self._template_cache.get(key)
        if cached is not None and cached[:2] == signature:
            return cached[2]

        target = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if target is None:
            raise FileNotFoundError(f"Template image not found or unreadable: {template}")
        self._template_cache[key] = (signature[0], signature[1], target)
        return target

    @staticmethod
    def _metadata(template: str | Path) -> dict:
        try:
            from gamesight.storage import template_metadata

            return template_metadata(Path(template))
        except Exception:
            return {}

    def locate(
        self,
        image: np.ndarray,
        template: str | Path,
        *,
        threshold: float = 0.85,
        region: Rect | None = None,
        scale_mode: str = "auto",
    ) -> Match | None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between 0 and 1")
        source = image
        offset_x = offset_y = 0
        if region is not None:
            offset_x, offset_y = region.x, region.y
            source = source[region.y : region.y + region.height, region.x : region.x + region.width]
        result = self.locate_best(source, template, threshold=threshold, scale_mode=scale_mode)
        if not result.matched or result.box is None:
            return None
        box = result.box
        return Match(box=Rect(box.x + offset_x, box.y + offset_y, box.width, box.height), confidence=result.score)

    def locate_detailed(
        self,
        image: np.ndarray,
        template: str | Path,
        *,
        threshold: float = 0.85,
        scale_mode: str = "auto",
    ) -> tuple[bool, float, Rect | None, tuple[int, int]]:
        result = self.locate_best(image, template, threshold=threshold, scale_mode=scale_mode)
        return result.matched, result.score, result.box, result.center

    def locate_best(
        self,
        image: np.ndarray,
        template: str | Path,
        *,
        threshold: float = 0.85,
        scale_mode: str = "auto",
        template_meta: dict | None = None,
    ) -> MatchResult:
        """Find the template at whatever scale the current frame shows it.

        ``scale_mode``: ``off`` only tries the template as-is; ``auto`` adds the
        predicted scales and, when those miss, a throttled sweep; ``wide``
        always sweeps when the cheap candidates miss.
        """

        mode = (scale_mode or "auto").strip().lower()
        if mode not in SCALE_MODES:
            mode = "auto"
        target = self._load_template(template)
        source = _to_bgr(image)
        frame_h, frame_w = source.shape[:2]
        key = (str(Path(template).resolve()), frame_w, frame_h)
        meta = template_meta if template_meta is not None else (self._metadata(template) if mode != "off" else {})

        candidates: list[tuple[float, str]] = [(1.0, "direct")]
        if mode != "off":
            with _CACHE_LOCK:
                remembered = _GOOD_SCALES.get(key)
            if remembered is not None:
                candidates.insert(0, (remembered, "predicted"))
            for value in predicted_scales(meta, (frame_w, frame_h)):
                candidates.append((value, "predicted"))

        best = MatchResult(False, 0.0, None, (0, 0))
        tried: list[float] = []
        for value, method in candidates:
            if any(abs(value - seen) < 0.005 for seen in tried):
                continue
            tried.append(value)
            score, box = _match_at_scale(source, target, value)
            if box is not None and score > best.score:
                best = self._result(score, box, value, method, threshold)
            if best.matched:
                break

        if not best.matched and mode != "off" and self._should_sweep(key, mode, meta, (frame_w, frame_h)):
            swept = self._sweep(source, target, threshold, self._sweep_range(mode, meta, (frame_w, frame_h)))
            with _CACHE_LOCK:
                _SWEEPS[key] = (time.monotonic(), swept.scale)
            if swept.score > best.score:
                best = swept

        if best.matched:
            with _CACHE_LOCK:
                _GOOD_SCALES[key] = best.scale
        return best

    @staticmethod
    def _result(score: float, box: Rect, scale: float, method: str, threshold: float) -> MatchResult:
        center = (box.x + box.width // 2, box.y + box.height // 2)
        return MatchResult(score >= threshold, score, box, center, round(scale, 4), method)

    @staticmethod
    def _should_sweep(key: tuple[str, int, int], mode: str, meta: dict, frame_size: tuple[int, int]) -> bool:
        source = meta.get("source_size")
        if mode == "auto" and source is not None and tuple(source) == frame_size:
            # Cut at exactly this resolution: a miss means the UI is not on
            # screen, not that it changed size.
            return False
        with _CACHE_LOCK:
            last = _SWEEPS.get(key)
        return last is None or time.monotonic() - last[0] >= _SWEEP_RETRY_SECONDS

    @staticmethod
    def _sweep_range(mode: str, meta: dict, frame_size: tuple[int, int]) -> tuple[float, float]:
        if mode == "wide":
            return _WIDE_RANGE
        predicted = predicted_scales(meta, frame_size)
        if predicted:
            # Resolution facts say roughly where to look; allow for UI that
            # scales by neither side exactly.
            low, high = min(predicted + [1.0]) * 0.8, max(predicted + [1.0]) * 1.25
            return max(_WIDE_RANGE[0], low), min(_WIDE_RANGE[1], high)
        return _AUTO_RANGE

    def _sweep(
        self,
        source: np.ndarray,
        template: np.ndarray,
        threshold: float,
        scale_range: tuple[float, float] = _AUTO_RANGE,
    ) -> MatchResult:
        frame_h, frame_w = source.shape[:2]
        coarse_factor = min(1.0, _COARSE_MAX_HEIGHT / frame_h)
        coarse = (
            cv2.resize(source, (round(frame_w * coarse_factor), round(frame_h * coarse_factor)), interpolation=cv2.INTER_AREA)
            if coarse_factor < 1.0
            else source
        )
        # The coarse pass only ranks scales, so grayscale is enough (and ~3x cheaper).
        coarse = cv2.cvtColor(coarse, cv2.COLOR_BGR2GRAY)
        coarse_template = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
        low, high = scale_range
        steps = max(3, int(np.ceil(np.log(high / low) / np.log(_SWEEP_STEP_RATIO))) + 1)
        scales = np.geomspace(low, high, steps)
        coarse_hits: list[tuple[float, float, Rect]] = []
        for value in scales:
            # Ranking only; colour checks happen on the full-resolution refine.
            score, box = _match_at_scale(coarse, coarse_template, float(value) * coarse_factor, verify=False)
            if box is not None:
                coarse_hits.append((score, float(value), box))
        if not coarse_hits:
            return MatchResult(False, 0.0, None, (0, 0), 1.0, "sweep")
        coarse_hits.sort(key=lambda item: item[0], reverse=True)
        step = float(scales[1] / scales[0]) if len(scales) > 1 else 1.05
        best = MatchResult(False, 0.0, None, (0, 0), 1.0, "sweep")
        tmpl_h, tmpl_w = template.shape[:2]
        for _score, value, box in coarse_hits[:3]:
            # Refine at full resolution in a window around the coarse hit.
            cx, cy = box.x / coarse_factor, box.y / coarse_factor
            pad_w, pad_h = tmpl_w * value * 1.5 + 16, tmpl_h * value * 1.5 + 16
            roi = (
                int(cx - pad_w),
                int(cy - pad_h),
                int(tmpl_w * value + pad_w * 2),
                int(tmpl_h * value + pad_h * 2),
            )
            for factor in (step ** -0.5, 1.0, step ** 0.5):
                refined_scale = value * factor
                score, refined = _match_at_scale(source, template, refined_scale, roi=roi)
                if refined is not None and score > best.score:
                    best = self._result(score, refined, refined_scale, "sweep", threshold)
        if best.box is None:
            return best
        # Hill-climb the scale in ~1% steps near the winner; cheap because the
        # window is just around the hit, and it lifts scores to the true peak.
        box = best.box
        roi = (box.x - box.width // 2 - 8, box.y - box.height // 2 - 8, box.width * 2 + 16, box.height * 2 + 16)
        for delta in (0.02, 0.01, 0.005):
            improved = True
            while improved:
                improved = False
                for candidate in (best.scale * (1 - delta), best.scale * (1 + delta)):
                    score, refined = _match_at_scale(source, template, candidate, roi=roi)
                    if refined is not None and score > best.score + 1e-4:
                        best = self._result(score, refined, candidate, "sweep", threshold)
                        improved = True
        return best


def annotate_match_on_image(
    image: np.ndarray,
    box: Rect | None,
    confidence: float,
    target_point: tuple[int, int] | None = None,
    matched: bool = True,
) -> np.ndarray:
    annotated = image.copy()
    if annotated.shape[2] == 4:
        annotated = cv2.cvtColor(annotated, cv2.COLOR_BGRA2BGR)
    if box:
        x, y, w, h = box.x, box.y, box.width, box.height
        color = (0, 230, 0) if matched else (0, 0, 255)  # BGR: Green / Red
        cv2.rectangle(annotated, (x, y), (x + w, y + h), color, 2)
        label = f"Score: {confidence:.3f}"
        cv2.putText(annotated, label, (x, max(18, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2)
        if target_point:
            tx, ty = target_point
            cv2.drawMarker(annotated, (tx, ty), (0, 255, 255), markerType=cv2.MARKER_CROSS, markerSize=16, thickness=2)
            cv2.circle(annotated, (tx, ty), 4, (0, 0, 255), -1)
    return annotated


def _crop_edge_clipping_sides(frame: np.ndarray, x: int, y: int, width: int, height: int) -> list[str]:
    """检测裁剪框四条边界是否穿过前景图标/文字（线稿边缘击中或前景跨边界延续），从而避免把图标切半。"""
    if width < 12 or height < 12:
        return []
    frame_h, frame_w = frame.shape[:2]
    pad = max(12, min(40, max(width, height) // 3))
    rx1, ry1 = max(0, x - pad), max(0, y - pad)
    rx2, ry2 = min(frame_w, x + width + pad), min(frame_h, y + height + pad)
    roi = _to_bgr(frame[ry1:ry2, rx1:rx2])
    # 用局部搜索区域周围像素的中值估算背景底色
    bg_color = np.median(roi.reshape(-1, 3), axis=0).astype(np.float32)

    crop = _to_bgr(frame[y : y + height, x : x + width])
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 60, 160) > 0
    band = max(2, min(4, min(height, width) // 8))

    def _side_clipped(edge_slice: np.ndarray, inner: np.ndarray, outer: np.ndarray | None) -> bool:
        if float(edge_slice.mean()) >= 0.14:
            return True
        if outer is None or inner.size == 0 or outer.size == 0:
            return False
        # 若内侧贴边与外侧紧邻像素同时明显偏离背景，说明高亮图标/按钮横跨了这条裁剪线
        in_fg = np.mean(np.abs(inner.astype(np.float32) - bg_color), axis=2) > 35.0
        out_fg = np.mean(np.abs(outer.astype(np.float32) - bg_color), axis=2) > 35.0
        cross_axis = 0 if inner.shape[0] < inner.shape[1] else 1
        both_fg = in_fg.any(axis=cross_axis) & out_fg.any(axis=cross_axis)
        return float(both_fg.mean()) >= 0.15

    top_outer = frame[max(0, y - 3) : y, x : x + width] if y >= 2 else None
    bot_outer = frame[y + height : min(frame_h, y + height + 3), x : x + width] if y + height + 2 <= frame_h else None
    left_outer = frame[y : y + height, max(0, x - 3) : x] if x >= 2 else None
    right_outer = frame[y : y + height, x + width : min(frame_w, x + width + 3)] if x + width + 2 <= frame_w else None

    checks = [
        ("top", _side_clipped(edges[:band, :], crop[:band, :], top_outer)),
        ("bottom", _side_clipped(edges[-band:, :], crop[-band:, :], bot_outer)),
        ("left", _side_clipped(edges[:, :band], crop[:, :band], left_outer)),
        ("right", _side_clipped(edges[:, -band:], crop[:, -band:], right_outer)),
    ]
    return [name for name, clipped in checks if clipped]


def _suggest_icon_rect(frame: np.ndarray, x: int, y: int, width: int, height: int) -> dict[str, int] | None:
    """在请求裁剪框周边搜索完整独立的前景图标外接矩形，用于辅助纠偏或自动收紧。"""
    frame_h, frame_w = frame.shape[:2]
    pad = max(24, min(80, max(width, height) // 2))
    rx1 = max(0, x - pad)
    ry1 = max(0, y - pad)
    rx2 = min(frame_w, x + width + pad)
    ry2 = min(frame_h, y + height + pad)
    roi = _to_bgr(frame[ry1:ry2, rx1:rx2])
    roi_h, roi_w = roi.shape[:2]
    if roi_h < 16 or roi_w < 16:
        return None

    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 55, 160)
    # 轻微膨胀+闭运算把同一图标内的离散笔画/组件连成整块候选，同时保持相邻图标间的空隙不粘连
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
    dilated = cv2.dilate(closed, np.ones((3, 3), dtype=np.uint8), iterations=1)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    req_cx = (x - rx1) + width / 2.0
    req_cy = (y - ry1) + height / 2.0
    req_area = max(1, width * height)

    best_score = float("inf")
    best_box: tuple[int, int, int, int] | None = None
    for contour in contours:
        bx, by, bw, bh = cv2.boundingRect(contour)
        if bw < 10 or bh < 10:
            continue
        if bw >= roi_w * 0.92 and bh >= roi_h * 0.92:
            continue
        area = bw * bh
        if area < max(100, req_area * 0.08):
            continue
        bcx = bx + bw / 2.0
        bcy = by + bh / 2.0
        dist = float(np.hypot(bcx - req_cx, bcy - req_cy))
        # 只考虑中心在原请求区域附近范围内的图标，避免跳去另一个按钮
        max_reach = max(width, height) * 0.85 + 12.0
        if dist > max_reach:
            continue
        size_ratio = max(area / req_area, req_area / area)
        score = dist + size_ratio * 6.0
        if score < best_score:
            best_score = score
            best_box = (bx, by, bw, bh)

    if best_box is None:
        return None
    bx, by, bw, bh = best_box
    margin = 3
    sx = max(0, rx1 + bx - margin)
    sy = max(0, ry1 + by - margin)
    sx2 = min(frame_w, rx1 + bx + bw + margin)
    sy2 = min(frame_h, ry1 + by + bh + margin)
    if sx2 <= sx or sy2 <= sy:
        return None
    return {"x": int(sx), "y": int(sy), "width": int(sx2 - sx), "height": int(sy2 - sy)}


def analyze_crop_alignment(frame: np.ndarray, x: int, y: int, width: int, height: int) -> dict[str, object]:
    """检查裁剪框是否切偏/切边，并在局部周围寻找更完整紧致的前景图标框。"""
    bgr = _to_bgr(frame)
    clipped_sides = _crop_edge_clipping_sides(bgr, x, y, width, height)
    suggested = _suggest_icon_rect(bgr, x, y, width, height)

    result: dict[str, object] = {}
    if clipped_sides:
        result["clipped_sides"] = clipped_sides
        result["edge_clipping_warning"] = (
            f"裁剪框边缘 ({', '.join(clipped_sides)}) 疑似压在图标线条或文字边界上导致切半/截断，请看返回图核对是否完整。"
        )
    if suggested is not None:
        inter_x1 = max(x, suggested["x"])
        inter_y1 = max(y, suggested["y"])
        inter_x2 = min(x + width, suggested["x"] + suggested["width"])
        inter_y2 = min(y + height, suggested["y"] + suggested["height"])
        inter_area = max(0, inter_x2 - inter_x1) * max(0, inter_y2 - inter_y1)
        union_area = max(1, width * height + suggested["width"] * suggested["height"] - inter_area)
        iou = inter_area / union_area
        center_dx = abs((suggested["x"] + suggested["width"] / 2) - (x + width / 2))
        center_dy = abs((suggested["y"] + suggested["height"] / 2) - (y + height / 2))
        if iou < 0.72 or center_dx >= 5 or center_dy >= 5:
            result["suggested_rect"] = suggested
    return result


def annotate_crop_context(
    frame: np.ndarray,
    x: int,
    y: int,
    width: int,
    height: int,
    *,
    suggested_rect: dict[str, int] | None = None,
) -> np.ndarray:
    """在原图上用红框标出实际裁剪区域，如有建议精修框则同时用青色框标出。"""
    canvas = _to_bgr(frame).copy()
    cv2.rectangle(canvas, (x, y), (x + width, y + height), (0, 0, 255), 2)
    cv2.putText(canvas, f"CROP {width}x{height}", (x, max(16, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 2)
    if suggested_rect:
        sx, sy, sw, sh = suggested_rect["x"], suggested_rect["y"], suggested_rect["width"], suggested_rect["height"]
        cv2.rectangle(canvas, (sx, sy), (sx + sw, sy + sh), (255, 220, 0), 2)
        cv2.putText(
            canvas,
            f"SUGGEST ({sx},{sy} {sw}x{sh})",
            (sx, min(canvas.shape[0] - 6, sy + sh + 16)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            (255, 220, 0),
            1,
        )
    return canvas


def encode_crop_preview(crop_bgr: np.ndarray, *, target_max_side: int = 320) -> bytes:
    """把裁出的小图标放大并加边框，让 Agent 清晰看清裁出来的实际画面。"""
    bgr = _to_bgr(crop_bgr)
    h, w = bgr.shape[:2]
    scale = min(6.0, max(1.0, float(target_max_side) / max(1, w, h)))
    resized = (
        cv2.resize(bgr, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_NEAREST)
        if scale > 1.0
        else bgr.copy()
    )
    bordered = cv2.copyMakeBorder(resized, 24, 6, 6, 6, cv2.BORDER_CONSTANT, value=(28, 32, 42))
    cv2.putText(
        bordered,
        f"Cropped Asset: {w}x{h}px",
        (6, 17),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.48,
        (120, 255, 160),
        1,
    )
    ok, encoded = cv2.imencode(".jpg", bordered, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok:
        return b""
    return encoded.tobytes()

