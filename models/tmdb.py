from pydantic import BaseModel, Field, field_validator

from core.config import genre_mapping


class TmdbTvSeries(BaseModel):
    id: int
    name: str
    original_name: str
    overview: str
    first_air_date: str
    genre_ids: list[int | str] = Field(default_factory=list)
    genres: list[str] = Field(default_factory=list)
    seasons: list[TmdbSeason] = Field(default_factory=list)

    @field_validator("genre_ids", mode="before")
    @classmethod
    def validate_genre_ids(cls, value):
        if isinstance(value, list):
            return [genre_mapping.get(genre, genre) for genre in value]
        if isinstance(value, str):
            return [genre_mapping.get(value, value)]
        raise ValueError("无效的genre_ids格式，预期的列表或字符串")

    @field_validator("genres", mode="before")
    @classmethod
    def validate_genres(cls, value):
        if isinstance(value, list):
            results = []
            for genre in value:
                key = None
                if isinstance(genre, dict):
                    key = genre.get("id") or genre.get("name")
                else:
                    key = genre

                if key is not None:
                    results.append(genre_mapping.get(key, key))
            return results
        if isinstance(value, str):
            return [genre_mapping.get(value, value)]
        raise ValueError("类型格式、预期列表或字符串无效")

    @field_validator("seasons", mode="before")
    @classmethod
    def validate_seasons(cls, value):
        if isinstance(value, list):
            return [TmdbSeason.model_validate(season) for season in value]
        return []


class TmdbEpisode(BaseModel):
    id: int
    name: str
    overview: str
    media_type: str | None = None
    air_date: str | None = None
    episode_number: int
    episode_type: str
    runtime: int | None = None
    season_number: int
    show_id: int | None = None
    vote_average: float | None = None
    vote_count: int | None = None


class TmdbSeason(BaseModel):
    _id: str | None = None
    air_date: str | None = None
    name: str
    overview: str
    id: int
    season_number: int
    vote_average: float | None = None
    episodes: list[TmdbEpisode] = Field(default_factory=list)

    @field_validator("episodes", mode="before")
    @classmethod
    def validate_episodes(cls, value):
        if isinstance(value, list):
            return [TmdbEpisode.model_validate(episode) for episode in value]
        return []

    def find_aired_on(self, air_date: str, number: int | None) -> TmdbEpisode | None:
        """按首播日期查找单集；同日播出多集时须集号一致，无法确定时返回 ``None``。"""
        matches = [ep for ep in self.episodes if ep.air_date == air_date]
        if len(matches) > 1:
            matches = [ep for ep in matches if ep.episode_number == number]
        return matches[0] if len(matches) == 1 else None


class TmdbFindPayload(BaseModel):
    tv_results: list[TmdbTvSeries] = Field(default_factory=list)
    tv_episode_results: list[TmdbEpisode] = Field(default_factory=list)

    @field_validator("tv_results", mode="before")
    @classmethod
    def validate_tv_results(cls, value):
        if isinstance(value, list):
            return [TmdbTvSeries.model_validate(tv) for tv in value]
        if isinstance(value, dict):
            return [TmdbTvSeries.model_validate(value)]
        raise ValueError("tv_results 格式无效，需要列表或字典")

    @field_validator("tv_episode_results", mode="before")
    @classmethod
    def validate_tv_episode_results(cls, value):
        if isinstance(value, list):
            return [TmdbEpisode.model_validate(episode) for episode in value]
        if isinstance(value, dict):
            return [TmdbEpisode.model_validate(value)]
        raise ValueError("tv_episode_results 格式、预期列表或字典无效")


class TmdbMovie(BaseModel):
    id: int
    imdb_id: str | None = None
    origin_country: list[str] = Field(default_factory=list)
    original_language: str
    original_title: str
    overview: str
    popularity: float | None = None
    poster_path: str | None = None
    release_date: str
    runtime: int | None = None
    status: str
    title: str
    vote_average: float | None = None
    vote_count: int | None = None
    genres: list[str] = Field(default_factory=list)

    @field_validator("genres", mode="before")
    @classmethod
    def validate_genres(cls, value):
        if isinstance(value, list):
            results = []
            for genre in value:
                key = None
                if isinstance(genre, dict):
                    key = genre.get("id") or genre.get("name")
                else:
                    key = genre

                if key is not None:
                    results.append(genre_mapping.get(key, key))
            return results
        if isinstance(value, str):
            return [genre_mapping.get(value, value)]
        raise ValueError("类型格式、预期列表或字符串无效")


TmdbTvSeries.model_rebuild()
TmdbEpisode.model_rebuild()
TmdbSeason.model_rebuild()
TmdbFindPayload.model_rebuild()
TmdbMovie.model_rebuild()
