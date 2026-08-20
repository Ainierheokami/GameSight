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
