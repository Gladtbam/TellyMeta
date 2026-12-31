"""检查整个文件是不是字幕，避免把其他文件或夹带的数据写入媒体库。"""

import re
from pathlib import Path

# 文字字幕在每一段这么长的内容中，都应至少出现一处时间轴
_WINDOW_BYTES = 256 * 1024
_VOBSUB_SECTOR = 2048
_PACK_HEADER = b"\x00\x00\x01\xba"
# 系统头、字幕所在的私有流与填充；音频和视频流不会出现在字幕文件中
_VOBSUB_STREAMS = frozenset((0xBB, 0xBD, 0xBE, 0xBF))
_PGS_SEGMENTS = frozenset((0x14, 0x15, 0x16, 0x17, 0x80))

# 文字中不会出现的控制字符；制表、换行与换页除外
_CONTROL_BYTES = bytes({*range(0x20), 0x7F} - {0x09, 0x0A, 0x0C, 0x0D})

# 数字与空白的长度都有上限，避免整段数字之类的特制内容拖慢匹配
_TIMELINE = (
    # SRT 与 VTT
    rb"\d{2}(?:[.,]\d{1,6})?[ \t]{0,8}-->[ \t]{0,8}\d{1,3}:\d{2}",
    # ASS、SSA 与 SubViewer
    rb"\d{2}:\d{2}\.\d{1,3},\d{1,3}:\d{2}:\d{2}\.\d",
    # MicroDVD
    rb"^\{\d{1,9}\}\{\d{1,9}\}",
    # VobSub 索引
    rb"^timestamp:[ \t]{0,8}\d{1,3}:\d{2}",
)
# ASS 开头可能先是很长的内嵌字体，之后才有时间轴
_ASS_SECTION = (rb"\[(?:script info|v4\+? styles|events)\]",)
# ASS 内嵌的字体与图片，每行 80 个字符
_EMBEDDED_FILE = (rb"^[!-`]{80}\r?$",)


def _compile(*patterns: bytes) -> re.Pattern[bytes]:
    return re.compile(b"|".join(patterns), re.IGNORECASE | re.MULTILINE)


_START = _compile(*_ASS_SECTION, *_TIMELINE)
_BODY = _compile(*_TIMELINE, *_EMBEDDED_FILE)


def is_subtitle_content(path: Path) -> bool:
    """整个文件是否为常见的字幕格式。

    不要求内容与扩展名一致：播放器按内容识别，写错扩展名的字幕同样可以使用。
    """
    data = path.read_bytes()
    extension = path.suffix.lower()
    if extension == ".sup":
        return _is_pgs(data)
    if extension == ".sub" and data.startswith(_PACK_HEADER):
        return _is_vobsub(data)
    return _is_text_subtitle(data)


def _is_text_subtitle(data: bytes) -> bool:
    """全文都是文字，且从头到尾都有时间轴。"""
    # GBK、Shift-JIS 等编码不影响其中的 ASCII 标记，只有 UTF-16 需要先转换
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        data = data.decode("utf-16", errors="replace").encode("utf-8", "replace")
    if not _START.search(data[:_WINDOW_BYTES]):
        return False

    # 最后一段从文件末尾往前取，结尾不足一段的部分也会查到
    last = max(len(data) - _WINDOW_BYTES, 0)
    return all(
        _is_text_window(data[start : start + _WINDOW_BYTES])
        for start in (*range(0, last, _WINDOW_BYTES), last)
    )


def _is_text_window(window: bytes) -> bool:
    """这一段是否为带时间轴的文字；允许零星的控制字符，例如末尾的 Ctrl-Z。"""
    controls = len(window) - len(window.translate(None, _CONTROL_BYTES))
    return controls <= 16 + len(window) // 1000 and bool(_BODY.search(window))


def _is_pgs(data: bytes) -> bool:
    """蓝光图形字幕：整个文件由首尾相接的分段组成。"""
    position = 0
    while position < len(data):
        header = data[position : position + 13]
        if len(header) < 13 or header[:2] != b"PG" or header[10] not in _PGS_SEGMENTS:
            return False
        position += 13 + int.from_bytes(header[11:13])
    return position == len(data) > 0


def _is_vobsub(data: bytes) -> bool:
    """DVD 图形字幕：整个文件由 MPEG 数据包组成，扇区末尾可以有填充。"""
    position = 0
    while position < len(data):
        header = data[position : position + 14]
        if header[:3] != b"\x00\x00\x01":
            sector_end = (position // _VOBSUB_SECTOR + 1) * _VOBSUB_SECTOR
            padding = data[position:sector_end]
            if position % _VOBSUB_SECTOR == 0 or padding.strip(b"\x00\xff"):
                return False
            position = sector_end
        elif header[3:4] == b"\xb9":  # 结束标记
            position += 4
        elif len(header) < 6:
            return False
        elif header[:4] == _PACK_HEADER:
            is_mpeg2 = header[4] >> 6 == 1
            position += 14 + (header[-1] & 7) if is_mpeg2 else 12
        elif header[3] in _VOBSUB_STREAMS:
            position += 6 + int.from_bytes(header[4:6])
        else:
            return False
    return True
