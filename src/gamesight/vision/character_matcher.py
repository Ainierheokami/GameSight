"""基于人物识别素材库的角色头像/立绘屏幕识别模块。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from gamesight.storage import AppPaths, character_catalog, resolve_asset_reference
from gamesight.vision.template import TemplateMatcher


@dataclass(frozen=True, slots=True)
class CharacterMatch:
    character_id: str
    character_name: str
    role: str
    asset_id: str
    variant: str
    confidence: float
    x: int
    y: int
    width: int
    height: int
    slot: int | None = None

    def json(self) -> dict[str, Any]:
        return asdict(self)


def _crop_normalized_region(frame: np.ndarray, region: str) -> tuple[np.ndarray, int, int]:
    """将比例区域字符串 'x y w h' 转为裁剪图和左上偏移坐标 (ox, oy)。"""
    h, w = frame.shape[:2]
    if not region or not region.strip():
        return frame, 0, 0
    parts = [float(v) for v in region.replace(",", " ").split()]
    if len(parts) != 4:
        return frame, 0, 0
    rx, ry, rw, rh = parts
    x1 = max(0, min(w - 1, int(round(rx * w))))
    y1 = max(0, min(h - 1, int(round(ry * h))))
    x2 = max(x1 + 1, min(w, int(round((rx + rw) * w))))
    y2 = max(y1 + 1, min(h, int(round((ry + rh) * h))))
    return frame[y1:y2, x1:x2], x1, y1


def identify_characters_on_frame(
    frame: np.ndarray,
    *,
    paths: AppPaths,
    game_id: str,
    threshold: float = 0.80,
    region: str = "",
    slot_regions: list[str] | None = None,
    variants: tuple[str, ...] | None = None,
    matcher: TemplateMatcher | None = None,
) -> dict[str, Any]:
    """在单帧画面中匹配已录入的人物识别素材，返回角色列表及槽位映射。"""
    if frame is None or getattr(frame, "size", 0) == 0:
        raise ValueError("输入图像为空，无法识别人物")

    catalog = character_catalog(paths, game_id)
    if not catalog:
        return {
            "game_id": game_id,
            "matched": [],
            "squad_ids": [],
            "catalog_count": 0,
            "frame_size": f"{frame.shape[1]}x{frame.shape[0]}",
        }

    engine = matcher or TemplateMatcher()
    allowed_variants = {v.strip().lower() for v in variants} if variants else None
    candidates: list[tuple[dict[str, Any], dict[str, Any], Path]] = []
    for char_entry in catalog:
        for asset in char_entry.get("assets", []):
            v = str(asset.get("variant") or "avatar").lower()
            if allowed_variants and v not in allowed_variants:
                continue
            resolved = resolve_asset_reference(paths, game_id, f"asset://{asset['id']}")
            if resolved and resolved.is_file():
                candidates.append((char_entry, asset, resolved))

    results: list[CharacterMatch] = []

    if slot_regions:
        for slot_idx, slot_reg in enumerate(slot_regions, start=1):
            sub_frame, ox, oy = _crop_normalized_region(frame, slot_reg)
            best_match: CharacterMatch | None = None
            for char_entry, asset, tpl_path in candidates:
                res = engine.locate_best(sub_frame, tpl_path, threshold=threshold, scale_mode="auto")
                if not res.matched or res.box is None:
                    continue
                if best_match is None or res.score > best_match.confidence:
                    best_match = CharacterMatch(
                        character_id=char_entry["character_id"],
                        character_name=char_entry["character_name"],
                        role=str(asset.get("role") or char_entry.get("role") or ""),
                        asset_id=asset["id"],
                        variant=str(asset.get("variant") or "avatar"),
                        confidence=round(float(res.score), 4),
                        x=int(ox + res.box.x),
                        y=int(oy + res.box.y),
                        width=int(res.box.width),
                        height=int(res.box.height),
                        slot=slot_idx,
                    )
            if best_match is not None:
                results.append(best_match)
    else:
        sub_frame, ox, oy = _crop_normalized_region(frame, region)
        best_by_char: dict[str, CharacterMatch] = {}
        for char_entry, asset, tpl_path in candidates:
            res = engine.locate_best(sub_frame, tpl_path, threshold=threshold, scale_mode="auto")
            if not res.matched or res.box is None:
                continue
            cid = char_entry["character_id"]
            prev = best_by_char.get(cid)
            if prev is None or res.score > prev.confidence:
                best_by_char[cid] = CharacterMatch(
                    character_id=cid,
                    character_name=char_entry["character_name"],
                    role=str(asset.get("role") or char_entry.get("role") or ""),
                    asset_id=asset["id"],
                    variant=str(asset.get("variant") or "avatar"),
                    confidence=round(float(res.score), 4),
                    x=int(ox + res.box.x),
                    y=int(oy + res.box.y),
                    width=int(res.box.width),
                    height=int(res.box.height),
                    slot=None,
                )
        results = sorted(best_by_char.values(), key=lambda m: (m.y // 40, m.x))
        for idx, item in enumerate(results, start=1):
            results[idx - 1] = CharacterMatch(
                character_id=item.character_id,
                character_name=item.character_name,
                role=item.role,
                asset_id=item.asset_id,
                variant=item.variant,
                confidence=item.confidence,
                x=item.x,
                y=item.y,
                width=item.width,
                height=item.height,
                slot=idx,
            )

    return {
        "game_id": game_id,
        "matched": [m.json() for m in results],
        "squad_ids": [m.character_id for m in results],
        "catalog_count": len(catalog),
        "frame_size": f"{frame.shape[1]}x{frame.shape[0]}",
    }
