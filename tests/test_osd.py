from pathlib import Path

import pytest

from gamesight.osd import OsdRegistry, OsdTarget


def test_osd_registry_only_persists_explicit_targets(tmp_path: Path) -> None:
    registry = OsdRegistry(tmp_path / "local.osd.json")
    target = registry.upsert(OsdTarget("MSEDGE.EXE", "d3d11", True, "Browser"))
    assert target.process_name == "msedge.exe"
    assert registry.list() == [target]


def test_osd_registry_rejects_unknown_backend(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        OsdRegistry(tmp_path / "local.osd.json").upsert(OsdTarget("game.exe", "metal"))
