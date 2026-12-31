import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import SubtitleUpload


class SubtitleUploadRepository:
    """媒体库中的字幕由谁上传的记录。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_user(self, user_id: int) -> dict[str, str]:
        """返回用户上传过的字幕：文件路径 -> 写入时的内容哈希。"""
        rows = await self.session.execute(
            select(SubtitleUpload.path, SubtitleUpload.content_hash).where(
                SubtitleUpload.user_id == user_id
            )
        )
        return {row.path: row.content_hash for row in rows}

    async def save(self, user_id: int, files: dict[str, str]) -> None:
        """记录本次写入的字幕；同一路径以最后一次写入的用户为准。"""
        now = utc_now()
        for path, content_hash in files.items():
            await self.session.merge(
                SubtitleUpload(
                    path_hash=hashlib.sha256(path.encode()).hexdigest(),
                    path=path,
                    user_id=user_id,
                    content_hash=content_hash,
                    uploaded_at=now,
                )
            )
        await self.session.commit()
