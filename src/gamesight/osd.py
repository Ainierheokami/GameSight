"""Opt-in OSD target registry; never discovers or enables processes implicitly."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from gamesight.storage import app_paths


BACKENDS = ("d3d11", "d3d12", "opengl", "vulkan")


@dataclass(frozen=True, slots=True)
class OsdTarget:
    process_name: str
    backend: str
    enabled: bool = False
    label: str = ""

    def json(self) -> dict[str, object]:
        return asdict(self)


class OsdRegistry:
    """Small local whitelist persisted separately from committed profiles."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or app_paths.config_dir / "osd.json"

    def list(self) -> list[OsdTarget]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return [OsdTarget(**item) for item in raw.get("targets", [])]

    def upsert(self, target: OsdTarget) -> OsdTarget:
        if target.backend not in BACKENDS:
            raise ValueError(f"Unsupported OSD backend: {target.backend}")
        process_name = Path(target.process_name).name.lower()
        if not process_name.endswith(".exe"):
            raise ValueError("Process name must be an .exe filename, for example msedge.exe")
        normalized = OsdTarget(process_name, target.backend, target.enabled, target.label.strip())
        targets = {item.process_name.lower(): item for item in self.list()}
        targets[normalized.process_name] = normalized
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"targets": [item.json() for item in targets.values()]}, indent=2) + "\n", encoding="utf-8")
        return normalized
