"""投资环境、投资策略、补给包这类「几选一」：按文字给每个选项打分。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import math
import re
from typing import Any

from gamesight.autochess.models import GameState, Unit
from gamesight.autochess.profile import ChessProfile, clean_name
from gamesight.vision.ocr import normalize_text


@dataclass(slots=True)
class Scored:
    index: int
    text: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)


_LOSE = "失去|扣除|扣|减少|降低|损失|消耗|流失|下降"
_IN = "[^,，。;；]"  # 同一个分句里；读字时全角标点可能变成半角
_HP = "(?:生命|血量)(?!上限)"
_HP_LOSS = (
    re.compile(rf"(?:{_LOSE})[^\d,，。;；]{{0,8}}(\d+)\s*(%?)[^\d,，。;；]{{0,4}}{_HP}"),
    re.compile(rf"{_HP}[^\d,，。;；]{{0,6}}(?:{_LOSE}|-|－|−)[^\d,，。;；至到为]{{0,4}}(\d+)\s*(%?)"),
)
_HP_LEFT = re.compile(rf"{_HP}{_IN}{{0,6}}(?:降低|减少|下降|降|变|扣|只剩|剩余?)(?:至|到|为|成)?{_IN}{{0,4}}?(\d+)\s*(%?)")
_HP_LEFT_MARK = re.compile(rf"{_HP}{_IN}{{0,8}}(?:至|到|为|成|剩)")
_HP_LOSS_WORDS = re.compile(rf"(?:{_LOSE}){_IN}{{0,10}}{_HP}|{_HP}{_IN}{{0,6}}(?:{_LOSE})")
_ENEMY = re.compile(rf"{_IN}{{0,12}}(?:敌人|敌方|敌军|怪物){_IN}{{0,16}}")
_NOT_LOST = re.compile(rf"(?:未|没有?|不会|不再|不)(?:{_LOSE})")
_LEAST_LEFT = 20  # 「降到 N」剩得不比这多，下一场没过就输了，等于扣光


def hp_loss(text: str, hp: int | None) -> int | None:
    """选了会扣小队多少生命；不扣是 0，看得出会扣但说不准扣多少是 None。"""

    plain = _ENEMY.sub("", normalize_text(text))  # 扣敌人生命的不算
    plain = _NOT_LOST.sub("", plain)  # 「若未损失生命」说的是没扣
    if re.search(r"(交换|互换|对调).{0,10}生命.{0,8}金币|(交换|互换|对调).{0,10}金币.{0,8}生命", plain):
        return None  # 金币一般比生命少得多，换完就剩一点命
    if _HP_LEFT_MARK.search(plain) and (left := _HP_LEFT.search(plain)):
        if hp is None:
            return None
        remain = hp * int(left.group(1)) // 100 if left.group(2) else int(left.group(1))
        return hp if remain <= _LEAST_LEFT else max(0, hp - remain)
    amounts = [match.groups() for pattern in _HP_LOSS for match in pattern.finditer(plain)]
    if not amounts:
        return None if _HP_LOSS_WORDS.search(plain) else 0
    if any(percent for _amount, percent in amounts) and hp is None:
        return None
    return max(math.ceil((hp or 0) * int(amount) / 100) if percent else int(amount) for amount, percent in amounts)


def is_deadly(text: str, hp: int | None) -> bool:
    """选了会输掉整局，或者没法确定不会。"""

    loss = hp_loss(text, hp)
    return loss is None or (loss > 0 and (hp is None or loss >= hp))


def named_units(profile: ChessProfile, plain: str) -> list[str]:
    """这段文字（clean_name 过的）里写到的角色；「知更鸟·晴歌」不会同时算成「知更鸟」。"""

    found = [name for name in profile.units if len(clean_name(name)) >= 2 and clean_name(name) in plain]
    return [
        name
        for name in found
        if not any(name != other and clean_name(name) in clean_name(other) and plain.count(clean_name(name)) <= plain.count(clean_name(other)) for other in found)
    ]


def unit_facts(profile: ChessProfile, state: GameState, text: str, target: Any = None) -> str:
    """选项里给的角色对现在的队伍实际有什么用，算好了写给选的人看：羁绊涨不涨、离升星还差几张。"""

    held = state.units()
    fielded = {unit.name: unit for unit in state.units("front", "back")}
    counts = Counter(bond for unit in fielded.values() for bond in unit.info.bonds)
    facts = []
    for name in named_units(profile, clean_name(text)):
        same = [unit for unit in held if unit.name == name]
        parts = []
        if same:
            star = max(unit.star for unit in same)
            cards = sum(3 ** (unit.star - 1) for unit in same)
            where = "已经在场上，羁绊人数不会再涨" if name in fielded else "备战席上已经有"
            if star < 3:
                left = 3**star - cards
                parts.append(f"{where}；现在最高 {star} 星，" + (f"再要 {left} 张升 {star + 1} 星" if left > 1 else f"拿到就升 {star + 1} 星"))
            else:
                parts.append(f"{where}；已经 {star} 星，再拿用处不大")
        if name not in fielded:
            changes = []
            for bond_name in profile.units[name].bonds:
                bond, now = profile.bonds.get(bond_name), counts[bond_name]
                if bond is None:
                    continue
                reached = now + 1 in bond.tiers
                after = next((tier for tier in sorted(bond.tiers) if tier > now), None)
                changes.append(f"{bond_name} {now}→{now + 1}（" + ("够一档，生效" if reached else f"下一档要 {after}" if after else "没有更高的档") + "）")
            parts.append(("" if same else "队里没有；") + "上场的话 " + "、".join(changes) if changes else "队里没有")
        if target is not None:
            twin = next((unit for unit in target.areas if unit != name and unit.split("·")[0] == name.split("·")[0]), "")
            if name in target.areas:
                parts.append("攻略阵容要用" + ("，是主C" if name in target.carries else ""))
            else:
                parts.append((f"和攻略要的「{twin}」不是同一个角色" if twin else "攻略阵容里没有") + "，之后用不上可能会卖掉")
        facts.append(f"{name}：{'；'.join(parts)}")
    return "。".join(facts)


def score_options(
    profile: ChessProfile, state: GameState, options: list[str], target: Any = None, hp: int | None = None
) -> list[Scored]:
    """从高到低排好；分数相同时靠左的在前。空选项和会扣光生命的不会被选。

    target 是正在凑的攻略阵容；hp 是现在的小队生命，不知道就留空，会扣生命的都当成危险的。
    """

    rules = profile.strategy["choices"]
    held: Counter[str] = Counter()
    for name in {unit.name: unit for unit in state.units()}.values():
        held.update(name.info.bonds)
    names = {unit.name for unit in state.units()}
    result = []
    for index, text in enumerate(options):
        plain = clean_name(re.sub(r"(刷新|剩余)次数\D{0,2}\d*", "", text))
        if not plain or is_deadly(text, hp):
            continue
        item = Scored(index, text)
        for rule in rules["keywords"]:
            if re.search(rule["pattern"], plain):
                item.score += float(rule["score"])
                item.reasons.append(rule.get("why") or rule["pattern"])
        if hp and (loss := hp_loss(text, hp)):
            item.score -= float(rules["hp_loss"]) * loss / hp
            item.reasons.append(f"扣 {loss} 生命，现在 {hp}")
        given = named_units(profile, plain)
        counted = {bond for name in given if name in names for bond in profile.units[name].bonds}
        fresh = {bond for name in given if name not in names for bond in profile.units[name].bonds}
        for bond in profile.bonds:
            if clean_name(bond) in plain and bond in counted - fresh:  # 同名角色只算 1 人，再来一张羁绊不会涨
                continue
            if clean_name(bond) in plain:
                gain = float(rules["bond_base"]) + float(rules["bond_per_member"]) * held[bond]
                item.score += gain * profile.bonds[bond].weight
                item.reasons.append(f"{bond}已有 {held[bond]} 人")
        for name in given:
            info = profile.units[name]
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


def fits_aura(text: str, unit: Unit, area: str) -> bool:
    """这个主角光环对站在 area 的角色有没有用：看「仅限 4 费角色」和标题下面的「前台」「后台」。"""

    plain = normalize_text(text)
    if (cost := re.search(r"(?:仅限|限定|若是)\s*(\d)\s*费\s*角色", plain)) and int(cost.group(1)) != unit.info.cost:
        return False
    if (bond := re.search(r"(?:仅限|限定|若是)\W*([^\W\d]{2,6}?)\W*角色", plain)) and "费" not in bond[1] and bond[1] not in {clean_name(name) for name in unit.info.bonds}:
        return False
    head = re.split("获得|该角色|使", plain)[0]
    return not ("前台" in head and area != "front" or "后台" in head and area != "back")


def aura_conditions(text: str, unit: Unit) -> tuple[int, int]:
    """「若是3星/3费/穿戴3件装备」这种满足几条算几条的：（满足几条，一共几条）；不是这种写法返回 (0, 0)。"""

    body = re.search(r"若是(.*?)角色", normalize_text(text))
    asked = re.findall(r"(?:穿戴)?(\d)\s*(星|费|件)", body[1]) if body else []
    if len(asked) < 2:
        return 0, 0
    has = {"星": unit.star, "费": unit.info.cost, "件": unit.items}
    return sum(has[kind] == int(need) if kind == "费" else has[kind] >= int(need) for need, kind in asked), len(asked)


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
