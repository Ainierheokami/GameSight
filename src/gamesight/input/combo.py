"""把一小段写法变成一串有先后、有间隔的键鼠动作。

空格隔开，照着写的顺序做：
- ``E`` 按一下；``E:0.5`` 按住 0.5 秒；``左键``、``右键``、``中键`` 是鼠标
- ``左键*4`` 连着按四下，每 0.3 秒一下；``左键*4@0.25`` 每 0.25 秒一下
- ``0.4`` 等 0.4 秒
"""

from __future__ import annotations

from collections.abc import Callable
import re

MOUSE = {"左键": "left", "右键": "right", "中键": "middle", "LMB": "left", "RMB": "right", "MMB": "middle"}
TAP_SECONDS = 0.05
EVERY_SECONDS = 0.3
MAX_HOLD_SECONDS = 4.5
MAX_SECONDS = 180.0
_TOKEN = re.compile(r"(?P<key>[^:*@\s]+)(?::(?P<hold>\d*\.?\d+))?(?:\*(?P<count>\d+))?(?:@(?P<every>\d*\.?\d+))?")

# ("key", 扫描码, 按住几秒) / ("button", 鼠标键, 按住几秒) / ("wait", 0, 几秒)
Beat = tuple[str, "int | str", float]


def parse(text: str, scan_of: Callable[[str], int]) -> list[Beat]:
    """写得不对就抛 ValueError，说清是哪一段。"""
    beats: list[Beat] = []
    for token in text.split():
        if re.fullmatch(r"\d*\.\d+", token):  # 单写数字 1、2、3 是切人的键，等待要带小数点
            left = float(token)
            while left > 0:  # 长的拆开，中途好停下来
                beats.append(("wait", 0, min(2.0, left)))
                left = round(left - 2.0, 3)
            continue
        found = _TOKEN.fullmatch(token)
        if found is None:
            raise ValueError(f"「{token}」看不懂：按一下写 E，按住写 E:0.5，连按写 左键*4@0.3，等待写 0.4")
        name = found["key"]
        button = MOUSE.get(name.upper())
        scan = 0 if button else scan_of(name)
        if not button and scan <= 0:
            raise ValueError(f"「{token}」里的键名 {name} 认不出来")
        hold, count, every = float(found["hold"] or TAP_SECONDS), int(found["count"] or 1), float(found["every"] or EVERY_SECONDS)
        if not 0 < hold <= MAX_HOLD_SECONDS or not 1 <= count <= 100:
            raise ValueError(f"「{token}」：一次最多按住 {MAX_HOLD_SECONDS:g} 秒、连按 100 下")
        for index in range(count):
            beats.append(("button", button, hold) if button else ("key", scan, hold))
            if count > 1 or found["every"]:
                beats.append(("wait", 0, max(0.02, every - hold)))
    if not beats:
        raise ValueError("combo 要写 keys，如 keys=\"左键*4 E 0.3 R\"")
    if seconds(beats) > MAX_SECONDS:
        raise ValueError(f"combo 一次最多 {MAX_SECONDS:.0f} 秒，长的用 loop 重复")
    return beats


def seconds(beats: list[Beat]) -> float:
    return sum(beat[2] for beat in beats)
