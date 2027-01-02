"""小游戏用到的海报图片。"""

from __future__ import annotations

import base64
import io
from collections.abc import Sequence

from PIL import Image, ImageOps

_POSTER_SIZE = (240, 360)
_ROW_SIZE = (200, 300)
_ROW_GAP = 12
_ROW_COLOR = (24, 24, 27)


def _fit(raw: bytes, size: tuple[int, int], *, bleed: float = 0.0) -> Image.Image:
    """居中裁剪为指定大小；``bleed`` 为四周额外裁掉的比例。"""
    with Image.open(io.BytesIO(raw)) as image:
        return ImageOps.fit(
            image.convert("RGB"), size, Image.Resampling.LANCZOS, bleed=bleed
        )


def _to_jpeg(image: Image.Image, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    return buffer.getvalue()


def shrink_posters(images: Sequence[bytes]) -> list[bytes]:
    """把海报缩小到适合在手机上显示的大小。"""
    return [_to_jpeg(_fit(raw, _POSTER_SIZE), 82) for raw in images]


def make_tiles(images: Sequence[bytes]) -> list[bytes]:
    """为每张海报生成一对翻牌，第 2n 与 2n+1 张是同一部影片。

    两张的裁剪和压缩略有不同，看起来一样，但不能靠比较文件内容找出成对的牌。
    """
    return [
        _to_jpeg(_fit(raw, _POSTER_SIZE, bleed=bleed), quality)
        for raw in images
        for bleed, quality in ((0.0, 80), (0.02, 76))
    ]


def join_posters(images: Sequence[bytes], filename: str) -> io.BytesIO:
    """把海报横向排成一张图，供群里的卡片使用。"""
    width, height = _ROW_SIZE
    canvas = Image.new(
        "RGB",
        ((width + _ROW_GAP) * len(images) + _ROW_GAP, height + _ROW_GAP * 2),
        _ROW_COLOR,
    )
    for index, raw in enumerate(images):
        canvas.paste(
            _fit(raw, _ROW_SIZE), (_ROW_GAP + (width + _ROW_GAP) * index, _ROW_GAP)
        )
    buffer = io.BytesIO(_to_jpeg(canvas, 85))
    buffer.name = filename
    return buffer


def to_data_url(image: bytes) -> str:
    """转换为可以直接显示的地址；小程序的图片请求不能携带登录信息，因此随接口返回。"""
    return f"data:image/jpeg;base64,{base64.b64encode(image).decode()}"
