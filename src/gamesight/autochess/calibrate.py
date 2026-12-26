"""校准工具：拿真实截图核对 ui.json 里的画面、区域和位置。

    python -m gamesight.autochess.calibrate <数据目录> 截图.png ...          看每一项识别到什么，并画出框
    python -m gamesight.autochess.calibrate <数据目录> --status              还有哪些没校准
    python -m gamesight.autochess.calibrate <数据目录> --set regions.gold="0.85 0.84 0.04 0.04"
    python -m gamesight.autochess.calibrate <数据目录> --accept regions.gold screens.prep 截图.png
    python -m gamesight.autochess.calibrate <数据目录> --revoke regions.gold

--accept 会先用给的截图验证，认不出来的不会标成已校准；位置类的项只能靠人看画出来的框。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import numpy as np

from gamesight.autochess.perception import Perception
from gamesight.autochess.profile import ChessProfile, load_profile
from gamesight.autochess.session import ESSENTIAL, find_orbs
from gamesight.vision.ocr import parse_region

GROUPS = ("screens", "regions", "buttons", "points", "slots", "keys")


def entries(ui: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """所有要校准的项，名字写成 ``组.名``。"""

    found = {f"screens.{item['id']}": item for item in ui["screens"]}
    for group in GROUPS[1:]:
        found |= {f"{group}.{name}": item for name, item in ui[group].items()}
    return found


def read_image(path: Path) -> np.ndarray:
    import cv2

    image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"打不开图片 {path}")
    return image


def write_image(path: Path, image: np.ndarray) -> None:
    import cv2

    ok, data = cv2.imencode(".png", image)
    if not ok:
        raise ValueError(f"图片编码失败：{path}")
    data.tofile(path)


def inspect(profile: ChessProfile, frame: np.ndarray, see: Perception | None = None) -> dict[str, Any]:
    """一张截图里每一项识别到什么。ok 为 None 表示只能靠人看框。"""

    see = see or Perception(profile, trial=True)
    look = see.look(frame)
    screen = look.screen_id
    items: dict[str, dict[str, Any]] = {}
    if screen:
        items[f"screens.{screen}"] = {"ok": True, "text": look.screen.name if look.screen else ""}
    for name, entry in profile.ui["regions"].items():
        if screen not in entry["screens"]:
            continue
        if entry["read"] == "circles":
            items[f"regions.{name}"] = {"ok": None, "text": f"圆形 {find_orbs(see, frame)}", "box": entry["box"]}
            continue
        reading = see.read_region(frame, name)
        wants_value = entry["read"] == "number" or "pattern" in entry
        value_ok = reading.value is not None or (name == "detail_position" and bool(reading.text))
        items[f"regions.{name}"] = {
            "ok": value_ok if wants_value else bool(reading.text),
            "text": reading.text,
            "value": reading.value,
            "score": round(reading.score, 3),
            "box": entry["box"],
        }
    for name, entry in profile.ui["buttons"].items():
        if screen in entry["screens"]:
            box = see.find_button(look, name)
            at = f"文字在 ({box.x}, {box.y})" if box else f"没找到「{entry['text']}」"
            items[f"buttons.{name}"] = {"ok": box is not None, "text": at, "box": entry["region"]}
    for name, entry in profile.ui["points"].items():
        if screen in entry["screens"]:
            items[f"points.{name}"] = {"ok": None, "text": "看标出来的点会不会碰到别的东西", "point": entry["at"]}
    for name, entry in profile.ui["slots"].items():
        if screen in entry["screens"]:
            filled = [see.occupied(frame, name, index) for index in range(see.slot_count(name))]
            text = "有东西的格子：" + ("、".join(str(i + 1) for i, on in enumerate(filled) if on) or "无")
            if name == "shop":
                try:
                    cards = see.read_shop(frame)
                    text += "；" + "，".join(f"{c.name}({c.cost}){c.position or '站位？'}" if c else "空" for c in cards)
                except ValueError as error:
                    text += f"；{error}"
            items[f"slots.{name}"] = {"ok": None, "text": text}
    options: list[str] = []
    if screen in profile.ui["regions"]["options"]["screens"]:
        options = [text for text, _box in see.read_options(look)]
    return {"screen": screen, "items": items, "options": options, "seen": look.seen, "look": look}


def annotate(profile: ChessProfile, frame: np.ndarray, result: dict[str, Any]) -> np.ndarray:
    """绿=读到了，红=没读到，黄=要靠人看。OpenCV 画不了中文，框旁边写的是项的英文名。"""

    import cv2

    image, look = np.ascontiguousarray(frame[:, :, :3]).copy(), result["look"]
    width, height = look.size
    colours = {True: (0, 200, 0), False: (0, 0, 255), None: (0, 200, 255)}

    def draw(box: Any, colour: tuple[int, int, int], label: str) -> None:
        cv2.rectangle(image, (box.x, box.y), (box.x + box.width, box.y + box.height), colour, 2)
        cv2.putText(image, label, (box.x + 2, max(12, box.y - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, colour, 1, cv2.LINE_AA)

    see = Perception(profile, trial=True)
    for key, item in result["items"].items():
        group, name = key.split(".", 1)
        colour = colours[item["ok"]]
        if group == "slots":
            for index in range(see.slot_count(name)):
                draw(see.slot_box(name, index, look.size), colour, f"{name}{index + 1}")
                cv2.drawMarker(image, see.slot_center(name, index, look.size, look.frame), colour, cv2.MARKER_CROSS, 18, 2)
        elif "point" in item:
            x, y = (float(value) for value in item["point"].split())
            cv2.drawMarker(image, (round(x * width), round(y * height)), colour, cv2.MARKER_CROSS, 24, 2)
        elif item.get("box") and (box := parse_region(item["box"], look.size)):
            draw(box, colour, name)
    return image


def missing(profile: ChessProfile) -> tuple[list[str], list[str]]:
    """还没校准的项：（没有就不能开始的, 其他）。"""

    needed = {f"{group}.{name}" for group, names in ESSENTIAL.items() for name in names}
    todo = [key for key, item in entries(profile.ui).items() if not item.get("calibrated")]
    return [key for key in todo if key in needed], [key for key in todo if key not in needed]


def set_value(ui: dict[str, Any], key: str, value: str) -> None:
    """改一项的位置；改过就要重新核对，所以同时取消已校准。格子的写成 ``slots.bench.3``。"""

    group, _, name = key.partition(".")
    name, _, index = name.partition(".")
    entry = entries(ui).get(f"{group}.{name}")
    if entry is None:
        raise ValueError(f"没有「{key}」这一项")
    numbers = [float(part) for part in value.split()]
    field, size = {"regions": ("box", 4), "buttons": ("region", 4), "points": ("at", 2), "slots": ("centers", 2)}.get(group, ("", 0))
    if not field:
        raise ValueError(f"{group} 不是位置，直接改 ui.json 里的文字")
    if len(numbers) != size or not all(0 <= number <= 1 for number in numbers):
        raise ValueError(f"{key} 要写 {size} 个 0~1 之间的画面比例，用空格分开")
    if group == "slots":
        if not index.isdigit() or not 1 <= int(index) <= len(entry["centers"]):
            raise ValueError(f"格子要写第几个，例如 {group}.{name}.1，最多到 {len(entry['centers'])}")
        entry["centers"][int(index) - 1] = value
    else:
        entry[field] = value
    entry["calibrated"] = False


def dump_ui(ui: dict[str, Any]) -> str:
    """一项一行，改动时好看差异。"""

    def text(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    parts = []
    for key, value in ui.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            body = "[\n" + ",\n".join(f"    {text(item)}" for item in value) + "\n  ]"
        elif isinstance(value, dict) and value and all(isinstance(item, dict) for item in value.values()):
            body = "{\n" + ",\n".join(f"    {text(name)}: {text(item)}" for name, item in value.items()) + "\n  }"
        else:
            body = text(value)
        parts.append(f"  {text(key)}: {body}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def _save(profile: ChessProfile) -> None:
    (profile.folder / "ui.json").write_text(dump_ui(profile.ui), encoding="utf-8")


def _accept(profile: ChessProfile, keys: list[str], results: list[dict[str, Any]]) -> int:
    known, failed = entries(profile.ui), 0
    for key in keys:
        if key not in known:
            print(f"✗ 没有「{key}」这一项")
            failed += 1
            continue
        group = key.split(".", 1)[0]
        seen = [result["items"][key] for result in results if key in result["items"]]
        if group != "keys" and not seen:
            print(f"✗ {key}：给的截图里没有出现它所在的画面，没有标成已校准")
            failed += 1
        elif any(item["ok"] is False for item in seen):
            print(f"✗ {key}：有截图没读出来，没有标成已校准")
            failed += 1
        else:
            known[key]["calibrated"] = True
            print(f"✓ {key} 已标成校准过" + ("（只能靠人确认）" if not seen or seen[0]["ok"] is None else ""))
    _save(profile)
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用真实截图核对自走棋的画面数据")
    parser.add_argument("folder", type=Path, help="数据目录，如 workspace/games/<游戏>/autochess")
    parser.add_argument("images", nargs="*", type=Path, help="整个游戏画面的截图（不带窗口边框）")
    parser.add_argument("--out", type=Path, help="画好框的图放哪里，默认在截图旁边")
    parser.add_argument("--status", action="store_true", help="列出还没校准的项")
    parser.add_argument("--set", action="append", default=[], metavar='组.名="x y 宽 高"', help="改一项的位置")
    parser.add_argument("--accept", nargs="+", default=[], metavar="组.名", help="用给的截图核对后标成已校准")
    parser.add_argument("--revoke", nargs="+", default=[], metavar="组.名", help="取消已校准")
    args = parser.parse_args(argv)
    # --accept 后面跟着的截图路径会被一起收进来，按是不是项名分开
    keys = [item for item in args.accept if item.split(".", 1)[0] in GROUPS]
    args.images += [Path(item) for item in args.accept if item not in keys]
    try:
        profile = load_profile(args.folder)
        for item in args.set:
            key, _, value = item.partition("=")
            set_value(profile.ui, key.strip(), value.strip().strip('"'))
            print(f"已改 {key.strip()}，要重新核对")
        for key in args.revoke:
            entries(profile.ui)[key]["calibrated"] = False
        if args.set or args.revoke:
            _save(profile)
        results = []
        see = Perception(profile, trial=True)
        for path in args.images:
            frame = read_image(path)
            result = inspect(profile, frame, see)
            results.append(result)
            height, width = frame.shape[:2]
            print(f"\n== {path.name}（{width}x{height}）：{result['screen'] or '认不出是哪个画面'}")
            if abs(width / height - 16 / 9) > 0.01:
                print("  注意：不是 16:9，现有比例都是按 16:9 量的")
            for key, item in result["items"].items():
                mark = {True: "✓", False: "✗", None: "?"}[item["ok"]]
                value = f" → {item['value']}" if item.get("value") is not None else ""
                score = f"（{item['score']:.2f}）" if item.get("score") else ""
                print(f"  {mark} {key}：{item['text'] or '没有文字'}{value}{score}")
            for index, text in enumerate(result["options"], 1):
                print(f"  选项 {index}：{text}")
            if not result["screen"]:
                print("  画面上的文字：" + "、".join(result["seen"][:60]))
            folder = args.out or path.parent
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{path.stem}.marked.png"
            write_image(target, annotate(profile, frame, result))
            print(f"  画好框的图：{target}")
        failed = _accept(profile, keys, results) if keys else 0
        if args.status:
            essential, others = missing(profile)
            print(f"没有就不能开始的 {len(essential)} 项：{'、'.join(essential) or '无'}")
            print(f"其他没校准的 {len(others)} 项（用到时会停下求助，或跳过那个功能）：{'、'.join(others) or '无'}")
        return 1 if failed else 0
    except (ValueError, KeyError, OSError) as error:
        print(f"出错：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
