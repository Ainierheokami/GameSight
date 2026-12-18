"""Set-of-Mark UI 对象识别与渲染模块（为低参数/视觉 Agent 提供编号式图标与按钮选择器）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import cv2
import numpy as np

from gamesight.core.contracts import Rect

# 轮流使用高区分度框色，方便相邻紧挨着的图标一眼区分
_PALETTE_BGR: tuple[tuple[int, int, int], ...] = (
    (60, 230, 110),   # 亮绿
    (255, 200, 40),   # 亮青
    (50, 165, 255),   # 橙黄
    (235, 110, 240),  # 紫粉
    (90, 235, 255),   # 明黄
)


@dataclass(frozen=True, slots=True)
class DetectedUiObject:
    """被检出的单个 UI 对象（图标、按钮或文字块），使用原图绝对像素坐标。"""

    object_id: int
    kind: str
    x: int
    y: int
    width: int
    height: int
    score: float
    text: str = ""

    @property
    def center_x(self) -> int:
        return self.x + self.width // 2

    @property
    def center_y(self) -> int:
        return self.y + self.height // 2

    def rect_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    def json(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": self.object_id,
            "kind": self.kind,
            "rect": self.rect_dict(),
            "center": {"x": self.center_x, "y": self.center_y},
        }
        if self.text:
            payload["text"] = self.text
        return payload


def _to_bgr(frame: np.ndarray) -> np.ndarray:
    if frame.ndim == 2:
        return cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    if frame.shape[2] == 4:
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    return frame


def _box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1 = max(ax, bx)
    iy1 = max(ay, by)
    ix2 = min(ax + aw, bx + bw)
    iy2 = min(ay + ah, by + bh)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / max(1, union)


def _overlap_fraction(inner: tuple[int, int, int, int], outer: tuple[int, int, int, int]) -> float:
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    x1 = max(ix, ox)
    y1 = max(iy, oy)
    x2 = min(ix + iw, ox + ow)
    y2 = min(iy + ih, oy + oh)
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    return inter / max(1, iw * ih)


def _extract_contour_candidates(roi_bgr: np.ndarray) -> list[tuple[int, int, int, int, float, bool]]:
    """结合边缘连通与局部对比前景掩码提取图标及按钮候选框。"""
    rh, rw = roi_bgr.shape[:2]
    gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)

    # 1. 边缘连通通道：把单图标内部的几条断线聚合成整体轮廓，避免把旁边的相邻图标粘进来
    edges = cv2.Canny(gray, 55, 160)
    edge_closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
    edge_mask = cv2.dilate(edge_closed, np.ones((3, 3), dtype=np.uint8), iterations=1)

    # 2. 颜色/亮度显著性通道：补捉无强线框但本身和底色有反差的纯色按钮、圆点徽章（用开运算抑制相邻图标间的模糊光晕桥接）
    ksize = min(21, max(9, (min(rw, rh) // 5) | 1))
    local_bg = cv2.GaussianBlur(roi_bgr, (ksize, ksize), 0)
    diff = np.mean(np.abs(roi_bgr.astype(np.float32) - local_bg.astype(np.float32)), axis=2)
    salient = (diff > 32.0).astype(np.uint8) * 255
    salient_mask = cv2.morphologyEx(salient, cv2.MORPH_OPEN, np.ones((3, 3), dtype=np.uint8))

    candidates: list[tuple[int, int, int, int, float, bool]] = []
    roi_area = max(1, rw * rh)
    for mask, weight, from_edge in ((edge_mask, 1.0, True), (salient_mask, 0.9, False)):
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if w < 14 or h < 14:
                continue
            area = w * h
            if area < 200 or area > roi_area * 0.65:
                continue
            aspect = w / max(1.0, float(h))
            if not 0.18 <= aspect <= 10.0:
                continue
            patch_edges = edges[y : y + h, x : x + w]
            patch_diff = diff[y : y + h, x : x + w]
            edge_density = float((patch_edges > 0).mean())
            contrast_score = float(patch_diff.mean())
            if edge_density < 0.015 and contrast_score < 12.0:
                continue
            # 鼓励清晰紧凑的图标和按钮，抑制超大低纹理杂波
            compactness = min(1.5, 4000.0 / max(800.0, float(area)))
            score = (edge_density * 100.0 + contrast_score * 0.8) * weight * compactness
            candidates.append((x, y, w, h, score, from_edge))
    return candidates


def detect_ui_objects(
    frame: np.ndarray,
    *,
    region: Rect | None = None,
    max_objects: int = 45,
    ocr_lines: Iterable[dict[str, object]] = (),
) -> list[DetectedUiObject]:
    """在当前帧（或局部 ROI）检测 UI 对象，按阅读顺序分配 1..N 编号返回原图坐标。"""
    bgr = _to_bgr(frame)
    frame_h, frame_w = bgr.shape[:2]
    if region is not None:
        rx = max(0, int(region.x))
        ry = max(0, int(region.y))
        rx2 = min(frame_w, rx + max(1, int(region.width)))
        ry2 = min(frame_h, ry + max(1, int(region.height)))
        if rx2 <= rx or ry2 <= ry:
            raise ValueError(f"Region is outside the frame {frame_w}x{frame_h}")
    else:
        rx, ry, rx2, ry2 = 0, 0, frame_w, frame_h

    roi = bgr[ry:ry2, rx:rx2]
    raw = _extract_contour_candidates(roi)

    # 先按得分降序去重（同大小高重叠保留得分更高者；紧凑图标内部子零件自动合并为完整外框）
    raw.sort(key=lambda item: item[4], reverse=True)
    kept: list[tuple[int, int, int, int, float, str, str, bool]] = []
    for x, y, w, h, score, from_edge in raw:
        abs_box = (rx + x, ry + y, w, h)
        skip = False
        replace_idx: int | None = None
        for idx, (kx, ky, kw, kh, kscore, _kkind, _ktext, _kedge) in enumerate(kept):
            kbox = (kx, ky, kw, kh)
            if _box_iou(abs_box, kbox) >= 0.58:
                skip = True
                break
            # 若当前框是已入榜紧凑图标（<=96px）的内部子图案，直接略过避免同一图标拆成多个号
            if _overlap_fraction(abs_box, kbox) >= 0.88 and kw <= 96 and kh <= 96:
                skip = True
                break
            # 若当前紧凑外框完整包住了之前先入榜的内部子图案，用完整外框替换掉碎片
            if _overlap_fraction(kbox, abs_box) >= 0.88 and w <= 96 and h <= 96:
                replace_idx = idx
                break
        if skip:
            continue
        kind = "button" if (w >= 90 and w > h * 1.6) else "icon"
        entry = (abs_box[0], abs_box[1], w, h, score, kind, "", from_edge)
        if replace_idx is not None:
            kept[replace_idx] = entry
        else:
            kept.append(entry)

    # 剔除仅由显著性光晕桥接多个独立图标形成的“串联虚框”（内部包含 >=2 个独立的 edge 图标）
    filtered: list[tuple[int, int, int, int, float, str, str]] = []
    for idx, (kx, ky, kw, kh, kscore, kkind, ktext, from_edge) in enumerate(kept):
        if not from_edge:
            nested_children = sum(
                1
                for j, (cx, cy, cw, ch, _cs, _ck, _ct, c_edge) in enumerate(kept)
                if j != idx and c_edge and _overlap_fraction((cx, cy, cw, ch), (kx, ky, kw, kh)) >= 0.85
            )
            if nested_children >= 2:
                continue
        filtered.append((kx, ky, kw, kh, kscore, kkind, ktext))
    kept_clean = filtered

    # 融入 OCR 文本识别结果：给匹配到的图形框标注文字，未匹配到的作为 text 候选项补入
    for line in ocr_lines:
        box = line.get("box") if isinstance(line, dict) else None
        text = str(line.get("text") or "").strip() if isinstance(line, dict) else ""
        if not isinstance(box, dict) or not text:
            continue
        tx, ty, tw, th = int(box.get("x", 0)), int(box.get("y", 0)), int(box.get("width", 0)), int(box.get("height", 0))
        if tw <= 0 or th <= 0:
            continue
        tbox = (tx, ty, tw, th)
        if _overlap_fraction(tbox, (rx, ry, rx2 - rx, ry2 - ry)) < 0.5:
            continue
        attached = False
        for idx, (kx, ky, kw, kh, kscore, kkind, ktext) in enumerate(kept_clean):
            if _overlap_fraction(tbox, (kx, ky, kw, kh)) >= 0.55 or _box_iou(tbox, (kx, ky, kw, kh)) >= 0.45:
                merged_text = f"{ktext} {text}".strip() if ktext else text
                kept_clean[idx] = (kx, ky, kw, kh, kscore + 10.0, kkind, merged_text)
                attached = True
        if not attached:
            kept_clean.append((tx, ty, tw, th, 45.0, "text", text))

    # 取 Top-K 后再按“从上到下、从左到右”阅读顺序排号 [1..N]，视觉上最顺眼
    limit = max(1, min(100, int(max_objects)))
    top_items = sorted(kept_clean, key=lambda item: item[4], reverse=True)[:limit]
    ordered = sorted(top_items, key=lambda item: (item[1] // 28, item[0]))

    return [
        DetectedUiObject(
            object_id=index,
            kind=kind,
            x=ox,
            y=oy,
            width=ow,
            height=oh,
            score=round(float(oscore), 2),
            text=otext,
        )
        for index, (ox, oy, ow, oh, oscore, kind, otext) in enumerate(ordered, start=1)
    ]


def render_object_picker_image(
    frame: np.ndarray,
    objects: list[DetectedUiObject],
    *,
    region: Rect | None = None,
    max_side: int = 1600,
) -> tuple[bytes, dict[str, object]]:
    """绘制 Set-of-Mark 彩色框与 `[编号]` 标签并编码 JPEG，让 Agent 直接看图点号。"""
    bgr = _to_bgr(frame)
    frame_h, frame_w = bgr.shape[:2]
    if region is not None:
        left = max(0, int(region.x))
        top = max(0, int(region.y))
        right = min(frame_w, left + max(1, int(region.width)))
        bottom = min(frame_h, top + max(1, int(region.height)))
    else:
        left, top, right, bottom = 0, 0, frame_w, frame_h

    view = bgr[top:bottom, left:right].copy()
    vw, vh = view.shape[1], view.shape[0]
    if (left, top, right, bottom) == (0, 0, frame_w, frame_h):
        scale = min(1.0, float(max_side) / max(1, vw, vh))
    else:
        scale = min(4.0, max(1.0, 1000.0 / max(1, vw, vh)))

    if scale != 1.0:
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
        view = cv2.resize(view, (max(1, round(vw * scale)), max(1, round(vh * scale))), interpolation=interp)

    out_h, out_w = view.shape[:2]
    for obj in objects:
        color = _PALETTE_BGR[(obj.object_id - 1) % len(_PALETTE_BGR)]
        bx = int(round((obj.x - left) * scale))
        by = int(round((obj.y - top) * scale))
        bx2 = int(round((obj.x + obj.width - left) * scale))
        by2 = int(round((obj.y + obj.height - top) * scale))
        cv2.rectangle(view, (bx, by), (bx2, by2), color, 2)

        tag = f"[{obj.object_id}]"
        (tw, th), _baseline = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
        lx = max(0, min(out_w - tw - 6, bx))
        # 标签优先放框外左上角，贴顶放不下则放在框内左上角
        ly_bottom = by - 2 if by >= th + 6 else min(out_h - 1, by + th + 6)
        ly_top = max(0, ly_bottom - th - 5)
        cv2.rectangle(view, (lx, ly_top), (min(out_w - 1, lx + tw + 6), ly_bottom), (16, 20, 28), -1)
        cv2.rectangle(view, (lx, ly_top), (min(out_w - 1, lx + tw + 6), ly_bottom), color, 1)
        cv2.putText(view, tag, (lx + 3, ly_bottom - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)

    ok, encoded = cv2.imencode(".jpg", view, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        raise RuntimeError("Unable to encode UI object picker snapshot")
    info = {
        "frame_size": {"width": frame_w, "height": frame_h},
        "region": {"x": left, "y": top, "width": right - left, "height": bottom - top},
        "display_scale": round(scale, 4),
    }
    return encoded.tobytes(), info


def select_object_at_point(
    frame: np.ndarray,
    x: int,
    y: int,
    *,
    search_radius: int = 120,
) -> DetectedUiObject | None:
    """类似 PS 对象选择工具：给定目标图标大致中心点 (x, y)，自动吸附提取完整独立前景外接矩形。"""
    bgr = _to_bgr(frame)
    frame_h, frame_w = bgr.shape[:2]
    px = max(0, min(frame_w - 1, int(x)))
    py = max(0, min(frame_h - 1, int(y)))
    radius = max(40, min(260, int(search_radius)))
    roi = Rect(
        x=max(0, px - radius),
        y=max(0, py - radius),
        width=min(frame_w, px + radius) - max(0, px - radius),
        height=min(frame_h, py + radius) - max(0, py - radius),
    )
    candidates = detect_ui_objects(bgr, region=roi, max_objects=40)

    # 1. 优先命中直接包住点击点且面积最紧凑的对象（避免外层大面板抢占内层图标）
    containing = [
        obj for obj in candidates if obj.x <= px <= obj.x + obj.width and obj.y <= py <= obj.y + obj.height
    ]
    if containing:
        best = min(containing, key=lambda obj: (obj.width * obj.height, -obj.score))
        return DetectedUiObject(1, best.kind, best.x, best.y, best.width, best.height, best.score, best.text)

    # 2. 若点击点在细线轮廓旁边或实心彩色按钮渐变区，用局部 GrabCut 从点周围生长分割主体
    rx, ry, rw, rh = roi.x, roi.y, roi.width, roi.height
    patch = bgr[ry : ry + rh, rx : rx + rw]
    if rw >= 24 and rh >= 24:
        try:
            mask = np.full((rh, rw), cv2.GC_PR_BGD, dtype=np.uint8)
            border = max(3, min(10, min(rw, rh) // 10))
            mask[:border, :] = cv2.GC_BGD
            mask[-border:, :] = cv2.GC_BGD
            mask[:, :border] = cv2.GC_BGD
            mask[:, -border:] = cv2.GC_BGD

            lx, ly = px - rx, py - ry
            seed_r = max(4, min(12, min(rw, rh) // 12))
            cv2.circle(mask, (lx, ly), seed_r, int(cv2.GC_FGD), -1)
            bgd_model = np.zeros((1, 65), np.float64)
            fgd_model = np.zeros((1, 65), np.float64)
            cv2.grabCut(patch, mask, None, bgd_model, fgd_model, 2, cv2.GC_INIT_WITH_MASK)
            fg = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
            num_labels, labels, stats, _centroids = cv2.connectedComponentsWithStats(fg)
            if num_labels > 1:
                hit_label = int(labels[ly, lx])
                if hit_label > 0:
                    bx, by, bw, bh, area = (int(v) for v in stats[hit_label])
                    if area >= 144 and bw < rw * 0.92 and bh < rh * 0.92:
                        kind = "button" if (bw >= 90 and bw > bh * 1.6) else "icon"
                        return DetectedUiObject(1, kind, rx + bx, ry + by, bw, bh, 80.0)
        except Exception:
            pass

    # 3. 兜底找距离点击点最近且半径合理的显著对象
    if candidates:
        nearest = min(candidates, key=lambda obj: (obj.center_x - px) ** 2 + (obj.center_y - py) ** 2)
        dist = float(np.hypot(nearest.center_x - px, nearest.center_y - py))
        if dist <= max(nearest.width, nearest.height, 48):
            return DetectedUiObject(1, nearest.kind, nearest.x, nearest.y, nearest.width, nearest.height, nearest.score, nearest.text)
    return None

