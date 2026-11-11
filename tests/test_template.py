from pathlib import Path

from PIL import Image, ImageDraw

from gamesight.core.contracts import Rect
from gamesight.vision.template import TemplateMatcher


def test_locate_finds_template_at_expected_coordinates(tmp_path: Path) -> None:
    image = Image.new("RGB", (100, 80), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 20, 54, 31), fill="white")
    draw.rectangle((42, 22, 45, 25), fill="red")
    draw.line((48, 22, 52, 29), fill="blue", width=2)
    template = image.crop((40, 20, 55, 32))
    path = tmp_path / "target.png"
    template.save(path)

    # DXcam supplies BGR frames; preserve that production contract in the test.
    match = TemplateMatcher().locate(__import__("numpy").asarray(image)[:, :, ::-1].copy(), path, threshold=0.99)

    assert match is not None
    assert match.box == Rect(40, 20, 15, 12)


def test_matcher_caches_template_decode_until_file_changes(monkeypatch, tmp_path: Path) -> None:
    import cv2
    import numpy as np

    template = np.zeros((4, 4, 3), dtype=np.uint8)
    path = tmp_path / "target.png"
    assert cv2.imwrite(str(path), template)

    original = cv2.imread
    reads = 0

    def counted_read(*args, **kwargs):
        nonlocal reads
        reads += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(cv2, "imread", counted_read)
    matcher = TemplateMatcher()
    frame = np.zeros((10, 10, 3), dtype=np.uint8)

    matcher.locate_detailed(frame, path, threshold=0.0)
    matcher.locate_detailed(frame, path, threshold=0.0)

    assert reads == 1
