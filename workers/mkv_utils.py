import asyncio
import contextlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

import aiofiles.os as aio_os
from loguru import logger

PROBE_TIMEOUT_SECONDS = 300.0
MERGE_TIMEOUT_SECONDS = 4 * 3600.0
_DURATION_TOLERANCE_SECONDS = 10.0
_CHINESE_LANGUAGES = frozenset({"chi", "zho", "zh", "cmn", "yue"})
_UNKNOWN_LANGUAGES = frozenset({"", "und"})


async def _run_mkvmerge(*args: str, timeout_seconds: float) -> tuple[str, str | None]:
    """执行 mkvmerge，返回 ``(标准输出, 错误信息)``。

    退出码 1 表示已完成但有警告，视为成功；超时或任务取消时终止子进程，避免其在后台继续写入。
    """
    process = await asyncio.create_subprocess_exec(
        "mkvmerge",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            raw_out, raw_err = await process.communicate()
    except TimeoutError:
        return "", f"mkvmerge 执行超过 {timeout_seconds:.0f} 秒，已终止"
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()

    stdout = raw_out.decode(errors="replace")
    if process.returncode not in (0, 1):
        detail = raw_err.decode(errors="replace").strip() or stdout.strip()
        return stdout, f"mkvmerge 执行失败 (code={process.returncode}): {detail}"
    if process.returncode == 1:
        logger.warning("mkvmerge 完成但有警告: {}", stdout.strip()[-500:])
    return stdout, None


async def _probe_mkv_json(
    file_path: Path,
) -> tuple[dict[str, Any] | None, str | None]:
    """调用 mkvmerge -J 探测 MKV 元数据，返回 (JSON 数据, 错误信息)"""
    stdout, err = await _run_mkvmerge(
        "-J", str(file_path), timeout_seconds=PROBE_TIMEOUT_SECONDS
    )
    if err is not None:
        return None, err

    try:
        return json.loads(stdout), None
    except json.JSONDecodeError as e:
        return None, f"无法解析 mkvmerge JSON 输出: {e}"


def _duration_seconds(mkv_json: dict[str, Any]) -> float:
    """读取音视频时长（秒）；未记录时长时返回 ``0``。

    容器时长取最长的轨道，待移除的字幕可能比视频更长，因此优先采用音视频轨道自己的时长。
    """
    properties = mkv_json.get("container", {}).get("properties", {})
    container = float(properties.get("duration") or 0) / 1e9
    tracks = [
        _parse_track_duration(track.get("properties", {}).get("tag_duration"))
        for track in mkv_json.get("tracks", [])
        if track.get("type") != "subtitles"
    ]
    longest = max(tracks, default=0.0)
    return min(container, longest) if longest else container


def _parse_track_duration(raw: str | None) -> float:
    """解析形如 ``00:45:10.123000000`` 的轨道时长；缺失或无效时返回 ``0``。"""
    try:
        hours, minutes, seconds = str(raw or "").split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except ValueError:
        return 0.0


async def get_mkv_info(
    episode_path: Path,
    *,
    stability_wait: float = 2.0,
    timeout: float = 600.0,  # noqa: ASYNC109 - 显式保留 timeout 参数以兼容调用方
) -> dict[str, Any] | None:
    """获取 MKV 文件的轨道、附件信息与时长（秒），确保文件存在且大小稳定后再进行处理"""
    start_time = time.time()
    if not await aio_os.path.exists(episode_path):
        logger.debug("正在等待 {} 存在...", episode_path)
    while not await aio_os.path.exists(episode_path):
        if time.time() - start_time > timeout:
            logger.error("超时：文件 {} 从未出现。", episode_path)
            return None
        await asyncio.sleep(min(5.0, max(0.05, stability_wait)))

    last_size = -1
    stable_checks = 0
    stable_checks_required = 3  # 连续3次检查文件大小不变才认为文件稳定
    while stable_checks < stable_checks_required:
        if time.time() - start_time > timeout:
            logger.error("超时：文件 {} 从未稳定。", episode_path)
            return None

        try:
            current_size = await aio_os.path.getsize(episode_path)
        except FileNotFoundError:
            last_size = -1
            stable_checks = 0
            await asyncio.sleep(stability_wait)
            continue

        if current_size == last_size and current_size > 0:
            stable_checks += 1
        else:
            stable_checks = 0

        last_size = current_size
        await asyncio.sleep(stability_wait)

    mkvinfo_json, err = await _probe_mkv_json(episode_path)
    if mkvinfo_json is None:
        logger.error("在 {} 上运行 mkvmerge -J 时出错：{}", episode_path, err)
        return None

    tracks = [
        {
            "id": track.get("id"),
            "type": track.get("type"),
            "language": track.get("properties", {}).get("language"),
            "language_ietf": track.get("properties", {}).get("language_ietf"),
            "name": track.get("properties", {}).get("track_name"),
        }
        for track in mkvinfo_json.get("tracks", [])
    ]
    attachments = [
        {
            "id": attachment.get("id"),
            "name": attachment.get("file_name"),
            "type": attachment.get("content_type"),
        }
        for attachment in mkvinfo_json.get("attachments", [])
    ]
    return {
        "tracks": tracks,
        "attachments": attachments,
        "duration": _duration_seconds(mkvinfo_json),
    }


async def _verify_merged_output(
    output_path: Path, expected_non_sub_count: int, source_duration: float
) -> tuple[bool, str | None]:
    """验证独立生成的输出 MKV 文件是否完整可用"""
    if not await aio_os.path.exists(output_path):
        return False, f"输出文件不存在: {output_path}"

    try:
        out_size = await aio_os.path.getsize(output_path)
    except OSError as e:
        return False, f"无法读取输出文件大小: {e}"

    if out_size <= 0:
        return False, "输出文件大小为 0"

    out_json, err = await _probe_mkv_json(output_path)
    if out_json is None:
        return False, f"输出文件格式校验失败: {err}"

    out_tracks = out_json.get("tracks", [])
    if not out_tracks:
        return False, "输出文件未包含任何有效轨道"

    out_non_sub_count = sum(
        1 for track in out_tracks if track.get("type") != "subtitles"
    )
    if out_non_sub_count < expected_non_sub_count:
        return (
            False,
            f"输出文件非字幕轨道数量异常（期望至少 {expected_non_sub_count}，实际 {out_non_sub_count}）",
        )

    # mkvmerge 遇到损坏的源文件时仍可能以成功状态结束，但只写出前面一段
    out_duration = _duration_seconds(out_json)
    tolerance = max(_DURATION_TOLERANCE_SECONDS, source_duration * 0.01)
    if out_duration < source_duration - tolerance:
        return (
            False,
            f"输出文件时长不足（原文件 {source_duration:.0f} 秒，实际 {out_duration:.0f} 秒），原文件可能已损坏",
        )

    return True, None


def _cleanup_temp_file(temp_path: Path) -> None:
    """安全清理临时输出文件，避免残留污染媒体目录"""
    try:
        if temp_path.exists():
            temp_path.unlink()
    except OSError as e:
        logger.warning("清理 MKV 临时文件失败 {}: {}", temp_path, e)


def _should_keep_subtitle(track: dict[str, Any]) -> bool:
    """判断字幕轨道是否保留：中文轨道，以及未标注语言、无法确认不是中文的轨道。"""
    ietf = str(track.get("language_ietf") or "").lower()
    language = str(track.get("language") or "").lower()
    if ietf.partition("-")[0] in _CHINESE_LANGUAGES or language in _CHINESE_LANGUAGES:
        return True
    return language in _UNKNOWN_LANGUAGES and ietf in _UNKNOWN_LANGUAGES


def _file_identity(path: Path) -> tuple[int, int, int]:
    """返回用于判断文件是否被替换或改写的标识 ``(inode, 大小, 修改时间)``。"""
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _replace_if_unchanged(
    output_path: Path, target_path: Path, identity: tuple[int, int, int]
) -> bool:
    """原文件自处理开始后未变化时，以输出文件原子替换并沿用其权限；已变化则不替换。"""
    try:
        if _file_identity(target_path) != identity:
            return False
    except FileNotFoundError:
        return False
    shutil.copymode(target_path, output_path)
    output_path.replace(target_path)
    return True


async def mkv_merge(
    episode_path: Path,
    *,
    stability_wait: float = 2.0,
    timeout: float = 600.0,  # noqa: ASYNC109 - 显式保留 timeout 参数以兼容调用方
) -> tuple[bool, str | None]:
    """安全清理 MKV 冗余字幕：先校验路径与目录权限，再生成并验证独立输出文件，最后原子替换原文件

    Args:
        episode_path (Path): MKV 文件本地路径

    Returns:
        tuple[bool, str | None]: (是否成功或无需处理, 失败时的可诊断错误信息)
    """
    try:
        err = await _clean_subtitles(
            episode_path, stability_wait=stability_wait, timeout_seconds=timeout
        )
    except OSError as e:
        err = f"处理失败: {e}"
    if err is None:
        return True, None
    logger.error("{}: {}（原文件保持完整）", episode_path, err)
    return False, err


async def _clean_subtitles(
    episode_path: Path, *, stability_wait: float, timeout_seconds: float
) -> str | None:
    """清理冗余字幕，返回失败原因；成功或无需处理时返回 ``None``。"""
    if not await aio_os.path.exists(episode_path):
        return f"目标文件不存在（请检查路径映射）: {episode_path}"

    # 权限预检：目录写/执行权限或文件读写权限不足时，绝不尝试破坏性处理或替换
    if not os.access(episode_path.parent, os.W_OK | os.X_OK) or not os.access(
        episode_path, os.R_OK | os.W_OK
    ):
        return f"目录或文件权限不足，已拒绝处理: {episode_path}"

    mkv_info = await get_mkv_info(
        episode_path, stability_wait=stability_wait, timeout=timeout_seconds
    )
    if mkv_info is None:
        return f"无法获取 MKV 轨道信息（文件未就绪或损坏）: {episode_path}"
    identity = await asyncio.to_thread(_file_identity, episode_path)

    tracks = mkv_info["tracks"]
    subtitle_tracks = [t for t in tracks if t.get("type") == "subtitles"]
    kept_tracks = [t for t in subtitle_tracks if _should_keep_subtitle(t)]
    if len(kept_tracks) == len(subtitle_tracks):
        logger.debug("{} 中没有需要清理的字幕，正在跳过合并", episode_path)
        return None

    if kept_tracks:
        # 保留中文与未标注语言的字幕、全部非字幕轨道和附件
        track_ids = ",".join(str(track["id"]) for track in kept_tracks)
        options = ["--subtitle-tracks", track_ids]
    else:
        options = ["--no-subtitles", "--no-attachments"]

    # 在同目录生成独立临时输出文件，确保校验通过后可同一文件系统原子替换
    output_path = episode_path.with_name(
        f".{episode_path.stem}.merging.{os.getpid()}.{int(time.time())}.mkv"
    )
    try:
        _, err = await _run_mkvmerge(
            "-o",
            str(output_path),
            *options,
            str(episode_path),
            timeout_seconds=MERGE_TIMEOUT_SECONDS,
        )
        if err is not None:
            return err

        verified, verify_err = await _verify_merged_output(
            output_path, len(tracks) - len(subtitle_tracks), mkv_info["duration"]
        )
        if not verified:
            return f"独立输出文件校验失败: {verify_err}"

        if await asyncio.to_thread(
            _replace_if_unchanged, output_path, episode_path, identity
        ):
            logger.info("已成功生成、验证并安全替换 MKV 文件: {}", episode_path)
        else:
            # 通常是 Arr 升级了文件，新文件会由其自身的 Webhook 触发处理
            logger.warning("处理期间原文件已被更新或移除，放弃替换: {}", episode_path)
        return None
    finally:
        # 替换成功后临时文件已不存在；失败、超时或取消时在此清理
        _cleanup_temp_file(output_path)
