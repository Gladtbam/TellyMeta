"""媒体卡片共用：技术规格提取、海报、题材与外部链接。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from core.config import genre_mapping
from core.telegram_message import TelegramMessage
from models.radarr_webhook import MediaCover, MediaInfoDto


def extract_arr_poster_url(
    images: Sequence[MediaCover | Mapping[str, Any]],
) -> str | None:
    """从 Sonarr/Radarr 图片列表中优先提取合法的远程海报 URL。"""
    for img in images:
        if isinstance(img, Mapping):
            cover_type = str(img.get("coverType") or "")
            remote_url = img.get("remoteUrl")
            local_url = img.get("url")
        else:
            cover_type = str(img.coverType or "")
            remote_url = img.remoteUrl
            local_url = img.url
        if cover_type.lower() != "poster":
            continue
        if isinstance(remote_url, str) and remote_url.strip():
            return remote_url.strip()
        if isinstance(local_url, str) and local_url.strip().startswith(
            ("https://", "http://")
        ):
            return local_url.strip()
    return None


@dataclass(frozen=True, slots=True)
class MediaTechSpec:
    """跨 Sonarr / Radarr / Emby / Jellyfin 统一的音视频媒体技术规格摘要。"""

    resolution: str = ""
    video_codec: str = ""
    dynamic_range: str = ""
    audio_codec: str = ""
    audio_channels: str = ""
    audio_languages: tuple[str, ...] = ()
    subtitles: tuple[str, ...] = ()
    container: str = ""

    @property
    def is_empty(self) -> bool:
        """判断是否未提取到任何有效技术规格字段。"""
        return not any(
            (
                self.resolution,
                self.video_codec,
                self.dynamic_range,
                self.audio_codec,
                self.audio_channels,
                self.audio_languages,
                self.subtitles,
                self.container,
            )
        )


_VIDEO_CODEC_MAP: dict[str, str] = {
    "hevc": "HEVC",
    "h265": "HEVC",
    "h.265": "HEVC",
    "x265": "HEVC",
    "h264": "H.264",
    "h.264": "H.264",
    "x264": "H.264",
    "avc": "H.264",
    "av1": "AV1",
    "vp9": "VP9",
    "mpeg2": "MPEG2",
    "mpeg2video": "MPEG2",
    "vc1": "VC-1",
}


_AUDIO_CODEC_MAP: dict[str, str] = {
    "truehd": "TrueHD",
    "truehd atmos": "TrueHD Atmos",
    "eac3": "EAC3",
    "eac3 atmos": "EAC3 Atmos",
    "ec-3": "EAC3",
    "dd+": "DD+",
    "ddp": "DD+",
    "ac3": "AC3",
    "ac-3": "AC3",
    "dts": "DTS",
    "dts-hd ma": "DTS-HD MA",
    "dts-hd": "DTS-HD",
    "dts-x": "DTS:X",
    "dca": "DTS",
    "aac": "AAC",
    "flac": "FLAC",
    "opus": "Opus",
    "mp3": "MP3",
    "pcm": "PCM",
    "vorbis": "Vorbis",
}


_HDR_LABEL_MAP: dict[str, str] = {
    "dolbyvision": "DV",
    "dv": "DV",
    "dovi": "DV",
    "hdr10plus": "HDR10+",
    "hdr10+": "HDR10+",
    "hdr10": "HDR10",
    "hdr": "HDR",
    "hlg": "HLG",
    "hyperloggamma": "HLG",
}


_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home", ".arpa", ".localhost")


def _normalize_resolution(width: int | None, height: int | None) -> str:
    """根据视频宽高归一化标准分辨率标签（4K / 1080p / 720p / 480p）。"""
    w = int(width) if isinstance(width, int) and not isinstance(width, bool) else 0
    h = int(height) if isinstance(height, int) and not isinstance(height, bool) else 0
    if w >= 3800 or h >= 2100:
        return "4K"
    if w >= 2500 or h >= 1400:
        return "1440p"
    if w >= 1900 or h >= 1000:
        return "1080p"
    if w >= 1200 or h >= 700:
        return "720p"
    if w >= 700 or h >= 460:
        return "480p"
    if w > 0 and h > 0:
        return f"{w}×{h}"
    return ""


def _normalize_video_codec(raw: str | None) -> str:
    """将常见视频编码标识归一化为简洁 Notifiarr 展示名称。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return _VIDEO_CODEC_MAP.get(text.lower(), text.upper() if len(text) <= 5 else text)


def _normalize_audio_codec(raw: str | None) -> str:
    """将常见音频编码标识归一化为简洁 Notifiarr 展示名称。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return _AUDIO_CODEC_MAP.get(text.lower(), text.upper() if len(text) <= 5 else text)


def _normalize_dynamic_range(*candidates: str | None) -> str:
    """清洗并合并 HDR / 杜比视界动态范围标识，忽略 SDR/None。"""
    for raw in candidates:
        text = str(raw or "").strip()
        if not text:
            continue
        low = text.lower()
        if low in ("sdr", "none", "unknown", "standard"):
            continue
        if low in _HDR_LABEL_MAP:
            return _HDR_LABEL_MAP[low]
        # 兼容形如 "DV HDR10" / "HDR10/HLG" 等复合字符串
        return text
    return ""


def _normalize_audio_channels(raw: float | int | str | None) -> str:
    """将声道数格式化为 7.1 / 5.1 / 2.0 / 1.0 风格。"""
    if raw is None or isinstance(raw, bool):
        return ""
    try:
        val = float(raw)
    except ValueError, TypeError:
        return str(raw).strip()
    if val <= 0:
        return ""
    # 兼容整数声道数（Emby/Jellyfin 常见 8/6/2/1）与小数声道数（Arr 常见 7.1/5.1/2.0）
    int_map = {8.0: "7.1", 6.0: "5.1", 2.0: "2.0", 1.0: "1.0"}
    if val in int_map:
        return int_map[val]
    return f"{val:g}"


def _dedupe_lang_tokens(
    raw_langs: Sequence[str] | str | None, *, limit: int = 4
) -> tuple[str, ...]:
    """清洗并去重音轨/字幕语言标签（保序、截断上限）。"""
    if not raw_langs:
        return ()
    tokens: list[str]
    if isinstance(raw_langs, str):
        tokens = [p.strip() for p in re.split(r"[,，/|、;]+", raw_langs) if p.strip()]
    else:
        tokens = [str(x).strip() for x in raw_langs if str(x).strip()]
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        low = token.lower()
        if low in ("und", "unknown", "none", "n/a"):
            continue
        if low not in seen:
            seen.add(low)
            result.append(token)
            if len(result) >= limit:
                break
    return tuple(result)


def extract_arr_media_spec(media_info: MediaInfoDto | None) -> MediaTechSpec | None:
    """从 Sonarr/Radarr Webhook 的 ``MediaInfoDto`` 提取标准化媒体规格。"""
    if media_info is None:
        return None
    spec = MediaTechSpec(
        resolution=_normalize_resolution(media_info.width, media_info.height),
        video_codec=_normalize_video_codec(media_info.videoCodec),
        dynamic_range=_normalize_dynamic_range(
            media_info.videoDynamicRangeType, media_info.videoDynamicRange
        ),
        audio_codec=_normalize_audio_codec(media_info.audioCodec),
        audio_channels=_normalize_audio_channels(media_info.audioChannels),
        audio_languages=_dedupe_lang_tokens(media_info.audioLanguages, limit=3),
        subtitles=_dedupe_lang_tokens(media_info.subtitles, limit=4),
    )
    return None if spec.is_empty else spec


def _stream_attr(stream: Any, *names: str) -> Any:
    """兼容 dict 与蛇形/帕斯卡模型属性读取媒体流字段。"""
    for name in names:
        if isinstance(stream, Mapping):
            val = stream.get(name)
        else:
            val = getattr(stream, name, None)
        if val is not None and val != "":
            return val
    return None


def extract_emby_media_spec(item: Any) -> MediaTechSpec | None:
    """从 Emby / Jellyfin Webhook 或 REST API 媒体项模型提取标准化音视频规格。"""
    if item is None:
        return None
    streams: list[Any] = []
    raw_streams = _stream_attr(item, "media_streams", "MediaStreams")
    if isinstance(raw_streams, list) and raw_streams:
        streams = list(raw_streams)
    else:
        raw_sources = _stream_attr(item, "media_sources", "MediaSources")
        if isinstance(raw_sources, list):
            for src in raw_sources:
                src_streams = _stream_attr(src, "media_streams", "MediaStreams")
                if isinstance(src_streams, list) and src_streams:
                    streams = list(src_streams)
                    break

    width = _stream_attr(item, "width", "Width")
    height = _stream_attr(item, "height", "Height")
    video_codec = ""
    dynamic_range = ""
    audio_codec = ""
    audio_channels = ""
    audio_langs: list[str] = []
    sub_langs: list[str] = []

    for st in streams:
        st_type = str(_stream_attr(st, "type", "Type") or "").strip().lower()
        if st_type.endswith("video"):
            if not width:
                width = _stream_attr(st, "width", "Width")
            if not height:
                height = _stream_attr(st, "height", "Height")
            if not video_codec:
                video_codec = _normalize_video_codec(_stream_attr(st, "codec", "Codec"))
            if not dynamic_range:
                ext_type = _stream_attr(
                    st,
                    "extended_video_type",
                    "ExtendedVideoType",
                    "video_range_type",
                    "VideoRangeType",
                    "video_range",
                    "VideoRange",
                )
                ext_val = getattr(ext_type, "value", ext_type)
                dynamic_range = _normalize_dynamic_range(str(ext_val or ""))
        elif st_type.endswith("audio"):
            lang = _stream_attr(st, "language", "Language")
            if isinstance(lang, str) and lang.strip():
                audio_langs.append(lang.strip())
            if not audio_codec:
                audio_codec = _normalize_audio_codec(_stream_attr(st, "codec", "Codec"))
                audio_channels = _normalize_audio_channels(
                    _stream_attr(st, "channels", "Channels")
                )
        elif st_type.endswith("subtitle"):
            lang = _stream_attr(st, "language", "Language")
            if isinstance(lang, str) and lang.strip():
                sub_langs.append(lang.strip())

    container = str(_stream_attr(item, "container", "Container") or "").strip().upper()
    if not container:
        raw_sources = _stream_attr(item, "media_sources", "MediaSources")
        if isinstance(raw_sources, list) and raw_sources:
            container = (
                str(_stream_attr(raw_sources[0], "container", "Container") or "")
                .strip()
                .upper()
            )
    if container and len(container) > 10:
        container = ""

    spec = MediaTechSpec(
        resolution=_normalize_resolution(
            width if isinstance(width, int) else None,
            height if isinstance(height, int) else None,
        ),
        video_codec=video_codec,
        dynamic_range=dynamic_range,
        audio_codec=audio_codec,
        audio_channels=audio_channels,
        audio_languages=_dedupe_lang_tokens(audio_langs, limit=3),
        subtitles=_dedupe_lang_tokens(sub_langs, limit=4),
        container=container,
    )
    return None if spec.is_empty else spec


def extract_jellyfin_extra_media_spec(
    extra: Mapping[str, Any] | None,
) -> MediaTechSpec | None:
    """从 Jellyfin Webhook 插件透传的 ``Video_0_* / Audio_0_* / Subtitle_*`` 扩展键提取音视频规格。"""
    if not extra:
        return None
    ci_map = {
        str(k).strip().lower(): v for k, v in extra.items() if v not in (None, "")
    }

    def _pick_int(*keys: str) -> int | None:
        for k in keys:
            raw = ci_map.get(k)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = int(str(raw).strip())
                if val > 0:
                    return val
            except ValueError:
                continue
        return None

    width = _pick_int("video_0_width", "width")
    height = _pick_int("video_0_height", "height")
    video_codec = _normalize_video_codec(str(ci_map.get("video_0_codec") or ""))
    dynamic_range = _normalize_dynamic_range(
        str(ci_map.get("video_0_rangetype") or ""),
        str(ci_map.get("video_0_range") or ""),
    )
    audio_codec = _normalize_audio_codec(str(ci_map.get("audio_0_codec") or ""))
    audio_channels = _normalize_audio_channels(ci_map.get("audio_0_channels"))

    audio_langs: list[str] = []
    sub_langs: list[str] = []
    for idx in range(8):
        a_lang = ci_map.get(f"audio_{idx}_language")
        if a_lang:
            audio_langs.append(str(a_lang))
        s_lang = ci_map.get(f"subtitle_{idx}_language")
        if s_lang:
            sub_langs.append(str(s_lang))

    spec = MediaTechSpec(
        resolution=_normalize_resolution(width, height),
        video_codec=video_codec,
        dynamic_range=dynamic_range,
        audio_codec=audio_codec,
        audio_channels=audio_channels,
        audio_languages=_dedupe_lang_tokens(audio_langs, limit=3),
        subtitles=_dedupe_lang_tokens(sub_langs, limit=4),
    )
    return None if spec.is_empty else spec


def _format_media_spec_lines(spec: MediaTechSpec | None) -> str:
    """将 ``MediaTechSpec`` 渲染为 Notifiarr 风格的紧凑音视频与字幕 HTML 行。"""
    if spec is None or spec.is_empty:
        return ""
    video_parts = [p for p in (spec.resolution, spec.video_codec) if p]
    video_summary = " ".join(video_parts)
    if spec.dynamic_range:
        video_summary = (
            f"{video_summary} · {spec.dynamic_range}"
            if video_summary
            else spec.dynamic_range
        )
    if spec.container and not video_summary:
        video_summary = spec.container

    audio_parts = [p for p in (spec.audio_codec, spec.audio_channels) if p]
    audio_summary = " ".join(audio_parts)
    if spec.audio_languages:
        lang_text = "/".join(spec.audio_languages)
        audio_summary = f"{audio_summary} ({lang_text})" if audio_summary else lang_text

    lines: list[str] = []
    if video_summary and audio_summary:
        lines.append(
            TelegramMessage.render_html(
                t"🎞️ <b>规格</b>: <code>{video_summary}</code> | 🔊 <code>{audio_summary}</code>"
            )
        )
    elif video_summary:
        lines.append(
            TelegramMessage.render_html(t"🎞️ <b>规格</b>: <code>{video_summary}</code>")
        )
    elif audio_summary:
        lines.append(
            TelegramMessage.render_html(t"🔊 <b>音频</b>: <code>{audio_summary}</code>")
        )

    if spec.subtitles:
        sub_text = " / ".join(spec.subtitles)
        lines.append(
            TelegramMessage.render_html(t"💬 <b>字幕</b>: <code>{sub_text}</code>")
        )
    return "\n".join(lines)


def _is_public_http_url(raw_url: str | None) -> bool:
    """判断给定 URL 是否为非内网公网 HTTP(S) 地址，防止通知外链泄露局域网或容器地址。"""
    if not raw_url or not isinstance(raw_url, str):
        return False
    cleaned = raw_url.strip()
    if not cleaned:
        return False
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        # 域名必须包含点号（排除如 emby / jellyfin 等 Docker 内部短主机名）
        return "." in host
    return bool(
        ip_obj.is_global
        and not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    )


def _build_public_media_server_item_url(
    server_url: str | None,
    *,
    server_type: Literal["emby", "jellyfin"],
    item_id: str | None,
    media_server_id: str | None = None,
) -> str | None:
    """仅当媒体服务器 URL 为公网地址且具备有效 ``item_id`` 时，构造 Emby/Jellyfin 直达播放链接。"""
    if not item_id or not str(item_id).strip() or not _is_public_http_url(server_url):
        return None
    assert server_url is not None
    base = server_url.strip().rstrip("/")
    encoded_item = quote(str(item_id).strip(), safe="")
    route = "item" if server_type == "emby" else "details"
    url = f"{base}/web/index.html#!/{route}?id={encoded_item}"
    if media_server_id and str(media_server_id).strip():
        encoded_sid = quote(str(media_server_id).strip(), safe="")
        url = f"{url}&serverId={encoded_sid}"
    return url


_IMDB_ID_RE = re.compile(r"^tt\d+$", re.IGNORECASE)


_HMS_RUNTIME_RE = re.compile(r"^(\d+):(\d{1,2})(?::(\d{1,2}))?$")


def _extract_provider_id_ci(
    mapping: Mapping[str, Any] | None, *keys: str
) -> str | None:
    """大小写不敏感从外部标识字典中提取首个非空 ID 字符串。"""
    if not mapping:
        return None
    normalized_keys = {k.strip().lower() for k in keys}
    for raw_k, raw_v in mapping.items():
        if str(raw_k).strip().lower() in normalized_keys and raw_v is not None:
            text = str(raw_v).strip()
            if text:
                return text
    return None


def _normalize_genres(
    raw_genres: Sequence[str] | str | None, *, limit: int = 5
) -> list[str]:
    """解析并按内置中文类型映射表转换媒体流派列表（去重且保序）。"""
    if not raw_genres:
        return []
    tokens: list[str]
    if isinstance(raw_genres, str):
        tokens = [
            part.strip() for part in re.split(r"[,，/|、]+", raw_genres) if part.strip()
        ]
    else:
        tokens = [str(g).strip() for g in raw_genres if str(g).strip()]
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        mapped = str(genre_mapping.get(token, token)).strip()
        if mapped and mapped not in seen:
            seen.add(mapped)
            result.append(mapped)
            if len(result) >= limit:
                break
    return result


def _format_runtime(
    run_time_ticks: int | None = None,
    run_time: str | None = None,
) -> str:
    """将 Emby/Jellyfin 的 RunTimeTicks（1 秒 = 1e7 ticks）或 HH:MM:SS 格式化为中文片长。"""
    total_minutes: int | None = None
    if (
        isinstance(run_time_ticks, int)
        and not isinstance(run_time_ticks, bool)
        and run_time_ticks > 0
    ):
        total_minutes = max(1, round(run_time_ticks / 600_000_000))
    elif isinstance(run_time, str) and run_time.strip():
        cleaned = run_time.strip()
        match = _HMS_RUNTIME_RE.match(cleaned)
        if match:
            hours = int(match.group(1))
            mins = int(match.group(2))
            secs = int(match.group(3) or 0)
            calc_mins = hours * 60 + mins + (1 if secs >= 30 else 0)
            if calc_mins > 0:
                total_minutes = calc_mins
        else:
            return cleaned
    if total_minutes is None or total_minutes <= 0:
        return ""
    hours, mins = divmod(total_minutes, 60)
    if hours > 0 and mins > 0:
        return f"{hours}小时{mins}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{mins}分钟"


def _build_library_external_links(
    item_type: str,
    *,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    imdb_id: str | None = None,
) -> list[str]:
    """按媒体类型构造 TMDB / TVDB / IMDb 外链 HTML 锚点列表（严格校验 ID 格式防注入）。"""
    is_tv = item_type.strip().lower() in ("series", "season", "episode")
    links: list[str] = []
    clean_tmdb = str(tmdb_id).strip() if tmdb_id is not None else ""
    if clean_tmdb.isdigit():
        tmdb_kind = "tv" if is_tv else "movie"
        tmdb_url = f"https://www.themoviedb.org/{tmdb_kind}/{clean_tmdb}"
        links.append(TelegramMessage.render_html(t'<a href="{tmdb_url}">TMDB</a>'))
    clean_tvdb = str(tvdb_id).strip() if tvdb_id is not None else ""
    if clean_tvdb.isdigit():
        tvdb_kind = "series" if is_tv else "movie"
        tvdb_url = f"https://www.thetvdb.com/dereferrer/{tvdb_kind}/{clean_tvdb}"
        links.append(TelegramMessage.render_html(t'<a href="{tvdb_url}">TVDB</a>'))
    clean_imdb = str(imdb_id).strip() if imdb_id is not None else ""
    if _IMDB_ID_RE.match(clean_imdb):
        imdb_url = f"https://www.imdb.com/title/{clean_imdb}/"
        links.append(TelegramMessage.render_html(t'<a href="{imdb_url}">IMDb</a>'))
    return links


def _extract_item_size_bytes(item: Any) -> int | None:
    """从 Emby / Jellyfin Webhook 或 REST API 模型提取媒体文件字节大小。"""
    if item is None:
        return None
    direct_size = _stream_attr(item, "size", "Size")
    if (
        isinstance(direct_size, int)
        and not isinstance(direct_size, bool)
        and direct_size > 0
    ):
        return direct_size
    raw_sources = _stream_attr(item, "media_sources", "MediaSources")
    if isinstance(raw_sources, list):
        for src in raw_sources:
            src_size = _stream_attr(src, "size", "Size")
            if (
                isinstance(src_size, int)
                and not isinstance(src_size, bool)
                and src_size > 0
            ):
                return src_size
    return None
