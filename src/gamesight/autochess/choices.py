"""投资环境、投资策略、补给包这类「几选一」：按文字给每个选项打分。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
from typing import Any

from gamesight.autochess.models import GameState
from gamesight.autochess.profile import ChessProfile, clean_name


@dataclass(slots=True)
class Scored:
    index: int
    text: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)


def score_options(profile: ChessProfile, state: GameState, options: list[str], target: Any = None) -> list[Scored]:
    """从高到低排好；分数相同时靠左的在前。空选项不会被选。target 是正在凑的攻略阵容。"""

    rules = profile.strategy["choices"]
    held: Counter[str] = Counter()
    for name in {unit.name: unit for unit in state.units()}.values():
        held.update(name.info.bonds)
    names = {unit.name for unit in state.units()}
    result = []
    for index, text in enumerate(options):
        plain = clean_name(re.sub(r"(刷新|剩余)次数\D{0,2}\d*", "", text))
        if not plain:
            continue
        item = Scored(index, text)
        for rule in rules["keywords"]:
            if re.search(rule["pattern"], plain):
                item.score += float(rule["score"])
                item.reasons.append(rule.get("why") or rule["pattern"])
        for bond in profile.bonds:
            if clean_name(bond) in plain:
                gain = float(rules["bond_base"]) + float(rules["bond_per_member"]) * held[bond]
                item.score += gain * profile.bonds[bond].weight
                item.reasons.append(f"{bond}已有 {held[bond]} 人")
        for name, info in profile.units.items():
            if len(clean_name(name)) >= 2 and clean_name(name) in plain:
                item.score += float(rules["held_unit"] if name in names else rules["new_unit"]) + 0.2 * info.cost
                item.reasons.append(f"给 {name}")
                if target is not None and name in target.areas:
                    item.score += float(rules["lineup_unit"]) * (1.5 if name in target.carries else 1.0)
                    item.reasons.append("攻略阵容要用")
        result.append(item)
    return sorted(result, key=lambda item: (-item.score, item.index))


def unsure_why(ranked: list[Scored], gap: float) -> str:
    """本地规则拿不准的原因；有把握时返回空。"""

    if len(ranked) < 2:
        return ""
    if odd := [item for item in ranked if not item.reasons]:
        return f"看不懂「{odd[0].text[:30]}」的效果"
    if ranked[0].score - ranked[1].score < gap:
        return f"前两个分数接近（{ranked[0].score:.1f} 和 {ranked[1].score:.1f}）"
    return ""


def pick_encounter(options: list[str]) -> int | None:
    """遭遇节点选难度最低的：标题「遭遇其一」到「其三」一个比一个难；读不出来返回 None。"""

    levels = []
    for index, text in enumerate(options):
        found = re.search(r"难度\D{0,4}(\d+)", text)
        if found:
            levels.append((int(found.group(1)), index))
        elif found := re.search(r"其([一二三四五])", text):
            levels.append(("一二三四五".index(found.group(1)), index))
        elif "简单" in text or "普通" in text:
            levels.append((0 if "简单" in text else 1, index))
    return min(levels)[1] if levels and len(levels) == len([text for text in options if text.strip()]) else None
