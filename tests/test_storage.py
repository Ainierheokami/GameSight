import json
from pathlib import Path

import pytest

from gamesight.profiles import GameProfile, ProfileRegistry, ScriptProfile, TaskProfile
from gamesight.storage import AppPaths, migrate_legacy_layout


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def test_legacy_migration_is_portable_and_non_destructive(tmp_path) -> None:
    paths = AppPaths.for_project(tmp_path, tmp_path / "automation-repo")
    asset = tmp_path / "games" / "StarRail" / "assets" / "menu.png"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"png")
    _write(
        tmp_path / "profiles" / "local.games.json",
        {"games": [{"id": "starrail", "name": "星铁", "process_name": "starrail.exe", "assets_dir": "games/StarRail/assets", "launch_path": "D:/Games/StarRail.exe"}]},
    )
    _write(
        tmp_path / "profiles" / "local.scripts.json",
        {"scripts": [{"id": "daily", "game_id": "starrail", "name": "每日", "steps": ['find_template(path="games/StarRail/assets/menu.png")'], "scope": "game"}]},
    )
    _write(tmp_path / "profiles" / "local.tasks.json", {"tasks": []})

    report = migrate_legacy_layout(paths)

    assert report["legacy_data_preserved"] is True
    assert asset.exists()
    assert (paths.workspace_dir / "games" / "starrail" / "assets" / "files" / "menu.png").exists()
    migrated_script = json.loads((paths.workspace_dir / "games" / "starrail" / "scripts" / "daily.json").read_text(encoding="utf-8"))
    assert migrated_script["steps"] == ['find_template(path="asset://menu")']
    installation = json.loads(paths.installations_file.read_text(encoding="utf-8"))["installations"][0]
    assert installation["launch_path"] == "D:/Games/StarRail.exe"
    assert (paths.var_dir / "backups" / "storage-v1" / "profiles" / "local.games.json").exists()


def test_workspace_registry_splits_machine_and_automation_data(tmp_path) -> None:
    paths = AppPaths.for_project(tmp_path, tmp_path / "automation-repo")
    registry = ProfileRegistry(paths=paths)
    game = registry.upsert_game(GameProfile("starrail", "星铁", "starrail.exe", launch_path="D:/Games/StarRail.exe"))
    registry.upsert_script(ScriptProfile("daily", game.id, "每日", steps=("foreground_window",)))
    registry.upsert_task(TaskProfile("routine", game.id, "日常", scripts=("daily",)))

    game_document = json.loads((paths.workspace_dir / "games" / "starrail" / "game.json").read_text(encoding="utf-8"))
    installation_document = json.loads(paths.installations_file.read_text(encoding="utf-8"))
    assert "launch_path" not in game_document
    assert installation_document["installations"][0]["launch_path"] == "D:/Games/StarRail.exe"
    assert (paths.workspace_dir / "games" / "starrail" / "scripts" / "daily.json").exists()
    assert (paths.workspace_dir / "games" / "starrail" / "tasks" / "routine.json").exists()


def test_referenced_script_cannot_be_deleted(tmp_path) -> None:
    paths = AppPaths.for_project(tmp_path)
    registry = ProfileRegistry(paths=paths)
    registry.upsert_game(GameProfile("demo", "Demo"))
    registry.upsert_script(ScriptProfile("login", "demo", "登录"))
    registry.upsert_task(TaskProfile("daily", "demo", "每日", scripts=("login",)))

    with pytest.raises(ValueError, match="仍被任务引用"):
        registry.delete_script("login")

    assert (paths.workspace_dir / "games" / "demo" / "scripts" / "login.json").exists()
