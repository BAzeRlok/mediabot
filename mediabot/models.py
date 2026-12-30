from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Positive = Annotated[int, Field(gt=0, le=2_147_483_647)]
Small = Annotated[int, Field(ge=0, le=300)]
Short = Annotated[str, Field(min_length=1, max_length=128)]
Query = Annotated[str, Field(min_length=1, max_length=220)]
Token = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{16}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")]
JellyID = Annotated[str, Field(pattern=r"^[0-9a-fA-F-]{32,36}$")]
SessionID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Kind = Literal["movie", "series"]
Year = Annotated[int, Field(ge=1880, le=2200)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Search(Model):
    kind: Kind
    query: Query
    year: Year | None = None


class MediaTitle(Model):
    query: Query
    year: Year | None = None


class SeriesDownloads(MediaTitle):
    unit: Literal["seasons", "episodes"] = "seasons"


class ArrRead(Model):
    kind: Kind
    view: Literal["list", "detail", "profiles", "roots", "queue", "history", "missing", "cutoff", "episodes"]
    target: Positive | None = None
    season: Small | None = None
    page: Annotated[int, Field(ge=1, le=100)] = 1


class Calendar(Model):
    kind: Kind | Literal["all"] = "all"
    offset: Annotated[int, Field(ge=0, le=365)] = 0
    days: Annotated[int, Field(ge=1, le=31)] = 7


class Releases(Model):
    kind: Kind | Literal["indexers"]
    target: Positive | None = None
    query: Query | None = None
    episode: bool = False
    resolution: Short | None = None
    codec: Short | None = None
    language: Short | None = None
    audio: Short | None = None
    video: Short | None = None
    source: Short | None = None
    min_seeds: Annotated[int, Field(ge=0, le=100000)] | None = None
    max_gib: Annotated[float, Field(gt=0, le=5000)] | None = None
    sort: Literal["relevant", "seeders"] = "relevant"


class Library(Model):
    mode: Literal["search", "recent", "detail", "resume", "next", "history", "favorites", "similar",
                  "recommend", "sessions"] = "search"
    kind: Literal["Movie", "Series"] | None = None
    query: Query | None = None
    genre: Short | None = None
    person: Short | None = None
    target: JellyID | None = None
    days: Annotated[int, Field(ge=1, le=365)] | None = None
    maximum: Annotated[int, Field(ge=1, le=15)] = 5
    max_minutes: Annotated[int, Field(ge=1, le=500)] | None = None


class Downloads(Model):
    view: Literal["list", "speed", "detail", "categories", "tags", "errors"] = "list"
    target: Hash | None = None
    query: Query | None = None


class Server(Model):
    view: Literal["status", "disk", "disk_summary", "files", "unimported", "indexers"] = "status"


class AddMedia(Model):
    kind: Kind
    external_id: Positive
    profile_id: Positive
    root_id: Positive
    monitored: bool = True
    season: Small | None = None
    series_type: Literal["standard", "anime", "daily"] | None = None


class ReleaseClarification(Model):
    text: Annotated[str, Field(min_length=1, max_length=900)]
    quality: Literal["2160p", "1440p", "1080p", "720p", "576p", "480p"] | None = None
    preferred: bool = False
    no_hdr: bool | None = None


class AcquisitionTarget(Model):
    kind: Kind
    external_id: Positive
    root_id: Positive
    root_path: Annotated[str, Field(min_length=1, max_length=1024)]
    profile_id: Positive
    season: Small | None
    item_id: Positive | None
    media_title: Query | None = None


class MonitoringPlan(AcquisitionTarget):
    monitor_only: Literal[True]


class AcquisitionPlan(AcquisitionTarget):
    release_guid: Annotated[str, Field(min_length=1, max_length=2048)]
    indexer: Short
    release_title: Annotated[str, Field(min_length=1, max_length=1024)]
    size: Annotated[int, Field(gt=0)]
    manual_quality: bool = False
    manual_seeds: bool = False
    redownload: bool = False
    quality: Short | None = None
    no_hdr: bool = False
    release_topic: Annotated[str, Field(max_length=400)] | None = None
    prowlarr_indexer_id: Positive | None = None
    prowlarr_query: Query | None = None
    import_category: Annotated[str, Field(min_length=1, max_length=220)] | None = None
    info_hash: Hash | None = None
    queue_title: Annotated[str, Field(min_length=1, max_length=1024)] | None = None
    monitor: bool = False
    arr_first: bool = False


MAX_ACQUISITION_PLANS = 100
AcquisitionStep = AcquisitionPlan | MonitoringPlan


class AcquisitionBatch(Model):
    plans: list[AcquisitionStep] = Field(min_length=1, max_length=MAX_ACQUISITION_PLANS)


class MediaAction(Model):
    kind: Kind
    target: Positive
    operation: Literal["refresh", "rename", "search", "missing", "cutoff", "monitor", "profile", "delete"]
    season: Small | None = None
    episode_id: Positive | None = None
    monitored: bool | None = None
    all_seasons: bool = False
    profile_id: Positive | None = None
    delete_files: bool = False


class TorrentAction(Model):
    target: Hash
    operation: Literal["pause", "resume", "recheck", "force", "delete", "priority_up", "priority_down",
                       "download_limit", "upload_limit", "category", "tag"]
    enabled: bool = True
    delete_files: bool = False
    limit: Annotated[int, Field(ge=0, le=1_000_000_000)] | None = None
    value: Short | None = None


class Playback(Model):
    session: SessionID
    command: Literal["Pause", "Unpause", "Stop", "NextTrack", "PreviousTrack"]


class Grab(Model):
    token: Token


class Scan(Model):
    pass


class Preferences(Model):
    preferred: list[Short] | None = Field(default=None, max_length=15)
    quality_priority: list[Short] | None = Field(default=None, max_length=15)
    preferred_voiceovers: list[Short] | None = Field(default=None, max_length=15)
    preferred_groups: list[Short] | None = Field(default=None, max_length=15)
    avoid_groups: list[Short] | None = Field(default=None, max_length=15)
    favorite_genres: list[Short] | None = Field(default=None, max_length=15)
    favorite_actors: list[Short] | None = Field(default=None, max_length=15)
    audio_preference: Literal["ru", "original", "any"] | None = None
    min_seeds: Annotated[int, Field(ge=0, le=100000)] | None = None
    max_movie_gib: Annotated[float, Field(gt=0, le=5000)] | None = None
    max_episode_gib: Annotated[float, Field(gt=0, le=5000)] | None = None
    voice_reply: bool | None = None
    tts_voice: Short | None = None
    google_tts_voice: Short | None = None
    deepseek_tts_voice: Short | None = None
    stt_language: Literal["ru", "en"] | None = None
    stt_priority: Literal["api", "local"] | None = None
    tts_priority: Literal["api", "local"] | None = None
    jellyfin_user: JellyID | Literal["default"] | None = None
    ai_prompt: Annotated[str, Field(min_length=1, max_length=3000)] | None = None
    direct_release: bool | None = None
    notifications: list[Literal["downloads", "imports", "episodes", "library", "disk", "services",
                                "indexers", "ai", "summary"]] | None = Field(default=None, max_length=9)
    quiet_from: Annotated[int, Field(ge=0, le=23)] | None = None
    quiet_to: Annotated[int, Field(ge=0, le=23)] | None = None
    daily_hour: Annotated[int, Field(ge=0, le=23)] | None = None
    weekly_hour: Annotated[int, Field(ge=0, le=23)] | None = None
