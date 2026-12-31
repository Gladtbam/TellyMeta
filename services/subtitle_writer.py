"""把字幕写入媒体库：用户只能替换自己上传的，管理员可以替换任何同名字幕。"""

import contextlib
import hashlib
import secrets
import shutil
from pathlib import Path

from loguru import logger


def _hash_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class SubtitleWriter:
    """处理一个压缩包期间的写入，并记录写入了哪些文件。"""

    def __init__(
        self, owned: dict[str, str] | None = None, *, can_replace_any: bool = False
    ) -> None:
        # 均为文件路径 -> 内容哈希
        self.owned = owned or {}
        self.written: dict[str, str] = {}
        self.can_replace_any = can_replace_any
        self.replaced = 0
        self.replaced_others = 0

    def write(self, src: Path, dst: Path) -> str | None:
        """写入一个字幕，返回未写入的原因；成功时返回 ``None``。"""
        path = str(dst)
        if path in self.written:
            return f"跳过 {src.name}: 压缩包内有多个文件对应 {dst.name}，只写入第一个"

        is_replacing = dst.exists()
        refusal = self._replace_refusal(dst) if is_replacing else None
        if refusal and not self.can_replace_any:
            return f"跳过: 已存在文件 {dst.name}，{refusal}"

        # 替换时先写入临时文件，中途失败也不会损坏原来的字幕
        target = (
            dst.with_name(f".subtitle-{secrets.token_hex(8)}.tmp")
            if is_replacing
            else dst
        )
        try:
            # 仅复制内容：部分网络文件系统不支持复制属性或 chmod，不应因此判定失败
            shutil.copyfile(src, target)
            try:
                target.chmod(0o644)
            except OSError as e:
                logger.warning("设置字幕文件权限失败 {}: {}", dst, e)
            if is_replacing:
                target.replace(dst)
        except OSError as e:
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
            logger.error("写入字幕文件失败 {}: {}", dst, e)
            return f"文件写入失败: {e.strerror or type(e).__name__}"

        self.written[path] = _hash_file(src)
        self.replaced += is_replacing
        self.replaced_others += refusal is not None
        return None

    def describe_replaced(self) -> str:
        """结果消息中的替换数量；没有替换时为空。"""
        if not self.replaced:
            return ""
        others = self.replaced_others
        note = f"，包括 {others} 个不是您上传或被改动过的" if others else ""
        return f"（其中替换 {self.replaced} 个{note}）"

    def _replace_refusal(self, dst: Path) -> str | None:
        """已有的字幕不是该用户上传的，或上传后被改动过时，返回普通用户不能替换的原因。"""
        content_hash = self.owned.get(str(dst))
        if content_hash is None:
            return "没有您的上传记录，不能替换"
        if _hash_file(dst) != content_hash:
            return "上传后被改动过，不能替换"
        return None
