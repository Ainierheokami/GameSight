import json

from gamesight import mcp_server
from gamesight.profiles import ProfileRegistry
from gamesight.storage import AppPaths, write_json


def _registry(tmp_path):
    workspace = tmp_path / "workspace"
    script_dir = workspace / "games" / "demo" / "scripts"
    script_dir.mkdir(parents=True)
    (workspace / "games" / "demo" / "game.json").write_text(
        json.dumps({"schema_version": 2, "id": "demo", "name": "Demo", "process_name": "demo.exe"}),
        encoding="utf-8",
    )
    write_json(
        script_dir / "demo_script.json",
        {
            "schema_version": 2,
            "id": "demo_script",
            "game_id": "demo",
            "name": "Demo Script",
            "description": "",
            "enabled": True,
            "steps": ["sleep(seconds=0.1)"],
            "scope": "game",
        },
    )
    return ProfileRegistry(paths=AppPaths.for_project(tmp_path, workspace))


def test_update_script_creates_revision_and_rollback_point(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)

    before = mcp_server.inspect_script("demo_script")
    updated = mcp_server.update_script(
        "demo_script",
        ["sleep(seconds=0.2)"],
        expected_revision=before["revision"],
    )

    assert updated["updated"] is True
    assert updated["script"]["steps"] == ["sleep(seconds=0.2)"]
    restored = mcp_server.rollback_script("demo_script", updated["backup_id"])
    assert restored["restored"] is True
    assert restored["script"]["steps"] == ["sleep(seconds=0.1)"]


def test_validate_script_rejects_unknown_step(monkeypatch, tmp_path) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(mcp_server, "profile_registry", registry)

    result = mcp_server.validate_script(steps=["unknown_step()"], game_id="demo")

    assert result["valid"] is False
    assert "Unsupported step kind" in result["errors"][0]["message"]
