from collections.abc import AsyncGenerator

from clients.arr_client import ArrClient
from clients.base_client import list_parser
from models.sonarr import (
    AddSeriesOptions,
    EpisodeResource,
    MonitorTypes,
    QualityProfileResource,
    RootFolderResource,
    SeriesResource,
)


class SonarrClient(ArrClient[RootFolderResource, QualityProfileResource]):
    """Sonarr v3 API 客户端"""

    _root_folder_model = RootFolderResource
    _quality_profile_model = QualityProfileResource

    async def lookup(self, term: str) -> AsyncGenerator[SeriesResource]:
        """根据电视剧名称查找 The TVDB 获取的剧集信息。
        Args:
            term (str): 电视剧名称。
        Returns:
            AsyncGenerator[SeriesResource, None]: 返回剧集信息的生成器。
        """
        url = "/api/v3/series/lookup"
        params = {"term": term}
        response = await self.get(
            url,
            params=params,
            parser=list_parser(SeriesResource),
        )
        if response is None:
            return

        for serie in response:
            serie.path = self.to_local_path(serie.path)
            yield serie

    async def get_series_by_tvdb(self, tvdb_id: int) -> SeriesResource | None:
        """根据 TVDB ID 获取 Sonarr 中的剧集信息。
        Args:
            tvdb_id (int): TVDB 剧集 ID。
        Returns:
            SeriesResource | None: 返回剧集信息，如果查询失败则返回 None。
        """
        url = "/api/v3/series"
        params = {"tvdbId": tvdb_id, "includeSeasonImages": "true"}
        response = await self.get(
            url,
            params=params,
            parser=list_parser(SeriesResource),
        )

        if response and response[0]:
            series = response[0]
            series.path = self.to_local_path(series.path)
            return series
        return None

    async def get_episode_by_series_id(
        self, series_id: int
    ) -> list[EpisodeResource] | None:
        """根据剧集 ID 获取 Sonarr 中的剧集的所有剧集信息。
        Args:
            series_id (int): 剧集 ID。
        Returns:
            list[EpisodeResource] | None: 返回剧集的所有剧集信息的列表，如果查询失败则返回 None。
        """
        url = "/api/v3/episode"
        params = {
            "seriesId": series_id,
            "includeSeries": "true",
            "includeEpisodeFile": "true",
            "includeImages": "true",
        }
        episodes = await self.get(
            url,
            params=params,
            parser=list_parser(EpisodeResource),
        )

        if episodes:
            for ep in episodes:
                if ep.series:
                    ep.series.path = self.to_local_path(ep.series.path)
                if ep.episodeFile:
                    ep.episodeFile.path = self.to_local_path(ep.episodeFile.path)
        return episodes

    async def post_series(
        self, series_resource: SeriesResource
    ) -> SeriesResource | None:
        """添加新剧集到 Sonarr。
        Args:
            series_data (dict): 包含剧集信息的字典。
        Returns:
            SeriesResource | None: 返回添加的剧集信息，如果添加失败则返回 None。
        """
        url = "/api/v3/series"
        series_resource.addOptions = AddSeriesOptions(
            ignoreEpisodesWithFiles=True,
            ignoreEpisodesWithoutFiles=False,
            monitor=MonitorTypes.all,
            searchForMissingEpisodes=True,
            searchForCutoffUnmetEpisodes=False,
        )
        series_resource.monitored = True
        series_resource.seasonFolder = True

        return await self.post(
            url,
            json=series_resource.model_dump(exclude_unset=True, mode="json"),
            response_model=SeriesResource,
        )

    async def get_all_series(self) -> list[SeriesResource] | None:
        """获取 Sonarr 中的所有剧集信息。
        Returns:
            list[SeriesResource] | None: 返回所有剧集信息的列表，如果查询失败则返回 None。
        """
        url = "/api/v3/series"
        series_list = await self.get(
            url,
            parser=list_parser(SeriesResource),
        )

        if series_list:
            for series in series_list:
                series.path = self.to_local_path(series.path)
        return series_list
