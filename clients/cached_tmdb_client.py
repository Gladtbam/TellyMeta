from typing import override

import httpx2

from clients.metadata_client import fetch_with_cache
from clients.tmdb_client import TmdbClient
from models.tmdb import TmdbFindPayload, TmdbMovie, TmdbSeason, TmdbTvSeries


class CachedTmdbClient(TmdbClient):
    """带缓存的 TMDB 客户端"""

    def __init__(
        self, client: httpx2.AsyncClient, api_key: str, cache_ttl: int = 86400 * 7
    ):
        super().__init__(client, api_key)
        self.cache_ttl = cache_ttl  # 默认缓存 7 天

    @override
    async def find_info_by_external_id(
        self, external_source: str, external_id: str
    ) -> TmdbFindPayload | None:
        fetch = super().find_info_by_external_id
        return await fetch_with_cache(
            f"tmdb:find:{external_source}:{external_id}",
            TmdbFindPayload,
            self.cache_ttl,
            lambda: fetch(external_source, external_id),
        )

    @override
    async def get_tv_series_details(self, tmdb_id: int) -> TmdbTvSeries | None:
        fetch = super().get_tv_series_details
        return await fetch_with_cache(
            f"tmdb:tv:{tmdb_id}",
            TmdbTvSeries,
            self.cache_ttl,
            lambda: fetch(tmdb_id),
        )

    @override
    async def get_tv_seasons_details(
        self, tmdb_id: int, season_number: int
    ) -> TmdbSeason | None:
        fetch = super().get_tv_seasons_details
        return await fetch_with_cache(
            f"tmdb:tv:{tmdb_id}:season:{season_number}",
            TmdbSeason,
            self.cache_ttl,
            lambda: fetch(tmdb_id, season_number),
        )

    @override
    async def get_movie_details(self, tmdb_id: int) -> TmdbMovie | None:
        fetch = super().get_movie_details
        return await fetch_with_cache(
            f"tmdb:movie:{tmdb_id}",
            TmdbMovie,
            self.cache_ttl,
            lambda: fetch(tmdb_id),
        )
