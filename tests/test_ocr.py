"""OCR text lookup: matching rules, regions, and the find_text step."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from gamesight.core.contracts import Rect
from gamesight.vision import ocr
from gamesight.vision.ocr import TextLine, find_in_lines, normalize_lang, parse_region


def _line(text: str, x: int, y: int, *, char_width: int = 20, score: float = 0.95) -> TextLine:
    chars = tuple((char, Rect(x + i * char_width, y, char_width, 30)) for i, char in enumerate(text))
    return TextLine(text, score, Rect(x, y, char_width * len(text), 30), chars)


def test_contains_clicks_just_the_matched_characters() -> None:
    lines = [_line("每日任务 领取奖励", 100, 100)]

    hit = find_in_lines(lines, "领取")[0]

    # "每日任务 领取奖励": 领 is the 6th character (index 5, the space included in char boxes).
    assert hit.box == Rect(200, 100, 40, 30)


def test_alternatives_width_and_case_are_forgiving() -> None:
    lines = [_line("ＣＬＡＩＭ Rewards", 10, 10), _line("领取", 10, 200)]

    assert find_in_lines(lines, "claim")[0].line.text == "ＣＬＡＩＭ Rewards"
    assert [hit.line.text for hit in find_in_lines(lines, "领 取|nothing")] == ["领取"]
    assert find_in_lines(lines, "领取奖励", match="exact") == []
    assert find_in_lines(lines, r"rew\w+", match="regex")[0].text == "Rewards"


def test_low_confidence_lines_are_ignored() -> None:
    assert find_in_lines([_line("领取", 0, 0, score=0.3)], "领取", min_score=0.5) == []


def test_region_is_a_frame_fraction() -> None:
    assert parse_region("0.5 0.75 0.5 0.25", (1920, 1080)) == Rect(960, 810, 960, 270)
    assert parse_region("0.5;0.75;0.5;0.25", (1280, 720)) == Rect(640, 540, 640, 180)
    assert parse_region("", (1280, 720)) is None
    with pytest.raises(ValueError):
        parse_region("0.5 0.5", (1280, 720))


def test_language_names() -> None:
    assert normalize_lang("") == "auto"
    assert normalize_lang("ja") == "auto"
    assert normalize_lang("ko") == "korean"
    with pytest.raises(ValueError):
        normalize_lang("klingon")


def test_find_text_step_clicks_the_word(monkeypatch) -> None:
    from gamesight.core import script_runner
    from gamesight.core.script_runner import ScriptRunner

    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    seen_regions = []

    def fake_read(self, image, *, region=None, lang=None):
        seen_regions.append(region)
        return [_line("每日任务 领取奖励", 100, 100)]

    monkeypatch.setattr(ocr.TextReader, "read", fake_read)

    class Capture:
        def latest_frame_with_source(self):
            return frame, None

    class Controller:
        def __init__(self):
            self.calls = []

        def move_to(self, x, y):
            self.calls.append(("move_to", (x, y)))

        def mouse_down(self, button):
            self.calls.append(("down", button))

        def mouse_up(self, button):
            self.calls.append(("up", button))

    runner = ScriptRunner(capture_manager=Capture())
    controller = Controller()
    runner._controller = controller
    monkeypatch.setattr(script_runner, "_capture_point_to_screen", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))

    assert runner.execute_step('find_text(text="领取", region="0 0 0.5 0.5")') is True
    assert ("move_to", (220, 115)) in controller.calls
    assert seen_regions == [Rect(0, 0, 640, 360)]


def test_find_text_reports_what_it_saw(monkeypatch) -> None:
    from gamesight.core.script_runner import ScriptRunner

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    monkeypatch.setattr(ocr.TextReader, "read", lambda self, image, **k: [_line("开始挑战", 0, 0)])

    class Capture:
        def latest_frame_with_source(self):
            return frame, None

    runner = ScriptRunner(capture_manager=Capture())
    runner._controller = None
    with pytest.raises(RuntimeError, match="领取"):
        runner.execute_step('find_text(text="领取")')
    assert runner.execute_step('find_text(text="领取", on_failure="skip")') is True


def _cjk_font() -> str | None:
    for candidate in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def test_real_engine_reads_chinese_english_and_japanese() -> None:
    pytest.importorskip("rapidocr")
    font_path = _cjk_font()
    if font_path is None:
        pytest.skip("no CJK font to draw the sample")
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (900, 300), (40, 30, 25))
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(font_path, 32)
    draw.text((40, 40), "每日任务 领取奖励", font=font, fill=(240, 240, 240))
    draw.text((40, 130), "Daily Training 3/5", font=font, fill=(240, 240, 240))
    draw.text((500, 220), "デイリー任務", font=font, fill=(240, 240, 240))
    frame = np.asarray(image)[:, :, ::-1].copy()

    hit, lines = ocr.text_reader.find(frame, "领取")
    texts = [ocr.normalize_text(line.text) for line in lines]

    assert hit is not None and 150 < hit.center[0] < 330 and 30 < hit.center[1] < 90
    assert any("dailytraining" in text for text in texts)
    assert any("デイリー" in text for text in texts)
    assert ocr.text_reader.find(frame, "Daily", region=parse_region("0 0.6 1 0.4", (900, 300)))[0] is None
