"""认出游戏现在停在哪个画面，并给出从那里回到目标画面的操作。

规则放在 ``workspace/games/<游戏>/screens.json``，按顺序匹配，第一条符合的算数：

    {"id": "menu", "name": "主菜单", "kind": "page",
     "all": [["通行证", "0.8 0.1 0.2 0.3"]], "none": [["撤离", "0 0 0.2 0.1"]],
     "leave": ["press_scan_codes(scan_code=\\"Esc\\")"],
     "go": {"mail": ["find_text(text=\\"邮件\\", action=\\"click\\", timeout_seconds=3)"]}}

``go``：从这里能直接去哪些画面、各要做哪几步，``ensure_screen`` 靠它找路。``leave``：退一步，退到哪由画面自己定。

kind：
- page：普通画面，按 leave 退出；
- popup：盖在别的画面上的弹窗，脚本中途碰到也可以随手关掉；
- wait：加载、过场，等它自己过去；写了 ``wait_seconds`` 就最多连着等这么久，再不变就按 ``reason`` 停下；
  ``"progress": true`` 表示画面上有下载进度，百分比或大小还在变就续等，不按步骤的时限算超时；
- stop：自动处理不合适（例如账号在别处登录），说明原因后停下。

``"forbidden": true``：付费、抽卡、账号设置、分解丢弃这类花钱或不可逆的画面。脚本求助时，agent 在这种画面上
不能点击和按键。只要文字对得上就算，不管排在第几条。和 stop 一起用（登录、顶号）时停下就不求助，等用户自己处理。

``"calibrated": false``：文字没在真机画面上核对过（``source`` 写明从哪来）。这种画面退出只用 Esc，不写要点按钮的步骤。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gamesight.vision.ocr import TextLine, find_in_lines, parse_region

KINDS = {"page", "popup", "wait", "stop"}


@dataclass(frozen=True)
class ScreenRule:
    id: str
    name: str
    kind: str
    all: tuple[tuple[str, str], ...]
    none: tuple[tuple[str, str], ...]
    leave: tuple[str, ...]
    reason: str = ""
    forbidden: bool = False
    calibrated: bool = True
    wait_seconds: float = 0.0
    progress: bool = False
    go: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def matches(self, lines: list[TextLine], frame_size: tuple[int, int]) -> bool:
        return all(_present(lines, text, region, frame_size) for text, region in self.all) and not any(
            _present(lines, text, region, frame_size) for text, region in self.none
        )


def _present(lines: list[TextLine], text: str, region: str, frame_size: tuple[int, int]) -> bool:
    area = parse_region(region, frame_size)
    for hit in find_in_lines(lines, text):
        x, y = hit.center
        if area is None or (area.x <= x < area.x + area.width and area.y <= y < area.y + area.height):
            return True
    return False


def _pairs(raw: Any) -> tuple[tuple[str, str], ...]:
    return tuple((item, "") if isinstance(item, str) else (str(item[0]), str(item[1])) for item in raw or ())


def parse_rules(data: dict[str, Any]) -> list[ScreenRule]:
    rules = []
    for item in data.get("screens", []):
        rule = ScreenRule(
            id=str(item["id"]),
            name=str(item.get("name") or item["id"]),
            kind=str(item.get("kind", "page")),
            all=_pairs(item.get("all")),
            none=_pairs(item.get("none")),
            leave=tuple(str(step) for step in item.get("leave") or ()),
            reason=str(item.get("reason", "")),
            forbidden=item.get("forbidden") is True,
            calibrated=item.get("calibrated") is not False,
            wait_seconds=float(item.get("wait_seconds") or 0),
            progress=item.get("progress") is True,
            go={str(there): tuple(str(step) for step in steps) for there, steps in (item.get("go") or {}).items()},
        )
        if rule.kind not in KINDS:
            raise ValueError(f"画面「{rule.id}」的 kind 只能是 {', '.join(sorted(KINDS))}")
        if not rule.all:
            raise ValueError(f"画面「{rule.id}」缺少 all（靠什么文字认出它）")
        rules.append(rule)
    known = {rule.id for rule in rules}
    for rule in rules:
        if unknown := [there for there in rule.go if there not in known or there == rule.id]:
            raise ValueError(f"画面「{rule.id}」的 go 写了不存在的画面: {'、'.join(unknown)}")
    return rules


def load_rules(workspace_dir: Path, game_id: str) -> list[ScreenRule]:
    path = workspace_dir / "games" / game_id / "screens.json"
    if not path.is_file():
        return []
    return parse_rules(json.loads(path.read_text(encoding="utf-8")))


def recognize(rules: list[ScreenRule], lines: list[TextLine], frame_size: tuple[int, int]) -> ScreenRule | None:
    return next((rule for rule in rules if rule.matches(lines, frame_size)), None)


def forbidden_screen(rules: list[ScreenRule], lines: list[TextLine], frame_size: tuple[int, int]) -> ScreenRule | None:
    """画面上有没有不许协助操作的界面；弹窗盖在别的画面上时，两条都要看，所以不是只看第一条符合的。"""
    return next((rule for rule in rules if rule.forbidden and rule.matches(lines, frame_size)), None)
