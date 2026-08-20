"""Local, user-editable game, script, and task profiles for the WebUI."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path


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

    def json(self) -> dict[str, object]:
        return asdict(self)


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

    def json(self) -> dict[str, object]:
        return {**asdict(self), "steps": list(self.steps)}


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

    def json(self) -> dict[str, object]:
        return {
            **asdict(self),
            "scripts": list(self.scripts),
            "steps": list(self.steps),
        }


class ProfileRegistry:
    """Persists personal profiles separately from portable game adapters."""

    def __init__(
        self,
        games_path: Path = Path("profiles/local.games.json"),
        tasks_path: Path = Path("profiles/local.tasks.json"),
        scripts_path: Path = Path("profiles/local.scripts.json"),
    ) -> None:
        self.games_path = games_path
        self.tasks_path = tasks_path
        self.scripts_path = scripts_path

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
        return [GameProfile(**item) for item in self._read(self.games_path, "games")]

    def scripts(self) -> list[ScriptProfile]:
        return [
            ScriptProfile(
                **{
                    **item,
                    "scope": item.get("scope", "game"),
                    "steps": tuple(item.get("steps", [])),
                }
            )
            for item in self._read(self.scripts_path, "scripts")
        ]

    def tasks(self) -> list[TaskProfile]:
        raw_tasks = self._read(self.tasks_path, "tasks")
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
                    enabled=item.get("enabled", True),
                    scripts=scripts,
                    steps=steps,
                    scope=item.get("scope", "game"),
                )
            )
        return result

    def ensure_defaults(self) -> None:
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
        normalized = GameProfile(
            normalized_id,
            name,
            process_name,
            assets_dir,
            launch_path,
            profile.launch_args.strip(),
            launch_cwd,
            wait_seconds,
        )
        games = {item.id: item for item in self.games()}
        games[normalized.id] = normalized
        self._write(self.games_path, "games", [item.json() for item in games.values()])
        return normalized

    def delete_game(self, game_id: str) -> None:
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
        )
        scripts = {item.id: item for item in self.scripts()}
        scripts[normalized.id] = normalized
        self._write(self.scripts_path, "scripts", [item.json() for item in scripts.values()])
        return normalized

    def delete_script(self, script_id: str) -> None:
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

        normalized = TaskProfile(
            normalized_id,
            game_id,
            name,
            profile.description.strip(),
            profile.enabled,
            tuple(scripts_list),
            tuple(step.strip() for step in profile.steps if step.strip()),
            scope,
        )
        tasks = {item.id: item for item in self.tasks()}
        tasks[normalized.id] = normalized
        self._write(self.tasks_path, "tasks", [item.json() for item in tasks.values()])
        return normalized

    def delete_task(self, task_id: str) -> None:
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
