from typing import override

import httpx2

from clients.metadata_client import fetch_with_cache
from clients.tvdb_client import TvdbClient
from models.tvdb import TvdbEpisodesData, TvdbPayload, TvdbSeriesData


class CachedTvdbClient(TvdbClient):
    """带缓存的 TVDB 客户端"""

    def __init__(
        self, client: httpx2.AsyncClient, api_key: str, cache_ttl: int = 86400 * 7
    ):
        super().__init__(client, api_key)
        self.cache_ttl = cache_ttl  # 默认缓存 7 天

    @override
    async def episodes_translations(
        self, episode_id: int, language: str = "zho"
    ) -> TvdbPayload | None:
        fetch = super().episodes_translations
        return await fetch_with_cache(
            f"tvdb:episode:{episode_id}:translations:{language}",
            TvdbPayload,
            self.cache_ttl,
            lambda: fetch(episode_id, language),
        )

    @override
    async def episodes_extended(self, episode_id: int) -> TvdbEpisodesData | None:
        fetch = super().episodes_extended
        return await fetch_with_cache(
            f"tvdb:episode:{episode_id}:extended",
            TvdbEpisodesData,
            self.cache_ttl,
            lambda: fetch(episode_id),
        )

    @override
    async def seasons_translations(
        self, season_id: int, language: str = "zho"
    ) -> TvdbPayload | None:
        fetch = super().seasons_translations
        return await fetch_with_cache(
            f"tvdb:season:{season_id}:translations:{language}",
            TvdbPayload,
            self.cache_ttl,
            lambda: fetch(season_id, language),
        )

    @override
    async def seasons_extended(self, season_id: int) -> TvdbPayload | None:
        fetch = super().seasons_extended
        return await fetch_with_cache(
            f"tvdb:season:{season_id}:extended",
            TvdbPayload,
            self.cache_ttl,
            lambda: fetch(season_id),
        )

    @override
    async def series_extended(
        self, series_id: int, meta: str = "translations"
    ) -> TvdbSeriesData | None:
        fetch = super().series_extended
        return await fetch_with_cache(
            f"tvdb:series:{series_id}:extended:{meta}",
            TvdbSeriesData,
            self.cache_ttl,
            lambda: fetch(series_id, meta),
        )

    @override
    async def series_translations(
        self, series_id: int, language: str = "zho"
    ) -> TvdbPayload | None:
        fetch = super().series_translations
        return await fetch_with_cache(
            f"tvdb:series:{series_id}:translations:{language}",
            TvdbPayload,
            self.cache_ttl,
            lambda: fetch(series_id, language),
        )
