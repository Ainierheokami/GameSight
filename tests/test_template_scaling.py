"""Templates keep matching after the game window changes resolution."""

from __future__ import annotations

import json

import cv2
import numpy as np
import pytest

from gamesight.profiles import GameProfile, ProfileRegistry
from gamesight.storage import AppPaths, register_asset, template_metadata
from gamesight.vision import template as template_module
from gamesight.vision.template import TemplateMatcher, predicted_scales


def _ui(width: int, height: int, scale: float) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """A fake game screen whose UI scales with the window height, button anchored bottom-right."""
    rng = np.random.default_rng(7)
    image = np.full((height, width, 3), (40, 30, 25), np.uint8)
    image = cv2.add(image, np.repeat(rng.integers(0, 30, (height, width, 1), dtype=np.uint8), 3, 2))
    bw, bh = int(180 * scale), int(56 * scale)
    x, y = width - int(260 * scale), height - int(120 * scale)
    cv2.rectangle(image, (x, y), (x + bw, y + bh), (60, 160, 230), -1)
    cv2.putText(image, "CHALLENGE", (x + int(14 * scale), y + int(38 * scale)), cv2.FONT_HERSHEY_SIMPLEX, 0.9 * scale, (255, 255, 255), max(1, int(2 * scale)))
    cv2.circle(image, (int(200 * scale), int(150 * scale)), int(40 * scale), (200, 80, 80), -1)
    return image, (x, y, bw, bh)


@pytest.fixture(autouse=True)
def _fresh_scale_cache():
    template_module._GOOD_SCALES.clear()
    template_module._SWEEPS.clear()
    yield


@pytest.fixture()
def paths(tmp_path):
    paths = AppPaths.for_project(tmp_path)
    ProfileRegistry(paths=paths).upsert_game(GameProfile("demo", "Demo"))
    return paths


def _register_crop(paths: AppPaths, *, with_source: bool):
    source, (x, y, w, h) = _ui(1280, 720, 1.0)
    ok, encoded = cv2.imencode(".png", source[y : y + h, x : x + w])
    assert ok
    record = register_asset(
        paths,
        "demo",
        "button.png",
        encoded.tobytes(),
        source_size=(1280, 720) if with_source else None,
        source_rect=(x, y, w, h) if with_source else None,
    )
    return paths.assets_dir("demo") / record["file"]


def test_crop_records_where_it_was_cut(paths) -> None:
    path = _register_crop(paths, with_source=True)

    meta = template_metadata(path)

    assert meta["source_size"] == (1280, 720)
    assert meta["source_rect"][2:] == (180, 56)


def test_bigger_window_uses_predicted_scale(paths) -> None:
    path = _register_crop(paths, with_source=True)
    frame, (ex, ey, _w, _h) = _ui(2296, 1080, 1.5)
    old_score = cv2.minMaxLoc(cv2.matchTemplate(frame, cv2.imread(str(path)), cv2.TM_CCOEFF_NORMED))[1]

    found = TemplateMatcher().locate_best(frame, path, threshold=0.85)

    assert old_score < 0.6
    assert found.matched and found.method == "predicted"
    assert found.scale == pytest.approx(1.5, abs=0.01)
    assert abs(found.box.x - ex) <= 2 and abs(found.box.y - ey) <= 2


def test_unknown_origin_falls_back_to_scale_sweep(paths) -> None:
    path = _register_crop(paths, with_source=False)
    # Same screen, window stretched from 1280x720 to 1600x900.
    frame = cv2.resize(_ui(1280, 720, 1.0)[0], (1600, 900), interpolation=cv2.INTER_LINEAR)
    _src, (sx, sy, _w, _h) = _ui(1280, 720, 1.0)
    ex, ey = round(sx * 1.25), round(sy * 1.25)

    found = TemplateMatcher().locate_best(frame, path, threshold=0.85)

    assert found.matched and found.method == "sweep"
    assert found.scale == pytest.approx(1.25, abs=0.03)
    assert abs(found.box.x - ex) <= 4 and abs(found.box.y - ey) <= 4
    # The scale that worked is remembered, so the next frame is a single match.
    again = TemplateMatcher().locate_best(frame, path, threshold=0.85)
    assert again.matched and again.method == "predicted"


def test_game_reference_resolution_covers_old_assets(paths) -> None:
    path = _register_crop(paths, with_source=False)
    game_file = paths.game_dir("demo") / "game.json"
    document = json.loads(game_file.read_text(encoding="utf-8"))
    document["reference_resolution"] = "1280x720"
    game_file.write_text(json.dumps(document), encoding="utf-8")

    assert predicted_scales(template_metadata(path), (1920, 1080)) == [pytest.approx(1.5)]
    found = TemplateMatcher().locate_best(_ui(1920, 1080, 1.5)[0], path, threshold=0.85)
    assert found.matched and found.method == "predicted"


def test_scale_off_keeps_old_behaviour(paths) -> None:
    path = _register_crop(paths, with_source=True)

    found = TemplateMatcher().locate_best(_ui(2296, 1080, 1.5)[0], path, threshold=0.85, scale_mode="off")

    assert not found.matched and found.scale == 1.0


def test_same_resolution_miss_does_not_sweep(paths, monkeypatch) -> None:
    path = _register_crop(paths, with_source=True)
    blank = np.full((720, 1280, 3), 50, np.uint8)
    calls = []
    monkeypatch.setattr(TemplateMatcher, "_sweep", lambda self, *a, **k: calls.append(1))

    found = TemplateMatcher().locate_best(blank, path, threshold=0.85)

    assert not found.matched and calls == []


def test_profile_keeps_resolution_settings(paths) -> None:
    registry = ProfileRegistry(paths=paths)
    registry.upsert_game(GameProfile("demo", "Demo", reference_resolution=" 1280 x 720 ", window_size="1920x1080"))

    game = next(item for item in registry.games() if item.id == "demo")

    assert game.reference_resolution == "1280x720"
    assert game.window_size == "1920x1080"
    assert "window_size" not in json.loads((paths.game_dir("demo") / "game.json").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="锁定窗口大小"):
        registry.upsert_game(GameProfile("demo", "Demo", window_size="big"))


def test_plain_template_does_not_match_a_differently_coloured_smooth_area(tmp_path) -> None:
    rng = np.random.default_rng(3)
    white_button = np.clip(235 + rng.normal(0, 3, (40, 120, 3)), 0, 255).astype(np.uint8)
    frame = np.clip(20 + rng.normal(0, 3, (300, 400, 3)), 0, 255).astype(np.uint8)
    path = tmp_path / "plain.png"
    cv2.imwrite(str(path), white_button)
    raw = cv2.minMaxLoc(cv2.matchTemplate(frame, white_button, cv2.TM_CCOEFF_NORMED))[1]

    found = TemplateMatcher().locate_best(frame, path, threshold=0.3, scale_mode="off")

    assert raw > found.score
    assert not found.matched


def test_falls_through_to_the_peak_whose_colours_agree(tmp_path) -> None:
    pattern = np.zeros((30, 30, 3), np.uint8)
    cv2.circle(pattern, (15, 15), 9, (255, 255, 255), -1)
    red = pattern.copy()
    red[pattern[:, :, 0] == 0] = (0, 0, 200)
    rng = np.random.default_rng(5)
    frame = np.full((200, 300, 3), 128, np.uint8)
    # A dim copy correlates perfectly (TM_CCOEFF_NORMED ignores contrast) but is not the button.
    frame[20:50, 20:50] = (red.astype(np.float32) * 0.25).astype(np.uint8)
    # The real button, with a little render noise, scores slightly lower.
    frame[120:150, 200:230] = np.clip(red.astype(np.int16) + rng.integers(-25, 25, red.shape), 0, 255).astype(np.uint8)
    path = tmp_path / "red.png"
    cv2.imwrite(str(path), red)
    raw_best = cv2.minMaxLoc(cv2.matchTemplate(frame, red, cv2.TM_CCOEFF_NORMED))[3]

    found = TemplateMatcher().locate_best(frame, path, threshold=0.8, scale_mode="off")

    assert raw_best == (20, 20)
    assert found.matched and (found.box.x, found.box.y) == (200, 120)


def test_quality_warning_flags_plain_and_single_edge_crops() -> None:
    from gamesight.vision.template import template_quality_warning

    plain = np.full((40, 110, 3), 235, np.uint8)
    edge = np.full((60, 66, 3), 230, np.uint8)
    edge[:20] = 30
    _src, (x, y, w, h) = _ui(1280, 720, 1.0)
    button = _src[y : y + h, x : x + w]

    assert "纯色" in template_quality_warning(plain)
    assert template_quality_warning(edge) is not None
    assert template_quality_warning(button) is None
