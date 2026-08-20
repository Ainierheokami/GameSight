"""Local, user-editable game and task profiles for the WebUI."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path


_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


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
class TaskProfile:
    id: str
    game_id: str
    name: str
    description: str = ""
    enabled: bool = True
    steps: tuple[str, ...] = ()
    scope: str = "game"

    def json(self) -> dict[str, object]:
        return {**asdict(self), "steps": list(self.steps)}


class ProfileRegistry:
    """Persists personal profiles separately from portable game adapters."""

    def __init__(self, games_path: Path = Path("profiles/local.games.json"), tasks_path: Path = Path("profiles/local.tasks.json")) -> None:
        self.games_path = games_path
        self.tasks_path = tasks_path

    @staticmethod
    def _read(path: Path, key: str) -> list[dict[str, object]]:
        if not path.exists():
            return []
        return json.loads(path.read_text(encoding="utf-8")).get(key, [])

    @staticmethod
    def _write(path: Path, key: str, items: list[dict[str, object]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({key: items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def games(self) -> list[GameProfile]:
        return [GameProfile(**item) for item in self._read(self.games_path, "games")]

    def tasks(self) -> list[TaskProfile]:
        return [TaskProfile(**{**item, "scope": item.get("scope", "game"), "steps": tuple(item.get("steps", []))}) for item in self._read(self.tasks_path, "tasks")]

    def ensure_defaults(self) -> None:
        if not self.games_path.exists():
            self.upsert_game(GameProfile("test", "test", "msedge.exe", "games/test/assets"))
        if not self.tasks_path.exists():
            self.upsert_task(TaskProfile(
                "browser-baidu",
                "test",
                "打开浏览器访问 baidu.com",
                "前台浏览器中打开 baidu.com，并通过捕获画面确认页面已加载。",
                True,
                ("foreground_window", "press_chord(Ctrl+L)", "type_text(https://www.baidu.com)", "press_scan_codes(Enter)", "capture_and_verify"),
            ))

    def upsert_game(self, profile: GameProfile) -> GameProfile:
        normalized_id = self._validate_id(profile.id, "Game")
        name = profile.name.strip()
        if not name:
            raise ValueError("Game name cannot be empty")
        process_name = Path(profile.process_name).name.lower() if profile.process_name.strip() else ""
        if process_name and not process_name.endswith(".exe"):
            raise ValueError("Process name must be an .exe filename")
        wait_seconds = max(0, min(120, int(profile.launch_wait_seconds)))
        normalized = GameProfile(normalized_id, name, process_name, profile.assets_dir.strip(), profile.launch_path.strip(), profile.launch_args.strip(), profile.launch_cwd.strip(), wait_seconds)
        games = {item.id: item for item in self.games()}
        games[normalized.id] = normalized
        self._write(self.games_path, "games", [item.json() for item in games.values()])
        return normalized

    def upsert_task(self, profile: TaskProfile) -> TaskProfile:
        normalized_id = self._validate_id(profile.id, "Task")
        scope = profile.scope if profile.scope in {"global", "game"} else "game"
        game_id = "" if scope == "global" else self._validate_id(profile.game_id, "Game")
        name = profile.name.strip()
        if not name:
            raise ValueError("Task name cannot be empty")
        if scope == "game" and game_id not in {game.id for game in self.games()}:
            raise ValueError(f"Unknown game id: {game_id}")
        normalized = TaskProfile(normalized_id, "" if scope == "global" else game_id, name, profile.description.strip(), profile.enabled, tuple(step.strip() for step in profile.steps if step.strip()), scope)
        tasks = {item.id: item for item in self.tasks()}
        tasks[normalized.id] = normalized
        self._write(self.tasks_path, "tasks", [item.json() for item in tasks.values()])
        return normalized

    @staticmethod
    def _validate_id(value: str, kind: str) -> str:
        normalized = value.strip().lower()
        if not _IDENTIFIER.fullmatch(normalized):
            raise ValueError(f"{kind} id must use lowercase letters, numbers, hyphens, or underscores")
        return normalized
