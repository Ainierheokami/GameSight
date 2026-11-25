"""On-screen text lookup built on RapidOCR (PaddleOCR models run by onnxruntime).

Text is the most resolution-proof handle a game UI offers: a button labelled
「领取」 reads the same at any window size, colour or background, and needs no
template. Engines are loaded lazily, once per language, and shared by every
caller in the process; nothing is loaded until the first lookup.

Languages: the default model (PP-OCRv6) reads simplified/traditional Chinese,
English and Japanese in one pass. Other scripts load a dedicated recognition
model (downloaded by RapidOCR on first use): korean, latin (French, German,
Spanish, Vietnamese, ...), cyrillic, eslav, arabic, devanagari, th, el, ta,
te, ka.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from threading import Lock
import unicodedata
from typing import Any

import numpy as np

from gamesight.core.contracts import Rect

DEFAULT_LANG = "auto"
# Read by the default multilingual model; no extra download.
_DEFAULT_LANG_ALIASES = {"", "auto", "default", "ch", "zh", "zh_cn", "zh-cn", "en", "japan", "ja", "jp", "chinese_cht", "zh_tw", "zh-tw"}
# Scripts that need their own recognition model, and the model generation that has one.
_EXTRA_LANGS = {
    "korean": "PP-OCRv5",
    "ko": "PP-OCRv5",
    "latin": "PP-OCRv5",
    "cyrillic": "PP-OCRv5",
    "eslav": "PP-OCRv5",
    "arabic": "PP-OCRv5",
    "devanagari": "PP-OCRv5",
    "th": "PP-OCRv5",
    "el": "PP-OCRv5",
    "ta": "PP-OCRv5",
    "te": "PP-OCRv5",
    "ka": "PP-OCRv4",
}
SUPPORTED_LANGS = sorted({"auto", *(_EXTRA_LANGS.keys() - {"ko"})})
MATCH_MODES = {"contains", "exact", "regex"}


@dataclass(frozen=True, slots=True)
class TextLine:
    text: str
    score: float
    box: Rect
    # Per-character boxes when the engine provides them: (char, box).
    chars: tuple[tuple[str, Rect], ...] = field(default=())

    def json(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "score": round(self.score, 3),
            "box": {"x": self.box.x, "y": self.box.y, "width": self.box.width, "height": self.box.height},
        }


@dataclass(frozen=True, slots=True)
class TextHit:
    """A requested text found on screen; ``box`` covers just the matched part when possible."""

    text: str
    line: TextLine
    box: Rect

    @property
    def center(self) -> tuple[int, int]:
        return self.box.x + self.box.width // 2, self.box.y + self.box.height // 2


def normalize_lang(lang: str | None) -> str:
    value = (lang or "").strip().lower()
    if value in _DEFAULT_LANG_ALIASES:
        return DEFAULT_LANG
    if value == "ko":
        return "korean"
    if value in _EXTRA_LANGS:
        return value
    raise ValueError(f"不支持的 OCR 语言「{lang}」，可选: {', '.join(SUPPORTED_LANGS)}")


def normalize_text(value: str) -> str:
    """Compare text the way a person would: full/half width, case and spaces don't matter."""

    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or "")).casefold()


def parse_region(value: str | None, frame_size: tuple[int, int]) -> Rect | None:
    """``"x y w h"`` as fractions of the frame (resolution independent), e.g. ``"0.6 0.75 0.4 0.25"``.

    Separators may be spaces, ``;`` or ``/`` (commas would split the step
    expression). Values above 1 are read as pixels.
    """

    text = (value or "").strip()
    if not text:
        return None
    parts = [item for item in re.split(r"[\s;/|]+", text) if item]
    if len(parts) != 4:
        raise ValueError(f"region 要写 4 个数「x y 宽 高」（画面比例 0~1），收到「{value}」")
    numbers = [float(item) for item in parts]
    frame_w, frame_h = frame_size
    if all(0.0 <= item <= 1.0 for item in numbers):
        x, y, w, h = numbers[0] * frame_w, numbers[1] * frame_h, numbers[2] * frame_w, numbers[3] * frame_h
    else:
        x, y, w, h = numbers
    left, top = max(0, int(round(x))), max(0, int(round(y)))
    right, bottom = min(frame_w, int(round(x + w))), min(frame_h, int(round(y + h)))
    if right - left < 4 or bottom - top < 4:
        raise ValueError(f"region「{value}」在 {frame_w}x{frame_h} 的画面里太小或越界")
    return Rect(left, top, right - left, bottom - top)


def _quad_to_rect(points: Any, dx: int = 0, dy: int = 0) -> Rect:
    array = np.asarray(points, dtype=np.float32).reshape(-1, 2)
    x0, y0 = array.min(axis=0)
    x1, y1 = array.max(axis=0)
    return Rect(int(round(x0)) + dx, int(round(y0)) + dy, max(1, int(round(x1 - x0))), max(1, int(round(y1 - y0))))


class TextReader:
    """Shared, lazily loaded OCR engines keyed by language."""

    _engines: dict[str, Any] = {}
    _locks: dict[str, Lock] = {}
    _guard = Lock()

    @classmethod
    def _engine(cls, lang: str) -> tuple[Any, Lock]:
        with cls._guard:
            engine = cls._engines.get(lang)
            if engine is None:
                engine = cls._build(lang)
                cls._engines[lang] = engine
                cls._locks[lang] = Lock()
            return engine, cls._locks[lang]

    @staticmethod
    def _build(lang: str) -> Any:
        try:
            from rapidocr import RapidOCR
        except ImportError as error:  # pragma: no cover - depends on install
            raise RuntimeError('没装 OCR 引擎：在 GameSight 的 .venv 里执行 pip install onnxruntime omegaconf colorlog requests，再 pip install --no-deps "rapidocr>=3.10,<4.0"') from error
        params: dict[str, Any] = {"Global.log_level": "error"}
        if lang != DEFAULT_LANG:
            from rapidocr import LangDet, LangRec, ModelType, OCRVersion

            version = OCRVersion(_EXTRA_LANGS[lang])
            params.update(
                {
                    "Det.ocr_version": version,
                    "Det.model_type": ModelType.MOBILE,
                    "Det.lang_type": LangDet.CH,
                    "Rec.ocr_version": version,
                    "Rec.model_type": ModelType.MOBILE,
                    "Rec.lang_type": LangRec(lang),
                }
            )
        return RapidOCR(params=params)

    def read(self, image: np.ndarray, *, region: Rect | None = None, lang: str | None = None) -> list[TextLine]:
        """All text lines in ``image`` (or ``region`` of it), in frame coordinates, top-to-bottom."""

        key = normalize_lang(lang)
        source = image
        dx = dy = 0
        if region is not None:
            dx, dy = region.x, region.y
            source = image[region.y : region.y + region.height, region.x : region.x + region.width]
        if source.ndim == 3 and source.shape[2] == 4:
            source = np.ascontiguousarray(source[:, :, :3])
        engine, lock = self._engine(key)
        with lock:  # onnxruntime sessions are not guaranteed re-entrant across RapidOCR's pre/post steps
            output = engine(source, return_word_box=True)
        texts = getattr(output, "txts", None) or ()
        boxes = getattr(output, "boxes", None)
        scores = getattr(output, "scores", None) or ()
        words = getattr(output, "word_results", None) or ()
        lines: list[TextLine] = []
        for index, text in enumerate(texts):
            if boxes is None or index >= len(boxes):
                continue
            chars: list[tuple[str, Rect]] = []
            if index < len(words) and words[index]:
                for item in words[index]:
                    try:
                        chars.append((str(item[0]), _quad_to_rect(item[2], dx, dy)))
                    except (IndexError, TypeError, ValueError):
                        chars = []
                        break
            lines.append(
                TextLine(
                    text=str(text),
                    score=float(scores[index]) if index < len(scores) else 0.0,
                    box=_quad_to_rect(boxes[index], dx, dy),
                    chars=tuple(chars),
                )
            )
        lines.sort(key=lambda line: (line.box.y, line.box.x))
        return lines

    def find(
        self,
        image: np.ndarray,
        text: str,
        *,
        match: str = "contains",
        region: Rect | None = None,
        lang: str | None = None,
        min_score: float = 0.5,
        nth: int = 1,
        lines: list[TextLine] | None = None,
    ) -> tuple[TextHit | None, list[TextLine]]:
        """Find ``text`` (``|`` separates alternatives) and return the hit plus every line read."""

        read = lines if lines is not None else self.read(image, region=region, lang=lang)
        hits = find_in_lines(read, text, match=match, min_score=min_score)
        if nth < 1 or len(hits) < nth:
            return None, read
        return hits[nth - 1], read


def find_in_lines(lines: list[TextLine], text: str, *, match: str = "contains", min_score: float = 0.5) -> list[TextHit]:
    mode = (match or "contains").strip().lower()
    if mode not in MATCH_MODES:
        raise ValueError(f"match 只能是 {', '.join(sorted(MATCH_MODES))}")
    wanted = text or ""
    if mode == "regex":
        pattern = re.compile(wanted, re.IGNORECASE)
    else:
        options = [normalize_text(item) for item in wanted.split("|") if normalize_text(item)]
        if not options:
            raise ValueError("要找的文字不能为空")
    hits: list[TextHit] = []
    for line in lines:
        if line.score < min_score:
            continue
        if mode == "regex":
            found = pattern.search(line.text)
            if found:
                hits.append(TextHit(found.group(0), line, _span_box(line, found.group(0))))
            continue
        normalized = normalize_text(line.text)
        for option in options:
            if (mode == "exact" and normalized == option) or (mode == "contains" and option in normalized):
                hits.append(TextHit(option, line, _span_box(line, option)))
                break
    return hits


def _span_box(line: TextLine, wanted: str) -> Rect:
    """Box of just ``wanted`` inside the line, from per-character boxes when available.

    So 「领取」 inside 「每日任务 领取奖励」 clicks on 领取, not the middle of the line.
    """

    if not line.chars:
        return line.box
    target = normalize_text(wanted)
    normalized_chars = [normalize_text(char) for char, _box in line.chars]
    joined = ""
    starts: list[int] = []
    for position, value in enumerate(normalized_chars):
        for _ in value:
            starts.append(position)
        joined += value
    index = joined.find(target)
    if index < 0 or not target:
        return line.box
    first, last = starts[index], starts[min(len(starts) - 1, index + len(target) - 1)]
    selected = [line.chars[position][1] for position in range(first, last + 1)]
    left = min(item.x for item in selected)
    top = min(item.y for item in selected)
    right = max(item.x + item.width for item in selected)
    bottom = max(item.y + item.height for item in selected)
    return Rect(left, top, right - left, bottom - top)


text_reader = TextReader()
