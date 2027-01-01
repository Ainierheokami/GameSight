"""Local, user-editable game, script, and task profiles for the WebUI."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
import shutil
from typing import Any

from gamesight.core.recovery import normalize_recover
from gamesight.core.run_params import normalize_params
from gamesight.storage import AppPaths, SCHEMA_VERSION, app_paths, parse_resolution, read_json, safe_id, write_json


_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _generate_sequential_id(prefix: str, existing_ids: set[str]) -> str:
    clean_prefix = re.sub(r"[^a-z0-9_-]+", "-", (prefix or "item").strip().lower()).strip("-")
    if not clean_prefix:
        clean_prefix = "item"
    index = 1
    while True:
        candidate = f"{clean_prefix}_{index:02d}"
        if candidate not in existing_ids:
            return candidate
        index += 1


def _normalize_size(value: str, label: str) -> str:
    """``" 1920 x 1080 "`` -> ``"1920x1080"``; empty stays empty; nonsense raises."""

    text = (value or "").strip()
    if not text:
        return ""
    size = parse_resolution(text)
    if size is None or min(size) < 64:
        raise ValueError(f"{label}要写成 宽x高，例如 1920x1080")
    return f"{size[0]}x{size[1]}"


def _read_params(item: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    raw = item.get("params")
    return tuple(p for p in raw if isinstance(p, dict) and p.get("name")) if isinstance(raw, list) else ()


@dataclass(frozen=True, slots=True)
class GameProfile:
    id: str
    name: str
    process_name: str = ""
    assets_dir: str = ""
    launch_path: str = ""
    launch_args: str = ""
    launch_cwd: str = ""
    launch_wait_seconds: int = 8
    # Resolution the game's assets were cut at (portable, lives in game.json).
    reference_resolution: str = ""
    # Client size to hold the game window at on this machine ("" = leave it alone).
    window_size: str = ""
    # OCR language of this game client ("" / "auto" = Chinese, English, Japanese).
    ocr_lang: str = ""
    # 运行时是否自动把窗口移至独立虚拟副屏并从任务栏隐藏（本机本字段存 installations.json）
    virtual_display: bool = False
    # 点「启动」时改跑这个脚本（写进 game.json）；要先过启动器的游戏用它，留空就直接启动程序
    launch_script: str = ""
    # 为打开游戏而开的启动器进程名（写进 game.json）；关游戏时一起关
    launcher_process: str = ""
    # 读一次体力、不消耗的脚本（写进 game.json）；同步体力时跑它
    stamina_sync_script: str = ""
    # 清体力打到一半中断时跑的脚本（写进 game.json），用来退出副本
    stamina_exit_script: str = ""
    # 从正在远程协助的电脑上登记的：只能对着远程窗口跑，这台电脑上的同名程序不归 GameSight 管（写进 game.json）
    remote_only: bool = False
    # 谁登记的，用 Foxran 给的那个人的编号；不能用这台电脑的人只能改自己登记的（本机本字段存 installations.json）
    added_by: str = ""

    def json(self) -> dict[str, object]:
        document = asdict(self)
        del document["added_by"]
        return document


@dataclass(frozen=True, slots=True)
class ScriptProfile:
    """A reusable functional unit composed of atomic action steps."""

    id: str
    game_id: str
    name: str
    description: str = ""
    enabled: bool = True
    steps: tuple[str, ...] = ()
    scope: str = "game"
    # 启动时可以调的参数，步骤里用 {参数名} 取值；格式见 core/run_params.py
    params: tuple[dict[str, Any], ...] = ()
    # 单独跑完后回到哪个画面（screens.json 的 id）；空的不动。作为任务的一环时不起作用
    finish_at: str = ""

    def json(self) -> dict[str, object]:
        document = {**asdict(self), "steps": list(self.steps), "params": list(self.params)}
        if not self.params:
            del document["params"]
        if not self.finish_at:
            del document["finish_at"]
        return document


@dataclass(frozen=True, slots=True)
class TaskProfile:
    """A business pipeline aggregating one or more reusable scripts."""

    id: str
    game_id: str
    name: str
    description: str = ""
    enabled: bool = True
    scripts: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    scope: str = "game"
    # 全部跑完后回到哪个画面；空的不动
    finish_at: str = ""
    # 跑到一半游戏断了要不要自动恢复，见 core/recovery.py；空的就是不恢复
    recover: dict[str, Any] = field(default_factory=dict)

    def json(self) -> dict[str, object]:
        document = {
            **asdict(self),
            "scripts": list(self.scripts),
            "steps": list(self.steps),
        }
        if not self.finish_at:
            del document["finish_at"]
        if not self.recover:
            del document["recover"]
        return document


def _read_recover(item: dict[str, Any]) -> dict[str, Any]:
    """文件里写坏了就当没开，不让整个任务列表读不出来。"""
    try:
        return normalize_recover(item.get("recover"))
    except ValueError:
        return {}


class ProfileRegistry:
    """Persists personal profiles separately from portable game adapters."""

    def __init__(
        self,
        games_path: Path | None = None,
        tasks_path: Path | None = None,
        scripts_path: Path | None = None,
        *,
        paths: AppPaths | None = None,
    ) -> None:
        self.paths = paths or app_paths
        self._legacy_mode = any(path is not None for path in (games_path, tasks_path, scripts_path))
        self.games_path = games_path or self.paths.config_dir / "legacy.games.json"
        self.tasks_path = tasks_path or self.paths.config_dir / "legacy.tasks.json"
        self.scripts_path = scripts_path or self.paths.config_dir / "legacy.scripts.json"

    @staticmethod
    def _read(path: Path, key: str) -> list[dict[str, object]]:
        if not path.exists():
            return []
        try:
            return json.loads(path.read_text(encoding="utf-8")).get(key, [])
        except Exception:
            return []

    @staticmethod
    def _write(path: Path, key: str, items: list[dict[str, object]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({key: items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def games(self) -> list[GameProfile]:
        if self._legacy_mode:
            return [GameProfile(**item) for item in self._read(self.games_path, "games")]
        installations = {
            item.get("game_id", ""): item
            for item in read_json(self.paths.installations_file, {}).get("installations", [])
        }
        result: list[GameProfile] = []
        for path in sorted((self.paths.workspace_dir / "games").glob("*/game.json")):
            item = read_json(path, {})
            if not item or item.get("archived", False):
                continue
            game_id = str(item.get("id", path.parent.name))
            local = installations.get(game_id, {})
            result.append(
                GameProfile(
                    game_id,
                    str(item.get("name", game_id)),
                    str(local.get("process_name") or item.get("process_name", "")),
                    str(self.paths.assets_dir(game_id) / "files"),
                    str(local.get("launch_path", "")),
                    str(local.get("launch_args", "")),
                    str(local.get("launch_cwd", "")),
                    int(local.get("launch_wait_seconds", 8)),
                    str(item.get("reference_resolution", "") or ""),
                    str(local.get("window_size", "") or ""),
                    str(item.get("ocr_lang", "") or ""),
                    bool(local.get("virtual_display", False)),
                    str(item.get("launch_script", "") or ""),
                    str(item.get("launcher_process", "") or ""),
                    str(item.get("stamina_sync_script", "") or ""),
                    str(item.get("stamina_exit_script", "") or ""),
                    item.get("remote_only") is True,
                    str(local.get("added_by", "") or ""),
                )
            )
        return result

    def scripts(self) -> list[ScriptProfile]:
        if not self._legacy_mode:
            raw_scripts = self._workspace_items("scripts")
            game_ids = {game.id for game in self.games()}
            return [
                ScriptProfile(
                    id=str(item.get("id", "")),
                    game_id=str(item.get("game_id", "")),
                    name=str(item.get("name", "")),
                    description=str(item.get("description", "")),
                    enabled=bool(item.get("enabled", True)) and (item.get("scope", "game") == "global" or item.get("game_id", "") in game_ids),
                    steps=tuple(item.get("steps", [])),
                    scope=str(item.get("scope", "game")),
                    params=_read_params(item),
                    finish_at=str(item.get("finish_at") or ""),
                )
                for item in raw_scripts
            ]
        return [
            ScriptProfile(
                **{
                    **item,
                    "scope": item.get("scope", "game"),
                    "steps": tuple(item.get("steps", [])),
                    "params": _read_params(item),
                }
            )
            for item in self._read(self.scripts_path, "scripts")
        ]

    def tasks(self) -> list[TaskProfile]:
        raw_tasks = self._read(self.tasks_path, "tasks") if self._legacy_mode else self._workspace_items("tasks")
        game_ids = {game.id for game in self.games()} if not self._legacy_mode else set()
        result: list[TaskProfile] = []
        for item in raw_tasks:
            scripts = tuple(item.get("scripts", []))
            steps = tuple(item.get("steps", []))
            result.append(
                TaskProfile(
                    id=item.get("id", ""),
                    game_id=item.get("game_id", ""),
                    name=item.get("name", ""),
                    description=item.get("description", ""),
                    enabled=bool(item.get("enabled", True)) and (self._legacy_mode or item.get("scope", "game") == "global" or item.get("game_id", "") in game_ids),
                    scripts=scripts,
                    steps=steps,
                    scope=item.get("scope", "game"),
                    finish_at=str(item.get("finish_at") or ""),
                    recover=_read_recover(item),
                )
            )
        return result

    def _workspace_items(self, kind: str) -> list[dict[str, object]]:
        paths = list((self.paths.workspace_dir / "games").glob(f"*/{kind}/*.json"))
        paths += list((self.paths.workspace_dir / "global" / kind).glob("*.json"))
        return [item for path in sorted(paths) if (item := read_json(path, {}))]

    def _item_path(self, kind: str, item_id: str, game_id: str, scope: str) -> Path:
        return self.paths.content_dir(kind, game_id, scope) / f"{safe_id(item_id, kind[:-1])}.json"

    def _save_installation(self, profile: GameProfile) -> None:
        document = read_json(self.paths.installations_file, {"schema_version": SCHEMA_VERSION, "installations": []})
        items = {str(item.get("game_id", "")): item for item in document.get("installations", [])}
        items[profile.id] = {
            "game_id": profile.id,
            "process_name": profile.process_name,
            "launch_path": profile.launch_path,
            "launch_args": profile.launch_args,
            "launch_cwd": profile.launch_cwd,
            "launch_wait_seconds": profile.launch_wait_seconds,
            "window_size": profile.window_size,
            "virtual_display": bool(profile.virtual_display),
            **({"added_by": profile.added_by} if profile.added_by else {}),
        }
        write_json(self.paths.installations_file, {"schema_version": SCHEMA_VERSION, "installations": list(items.values())})

    def ensure_defaults(self) -> None:
        if not self._legacy_mode:
            return
        if not self.games_path.exists():
            self.upsert_game(GameProfile("test", "test", "msedge.exe", "games/test/assets"))

        default_script_id = "browser-baidu-script"
        if not self.scripts_path.exists():
            self.upsert_script(
                ScriptProfile(
                    default_script_id,
                    "test",
                    "打开百度页面",
                    "前台聚焦浏览器并输入 URL 打开 baidu.com",
                    True,
                    (
                        "foreground_window",
                        "press_chord(Ctrl+L)",
                        "type_text(https://www.baidu.com)",
                        "press_scan_codes(Enter)",
                        "capture_and_verify",
                    ),
                    "game",
                )
            )

        if not self.tasks_path.exists():
            self.upsert_task(
                TaskProfile(
                    "browser-baidu",
                    "test",
                    "打开浏览器访问 baidu.com",
                    "业务任务：调用脚本打开百度，并验证页面已就绪。",
                    True,
                    scripts=(default_script_id,),
                    steps=(),
                    scope="game",
                )
            )
        else:
            existing_script_ids = {s.id for s in self.scripts()}
            for task in self.tasks():
                if task.steps and not task.scripts:
                    script_id = f"{task.id}-script"
                    if script_id not in existing_script_ids:
                        self.upsert_script(
                            ScriptProfile(
                                script_id,
                                task.game_id,
                                f"{task.name} 动作集",
                                task.description,
                                task.enabled,
                                task.steps,
                                task.scope,
                            )
                        )
                        existing_script_ids.add(script_id)
                    self.upsert_task(
                        TaskProfile(
                            task.id,
                            task.game_id,
                            task.name,
                            task.description,
                            task.enabled,
                            scripts=(script_id,),
                            steps=task.steps,
                            scope=task.scope,
                        )
                    )

    def upsert_game(self, profile: GameProfile) -> GameProfile:
        existing = {item.id for item in self.games()}
        if not profile.id.strip():
            clean_name = re.sub(r"[^a-zA-Z0-9_-]+", "", profile.name.strip()).lower()
            prefix = f"game_{clean_name}" if clean_name else "game"
            normalized_id = _generate_sequential_id(prefix, existing)
        else:
            normalized_id = self._validate_id(profile.id, "Game")

        name = profile.name.strip()
        if not name:
            raise ValueError("Game name cannot be empty")
        launch_path = profile.launch_path.strip()
        process_name = Path(profile.process_name).name.lower() if profile.process_name.strip() else ""
        if not process_name and launch_path:
            process_name = Path(launch_path).name.lower()
        if process_name and not process_name.endswith(".exe"):
            process_name = f"{process_name}.exe"
        assets_dir = profile.assets_dir.strip() or f"games/{normalized_id}/assets"
        launch_cwd = profile.launch_cwd.strip()
        if not launch_cwd and launch_path and Path(launch_path).parent:
            launch_cwd = str(Path(launch_path).parent)

        wait_seconds = max(0, min(120, int(profile.launch_wait_seconds)))
        reference_resolution = _normalize_size(profile.reference_resolution, "参考分辨率")
        window_size = _normalize_size(profile.window_size, "锁定窗口大小")
        ocr_lang = (profile.ocr_lang or "").strip().lower()
        if ocr_lang:
            from gamesight.vision.ocr import normalize_lang

            ocr_lang = normalize_lang(ocr_lang)
            ocr_lang = "" if ocr_lang == "auto" else ocr_lang
        normalized = GameProfile(
            normalized_id,
            name,
            process_name,
            assets_dir,
            launch_path,
            profile.launch_args.strip(),
            launch_cwd,
            wait_seconds,
            reference_resolution,
            window_size,
            ocr_lang,
            bool(profile.virtual_display),
            (profile.launch_script or "").strip(),
            Path((profile.launcher_process or "").strip()).name.lower(),
            (profile.stamina_sync_script or "").strip(),
            (profile.stamina_exit_script or "").strip(),
            bool(profile.remote_only),
            profile.added_by,
        )
        if not self._legacy_mode:
            write_json(
                self.paths.game_dir(normalized.id) / "game.json",
                {
                    "schema_version": SCHEMA_VERSION,
                    "id": normalized.id,
                    "name": normalized.name,
                    "process_name": normalized.process_name,
                    "reference_resolution": normalized.reference_resolution,
                    "ocr_lang": normalized.ocr_lang,
                    "launch_script": normalized.launch_script,
                    "launcher_process": normalized.launcher_process,
                    "stamina_sync_script": normalized.stamina_sync_script,
                    "stamina_exit_script": normalized.stamina_exit_script,
                    **({"remote_only": True} if normalized.remote_only else {}),
                    "archived": False,
                },
            )
            self._save_installation(normalized)
            return GameProfile(
                normalized.id,
                normalized.name,
                normalized.process_name,
                str(self.paths.assets_dir(normalized.id) / "files"),
                normalized.launch_path,
                normalized.launch_args,
                normalized.launch_cwd,
                normalized.launch_wait_seconds,
                normalized.reference_resolution,
                normalized.window_size,
                normalized.ocr_lang,
                normalized.virtual_display,
                normalized.launch_script,
                normalized.launcher_process,
                normalized.stamina_sync_script,
                normalized.stamina_exit_script,
                normalized.remote_only,
                normalized.added_by,
            )
        games = {item.id: item for item in self.games()}
        games[normalized.id] = normalized
        self._write(self.games_path, "games", [item.json() for item in games.values()])
        return normalized

    def delete_game(self, game_id: str) -> None:
        if not self._legacy_mode:
            game_path = self.paths.game_dir(game_id) / "game.json"
            item = read_json(game_path, {})
            if item:
                item["archived"] = True
                write_json(game_path, item)
            document = read_json(self.paths.installations_file, {})
            remaining = [item for item in document.get("installations", []) if item.get("game_id") != game_id]
            write_json(self.paths.installations_file, {"schema_version": SCHEMA_VERSION, "installations": remaining})
            return
        games = [item.json() for item in self.games() if item.id != game_id]
        self._write(self.games_path, "games", games)

    def upsert_script(self, profile: ScriptProfile) -> ScriptProfile:
        scope = profile.scope if profile.scope in {"global", "game"} else "game"
        game_id = ""
        if scope == "game":
            raw_gid = self._validate_id(profile.game_id, "Game")
            existing_games = {g.id.lower(): g.id for g in self.games()}
            if raw_gid.lower() not in existing_games:
                raise ValueError(f"Unknown game id: {raw_gid}")
            game_id = existing_games[raw_gid.lower()]

        existing = {item.id for item in self.scripts()}
        if not profile.id.strip():
            prefix = f"{game_id}_script" if game_id else "global_script"
            normalized_id = _generate_sequential_id(prefix, existing)
        else:
            normalized_id = self._validate_id(profile.id, "Script")

        name = profile.name.strip()
        if not name:
            raise ValueError("Script name cannot be empty")
        normalized = ScriptProfile(
            normalized_id,
            game_id,
            name,
            profile.description.strip(),
            profile.enabled,
            tuple(step.strip() for step in profile.steps if step.strip()),
            scope,
            normalize_params(profile.params),
            self._checked_finish(profile.finish_at, game_id),
        )
        if not self._legacy_mode:
            write_json(
                self._item_path("scripts", normalized.id, normalized.game_id, normalized.scope),
                {"schema_version": SCHEMA_VERSION, **normalized.json()},
            )
            return normalized
        scripts = {item.id: item for item in self.scripts()}
        scripts[normalized.id] = normalized
        self._write(self.scripts_path, "scripts", [item.json() for item in scripts.values()])
        return normalized

    def _checked_finish(self, screen: str, game_id: str) -> str:
        """「跑完回到」只能选走得到的画面。"""
        screen = (screen or "").strip()
        if not screen:
            return ""
        from gamesight.core.screen_nav import destinations
        from gamesight.vision.screens import load_rules

        choices = destinations(load_rules(self.paths.workspace_dir, game_id)) if game_id else []
        if screen not in {rule.id for rule in choices}:
            names = "、".join(f"{rule.id}（{rule.name}）" for rule in choices)
            raise ValueError(f"「跑完回到」没有画面 {screen}，可选：{names or '这个游戏还没有画面规则'}")
        return screen

    def delete_script(self, script_id: str) -> None:
        if not self._legacy_mode:
            references = []
            for task in self.tasks():
                for item in task.scripts:
                    reference = item if isinstance(item, str) else item.get("script_id", "")
                    if reference == script_id:
                        references.append(task.name)
            if references:
                raise ValueError(f"脚本仍被任务引用：{', '.join(references)}")
            target = next((path for path in self.paths.workspace_dir.rglob(f"scripts/{safe_id(script_id, 'script')}.json")), None)
            if target:
                archive = self.paths.workspace_dir / ".archive" / "scripts" / target.name
                archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(archive))
            return
        scripts = [item.json() for item in self.scripts() if item.id != script_id]
        self._write(self.scripts_path, "scripts", scripts)

    def upsert_task(self, profile: TaskProfile) -> TaskProfile:
        scope = profile.scope if profile.scope in {"global", "game"} else "game"
        game_id = ""
        if scope == "game":
            raw_gid = self._validate_id(profile.game_id, "Game")
            existing_games = {g.id.lower(): g.id for g in self.games()}
            if raw_gid.lower() not in existing_games:
                raise ValueError(f"Unknown game id: {raw_gid}")
            game_id = existing_games[raw_gid.lower()]

        existing = {item.id for item in self.tasks()}
        if not profile.id.strip():
            prefix = f"{game_id}_task" if game_id else "global_task"
            normalized_id = _generate_sequential_id(prefix, existing)
        else:
            normalized_id = self._validate_id(profile.id, "Task")

        name = profile.name.strip()
        if not name:
            raise ValueError("Task name cannot be empty")

        scripts_list: list[Any] = []
        for s in profile.scripts:
            if isinstance(s, str) and s.strip():
                scripts_list.append(s.strip())
            elif isinstance(s, dict) and s.get("script_id"):
                scripts_list.append({"script_id": str(s["script_id"]).strip(), "enabled": bool(s.get("enabled", True))})

        if not self._legacy_mode:
            known_scripts = {script.id for script in self.scripts()}
            missing = [
                item if isinstance(item, str) else item.get("script_id", "")
                for item in scripts_list
                if (item if isinstance(item, str) else item.get("script_id", "")) not in known_scripts
            ]
            if missing:
                raise ValueError(f"Unknown script id: {', '.join(missing)}")

        recover = normalize_recover(profile.recover)
        if recover.get("enabled") and scope == "global":
            raise ValueError("通用任务不绑定游戏，不能自动恢复")
        if recover.get("enter") and recover["enter"] not in {script.id for script in self.scripts()}:
            raise ValueError(f"recover 的 enter 指向了不存在的脚本: {recover['enter']}")

        normalized = TaskProfile(
            normalized_id,
            game_id,
            name,
            profile.description.strip(),
            profile.enabled,
            tuple(scripts_list),
            tuple(step.strip() for step in profile.steps if step.strip()),
            scope,
            self._checked_finish(profile.finish_at, game_id),
            recover,
        )
        if not self._legacy_mode:
            write_json(
                self._item_path("tasks", normalized.id, normalized.game_id, normalized.scope),
                {"schema_version": SCHEMA_VERSION, **normalized.json()},
            )
            return normalized
        tasks = {item.id: item for item in self.tasks()}
        tasks[normalized.id] = normalized
        self._write(self.tasks_path, "tasks", [item.json() for item in tasks.values()])
        return normalized

    def delete_task(self, task_id: str) -> None:
        if not self._legacy_mode:
            target = next((path for path in self.paths.workspace_dir.rglob(f"tasks/{safe_id(task_id, 'task')}.json")), None)
            if target:
                archive = self.paths.workspace_dir / ".archive" / "tasks" / target.name
                archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(archive))
            return
        tasks = [item.json() for item in self.tasks() if item.id != task_id]
        self._write(self.tasks_path, "tasks", tasks)

    @staticmethod
    def _validate_id(value: str, kind: str) -> str:
        raw = (value or "").strip().lower()
        if not raw:
            return ""
        clean = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-")
        if not clean:
            return ""
        if not clean[0].isalnum():
            clean = f"id_{clean}"
        return clean


profile_registry = ProfileRegistry()
