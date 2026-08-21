"""Local persistence for global HUD appearance."""

import json
from dataclasses import asdict
from pathlib import Path

from gamesight.core.overlay import HudStyle
from gamesight.storage import app_paths


class HudSettingsRegistry:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or app_paths.config_dir / "hud.json"

    def load(self) -> HudStyle:
        if not self.path.exists():
            return HudStyle()
        return HudStyle(**json.loads(self.path.read_text(encoding="utf-8"))).normalized()

    def save(self, style: HudStyle) -> HudStyle:
        normalized = style.normalized()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(asdict(normalized), indent=2) + "\n", encoding="utf-8")
        return normalized
