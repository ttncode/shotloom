"""Captions and titles: how narration text is cut into caption chunks, timed, measured and drawn."""
import os
import re
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

FONT_PATH = os.environ.get("SHOTLOOM_FONT", "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf")
WORDS_PER_CAPTION = 3
CAPTION_SIZE, CAPTION_STROKE = 78, 9
TITLE_SIZE, TITLE_STROKE, TITLE_LINE_SPACING = 150, 12, 10
CAPTION_COLOUR, TITLE_COLOUR, OUTLINE_COLOUR = (255, 255, 255, 255), (255, 226, 120, 255), (15, 12, 20, 255)
CLAUSE_END = re.compile(r"(?<=[.!?,;:…])\s+")
PUNCTUATION_AROUND_CAPTION = ",.:;!?…"


def time_captions(text: str, spoken_seconds: float) -> list[tuple[float, str]]:
    """(start second, caption) pairs; each caption shows for a time proportional to its letters."""
    captions = split_captions(text)
    total_letters = sum(len(caption) for caption in captions)

    timed, start = [], 0.0
    for caption in captions:
        timed.append((start, caption))
        start += spoken_seconds * len(caption) / total_letters
    return timed


def split_captions(text: str) -> list[str]:
    """Short word groups that never run across a comma or a sentence end."""
    captions = []
    for clause in CLAUSE_END.split(text.strip()):
        words = clause.split()
        captions += [" ".join(group) for group in group_words(words)]
    return captions


def group_words(words: list[str]) -> list[list[str]]:
    groups = [words[start:start + WORDS_PER_CAPTION] for start in range(0, len(words), WORDS_PER_CAPTION)]

    # A lone last word flashes by too fast to read, so it takes one word from the group before it.
    if len(groups) > 1 and len(groups[-1]) == 1:
        groups[-1].insert(0, groups[-2].pop())
    return groups


def caption_at(timed_captions: list[tuple[float, str]], seconds: float) -> str:
    return [caption for start, caption in timed_captions if start <= seconds][-1]


def draw_caption(picture: Image.Image, caption: str, centre: tuple[float, float]) -> None:
    ImageDraw.Draw(picture).text(centre, caption.strip(PUNCTUATION_AROUND_CAPTION), font=load_font(CAPTION_SIZE), anchor="mm",
                                 fill=CAPTION_COLOUR, stroke_width=CAPTION_STROKE, stroke_fill=OUTLINE_COLOUR)


def draw_title(picture: Image.Image, title: str, centre: tuple[float, float]) -> None:
    ImageDraw.Draw(picture).multiline_text(centre, title, font=load_font(TITLE_SIZE), anchor="mm", align="center",
                                           spacing=TITLE_LINE_SPACING, fill=TITLE_COLOUR,
                                           stroke_width=TITLE_STROKE, stroke_fill=OUTLINE_COLOUR)


def measure_caption(caption: str) -> float:
    """Width in pixels of one caption as drawn."""
    left, _, right, _ = measuring_pen().textbbox((0, 0), caption.strip(PUNCTUATION_AROUND_CAPTION), font=load_font(CAPTION_SIZE),
                                                 stroke_width=CAPTION_STROKE)
    return right - left


def measure_title(title: str) -> tuple[float, float]:
    """Width and height in pixels of a title as drawn."""
    left, top, right, bottom = measuring_pen().multiline_textbbox((0, 0), title, font=load_font(TITLE_SIZE),
                                                                  spacing=TITLE_LINE_SPACING, stroke_width=TITLE_STROKE)
    return right - left, bottom - top


@lru_cache(maxsize=None)
def load_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_PATH, size)


@lru_cache(maxsize=1)
def measuring_pen() -> ImageDraw.ImageDraw:
    return ImageDraw.Draw(Image.new("RGB", (1, 1)))
