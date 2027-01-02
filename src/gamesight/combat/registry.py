"""战斗配队与战斗轴档案的持久化注册表（workspace/games/<game_id>/combat/*.json）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from gamesight.combat.adapters import EndfieldCombatAdapter, WutheringCombatAdapter, adapter_for_game
from gamesight.combat.models import CombatProfile
from gamesight.storage import AppPaths, app_paths, read_json, safe_id, write_json

_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class CombatProfileRegistry:
    """管理每个游戏目录下的配队与战斗轴档案。"""

    def __init__(self, *, paths: AppPaths | None = None) -> None:
        self.paths = paths or app_paths

    def _combat_dir(self, game_id: str) -> Path:
        return self.paths.game_dir(game_id) / "combat"

    def _validate_id(self, value: str, label: str = "CombatProfile") -> str:
        text = value.strip()
        if not text:
            raise ValueError(f"{label} id is required")
        if not _IDENTIFIER.match(text):
            raise ValueError(f"{label} id must use lowercase letters, digits, '-' or '_'")
        return text

    def list_profiles(self, game_id: str) -> list[CombatProfile]:
        clean_gid = safe_id(game_id, "")
        if not clean_gid:
            return []
        folder = self._combat_dir(clean_gid)
        if not folder.is_dir():
            return []
        profiles: list[CombatProfile] = []
        for path in sorted(folder.glob("*.json")):
            data = read_json(path, {})
            if not isinstance(data, dict) or not data.get("id"):
                continue
            data.setdefault("game_id", clean_gid)
            profiles.append(CombatProfile.from_dict(data))
        return profiles

    def get(self, game_id: str, profile_id: str) -> CombatProfile | None:
        clean_id = safe_id(profile_id, "")
        if not clean_id:
            return None
        path = self._combat_dir(game_id) / f"{clean_id}.json"
        if not path.is_file():
            for p in self.list_profiles(game_id):
                if p.id == profile_id.strip():
                    return p
            return None
        data = read_json(path, {})
        if not isinstance(data, dict) or not data.get("id"):
            return None
        data.setdefault("game_id", game_id)
        return CombatProfile.from_dict(data)

    def upsert(self, profile: CombatProfile) -> CombatProfile:
        clean_gid = safe_id(profile.game_id, "")
        if not clean_gid:
            raise ValueError("game_id is required")
        clean_id = self._validate_id(profile.id, "CombatProfile")
        normalized = CombatProfile(
            id=clean_id,
            game_id=clean_gid,
            name=profile.name.strip() or clean_id,
            description=profile.description.strip(),
            enabled=bool(profile.enabled),
            adapter=profile.adapter.strip().lower() or "generic",
            tempo=max(0.4, min(3.0, float(profile.tempo))),
            auto_identify_squad=bool(profile.auto_identify_squad),
            squad_scan_region=profile.squad_scan_region.strip(),
            squad=list(profile.squad),
            opener_steps=list(profile.opener_steps),
            loop_steps=list(profile.loop_steps),
            indicators=list(profile.indicators),
            triggers=list(profile.triggers),
            completion=profile.completion,
        )
        target = self._combat_dir(clean_gid) / f"{clean_id}.json"
        write_json(target, normalized.json())
        return normalized

    def delete(self, game_id: str, profile_id: str) -> bool:
        clean_id = safe_id(profile_id, "")
        if not clean_id:
            return False
        target = self._combat_dir(game_id) / f"{clean_id}.json"
        if not target.is_file():
            return False
        target.unlink()
        return True

    def ensure_default(self, game_id: str, name: str = "") -> None:
        """第一次打开时，给认得的游戏放一份能直接改的档案；已经有档案就不动。"""
        adapter = adapter_for_game(game_id, name)
        if isinstance(adapter, EndfieldCombatAdapter):
            self.ensure_endfield_default(game_id)
        elif isinstance(adapter, WutheringCombatAdapter) and not self.list_profiles(game_id):
            self.upsert(adapter.build_default_profile(game_id))

    def ensure_endfield_default(self, game_id: str = "game_02") -> CombatProfile | None:
        """若存在终末地工作区目录但尚未建立任何战斗档案，则生成标准默认档案及祀诀洛洁配队轴。"""
        game_dir = self.paths.game_dir(game_id)
        if not (game_dir / "game.json").is_file():
            return None
        adapter = EndfieldCombatAdapter()
        existing = self.list_profiles(game_id)
        if not existing:
            default_profile = self.upsert(adapter.build_default_profile(game_id=game_id))
            self.upsert(adapter.build_sijueluojie_profile(game_id=game_id))
            return default_profile
        return existing[0]

    def ensure_sijueluojie_preset(self, game_id: str = "game_02") -> CombatProfile | None:
        """补充或获取终末地「祀诀洛洁」预设档案。"""
        game_dir = self.paths.game_dir(game_id)
        if not (game_dir / "game.json").is_file():
            return None
        existing = self.get(game_id, "endfield_sijueluojie")
        if existing is not None:
            return existing
        return self.upsert(EndfieldCombatAdapter().build_sijueluojie_profile(game_id=game_id))
