"""入群验证的算术图片，没有启用真人验证时使用。

字符的大小、角度与位置都不固定，并有同色的曲线穿过，不能靠比对固定的字形识别；
能看懂图片的人工智能仍然可以识别，要防住它们应启用真人验证。
"""

import io
import math
from random import Random

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from core.randomness import randint

type _Color = tuple[int, int, int]

_MARGIN = 15
_CANVAS = (330, 135)
_MAX_ANSWER = 60


def pick_answer() -> int:
    """随机选择一道题的答案。"""
    return randint(1, _MAX_ANSWER)


def _is_clear(number: int) -> bool:
    """倾斜后的 1 与 7 难以分辨，不能出现在个位；看错十位时，得数不会出现在选项中。"""
    return number % 10 not in (1, 7)


def _pick_question(answer: int, rng: Random) -> tuple[int, str, int]:
    """出一道得数为 ``answer`` 的题，数字都小到可以心算。"""
    questions = {
        "-": [(answer + right, right) for right in range(2, 21)],
        "+": [(answer - right, right) for right in range(2, min(answer - 1, 21))],
        "×": [
            (left, answer // left)
            for left in range(2, 10)
            if answer % left == 0 and 2 <= answer // left <= 9
        ],
    }
    clear = {
        kind: pairs
        for kind, candidates in questions.items()
        if (pairs := [pair for pair in candidates if all(map(_is_clear, pair))])
    }
    kind = rng.choice(list(clear))
    left, right = rng.choice(clear[kind])
    return left, kind, right


def _pick_color(rng: Random, low: int, high: int) -> _Color:
    return rng.randint(low, high), rng.randint(low, high), rng.randint(low, high)


def _draw_digit(digit: str, color: _Color, rng: Random) -> Image.Image:
    """把一个数字画成随机大小与角度的小图。"""
    font = ImageFont.load_default(rng.randint(48, 60))
    left, top, right, bottom = font.getbbox(digit)
    size = (math.ceil(right - left) + 8, math.ceil(bottom - top) + 8)
    glyph = Image.new("RGBA", size, (*color, 0))
    ImageDraw.Draw(glyph).text(
        (4 - left, 4 - top), digit, font=font, fill=(*color, 255), stroke_width=1
    )
    return glyph.rotate(rng.uniform(-20, 20), Image.Resampling.BICUBIC, expand=True)


def _draw_operator(kind: str, color: _Color, rng: Random) -> Image.Image:
    """画出运算符；字体中没有乘号，减号也太小，因此直接画线。"""
    size = rng.randint(30, 38)
    glyph = Image.new("RGBA", (size + 8, size + 8), (*color, 0))
    draw = ImageDraw.Draw(glyph)
    start, middle, end = 6, (size + 8) // 2, size + 2
    lines = {
        "-": [(start, middle, end, middle)],
        "+": [(start, middle, end, middle), (middle, start, middle, end)],
        "×": [(start, start, end, end), (start, end, end, start)],
    }
    for line in lines[kind]:
        draw.line(line, fill=(*color, 255), width=6)
    return glyph.rotate(rng.uniform(-9, 9), Image.Resampling.BICUBIC, expand=True)


def _draw_curve(draw: ImageDraw.ImageDraw, color: _Color, rng: Random) -> None:
    """画一条横穿图片的曲线。"""
    width, height = _CANVAS
    middle = rng.uniform(height * 0.25, height * 0.75)
    swing, period = rng.uniform(8, 26), rng.uniform(90, 220)
    phase, slope = rng.uniform(0, math.tau), rng.uniform(-0.12, 0.12)
    points = [
        (
            x,
            middle
            + slope * (x - width / 2)
            + swing * math.sin(x * math.tau / period + phase),
        )
        for x in range(0, width + 6, 6)
    ]
    draw.line(points, fill=color, width=rng.randint(2, 3), joint="curve")


def _warp(image: Image.Image, rng: Random) -> Image.Image:
    """让画面按波浪起伏，使笔画不再笔直。"""
    width, height = image.size
    step = 15
    swing_x, swing_y = rng.uniform(2, 4), rng.uniform(3, 6)
    phase_x, phase_y = rng.uniform(0, math.tau), rng.uniform(0, math.tau)

    def moved(x: int, y: int) -> tuple[float, float]:
        return (
            x + swing_x * math.sin(y * math.tau / 70 + phase_x),
            y + swing_y * math.sin(x * math.tau / 130 + phase_y),
        )

    mesh = []
    for x in range(0, width, step):
        for y in range(0, height, step):
            corners = ((x, y), (x, y + step), (x + step, y + step), (x + step, y))
            quad = tuple(part for corner in corners for part in moved(*corner))
            mesh.append(((x, y, x + step, y + step), quad))
    return image.transform(
        image.size, Image.Transform.MESH, mesh, Image.Resampling.BICUBIC
    )


def draw_captcha(answer: int, rng: Random) -> io.BytesIO:
    """画出得数为 ``answer`` 的算式。

    Args:
        answer: 题目的答案。
        rng: 决定题目与画面的随机源；状态相同时画出的图片也相同。
    """
    width, height = _CANVAS
    image = Image.new("RGB", _CANVAS, _pick_color(rng, 205, 245))
    draw = ImageDraw.Draw(image)
    for _ in range(14):
        x, y = rng.randint(0, width), rng.randint(0, height)
        radius = rng.randint(10, 45)
        draw.ellipse(
            (x - radius, y - radius, x + radius, y + radius),
            fill=_pick_color(rng, 185, 250),
        )

    colors = [_pick_color(rng, 10, 105) for _ in range(3)]
    left, kind, right = _pick_question(answer, rng)
    glyphs = [
        *(_draw_digit(digit, rng.choice(colors), rng) for digit in str(left)),
        _draw_operator(kind, rng.choice(colors), rng),
        *(_draw_digit(digit, rng.choice(colors), rng) for digit in str(right)),
    ]
    gap = rng.randint(-2, 5)
    total = sum(glyph.width for glyph in glyphs) + gap * (len(glyphs) - 1)
    x = (width - total) // 2 + rng.randint(-15, 15)
    for glyph in glyphs:
        y = (height - glyph.height) // 2 + rng.randint(-8, 8)
        image.paste(glyph, (x, y), glyph)
        x += glyph.width + gap
    for _ in range(3):
        _draw_curve(draw, rng.choice(colors), rng)
    for _ in range(600):
        draw.point(
            (rng.randrange(width), rng.randrange(height)), _pick_color(rng, 40, 200)
        )

    image = _warp(image, rng).filter(ImageFilter.GaussianBlur(0.6))
    # 起伏后边缘会露出空白，裁掉
    image = image.crop((_MARGIN, _MARGIN, width - _MARGIN, height - _MARGIN))
    data = io.BytesIO()
    image.save(data, format="PNG")
    data.seek(0)
    data.name = "captcha.png"
    return data
