"""低开销、非实时抽帧下的战斗 HUD 微区视觉感知器。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import time
from typing import Any, Callable

import cv2
import numpy as np

from gamesight.combat.models import HudIndicatorSpec
from gamesight.storage import AppPaths, resolve_asset_reference
from gamesight.vision.template import TemplateMatcher


_HSV_PRESETS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "gold": ((14, 90, 140), (34, 255, 255)),
    "cyan": ((80, 90, 130), (105, 255, 255)),
    "green": ((38, 70, 90), (80, 255, 255)),
    "white": ((0, 0, 200), (179, 55, 255)),
    "bright": ((0, 0, 185), (179, 255, 255)),
}


@dataclass(slots=True)
class IndicatorReading:
    id: str
    label: str
    kind: str
    region: str
    active: bool
    score: float
    threshold: float
    cached: bool = False
    detail: str = ""

    def json(self) -> dict[str, Any]:
        return asdict(self)


def crop_normalized_roi(frame: np.ndarray, region: str) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """按 'x y w h' 比例裁剪图像，返回 (roi_bgr, (x, y, w, h))。"""
    h, w = frame.shape[:2]
    parts: list[float] = []
    if region and region.strip():
        try:
            parts = [float(v) for v in region.replace(",", " ").split()]
        except ValueError:
            parts = []
    if len(parts) != 4:
        return frame, (0, 0, w, h)
    rx, ry, rw, rh = parts
    x1 = max(0, min(w - 1, int(round(rx * w))))
    y1 = max(0, min(h - 1, int(round(ry * h))))
    x2 = max(x1 + 1, min(w, int(round((rx + rw) * w))))
    y2 = max(y1 + 1, min(h, int(round((ry + rh) * h))))
    return frame[y1:y2, x1:x2], (x1, y1, x2 - x1, y2 - y1)


def _compare(score: float, threshold: float, comparator: str) -> bool:
    if comparator == "lte":
        return score <= threshold
    return score >= threshold


def _hsv_binary_mask(roi_bgr: np.ndarray, spec: HudIndicatorSpec) -> np.ndarray:
    hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
    if spec.color_preset == "custom" and len(spec.hsv_lower) == 3 and len(spec.hsv_upper) == 3:
        lower = np.array(spec.hsv_lower, dtype=np.uint8)
        upper = np.array(spec.hsv_upper, dtype=np.uint8)
        return cv2.inRange(hsv, lower, upper)
    if spec.color_preset == "red":
        mask1 = cv2.inRange(hsv, np.array((0, 90, 100), dtype=np.uint8), np.array((10, 255, 255), dtype=np.uint8))
        mask2 = cv2.inRange(hsv, np.array((168, 90, 100), dtype=np.uint8), np.array((179, 255, 255), dtype=np.uint8))
        return cv2.bitwise_or(mask1, mask2)
    low_t, high_t = _HSV_PRESETS.get(spec.color_preset, _HSV_PRESETS["gold"])
    return cv2.inRange(hsv, np.array(low_t, dtype=np.uint8), np.array(high_t, dtype=np.uint8))


def _hsv_mask_ratio(roi_bgr: np.ndarray, spec: HudIndicatorSpec) -> float:
    mask = _hsv_binary_mask(roi_bgr, spec)
    return float(np.count_nonzero(mask)) / float(max(1, mask.size))


def _bar_fill_ratio(roi_bgr: np.ndarray, spec: HudIndicatorSpec) -> float:
    """横向能量条/技力条填充比例（逐列投影检测有效亮色列，抗背景噪点与分格间隙）。"""
    mask = _hsv_binary_mask(roi_bgr, spec)
    col_fractions = np.count_nonzero(mask, axis=0) / float(max(1, mask.shape[0]))
    filled_cols = col_fractions >= 0.28
    return float(np.count_nonzero(filled_cols)) / float(max(1, filled_cols.size))


_COND_CMP_RE = re.compile(r"^([a-zA-Z0-9_:-]+)\s*(>=|<=|>|<|==)\s*([0-9]+(?:\.[0-9]+)?)$")


def evaluate_single_condition(
    token: str,
    readings: dict[str, IndicatorReading],
    blackboard: dict[str, float] | None = None,
    *,
    now: float | None = None,
) -> bool:
    """评估单条条件：支持 ind_id、!ind_id、ind_id>=0.66、flag:name、!flag:name。"""
    expr = token.strip()
    if not expr:
        return True
    ts = time.monotonic() if now is None else float(now)
    flags = blackboard or {}

    if expr.startswith("!"):
        return not evaluate_single_condition(expr[1:], readings, flags, now=ts)

    if expr.lower().startswith("flag:"):
        fname = expr[5:].strip()
        expiry = flags.get(fname)
        return expiry is not None and expiry > ts

    m = _COND_CMP_RE.match(expr)
    if m:
        ind_id, op, val_str = m.group(1), m.group(2), m.group(3)
        r = readings.get(ind_id)
        if r is None:
            return False
        target = float(val_str)
        if op == ">=":
            return r.score >= target
        if op == "<=":
            return r.score <= target
        if op == ">":
            return r.score > target
        if op == "<":
            return r.score < target
        return abs(r.score - target) < 1e-4

    r = readings.get(expr)
    return bool(r.active) if r is not None else False


def evaluate_condition_expr(
    expr: str,
    readings: dict[str, IndicatorReading],
    blackboard: dict[str, float] | None = None,
    *,
    now: float | None = None,
) -> bool:
    """评估支持 && 与 || 组合的条件表达式，如 'ult_gilberta && ult_rossi && sp_bar>=0.34'。"""
    clean = (expr or "").strip()
    if not clean:
        return True
    ts = time.monotonic() if now is None else float(now)
    for or_branch in clean.split("||"):
        parts = [p.strip() for p in re.split(r"&&|&", or_branch) if p.strip()]
        if parts and all(evaluate_single_condition(p, readings, blackboard, now=ts) for p in parts):
            return True
    return False


class CombatPerception:
    """面向战斗主循环的轻量状态感知器：优先微区 OpenCV，OCR 自带节流缓存。"""

    def __init__(
        self,
        *,
        paths: AppPaths,
        game_id: str,
        ocr_lang: str = "",
        matcher: TemplateMatcher | None = None,
        ocr_provider: Callable[[np.ndarray, str, str], tuple[bool, str]] | None = None,
    ) -> None:
        self.paths = paths
        self.game_id = game_id
        self.ocr_lang = ocr_lang
        self.matcher = matcher or TemplateMatcher()
        self._ocr_provider = ocr_provider
        self._ocr_cache: dict[str, tuple[float, IndicatorReading]] = {}
        self.ocr_calls = 0
        self.vision_ticks = 0

    def _default_ocr_check(self, roi_bgr: np.ndarray, pattern: str, lang: str) -> tuple[bool, str]:
        from gamesight.vision.ocr import find_text_match

        matched = find_text_match(roi_bgr, pattern, mode="contains", lang=lang)
        if matched is not None:
            return True, f"命中文字: {matched.text}"
        return False, "未检测到目标文字"

    def evaluate_indicator(
        self,
        frame_bgr: np.ndarray,
        spec: HudIndicatorSpec,
        *,
        now: float | None = None,
        force_ocr: bool = False,
    ) -> IndicatorReading:
        ts = time.monotonic() if now is None else float(now)
        roi_bgr, _bounds = crop_normalized_roi(frame_bgr, spec.region)
        if roi_bgr.ndim == 3 and roi_bgr.shape[2] == 4:
            roi_bgr = cv2.cvtColor(roi_bgr, cv2.COLOR_BGRA2BGR)

        if spec.kind == "luma_threshold":
            gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
            score = round(float(np.mean(gray)) / 255.0, 4)
            active = _compare(score, spec.threshold, spec.comparator)
            return IndicatorReading(
                id=spec.id,
                label=spec.label or spec.id,
                kind=spec.kind,
                region=spec.region,
                active=active,
                score=score,
                threshold=spec.threshold,
                detail=f"亮度均值 {score:.3f}",
            )

        if spec.kind == "template":
            tpl_path = resolve_asset_reference(self.paths, self.game_id, spec.pattern) if spec.pattern else None
            if tpl_path is None:
                return IndicatorReading(
                    id=spec.id,
                    label=spec.label or spec.id,
                    kind=spec.kind,
                    region=spec.region,
                    active=False,
                    score=0.0,
                    threshold=spec.threshold,
                    detail=f"未找到模板素材: {spec.pattern}",
                )
            res = self.matcher.locate_best(roi_bgr, tpl_path, threshold=spec.threshold, scale_mode="auto")
            score = round(float(res.score), 4)
            active = _compare(score, spec.threshold, spec.comparator) and res.matched
            return IndicatorReading(
                id=spec.id,
                label=spec.label or spec.id,
                kind=spec.kind,
                region=spec.region,
                active=active,
                score=score,
                threshold=spec.threshold,
                detail=f"模板置信度 {score:.3f}",
            )

        if spec.kind == "ocr_text":
            cached = self._ocr_cache.get(spec.id)
            if not force_ocr and cached is not None and (ts - cached[0]) < spec.check_interval_seconds:
                prev = cached[1]
                return IndicatorReading(
                    id=prev.id,
                    label=prev.label,
                    kind=prev.kind,
                    region=prev.region,
                    active=prev.active,
                    score=prev.score,
                    threshold=prev.threshold,
                    cached=True,
                    detail=prev.detail,
                )
            self.ocr_calls += 1
            fn = self._ocr_provider or self._default_ocr_check
            matched, detail = fn(roi_bgr, spec.pattern, self.ocr_lang)
            score = 1.0 if matched else 0.0
            reading = IndicatorReading(
                id=spec.id,
                label=spec.label or spec.id,
                kind=spec.kind,
                region=spec.region,
                active=bool(matched),
                score=score,
                threshold=1.0,
                cached=False,
                detail=detail,
            )
            self._ocr_cache[spec.id] = (ts, reading)
            return reading

        if spec.kind == "bar_fill":
            score = round(_bar_fill_ratio(roi_bgr, spec), 4)
            active = _compare(score, spec.threshold, spec.comparator)
            if spec.segments > 0:
                bars = round(score * spec.segments, 2)
                detail = f"能量进度 {bars:.1f}/{spec.segments} 格 ({score * 100:.0f}%)"
            else:
                detail = f"进度条填充 {score * 100:.1f}%"
            return IndicatorReading(
                id=spec.id,
                label=spec.label or spec.id,
                kind=spec.kind,
                region=spec.region,
                active=active,
                score=score,
                threshold=spec.threshold,
                detail=detail,
            )

        # 默认 hsv_ratio
        score = round(_hsv_mask_ratio(roi_bgr, spec), 4)
        active = _compare(score, spec.threshold, spec.comparator)
        return IndicatorReading(
            id=spec.id,
            label=spec.label or spec.id,
            kind=spec.kind,
            region=spec.region,
            active=active,
            score=score,
            threshold=spec.threshold,
            detail=f"色块占比({spec.color_preset}) {score:.3f}",
        )

    def evaluate_all(
        self,
        frame_bgr: np.ndarray,
        specs: list[HudIndicatorSpec],
        *,
        now: float | None = None,
        force_ocr: bool = False,
    ) -> dict[str, IndicatorReading]:
        self.vision_ticks += 1
        readings: dict[str, IndicatorReading] = {}
        for spec in specs:
            readings[spec.id] = self.evaluate_indicator(frame_bgr, spec, now=now, force_ocr=force_ocr)
        return readings


def annotate_indicators_preview(
    frame_bgr: np.ndarray,
    specs: list[HudIndicatorSpec],
    readings: dict[str, IndicatorReading],
) -> bytes:
    """在截图上绘制各 HUD 感知框颜色与实测数值，编码为 JPEG 用于调试预览。"""
    canvas = frame_bgr.copy()
    if canvas.ndim == 3 and canvas.shape[2] == 4:
        canvas = cv2.cvtColor(canvas, cv2.COLOR_BGRA2BGR)
    for spec in specs:
        _, (x, y, w, h) = crop_normalized_roi(canvas, spec.region)
        r = readings.get(spec.id)
        color = (34, 197, 94) if (r and r.active) else (100, 116, 139)
        cv2.rectangle(canvas, (x, y), (x + w, y + h), color, 2)
        if spec.kind == "bar_fill" and spec.segments > 1 and w >= spec.segments * 4:
            for seg_i in range(1, spec.segments):
                sx = x + int(round(w * seg_i / spec.segments))
                cv2.line(canvas, (sx, y), (sx, y + h), (255, 255, 255), 1)
        if r and spec.kind == "bar_fill" and spec.segments > 0:
            tag = f"{spec.id}: {r.score * spec.segments:.1f}/{spec.segments}"
        else:
            tag = f"{spec.id}: {r.score:.2f}{' [ON]' if (r and r.active) else ''}" if r else spec.id
        ty = max(18, y - 6)
        cv2.putText(canvas, tag, (x + 2, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.52, color, 2, cv2.LINE_AA)
    h, w = canvas.shape[:2]
    scale = min(960 / max(1, w), 540 / max(1, h), 1.0)
    if scale < 1.0:
        canvas = cv2.resize(canvas, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 78])
    return encoded.tobytes() if ok else b""
