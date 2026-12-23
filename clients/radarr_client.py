from collections.abc import AsyncGenerator

from clients.arr_client import ArrClient
from clients.base_client import list_parser
from models.radarr import (
    AddMovieMethod,
    AddMovieOptions,
    MonitorTypes,
    MovieResource,
    MovieStatusType,
    QualityProfileResource,
    RootFolderResource,
)


class RadarrClient(ArrClient[RootFolderResource, QualityProfileResource]):
    """Radarr v3 API 客户端"""

    _root_folder_model = RootFolderResource
    _quality_profile_model = QualityProfileResource

    def _localize_paths(self, movie: MovieResource) -> MovieResource:
        """将电影目录与已有文件路径原地转换为本地路径。"""
        movie.path = self.to_local_path(movie.path)
        if movie.movieFile:
            movie.movieFile.path = self.to_local_path(movie.movieFile.path)
        return movie

    async def lookup_by_tmdb(self, tmdb_id: int) -> MovieResource | None:
        """根据 TMDB ID 查找 The Movie Database 获取的电影信息。
        Args:
            tmdb_id (int): TMDB 电影 ID。
        Returns:
            MovieResource | None: 返回电影信息，如果查询失败则返回 None。
        """
        url = "/api/v3/movie/lookup/tmdb"
        params = {"tmdbId": tmdb_id}
        movie = await self.get(url, params=params, response_model=MovieResource)
        if movie:
            movie.path = self.to_local_path(movie.path)
        return movie

    async def lookup(self, term: str) -> AsyncGenerator[MovieResource]:
        """根据电影名称查找 Radarr 中的电影信息。
        Args:
            term (str): 电影名称。
        Returns:
            AsyncGenerator[MovieResource, None]: 返回电影信息的生成器。
        """
        url = "/api/v3/movie/lookup"
        params = {"term": term}
        response = await self.get(
            url,
            params=params,
            parser=list_parser(MovieResource),
        )
        if response is None:
            return

        for movie in response:
            movie.path = self.to_local_path(movie.path)
            yield movie

    async def get_movie_by_tmdb(self, tmdb_id: int) -> MovieResource | None:
        """根据 TMDB ID 获取 Radarr 中的电影信息。
        Args:
            tmdb_id (int): TMDB 电影 ID。
        Returns:
            MovieResource | None: 返回电影信息，如果查询失败则返回 None。
        """
        url = "/api/v3/movie"
        params = {"tmdbId": tmdb_id}
        response = await self.get(
            url,
            params=params,
            parser=list_parser(MovieResource),
        )

        if response and response[0]:
            return self._localize_paths(response[0])
        return None

    async def post_movie(self, movie_resource: MovieResource) -> MovieResource | None:
        """向 Radarr 添加电影。
        Args:
            movie_resource (MovieResource): 要添加的电影信息。
        Returns:
            MovieResource | None: 返回添加后的电影信息，如果添加失败则返回 None。
        """
        url = "/api/v3/movie"
        movie_resource.monitored = True
        movie_resource.minimumAvailability = MovieStatusType.released
        movie_resource.addOptions = AddMovieOptions(
            ignoreEpisodesWithFiles=False,
            ignoreEpisodesWithoutFiles=False,
            monitor=MonitorTypes.movieOnly,
            searchForMovie=True,
            addMethod=AddMovieMethod.manual,
        )

        return await self.post(
            url,
            json=movie_resource.model_dump(exclude_unset=True, mode="json"),
            response_model=MovieResource,
        )

    async def get_all_movies(self) -> list[MovieResource] | None:
        """获取 Radarr 中的所有电影信息。"""
        url = "/api/v3/movie"
        response = await self.get(
            url,
            parser=list_parser(MovieResource),
        )

        for movie in response or ():
            self._localize_paths(movie)
        return response
