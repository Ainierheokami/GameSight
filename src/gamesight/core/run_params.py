"""脚本自己声明的运行参数。

脚本文件里写 ``params``，步骤里用 ``{参数名}`` 取值；每次启动时传的值只对那一次运行有效，
没传就用声明的默认值，没有默认值就是空（步骤按没写这个参数处理）。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

TYPES = ("integer", "number", "text", "boolean")
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_CHILD = re.compile(r"\b(?:script_id|id|then_script|else_script)\s*=\s*[\"']?([\w-]+)")
# 选项来自别处配置、会随用户改动的参数
_CHOICE_SOURCES = ("stamina_targets",)


def normalize_params(raw: Iterable[dict[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    """保存脚本时检查参数声明，写错就报错。"""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw or ():
        if not isinstance(item, dict):
            raise ValueError("params 的每一项要写成 {name, type, description}")
        name = str(item.get("name", "")).strip()
        if not _NAME.fullmatch(name):
            raise ValueError(f"参数名「{name}」只能用小写字母、数字和下划线，并以字母开头")
        if name in seen:
            raise ValueError(f"参数 {name} 声明了两次")
        seen.add(name)
        kind = str(item.get("type") or "text").strip()
        if kind not in TYPES:
            raise ValueError(f"参数 {name} 的 type 只能是 {' / '.join(TYPES)}")
        spec: dict[str, Any] = {"name": name, "type": kind, "description": str(item.get("description", "")).strip()}
        for key in ("min", "max"):
            if item.get(key) not in (None, ""):
                if kind not in {"integer", "number"}:
                    raise ValueError(f"参数 {name} 不是数字，不能写 {key}")
                spec[key] = _number(name, item[key], kind)
        source = str(item.get("choices_from") or "").strip()
        if source and source not in _CHOICE_SOURCES:
            raise ValueError(f"参数 {name} 的 choices_from 只能是 {' / '.join(_CHOICE_SOURCES)}")
        if source:
            spec["choices_from"] = source
        if item.get("choices"):
            spec["choices"] = _choices(item["choices"])
        if item.get("default") not in (None, ""):
            _to_text(spec, item["default"])
            spec["default"] = item["default"]
        result.append(spec)
    return tuple(result)


def _choices(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(key): str(label) for key, label in raw.items()}
    return {str(item): str(item) for item in raw}


def _number(name: str, value: Any, kind: str) -> int | float:
    if not isinstance(value, bool):
        try:
            number = float(str(value).strip())
            if kind == "number" and number == number and abs(number) != float("inf"):
                return number
            if kind == "integer" and number == int(number):
                return int(number)
        except (ValueError, OverflowError):
            pass
    raise ValueError(f"参数 {name} 要填{'整数' if kind == 'integer' else '数字'}，收到的是 {value!r}")


def _to_text(spec: dict[str, Any], value: Any) -> str:
    name, kind = spec["name"], spec.get("type", "text")
    if kind in {"integer", "number"}:
        number = _number(name, value, kind)
        if spec.get("min") is not None and number < spec["min"]:
            raise ValueError(f"参数 {name} 不能小于 {spec['min']}，收到的是 {value}")
        if spec.get("max") is not None and number > spec["max"]:
            raise ValueError(f"参数 {name} 不能大于 {spec['max']}，收到的是 {value}")
        text = str(number)
    elif kind == "boolean":
        text = str(value).strip().lower()
        if text not in {"true", "false"}:
            raise ValueError(f"参数 {name} 要填 true 或 false，收到的是 {value!r}")
    else:
        text = str(value).strip()
    choices = spec.get("choices")
    if choices and text not in choices:
        options = "、".join(f"{key}（{label}）" if label != key else key for key, label in choices.items())
        raise ValueError(f"参数 {name} 没有「{text}」这个选项，可选：{options}")
    return text


def task_script_ids(task: Any, from_script: str = "") -> list[str]:
    """任务里会执行到的脚本 id。"""
    ids: list[str] = []
    reached = not from_script
    for item in task.scripts:
        script_id = str(item.get("script_id")) if isinstance(item, dict) else str(item)
        reached = reached or script_id == from_script
        if reached and (not isinstance(item, dict) or item.get("enabled", True)):
            ids.append(script_id)
    return ids


def launch_phase(registry: Any, game: Any | None) -> list[str]:
    """游戏的启动脚本和它依次调用的脚本：跑完这些才算进了游戏。没配启动脚本就是空的。"""
    launch = str(getattr(game, "launch_script", "") or "")
    script = next((item for item in registry.scripts() if item.id == launch), None) if registry and launch else None
    if script is None:
        return []
    called = [re.search(r'script_id\s*=\s*["\']([^"\']+)', step) for step in script.steps if step.strip().startswith("run_script(")]
    return [launch, *(found.group(1) for found in called if found)]


def declared_params(registry: Any, script_ids: Iterable[str]) -> list[dict[str, Any]]:
    """这些脚本和它们调用的子脚本声明的参数；同名的是同一个参数，以先声明的为准。"""
    scripts = {item.id: item for item in registry.scripts()}
    found: dict[str, dict[str, Any]] = {}
    queue, visited = list(script_ids), set()
    while queue:
        script_id = queue.pop(0)
        script = scripts.get(script_id)
        if script is None or script_id in visited:
            continue
        visited.add(script_id)
        for raw in getattr(script, "params", ()) or ():
            spec = dict(raw)
            if spec.get("choices_from") == "stamina_targets":
                targets = _stamina_targets(registry, script.game_id)
                if targets:
                    spec["choices"] = targets
            spec.pop("choices_from", None)
            found.setdefault(spec["name"], spec)
        for step in script.steps:
            queue.extend(called_scripts(step))
    return list(found.values())


def called_scripts(step: str) -> list[str]:
    """这一步会调用的脚本 id。"""
    return _CHILD.findall(step)


def _stamina_targets(registry: Any, game_id: str) -> dict[str, str]:
    from gamesight.stamina import StaminaManager

    config = StaminaManager(paths=getattr(registry, "paths", None)).get(game_id)
    return {option.id: option.label for option in config.target_options}


def resolve_params(declared: list[dict[str, Any]], given: dict[str, Any] | None) -> dict[str, str]:
    """检查传进来的值，返回每个参数这次用的文本值；名字或取值不对就报错。"""
    given = dict(given or {})
    names = [spec["name"] for spec in declared]
    unknown = [name for name in given if name not in names]
    if unknown:
        raise ValueError(f"没有参数 {'、'.join(unknown)}。可用参数：{'、'.join(names) or '（这个目标没有可调参数）'}")
    values: dict[str, str] = {}
    for spec in declared:
        value = given.get(spec["name"])
        if value in (None, ""):
            value = spec.get("default")
        values[spec["name"]] = "" if value in (None, "") else _to_text(spec, value)
    return values


def placeholders(step: str) -> list[str]:
    return _PLACEHOLDER.findall(step)


def fill_params(params: dict[str, str], values: dict[str, str]) -> dict[str, str]:
    """把步骤参数里的 {名字} 换成这次的值；没声明过的原样留着。"""
    if not values:
        return params
    return {
        key: _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), text) if isinstance(text, str) else text
        for key, text in params.items()
    }
