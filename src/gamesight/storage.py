"""Portable application paths, workspace assets, and legacy data migration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any


SCHEMA_VERSION = 2
ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
ASSET_CATEGORIES = {"ui", "character", "hud"}
ASSET_CATEGORY_SUBDIRS = {
    "ui": "files",
    "character": "files/characters",
    "hud": "files/hud",
}
CHARACTER_ROLES = {"", "main_dps", "sub_dps", "breaker", "support"}
CHARACTER_VARIANTS = {"", "avatar", "portrait", "skill", "ultimate", "nameplate"}
_SAFE_ID = re.compile(r"[^a-z0-9_-]+")


def normalize_asset_category(category: str | None, relative_file: str = "") -> str:
    """规范化素材分类，优先采用显式字段，其次根据子目录推断。"""
    clean = (category or "").strip().lower()
    if clean in ASSET_CATEGORIES:
        return clean
    rel = relative_file.replace("\\", "/").lower()
    if rel.startswith("files/characters/"):
        return "character"
    if rel.startswith("files/hud/"):
        return "hud"
    return "ui"


def _enrich_asset_record(item: dict[str, Any]) -> dict[str, Any]:
    """补齐素材记录默认分类及人物元数据视图字段。"""
    record = dict(item)
    rel = str(record.get("file", "")).replace("\\", "/")
    record["file"] = rel
    record["category"] = normalize_asset_category(record.get("category"), rel)
    if record.get("character_id"):
        record["character_id"] = str(record["character_id"]).strip()
    if record.get("character_name"):
        record["character_name"] = str(record["character_name"]).strip()
    if record.get("role"):
        record["role"] = str(record["role"]).strip().lower()
    if record.get("variant"):
        record["variant"] = str(record["variant"]).strip().lower()
    return record


def safe_id(value: str, fallback: str = "item") -> str:
    normalized = _SAFE_ID.sub("-", value.strip().lower()).strip("-")
    return normalized or fallback


def is_network_path(value: str) -> bool:
    """``\\\\server\\share``：光是检查它存不存在，Windows 就会带着登录凭据去连那台机器。"""

    return value.strip().replace("/", "\\").startswith("\\\\")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())  # 死机或断电时，没落盘的文件重启后会变成空的
    temporary.replace(path)


@dataclass(frozen=True, slots=True)
class AppPaths:
    """All mutable paths are portable and anchored outside the source package."""

    project_root: Path
    config_dir: Path
    workspace_dir: Path
    var_dir: Path

    @classmethod
    def discover(cls, project_root: Path | None = None) -> "AppPaths":
        root = (project_root or Path(__file__).resolve().parents[2]).resolve()
        config_dir = root / "config" / "local"
        configured_workspace = os.environ.get("GAMESIGHT_WORKSPACE", "").strip()
        if not configured_workspace:
            app_config = read_json(config_dir / "app.json", {})
            configured_workspace = str(app_config.get("workspace_path", "")).strip()
        workspace = Path(configured_workspace) if configured_workspace else root / "workspace"
        if not workspace.is_absolute():
            workspace = root / workspace
        configured_var = os.environ.get("GAMESIGHT_VAR_DIR", "").strip()
        var_dir = Path(configured_var) if configured_var else root / "var"
        if not var_dir.is_absolute():
            var_dir = root / var_dir
        return cls(root, config_dir, workspace.resolve(), var_dir.resolve())

    @classmethod
    def for_project(cls, root: Path, workspace: Path | None = None) -> "AppPaths":
        root = root.resolve()
        return cls(root, root / "config" / "local", (workspace or root / "workspace").resolve(), root / "var")

    @property
    def installations_file(self) -> Path:
        return self.config_dir / "installations.json"

    @property
    def migration_file(self) -> Path:
        return self.config_dir / "storage.json"

    def game_dir(self, game_id: str) -> Path:
        return self.workspace_dir / "games" / safe_id(game_id, "game")

    def assets_dir(self, game_id: str) -> Path:
        return self.game_dir(game_id) / "assets"

    def content_dir(self, kind: str, game_id: str = "", scope: str = "game") -> Path:
        if scope == "global":
            return self.workspace_dir / "global" / kind
        return self.game_dir(game_id) / kind


def _legacy_asset_reference(step: str, assets_dir: str) -> str:
    if "path=" not in step:
        return step
    legacy_root = Path(assets_dir).as_posix().rstrip("/")

    def replace(match: re.Match[str]) -> str:
        raw = match.group(2).replace("\\", "/")
        relative = raw
        if legacy_root and raw.lower().startswith(legacy_root.lower() + "/"):
            relative = raw[len(legacy_root) + 1 :]
        elif "/assets/" in raw.lower():
            relative = re.split(r"/assets/", raw, maxsplit=1, flags=re.IGNORECASE)[-1]
        if Path(relative).name != relative:
            relative = Path(relative).name
        return f'path="asset://{Path(relative).stem}"'

    return re.sub(r"path=([\"'])(.*?)(?:\1)", replace, step)


def _copy_legacy_assets(source: Path, destination: Path) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    if not source.is_dir():
        return records
    files_dir = destination / "files"
    used: set[str] = set()
    for source_file in sorted(source.rglob("*")):
        if not source_file.is_file():
            continue
        asset_id = safe_id(source_file.stem, "asset")
        base_id = asset_id
        counter = 2
        while asset_id in used:
            asset_id = f"{base_id}-{counter}"
            counter += 1
        used.add(asset_id)
        target = files_dir / f"{asset_id}{source_file.suffix.lower()}"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            shutil.copy2(source_file, target)
        records.append({"id": asset_id, "name": source_file.stem, "file": target.relative_to(destination).as_posix()})
    if records:
        write_json(destination / "index.json", {"schema_version": SCHEMA_VERSION, "assets": records})
    return records


def asset_records(paths: AppPaths, game_id: str, *, category: str = "") -> list[dict[str, Any]]:
    root = paths.assets_dir(game_id)
    document = read_json(root / "index.json", {"schema_version": SCHEMA_VERSION, "assets": []})
    raw_records = [dict(item) for item in document.get("assets", []) if item.get("id") and item.get("file")]
    known_files = {str(item["file"]).replace("\\", "/") for item in raw_records}
    used_ids = {str(item["id"]) for item in raw_records}
    changed = False
    for file in sorted((root / "files").rglob("*")) if (root / "files").is_dir() else ():
        if not file.is_file() or file.suffix.lower() not in ASSET_SUFFIXES:
            continue
        relative = file.relative_to(root).as_posix()
        if relative in known_files:
            continue
        asset_id = safe_id(file.stem, "asset")
        base_id = asset_id
        counter = 2
        while asset_id in used_ids:
            asset_id = f"{base_id}-{counter}"
            counter += 1
        raw_records.append(
            {
                "id": asset_id,
                "name": file.stem,
                "file": relative,
                "category": normalize_asset_category("", relative),
            }
        )
        known_files.add(relative)
        used_ids.add(asset_id)
        changed = True
    valid = [item for item in raw_records if (root / str(item["file"])).is_file()]
    if changed or len(valid) != len(raw_records):
        write_json(root / "index.json", {"schema_version": SCHEMA_VERSION, "assets": valid})
    enriched = [_enrich_asset_record(item) for item in valid]
    clean_cat = category.strip().lower()
    if clean_cat in ASSET_CATEGORIES:
        return [item for item in enriched if item.get("category") == clean_cat]
    return enriched


def resolve_asset_reference(paths: AppPaths, game_id: str, reference: str) -> Path | None:
    if not reference.startswith("asset://"):
        candidate = Path(reference)
        return candidate.resolve() if candidate.is_file() else None
    asset_id = reference.removeprefix("asset://").strip()
    record = next((item for item in asset_records(paths, game_id) if item["id"] == asset_id), None)
    if not record:
        return None
    root = paths.assets_dir(game_id).resolve()
    candidate = (root / record["file"]).resolve()
    return candidate if root in candidate.parents and candidate.is_file() else None


def register_asset(
    paths: AppPaths,
    game_id: str,
    filename: str,
    contents: bytes,
    *,
    source_size: tuple[int, int] | None = None,
    source_rect: tuple[int, int, int, int] | None = None,
    overwrite: bool = False,
    category: str = "ui",
    character_id: str = "",
    character_name: str = "",
    role: str = "",
    variant: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Store an image asset; optionally remember the frame it was cut from and character metadata.

    ``source_size`` is the capture resolution (width, height) the crop was taken
    at and ``source_rect`` its (x, y, width, height) in that frame. The matcher
    uses them to rescale the template when the game later runs at another size.
    """
    root = paths.assets_dir(game_id)
    clean_category = normalize_asset_category(category)
    subdir = ASSET_CATEGORY_SUBDIRS[clean_category]
    suffix = Path(filename).suffix.lower() or ".png"
    asset_id = safe_id(Path(filename).stem, "asset")
    document = read_json(root / "index.json", {"schema_version": SCHEMA_VERSION, "assets": []})
    raw_records = [dict(item) for item in document.get("assets", []) if item.get("id") and item.get("file")]
    valid_records = [item for item in raw_records if (root / str(item["file"])).is_file()]
    used_ids = {str(item["id"]) for item in valid_records}
    base_id = asset_id
    replaced_index: int | None = None
    if overwrite and base_id in used_ids:
        for idx, item in enumerate(valid_records):
            if item.get("id") == base_id:
                old_file = root / str(item.get("file", ""))
                if old_file.is_file() and (old_file.suffix.lower() != suffix or str(item.get("file", "")).split("/")[0:2] != subdir.split("/")):
                    try:
                        old_file.unlink()
                    except OSError:
                        pass
                replaced_index = idx
                break
    else:
        counter = 2
        while asset_id in used_ids:
            asset_id = f"{base_id}-{counter}"
            counter += 1
    target = root / subdir / f"{asset_id}{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(contents)
    record: dict[str, Any] = {
        "id": asset_id,
        "name": Path(filename).stem or asset_id,
        "file": target.relative_to(root).as_posix(),
        "category": clean_category,
    }
    clean_char_id = safe_id(character_id, "") if character_id.strip() else ""
    if clean_char_id:
        record["character_id"] = clean_char_id
    if character_name.strip():
        record["character_name"] = character_name.strip()
        if not clean_char_id:
            record["character_id"] = safe_id(character_name, asset_id)
    clean_role = role.strip().lower()
    if clean_role in CHARACTER_ROLES and clean_role:
        record["role"] = clean_role
    clean_variant = variant.strip().lower()
    if clean_variant in CHARACTER_VARIANTS and clean_variant:
        record["variant"] = clean_variant
    if tags:
        clean_tags = [str(t).strip() for t in tags if str(t).strip()]
        if clean_tags:
            record["tags"] = clean_tags
    if source_size and source_size[0] > 0 and source_size[1] > 0:
        record["source_size"] = {"width": int(source_size[0]), "height": int(source_size[1])}
    if source_rect and source_rect[2] > 0 and source_rect[3] > 0:
        x, y, w, h = (int(value) for value in source_rect)
        record["source_rect"] = {"x": x, "y": y, "width": w, "height": h}
    if replaced_index is not None:
        valid_records[replaced_index] = record
    else:
        valid_records.append(record)
    write_json(root / "index.json", {"schema_version": SCHEMA_VERSION, "assets": valid_records})
    return _enrich_asset_record(record)


def update_asset_metadata(
    paths: AppPaths,
    game_id: str,
    asset_ref: str,
    *,
    category: str | None = None,
    name: str | None = None,
    character_id: str | None = None,
    character_name: str | None = None,
    role: str | None = None,
    variant: str | None = None,
    tags: list[str] | None = None,
    move_to_category_dir: bool = True,
) -> dict[str, Any]:
    """更新已有素材的分类/人物元数据，并按需把文件整理至对应子目录，同时保留 asset://id 不变。"""
    root = paths.assets_dir(game_id)
    ref = asset_ref.strip()
    clean_id = ref.removeprefix("asset://").strip()
    records = asset_records(paths, game_id)
    target_idx: int | None = None
    for idx, item in enumerate(records):
        if item.get("id") == clean_id or item.get("file") == ref:
            target_idx = idx
            break
    if target_idx is None:
        raise KeyError(f"未找到素材: {asset_ref}")

    item = dict(records[target_idx])
    current_rel = str(item["file"]).replace("\\", "/")
    new_cat = normalize_asset_category(category if category is not None else item.get("category"), current_rel)
    item["category"] = new_cat

    if name is not None and name.strip():
        item["name"] = name.strip()
    if character_id is not None:
        clean_cid = safe_id(character_id, "") if character_id.strip() else ""
        if clean_cid:
            item["character_id"] = clean_cid
        else:
            item.pop("character_id", None)
    if character_name is not None:
        clean_cname = character_name.strip()
        if clean_cname:
            item["character_name"] = clean_cname
            if not item.get("character_id"):
                item["character_id"] = safe_id(clean_cname, item["id"])
        else:
            item.pop("character_name", None)
    if role is not None:
        clean_role = role.strip().lower()
        if clean_role in CHARACTER_ROLES and clean_role:
            item["role"] = clean_role
        else:
            item.pop("role", None)
    if variant is not None:
        clean_variant = variant.strip().lower()
        if clean_variant in CHARACTER_VARIANTS and clean_variant:
            item["variant"] = clean_variant
        else:
            item.pop("variant", None)
    if tags is not None:
        clean_tags = [str(t).strip() for t in tags if str(t).strip()]
        if clean_tags:
            item["tags"] = clean_tags
        else:
            item.pop("tags", None)

    if move_to_category_dir:
        src_file = (root / current_rel).resolve()
        target_subdir = ASSET_CATEGORY_SUBDIRS[new_cat]
        desired_dir = (root / target_subdir).resolve()
        if src_file.is_file() and src_file.parent != desired_dir:
            desired_dir.mkdir(parents=True, exist_ok=True)
            dest = desired_dir / src_file.name
            counter = 2
            while dest.exists() and dest.resolve() != src_file:
                dest = desired_dir / f"{src_file.stem}-{counter}{src_file.suffix}"
                counter += 1
            if dest.resolve() != src_file:
                shutil.move(str(src_file), str(dest))
                item["file"] = dest.relative_to(root).as_posix()

    records[target_idx] = item
    write_json(root / "index.json", {"schema_version": SCHEMA_VERSION, "assets": records})
    return _enrich_asset_record(item)


def character_catalog(paths: AppPaths, game_id: str) -> list[dict[str, Any]]:
    """按 character_id 聚合游戏内已录入的人物识别素材，供配队配置和视觉识别使用。"""
    assets = asset_records(paths, game_id)
    grouped: dict[str, dict[str, Any]] = {}
    for item in assets:
        if item.get("category") != "character" and not item.get("character_id") and not item.get("character_name"):
            continue
        cid = str(item.get("character_id") or safe_id(str(item.get("character_name") or item["id"]), item["id"]))
        cname = str(item.get("character_name") or item.get("name") or cid)
        entry = grouped.setdefault(
            cid,
            {
                "character_id": cid,
                "character_name": cname,
                "role": str(item.get("role") or ""),
                "primary_asset_id": item["id"],
                "variants": [],
                "assets": [],
            },
        )
        if not entry["role"] and item.get("role"):
            entry["role"] = str(item["role"])
        variant = str(item.get("variant") or "avatar")
        if variant not in entry["variants"]:
            entry["variants"].append(variant)
        if variant == "avatar":
            entry["primary_asset_id"] = item["id"]
        entry["assets"].append(item)
    return sorted(grouped.values(), key=lambda row: (row["character_name"], row["character_id"]))


def parse_resolution(value: Any) -> tuple[int, int] | None:
    """Accept ``"1280x720"`` or ``{"width": 1280, "height": 720}``; anything else is None."""

    if isinstance(value, dict):
        try:
            width, height = int(value.get("width", 0)), int(value.get("height", 0))
        except (TypeError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        parts = re.split(r"\s*[x×*,]\s*", value.strip().lower(), maxsplit=1)
        try:
            width, height = int(parts[0]), int(parts[1])
        except (IndexError, ValueError):
            return None
    else:
        return None
    return (width, height) if 16 <= width <= 16_384 and 16 <= height <= 16_384 else None


_TEMPLATE_META_CACHE: dict[str, tuple[tuple[int, int], dict[str, dict[str, Any]], tuple[int, int] | None]] = {}


def template_metadata(path: Path) -> dict[str, Any]:
    """Resolution facts for a template file, read from the asset index it lives in.

    Returns ``source_size`` (where the crop was cut, if recorded),
    ``source_rect`` and the game's ``reference_resolution`` (the size the
    game's assets were made at, from ``game.json``). Files outside the
    workspace layout simply return an empty dict.
    """

    try:
        resolved = path.resolve()
    except OSError:
        return {}
    assets_root = None
    for parent in resolved.parents:
        if (parent / "index.json").is_file() and parent.name == "assets":
            assets_root = parent
            break
    if assets_root is None:
        return {}
    index = assets_root / "index.json"
    game_file = assets_root.parent / "game.json"
    try:
        signature = (
            index.stat().st_mtime_ns,
            game_file.stat().st_mtime_ns if game_file.is_file() else 0,
        )
    except OSError:
        return {}
    key = str(assets_root)
    cached = _TEMPLATE_META_CACHE.get(key)
    if cached is None or cached[0] != signature:
        document = read_json(index, {})
        by_file = {
            str(item.get("file", "")).replace("\\", "/"): item
            for item in document.get("assets", [])
            if isinstance(item, dict) and item.get("file")
        }
        reference = parse_resolution(read_json(game_file, {}).get("reference_resolution")) if game_file.is_file() else None
        cached = (signature, by_file, reference)
        _TEMPLATE_META_CACHE[key] = cached
    _signature, by_file, reference = cached
    try:
        relative = resolved.relative_to(assets_root).as_posix()
    except ValueError:
        relative = ""
    record = by_file.get(relative, {})
    meta: dict[str, Any] = {}
    source_size = parse_resolution(record.get("source_size"))
    if source_size:
        meta["source_size"] = source_size
    rect = record.get("source_rect")
    if isinstance(rect, dict):
        try:
            meta["source_rect"] = (int(rect["x"]), int(rect["y"]), int(rect["width"]), int(rect["height"]))
        except (KeyError, TypeError, ValueError):
            pass
    if reference:
        meta["reference_resolution"] = reference
    return meta


def archive_asset(paths: AppPaths, game_id: str, relative_path: str) -> bool:
    root = paths.assets_dir(game_id).resolve()
    candidate = (root / relative_path).resolve()
    if root not in candidate.parents or not candidate.is_file():
        return False
    archive = paths.workspace_dir / ".archive" / "assets" / safe_id(game_id, "game") / candidate.name
    archive.parent.mkdir(parents=True, exist_ok=True)
    counter = 2
    while archive.exists():
        archive = archive.with_name(f"{archive.stem}-{counter}{archive.suffix}")
        counter += 1
    shutil.move(str(candidate), str(archive))
    remaining = [item for item in asset_records(paths, game_id) if item["file"] != relative_path]
    write_json(root / "index.json", {"schema_version": SCHEMA_VERSION, "assets": remaining})
    return True


def migrate_legacy_layout(paths: AppPaths) -> dict[str, Any]:
    """Copy V1 project data into V2 without deleting or overwriting the source."""

    marker = read_json(paths.migration_file, {})
    if marker.get("schema_version") == SCHEMA_VERSION:
        return marker

    legacy_profiles = paths.project_root / "profiles"
    legacy_games = paths.project_root / "games"
    backup = paths.var_dir / "backups" / "storage-v1"
    backup.mkdir(parents=True, exist_ok=True)
    for name in ("local.games.json", "local.scripts.json", "local.tasks.json", "local.hud.json", "local.osd.json"):
        source = legacy_profiles / name
        target = backup / "profiles" / name
        if source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    games = read_json(legacy_profiles / "local.games.json", {}).get("games", [])
    installations: list[dict[str, Any]] = []
    game_assets: dict[str, str] = {}
    for game in games:
        game_id = safe_id(str(game.get("id", "")), "game")
        assets_dir = str(game.get("assets_dir", "") or f"games/{game_id}/assets")
        game_assets[game_id] = assets_dir
        write_json(
            paths.game_dir(game_id) / "game.json",
            {
                "schema_version": SCHEMA_VERSION,
                "id": game_id,
                "name": game.get("name", game_id),
                "process_name": game.get("process_name", ""),
                "archived": False,
            },
        )
        installations.append(
            {
                "game_id": game_id,
                "process_name": game.get("process_name", ""),
                "launch_path": game.get("launch_path", ""),
                "launch_args": game.get("launch_args", ""),
                "launch_cwd": game.get("launch_cwd", ""),
                "launch_wait_seconds": game.get("launch_wait_seconds", 8),
            }
        )
        source_assets = Path(assets_dir)
        if not source_assets.is_absolute():
            source_assets = paths.project_root / source_assets
        _copy_legacy_assets(source_assets.resolve(), paths.assets_dir(game_id))
    write_json(paths.installations_file, {"schema_version": SCHEMA_VERSION, "installations": installations})

    scripts = read_json(legacy_profiles / "local.scripts.json", {}).get("scripts", [])
    for item in scripts:
        scope = item.get("scope", "game")
        game_id = safe_id(str(item.get("game_id", "")), "game") if scope != "global" else ""
        migrated = {
            **item,
            "schema_version": SCHEMA_VERSION,
            "steps": [_legacy_asset_reference(step, game_assets.get(game_id, "")) for step in item.get("steps", [])],
        }
        write_json(paths.content_dir("scripts", game_id, scope) / f"{safe_id(str(item.get('id', 'script')), 'script')}.json", migrated)

    tasks = read_json(legacy_profiles / "local.tasks.json", {}).get("tasks", [])
    for item in tasks:
        scope = item.get("scope", "game")
        game_id = safe_id(str(item.get("game_id", "")), "game") if scope != "global" else ""
        write_json(
            paths.content_dir("tasks", game_id, scope) / f"{safe_id(str(item.get('id', 'task')), 'task')}.json",
            {**item, "schema_version": SCHEMA_VERSION},
        )

    for old_name, new_name in (("local.hud.json", "hud.json"), ("local.osd.json", "osd.json")):
        source = legacy_profiles / old_name
        target = paths.config_dir / new_name
        if source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    report = {
        "schema_version": SCHEMA_VERSION,
        "migrated_at": datetime.now(timezone.utc).isoformat(),
        "source": str(paths.project_root),
        "workspace": str(paths.workspace_dir),
        "backup": str(backup),
        "games": len(games),
        "scripts": len(scripts),
        "tasks": len(tasks),
        "legacy_data_preserved": True,
    }
    write_json(paths.migration_file, report)
    return report


app_paths = AppPaths.discover()
