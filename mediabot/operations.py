import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo

from . import files, models as m
from .acquisition import Acquisition, Request, jellyfin_format, release_metadata
from .availability import jellyfin_episodes, jellyfin_title, nearby_titles, same_media
from .clients.ai import ChatAPI
from .clients.arr import Arr, records
from .clients.http import ServiceError
from .clients.jellyfin import Jellyfin, played_at
from .clients.prowlarr import Prowlarr, filter_releases, qb_client_categories
from .clients.qb import QBittorrent
from .cloud_voice import CloudVoice
from .db import ACQUISITION_BATCH_OPERATIONS, ACQUISITION_OPERATIONS
from .dialogue import MediaReference
from .discovery import PROVIDERS, movie_release_day
from .guided_jobs import GuidedJobs
from .recommendations import rank
from .security import check_source_addresses
from .series import catalog_titles, episode_statistics, localized_series_id, matching_series, season_statistics, series_label
from .views import arr_view, compact, jelly_view, qb_view
from .voice import voice_status

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Actor:
    key: str
    user: int
    admin: bool = False
    telegram: bool = False


@dataclass(frozen=True)
class Tool:
    schema: type[m.Model]
    description: str
    method: str
    mutation: bool = False


TOOLS = {
    "search_media": Tool(m.Search, "Поиск каталога Radarr/Sonarr. Возвращает TMDB/TVDB ID, год и описание. "
                         "Для Русского названия попробуй также оригинальное как поисковый запрос.", "search"),
    "series_downloads": Tool(m.SeriesDownloads, "Проверить скачанные серии и сезоны в Sonarr и Jellyfin. "
                             "Принимает название и необязательный год, проверяет все обычные сезоны. "
                             "Возвращает полные, частично скачанные и сезоны без файлов.", "series_downloads"),
    "movie_downloads": Tool(m.MediaTitle, "Проверить наличие фильма в Radarr и Jellyfin по названию и году.", "movie_downloads"),
    "manage_catalog": Tool(m.ArrRead, "Показать локальную коллекцию, профили качества, корневые каталоги, "
                            "очередь, историю, пропущенные релизы или эпизоды. target — внутренний ID сервиса.", "catalog"),
    "calendar": Tool(m.Calendar, "Календарь фильмов и эпизодов. offset=1 для завтра.", "calendar"),
    "find_releases": Tool(m.Releases, "Поиск релизов. Для каталога target — movieId или episodeId. "
                          "Для Prowlarr kind=indexers и query. Перед выбором сверяй отклонения и признаки качества.", "releases"),
    "library": Tool(m.Library, "Медиатека Jellyfin, поиск актёра через person, похожее, недосмотренное, "
                    "избранное, сессии и рекомендации. mode=history показывает последние просмотры фильмов "
                    "и эпизодов в обратном порядке, LastPlayedDate передаётся в часовом поясе сервера.", "library"),
    "downloads": Tool(m.Downloads, "Список qBittorrent, статус, скорость, категории, теги и ошибки.", "downloads"),
    "server": Tool(m.Server, "Состояние сервисов, импорт и индексаторы. Для объёма, свободного места и размеров "
                   "категорий одного или нескольких дисков используй view=disk_summary.", "server"),
    "add_media": Tool(m.AddMedia, "Предложить добавить фильм или сериал, не запуская поиск. "
                     "Укажи существующие profile_id и root_id. Для сезона передай его номер.", "prepare_add", True),
    "media_action": Tool(m.MediaAction, "Предложить действие Sonarr/Radarr. target — локальный ID. "
                         "search запускает поиск, refresh обновляет метаданные, rename переименовывает средствами Arr. "
                         "Для мониторинга всех сезонов сериала передай monitor, monitored и all_seasons=true. "
                         "Для отдельной серии передай episode_id и ID её сериала.", "prepare_media", True),
    "torrent_action": Tool(m.TorrentAction, "Предложить действие qBittorrent по одному хешу. limit в байтах/с.", "prepare_torrent", True),
    "grab_release": Tool(m.Grab, "Предложить отправить конкретный релиз в очередь. token получен при поиске релизов.", "prepare_grab", True),
    "scan_library": Tool(m.Scan, "Предложить сканирование Jellyfin.", "prepare_scan", True),
    "playback": Tool(m.Playback, "Предложить управление клиентом Jellyfin после запроса его сессий.", "prepare_playback", True),
}

MUTATION = re.compile(r"\b(?:добав\w*|скача\w*|загруз\w*|постав\w*|запуст\w*|"
                      r"останов\w*|приостанов\w*|пауз\w*|продолж\w*|возобнов\w*|"
                      r"удал\w*|обнов\w*|сканир\w*|просканир\w*|огранич\w*|включ\w*|отключ\w*|"
                      r"провер\w*|перепровер\w*|монитор\w*|измени\w*|выбери\w*|сделай\w*|"
                      r"переимен\w*|упорядоч\w*|установ\w*|следующ\w*|переключ\w*|сними\w*)\b", re.I)


def torrent_step(row):
    state = row.get("state", "")
    if state in {"error", "missingFiles"}:
        return "ошибка"
    if row.get("progress") == 1:
        return "завершена"
    if state in {"stalledDL", "stoppedDL", "pausedDL"}:
        return "остановлена"
    return "загружается"


class Operations:
    def __init__(self, http, qb_http, config, db, *, ai_http=None):
        self.c, self.db = config, db
        self.arr = {"movie": Arr(http, "Radarr", config.radarr), "series": Arr(http, "Sonarr", config.sonarr)}
        self.jelly = Jellyfin(http, config, db)
        self.prowlarr = Prowlarr(http, "Prowlarr", config.prowlarr)
        self.qb = QBittorrent(qb_http, config)
        self.ai = ChatAPI(ai_http if ai_http is not None else http, config)
        self.cloud_voice = CloudVoice(http, config)
        self.acquisition = Acquisition(self)
        self.guided_jobs = GuidedJobs(self)
        self.disk_identity = files.DiskIdentity(db, (config.radarr.url, config.sonarr.url))
        self.refs = {}

    def actor(self, user):
        if user not in self.c.allowed:
            return None
        return Actor(f"tg:{user}", user, user in self.c.admins, True)

    def store(self, actor, purpose, value, *, ttl=600):
        if len(self.refs) >= 600:
            self.refs.pop(next(iter(self.refs)))
        token = secrets.token_urlsafe(12)
        expires = time.monotonic() + ttl if ttl is not None else float("inf")
        self.refs[token] = (actor.key, purpose, expires, value)
        return token

    def resolve(self, actor, purpose, token):
        row = self.refs.get(token)
        if not row or row[0] != actor.key or row[1] != purpose or time.monotonic() > row[2]:
            raise ServiceError("Бот", "срок действия выбора истёк. Повторите поиск")
        return row[3]

    async def call(self, actor, name, args, *, can_propose=False):
        tool = TOOLS.get(name)
        if tool is None:
            raise ServiceError("Бот", "неизвестный инструмент")
        if tool.mutation and not (actor.telegram and actor.admin and can_propose):
            raise ServiceError("Бот", "операция требует явного запроса администратора в Telegram")
        validated = tool.schema.model_validate(args)
        return await getattr(self, tool.method)(actor, validated)

    async def search(self, actor, args):
        external = localized_series_id(args.query) if args.kind == "series" else None
        rows = await self.arr[args.kind].lookup(f"tvdb:{external}" if external else args.query)
        if external:
            rows = [row for row in rows if row.get("tvdbId") == external]
        return [arr_view(row) for row in rows if args.year is None or row.get("year") == args.year][:18]

    def media_reference(self, kind, row):
        external_id = row.get(self.arr[kind].external)
        if type(external_id) is int and external_id > 0:
            return MediaReference(kind, external_id, row["title"], row.get("year") or None, row.get("id") or None)

    async def refresh_media(self, reference):
        service = self.arr[reference.kind]
        if reference.item_id:
            try:
                row = await service.item(reference.item_id)
            except ServiceError as exc:
                if exc.status != 404:
                    raise
            else:
                if row.get(service.external) == reference.external_id:
                    return row
        rows = await service.lookup(f"{PROVIDERS[reference.kind]}:{reference.external_id}", refresh=True)
        return next((row for row in rows if row.get(service.external) == reference.external_id), None)

    async def movie_sequels(self, title, year):
        radarr = self.arr["movie"]
        collection, matches = await asyncio.gather(
            self.availability_rows(radarr.collection), self.acquisition.lookup(Request(title, "movie", year)))
        exact, _ = matches
        movies = collection or []
        bases = {row[radarr.external]: row for _, row in exact}
        bases.update({row[radarr.external]: row for row in matching_series(movies, title, year)})
        results = []
        for base in bases.values():
            group = (base.get("collection") or {}).get("tmdbId")
            base_release = movie_release_day(base)
            if not group:
                continue
            for movie in movies:
                if (not movie.get(radarr.external) or movie[radarr.external] == base[radarr.external] or
                        (movie.get("collection") or {}).get("tmdbId") != group):
                    continue
                release = movie_release_day(movie)
                newer = release > base_release if release and base_release else (
                    (movie.get("year") or 0) > (base.get("year") or 9999))
                if newer:
                    results.append((base, movie))
        results.sort(key=lambda result: result[1].get("year") or 0)
        return results, collection is not None

    async def find_library_series(self, title, year, *, allow_suggestions=False):
        sonarr = self.arr["series"]
        collection = await sonarr.collection()
        matches = matching_series(collection, title, year)
        if matches or localized_series_id(title):
            return matches
        results = await sonarr.lookup(title)
        library = {row["tvdbId"]: row for row in collection if row.get("tvdbId")}
        exact = matching_series(results, title, year)
        if exact:
            return [library[row["tvdbId"]] for row in exact if row.get("tvdbId") in library]
        if allow_suggestions and results and results[0].get("tvdbId") in library:
            ids = dict.fromkeys(row.get("tvdbId") for row in results[:4])
            return [library[key] for key in ids if key in library and (year is None or library[key].get("year") == year)]
        return []

    async def series_file_counts(self, series):
        sonarr = self.arr["series"]
        seasons = season_statistics(series.get("seasons") or [])
        if not seasons:
            seasons = episode_statistics(await sonarr.get("episode", seriesId=series["id"]))
        return seasons

    async def series_season_complete(self, series, season):
        stats = next((row.get("statistics") or {} for row in series.get("seasons") or []
                      if row["seasonNumber"] == season), {})
        total = stats.get("totalEpisodeCount")
        if not total or total != stats.get("episodeFileCount"):
            return False
        return any(row["number"] == season and row["episodes_with_file"] == row["total_episodes"]
                   for row in await self.series_file_counts(series))

    async def series_downloads(self, actor, args, *, alternatives=()):
        return await self.media_downloads(actor, args, "series", alternatives)

    async def movie_downloads(self, actor, args, *, alternatives=()):
        return await self.media_downloads(actor, args, "movie", alternatives)

    @staticmethod
    async def availability_rows(fetch, *args, **kwargs):
        try:
            async with asyncio.timeout(8):
                rows = await fetch(*args, **kwargs)
                if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                    return rows
        except (ServiceError, TimeoutError):
            pass
        return None

    async def media_downloads(self, actor, args, kind, alternatives):
        service = self.arr[kind]
        titles = tuple(dict.fromkeys((args.query, *alternatives)))

        async def jelly_search(queries):
            if not self.c.jellyfin.url:
                return None
            results = await asyncio.gather(*(self.availability_rows(self.jelly.find_title, actor.user, kind, query)
                                             for query in queries))
            if all(rows is None for rows in results):
                return None
            return list({record["Id"]: record for rows in results for row in rows or []
                         if (record := jellyfin_title(row))}.values())

        def exact(rows):
            return [match for title in titles for match in matching_series(rows, title, args.year)]

        catalog, library = await asyncio.gather(self.availability_rows(service.collection), jelly_search(titles))
        if catalog is None and library is None:
            return {"status": "unavailable", "kind": kind}
        candidates = [*(catalog or []), *(library or [])]
        matches = exact(candidates)
        if not matches and catalog is not None:
            terms = [f"tvdb:{external}" if kind == "series" and (external := localized_series_id(title)) else title
                     for title in titles]
            suggestions = await asyncio.gather(*(self.availability_rows(service.lookup, term) for term in terms))
            known = exact([row for rows in suggestions for row in rows or []])
            matches = [row for row in candidates if any(same_media(row, item, service.external) for item in known)]
        if not matches:
            return {"status": "not_found", "kind": kind, "nearby": nearby_titles(candidates, args.query, args.year)}
        anchors = []
        for item in matches:
            if not any(same_media(item, anchor, service.external) for anchor in anchors):
                anchors.append(item)
        if len(anchors) != 1:
            return {"status": "ambiguous", "matches": [compact(row, "title year") for row in anchors[:8]]}
        anchor = anchors[0]
        arr_row = next((row for row in catalog or [] if same_media(row, anchor, service.external)), None)
        jelly_row = next((row for row in library or [] if same_media(row, anchor, service.external)), None)
        if not jelly_row and library is not None:
            extra_titles = [title for title in dict.fromkeys(catalog_titles(arr_row or anchor)) if title not in titles]
            if extra_titles:
                extra = await jelly_search(extra_titles[:3])
                jelly_row = next((row for row in extra or [] if same_media(row, anchor, service.external)), None)

        def source_status(enabled, rows, match):
            if match:
                return "found"
            if enabled:
                return "not_found" if rows is not None else "unavailable"
            return None

        result = {"status": "found", kind: compact(arr_row or anchor, f"title year id {service.external}"),
                  "catalog": source_status(service.endpoint.url, catalog, arr_row),
                  "jellyfin": source_status(self.c.jellyfin.url, library, jelly_row)}
        if kind == "movie":
            result["has_file"] = bool(arr_row and arr_row.get("hasFile", bool(arr_row.get("movieFile"))))
            return result
        return await self.series_source_counts(actor, result, arr_row, jelly_row)

    async def series_source_counts(self, actor, result, arr_row, jelly_row):
        async def sonarr_seasons():
            if arr_row is None:
                return []
            episodes = None
            if self.c.sonarr.url:
                episodes = await self.availability_rows(self.arr["series"].get, "episode", seriesId=arr_row["id"])
            return episode_statistics(episodes or []) or season_statistics(arr_row.get("seasons") or [])

        async def library_episodes():
            if jelly_row:
                return await self.availability_rows(self.jelly.series_episodes, actor.user, jelly_row["Id"])
            return None

        seasons, episodes = await asyncio.gather(sonarr_seasons(), library_episodes())
        result.update(seasons=seasons,
                      complete=[s["number"] for s in seasons if s["episodes_with_file"] == s["total_episodes"]],
                      without_files=[s["number"] for s in seasons if not s["episodes_with_file"]])
        if jelly_row is not None:
            if episodes is None:
                result["jellyfin"] = "unavailable"
            else:
                result["jellyfin_seasons"] = jellyfin_episodes(episodes)
        return result

    async def arr_poster(self, kind, external):
        service = self.arr[kind]
        key = "tmdb" if kind == "movie" else "tvdb"
        result = await service.lookup(f"{key}:{external}")
        item = next((row for row in result if row.get(service.external) == external), None)
        if not item:
            raise ServiceError(service.kind, "позиция для постера отсутствует")
        return await service.poster(item)

    async def catalog(self, actor, args):
        service = self.arr[args.kind]
        if args.view in {"detail", "episodes"} and args.target is None:
            raise ServiceError(service.kind, "укажите внутренний ID")
        if args.view == "detail":
            return arr_view(await service.item(args.target), True)
        if args.view == "episodes":
            if args.kind != "series":
                raise ServiceError(service.kind, "доступно для сериалов")
            params = {"seriesId": args.target, "includeEpisodeFile": "true"}
            if args.season is not None:
                params["seasonNumber"] = args.season
            return [arr_view(row) for row in await service.get("episode", **params)][:50]
        if args.view == "profiles":
            return [compact(row, "id name cutoff upgradeAllowed") for row in await service.profiles()]
        if args.view == "roots":
            return [compact(row, "id path accessible freeSpace") for row in await service.roots()]
        if args.view == "queue":
            return [compact(row, "title status trackedDownloadStatus trackedDownloadState errorMessage "
                            "statusMessages timeleft size sizeleft estimatedCompletionTime movieId seriesId episodeId")
                    for row in records(await service.queue(args.page))]
        if args.view == "history":
            return [compact(row, "sourceTitle eventType date seriesId movieId episodeId")
                    for row in records(await service.history(args.page))]
        if args.view in {"missing", "cutoff"}:
            return [arr_view(row) for row in records(await service.missing(args.page, args.view == "cutoff"))]
        rows = await service.collection()
        offset = (args.page - 1) * 25
        return [arr_view(row) for row in rows[offset:offset+25]]

    async def calendar(self, actor, args):
        zone = ZoneInfo(self.c.timezone)
        date = datetime.now(zone).date() + timedelta(days=args.offset)
        start = datetime.combine(date, wall_time.min, zone)
        end = datetime.combine(date + timedelta(days=args.days - 1), wall_time.max, zone)
        kinds = self.arr if args.kind == "all" else (args.kind,)
        results = await asyncio.gather(*(self.arr[k].calendar(start, end) for k in kinds), return_exceptions=True)
        return {key: [arr_view(row) for row in rows[:30]] if not isinstance(rows, BaseException)
                else {"ошибка": str(rows) if isinstance(rows, ServiceError) else "ответ не получен"}
                for key, rows in zip(kinds, results)}

    async def releases(self, actor, args):
        if args.kind == "indexers":
            if not args.query:
                raise ServiceError("Prowlarr", "укажите поисковый запрос")
            rows = await self.prowlarr.search(args.query)
        else:
            if not args.target:
                raise ServiceError("Arr", "укажите ID фильма или эпизода")
            rows = await self.arr[args.kind].releases(args.target)
        if args.kind == "series":
            args = args.model_copy(update={"episode": True})
        prefs = await self.db.preferences(actor.key)
        matches = filter_releases(rows, args, prefs, proof_for=release_metadata)
        output = []
        for raw, view in matches[:24]:
            if (actor.admin and actor.telegram and not raw.get("rejected") and raw.get("approved") is not False
                    and raw.get("guid") and raw.get("indexerId") and jellyfin_format(raw)):
                view["выбор"] = self.store(actor, "release", {
                    "source": args.kind, "indexer": raw["indexerId"], "guid": raw["guid"], "target": args.target,
                    "title": view["название"][:170], "query": args.query,
                })
            output.append(view)
        return output

    async def library(self, actor, args):
        if args.mode == "sessions":
            return [compact(row, "Id Client DeviceName SupportsRemoteControl NowPlayingItem")
                    | {"NowPlayingItem": (row.get("NowPlayingItem") or {}).get("Name")}
                    for row in await self.jelly.sessions(actor.user)]
        if args.mode in {"detail", "similar"}:
            if not args.target:
                raise ServiceError("Jellyfin", "укажите ID медиатеки")
            if args.mode == "similar":
                return [jelly_view(row) for row in await self.jelly.similar(actor.user, args.target)]
            row = await self.jelly.detail(actor.user, args.target)
            return jelly_view(row, True) | {"ссылка": self.jelly.link(args.target)}
        since = None
        if args.days:
            since = (datetime.now(ZoneInfo(self.c.timezone)) - timedelta(days=args.days)).isoformat()
        rows = await self.jelly.items(actor.user, args.mode, args.kind, args.query, args.genre, args.person)
        if since and args.mode == "recent":
            rows = [row for row in rows if row.get("DateCreated") and
                    datetime.fromisoformat(row["DateCreated"]) >= datetime.fromisoformat(since)]
        if args.mode == "recommend":
            history = await self.jelly.items(actor.user, "history") if await self.jelly.user(actor.user) else []
            if args.max_minutes:
                rows = [row for row in rows if 0 < (row.get("RunTimeTicks") or 0) <= args.max_minutes * 600_000_000]
            rows = rank(rows, history, await self.db.preferences(actor.key), args.maximum)
        result = [jelly_view(row) for row in rows[:25]]
        if args.mode == "history":
            zone = ZoneInfo(self.c.timezone)
            for item in result:
                watch = item.get("просмотр", {})
                timestamp = played_at(watch.get("LastPlayedDate"))
                if timestamp:
                    watch["LastPlayedDate"] = timestamp.astimezone(zone).isoformat(timespec="seconds")
        return result

    async def downloads(self, actor, args):
        if args.view == "speed":
            return compact(await self.qb.transfer(), "dl_info_speed up_info_speed dl_info_data up_info_data "
                           "dl_rate_limit up_rate_limit connection_status")
        if args.view == "categories":
            return list((await self.qb.api("torrents/categories")).keys())
        if args.view == "tags":
            return await self.qb.api("torrents/tags")
        if args.view == "detail" and args.target:
            rows = await self.qb.list(hashes=args.target)
            return [qb_view(row) for row in rows]
        rows = await self.qb.list()
        if args.query:
            rows = [row for row in rows if args.query.casefold() in row["name"].casefold()]
        if args.view == "errors":
            rows = [row for row in rows if torrent_step(row) in {"ошибка", "остановлена"}]
        else:
            rows.sort(key=lambda row: (row.get("progress") == 1, -(row.get("added_on") or 0)))
        return [qb_view(row) for row in rows[:40]]

    async def status(self):
        checks = {
            "Sonarr": (self.c.sonarr.url, lambda: self.arr["series"].get("system/status")),
            "Radarr": (self.c.radarr.url, lambda: self.arr["movie"].get("system/status")),
            "Prowlarr": (self.c.prowlarr.url, lambda: self.prowlarr.get("system/status")),
            "Jellyfin": (self.c.jellyfin.url, lambda: self.jelly.get("/System/Info")),
            "qBittorrent": (self.c.qb_url, self.qb.status),
            "AI": (self.ai.configured, self.ai.status),
            "Whisper": (self.c.stt_host, lambda: voice_status("Whisper", self.c.stt_host, self.c.stt_port, "asr")),
            "Wyoming TTS": (self.c.tts_host,
                            lambda: voice_status("Wyoming TTS", self.c.tts_host, self.c.tts_port, "tts")),
        }
        cloud_stt, cloud_tts = self.c.stt_api_provider, self.c.tts_api_provider
        if cloud_stt == cloud_tts == "deepseek":
            checks["DeepSeek STT/TTS"] = (True, lambda: self.cloud_voice.status("stt"))
        else:
            if cloud_stt:
                checks["Облачный STT"] = (True, lambda: self.cloud_voice.status("stt"))
            if cloud_tts:
                checks["Облачный TTS"] = (True, lambda: self.cloud_voice.status("tts"))

        async def check(name, url, fn):
            if not url:
                return name, "не настроен"
            try:
                async with asyncio.timeout(12):
                    status = await fn()
                version = (status.get("version") or status.get("Version")) if isinstance(status, dict) else status
                return name, " ".join(str(version).split())[:160] if version else "доступен"
            except ServiceError as exc:
                return name, f"{name}: {exc.reason}"
            except TimeoutError:
                return name, f"{name}: тайм-аут проверки"
            except Exception as exc:
                log.debug("service_check_failed service=%s type=%s", name, type(exc).__name__)
                return name, f"{name}: не удалось выполнить проверку"

        return dict(await asyncio.gather(*(check(name, *value) for name, value in checks.items())))

    async def server(self, actor, args):
        if args.view == "status":
            return await self.status()
        if args.view == "disk":
            return files.catalog_disk_rows(await self.catalog_disks(with_sizes=False))
        if args.view == "disk_summary":
            return await self.disk_report()
        if args.view == "indexers":
            config, health = await asyncio.gather(self.prowlarr.get("indexer"), self.prowlarr.get("health"))
            return {"индексаторы": [compact(row, "id name enable protocol priority") for row in config],
                    "проверки": [compact(row, "source type message") for row in health]}
        async def service_report(kind, arr):
            try:
                if args.view == "unimported":
                    queue = records(await arr.queue(page_size=50, include_unknown=True))
                    return [compact(row, "title status trackedDownloadStatus trackedDownloadState errorMessage statusMessages")
                            for row in queue if row.get("trackedDownloadStatus") in {"warning", "error"}
                            or row.get("trackedDownloadState") in {"importPending", "importBlocked", "importFailed"}][:10]
                collection = await arr.collection()
                sizes = [(size, row) for row in collection
                         if type(size := files.catalog_item_size(kind, row)) is int and size > 0]
                return [{"название": row["title"], "байты": size}
                        for size, row in sorted(sizes, key=lambda pair: pair[0], reverse=True)[:5]]
            except ServiceError as exc:
                return {"ошибка": str(exc)}

        services = [(kind, arr) for kind, arr in self.arr.items() if arr.endpoint.url]
        reports = await asyncio.gather(*(service_report(kind, arr) for kind, arr in services))
        return {arr.kind: data or "Пусто" for (_, arr), data in zip(services, reports, strict=True)}

    async def disk_report(self):
        async def torrent_bytes():
            try:
                async with asyncio.timeout(5):
                    return await self.qb.downloaded_bytes()
            except (ServiceError, TimeoutError):
                return None

        if not self.c.qb_url:
            return await self.catalog_disks(with_sizes=True)
        report, downloaded = await asyncio.gather(self.catalog_disks(with_sizes=True), torrent_bytes())
        return {**report, "torrent_bytes": downloaded}

    async def catalog_disks(self, *, with_sizes):
        observed_at = time.monotonic()

        async def read(fetch):
            try:
                async with asyncio.timeout(5):
                    rows = await fetch()
                    if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                        return rows
            except (ServiceError, TimeoutError):
                return None

        async def report(kind, arr):
            roots, disks, *items = await asyncio.gather(read(arr.roots), read(arr.disk_space),
                                                        *([read(arr.collection)] if with_sizes else []))
            return kind, roots, disks, items[0] if items else None

        reports = await asyncio.gather(*(report(kind, arr) for kind, arr in self.arr.items() if arr.endpoint.url))
        return await self.disk_identity.merge(files.catalog_disk_summary(reports), observed_at=observed_at)

    async def propose(self, actor, operation, args, title, physical=False):
        if not (actor.admin and actor.telegram):
            raise ServiceError("Бот", "действие доступно администратору Telegram")
        if operation in ACQUISITION_BATCH_OPERATIONS:
            args = m.AcquisitionBatch.model_validate(args).model_dump()
        elif operation == "guided_download":
            args = (m.MonitoringPlan if args.get("monitor_only") else m.AcquisitionPlan).model_validate(args).model_dump()
        token = await self.db.propose(actor.key, operation, args, title, self.c.confirmation_seconds)
        return {"подтверждение": token, "действие": title, "физическое_удаление": physical}

    async def prepare_add(self, actor, args):
        service = self.arr[args.kind]
        prefix = "tmdb" if args.kind == "movie" else "tvdb"
        candidates, profiles, roots = await asyncio.gather(service.lookup(f"{prefix}:{args.external_id}"),
                                                           service.profiles(), service.roots())
        candidate = next((x for x in candidates if x.get(service.external) == args.external_id), None)
        profile = next((x for x in profiles if x["id"] == args.profile_id), None)
        root = next((x for x in roots if x["id"] == args.root_id), None)
        if candidate is None or profile is None or root is None:
            raise ServiceError(service.kind, "проверьте ID позиции, профиля и корневого каталога")
        if args.kind == "movie" and (args.season is not None or args.series_type):
            raise ServiceError(service.kind, "параметры сезона относятся к сериалам")
        name = f"{candidate['title']} ({candidate.get('year', '—')})"
        season = f", сезон {args.season}" if args.season is not None else ""
        monitor = "мониторинг включён" if args.monitored else "мониторинг выключен"
        return await self.propose(actor, "add_media", args.model_dump(),
                                  f"Добавить в {service.kind} «{name}»{season}\n"
                                  f"Качество {profile['name']}, каталог {root['path']}, {monitor}. Поиск отдельно.")

    async def prepare_media(self, actor, args):
        service = self.arr[args.kind]
        row = await service.item(args.target)
        if args.all_seasons and (args.kind != "series" or args.operation != "monitor"
                                 or args.season is not None or args.episode_id is not None):
            raise ServiceError(service.kind, "мониторинг всех сезонов можно применить только к сериалу целиком")
        if args.episode_id:
            if args.kind != "series" or args.operation not in {"search", "monitor"}:
                raise ServiceError(service.kind, "действие требует подходящего ID серии")
            episode = await service.get(f"episode/{args.episode_id}")
            if episode["seriesId"] != args.target:
                raise ServiceError(service.kind, "эпизод относится к другому сериалу")
            episode_name = f" — S{episode['seasonNumber']:02}E{episode['episodeNumber']:02}"
        else:
            episode_name = ""
        if args.season is not None:
            if args.kind != "series" or args.operation not in {"search", "monitor", "missing"} or not any(
                    s["seasonNumber"] == args.season for s in row.get("seasons", [])):
                raise ServiceError(service.kind, "укажите существующий сезон для подходящего действия")
            episode_name = f" — сезон {args.season}"
        if args.operation == "monitor" and args.monitored is None:
            raise ServiceError(service.kind, "укажите состояние мониторинга")
        if args.all_seasons:
            seasons = sorted(s["seasonNumber"] for s in row.get("seasons", []) if s["seasonNumber"] > 0)
            if not seasons:
                raise ServiceError(service.kind, "у сериала нет обычных сезонов")
            verb = "Включить" if args.monitored else "Выключить"
            title = f"{verb} мониторинг в Sonarr · {series_label(row)}\nСезоны — " + ", ".join(map(str, seasons)) + "."
            return await self.propose(actor, "media_action", args.model_dump(), title)
        if args.operation == "profile" and not args.profile_id:
            raise ServiceError(service.kind, "укажите профиль")
        if args.delete_files and args.operation != "delete":
            raise ServiceError(service.kind, "флаг удаления применим только к удалению")
        names = {"refresh": "Обновить метаданные", "rename": "Переименовать файлы по настройкам сервиса",
                 "search": "Запустить поиск релизов", "missing": "Искать отсутствующие",
                 "cutoff": "Искать улучшение качества", "delete": "Удалить из каталога",
                 "monitor": "Включить мониторинг" if args.monitored else "Выключить мониторинг",
                 "profile": "Изменить профиль качества"}
        suffix = " и физические файлы" if args.delete_files else ""
        if args.operation == "profile":
            profile = next((x for x in await service.profiles() if x["id"] == args.profile_id), None)
            if profile is None:
                raise ServiceError(service.kind, "профиль качества отсутствует")
            suffix += f" на «{profile['name']}»"
        return await self.propose(actor, "media_action", args.model_dump(),
                                  f"{names[args.operation]}{suffix} · {service.kind} «{row['title']}»{episode_name}",
                                  args.delete_files)

    async def prepare_torrent(self, actor, args):
        rows = await self.qb.list(hashes=args.target)
        if not rows:
            raise ServiceError("qBittorrent", "торрент отсутствует")
        if args.operation.endswith("_limit") and args.limit is None:
            raise ServiceError("qBittorrent", "укажите лимит байт/с")
        if args.operation in {"category", "tag"} and not args.value:
            raise ServiceError("qBittorrent", "укажите значение")
        if args.operation == "category" and args.value not in await self.qb.api("torrents/categories"):
            raise ServiceError("qBittorrent", "категория отсутствует")
        if args.delete_files and args.operation != "delete":
            raise ServiceError("qBittorrent", "флаг удаления применим только к удалению")
        names = {"pause": "Приостановить", "resume": "Возобновить", "force": "Принудительный запуск",
                 "recheck": "Перепроверить", "delete": "Удалить торрент", "priority_up": "Повысить приоритет",
                 "priority_down": "Понизить приоритет", "download_limit": "Ограничить загрузку",
                 "upload_limit": "Ограничить отдачу", "category": "Установить категорию", "tag": "Добавить тег"}
        suffix = " и физические файлы" if args.delete_files else ""
        if args.operation.endswith("_limit"):
            suffix += f" до {args.limit} байт/с"
        if args.operation in {"category", "tag"}:
            suffix += f" «{args.value}»"
        if args.operation == "force" and not args.enabled:
            suffix += " (выключить)"
        return await self.propose(actor, "torrent_action", args.model_dump(),
                                  f"{names[args.operation]}{suffix} · «{rows[0]['name']}»", args.delete_files)

    async def prepare_grab(self, actor, args):
        choice = self.resolve(actor, "release", args.token)
        return await self.propose(actor, "grab_release", choice,
                                  f"Отправить в очередь релиз «{choice['title']}»")

    async def prepare_scan(self, actor, args):
        return await self.propose(actor, "scan_library", {}, "Запустить сканирование медиатеки Jellyfin")

    async def prepare_playback(self, actor, args):
        session = next((s for s in await self.jelly.sessions(actor.user) if s["Id"] == args.session), None)
        if not session or not session.get("SupportsRemoteControl"):
            raise ServiceError("Jellyfin", "совместимая сессия отсутствует")
        title = {"Pause": "Пауза", "Unpause": "Продолжить", "Stop": "Остановить",
                 "NextTrack": "Следующая дорожка", "PreviousTrack": "Предыдущая дорожка"}
        return await self.propose(actor, "playback", args.model_dump(),
                                  f"{title[args.command]} · Jellyfin «{session.get('DeviceName', 'клиент')}»")

    async def upload_allowed(self, actor):
        if not (actor.telegram and actor.admin):
            return False
        prefs = await self.db.preferences(actor.key)
        return prefs.get("qb_upload", self.c.qb_upload) is True

    async def upload_categories(self, actor):
        if not await self.upload_allowed(actor):
            raise ServiceError("qBittorrent", "передача торрентов доступна администратору и включается в настройках")
        return await self.qb.categories()

    async def import_choices(self, kind):
        service = self.arr[kind]
        rows, clients = await asyncio.gather(service.get("downloadclient"), self.prowlarr.import_clients())
        field = "tvCategory" if kind == "series" else "movieCategory"
        tracked = qb_client_categories(rows, field)
        return {category: client_id for category, client_id in clients.items() if category in tracked}

    async def import_client(self, kind, expected_category=None):
        choices = await self.import_choices(kind)
        service = self.arr[kind].kind
        if expected_category is not None:
            if expected_category not in choices:
                raise ServiceError("Prowlarr", f"категория «{expected_category}» больше не совпадает с настройками {service}")
            return expected_category, choices[expected_category]
        saved = (await self.db.preferences("app:import")).get(kind)
        if saved in choices:
            return saved, choices[saved]
        if len(choices) == 1:
            return next(iter(choices.items()))
        if not choices:
            raise ServiceError("Prowlarr", f"задайте одинаковую категорию qBittorrent в {service} и Prowlarr")
        raise ServiceError("Prowlarr", f"выберите категорию {service} в «Настройки → Медиа → Торренты»")

    async def set_import_category(self, actor, kind, category):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Бот", "категории импорта настраивает администратор")
        if category not in await self.import_choices(kind):
            raise ServiceError("Prowlarr", "категория больше недоступна для импорта")
        await self.db.update_preferences("app:import", {kind: category})

    async def prepare_upload(self, actor, draft, category):
        if category not in await self.upload_categories(actor):
            raise ServiceError("qBittorrent", "категория больше недоступна")
        payload, title, hosts = self.resolve(actor, "upload-draft", draft)
        self.refs.pop(draft)
        token = self.store(actor, "upload", (payload, category, hosts))
        return await self.propose(actor, "upload", {"token": token},
                                  f"Добавить торрент «{title}» в qBittorrent\nКатегория · {category}")

    async def approve(self, actor, token, second=False, message_id=None):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Бот", "нужно разрешение администратора")
        row = await self.db.confirm(actor.key, token, 1 if second else 0, message_id)
        if not row:
            raise ServiceError("Бот", "подтверждение истекло или уже использовано")
        args = json.loads(row["args"])
        physical = args.get("delete_files", False)
        if physical and row["phase"] == 1:
            return {"повторить": token, "действие": row["title"]}
        outcome = "unknown"
        try:
            if row["operation"] in ACQUISITION_OPERATIONS:
                result = await self.guided_jobs.submit(token, media_list=row["operation"] == "guided_list")
                outcome = "accepted"
                downloads = any(not plan.get("monitor_only") for plan in args.get("plans", [args]))
                return {"принято": result, "отслеживание": bool(message_id and downloads)}
            track = await self.tracking_target(row["operation"], args) if message_id else None
            result = await self.execute(actor, row["operation"], args)
            outcome = "accepted"
            if track:
                await self.db.track(actor.key, message_id, track)
            return {"принято": result, "отслеживание": True} if track else {"принято": result}
        except ServiceError:
            outcome = "service_error"
            raise
        finally:
            await self.db.finish(token, outcome)
            log.info("action=%s actor=%s result=%s", row["operation"], actor.key, outcome)

    async def tracking_target(self, name, args):
        if name == "media_action" and args["operation"] in {"search", "missing", "cutoff"}:
            kind, target, episode = args["kind"], args["target"], args.get("episode_id")
        elif name == "grab_release" and args["source"] in self.arr:
            kind = args["source"]
            target, episode = (args["target"], None) if kind == "movie" else (None, args["target"])
        else:
            return None
        if kind == "series" and not episode:
            return None
        try:
            async with asyncio.timeout(6):
                service = self.arr[kind]
                item = await service.get(f"episode/{episode}") if episode else await service.item(target)
                if episode:
                    target = item["seriesId"]
                    series = await service.item(target)
                    return {"kind": kind, "target": target, "episode": episode,
                            "name": f"{series['title']} · S{item['seasonNumber']:02}E{item['episodeNumber']:02}",
                            "initial": item.get("episodeFileId") or 0, "external": series["tvdbId"],
                            "library_title": series["title"], "season": item["seasonNumber"], "number": item["episodeNumber"]}
                return {"kind": kind, "target": target, "name": item["title"],
                        "initial": (item.get("movieFile") or {}).get("id") or 0, "external": item["tmdbId"],
                        "library_title": item.get("originalTitle") or item["title"]}
        except (ServiceError, TimeoutError, KeyError):
            return None

    async def execute(self, actor, name, args):
        if name == "scan_library":
            await self.jelly.scan()
        elif name == "playback":
            p = m.Playback.model_validate(args)
            await self.jelly.playback(actor.user, p.session, p.command)
        elif name == "grab_release":
            source = args["source"]
            if source == "indexers" and args.get("query"):
                rows = await self.prowlarr.search(args["query"])
            elif source in self.arr and args.get("target"):
                rows = await self.arr[source].releases(args["target"])
            else:
                rows = []
            match = next((row for row in rows if row.get("guid") == args["guid"] and row.get("indexerId") == args["indexer"]
                          and not row.get("rejected") and row.get("approved") is not False and jellyfin_format(row)), None)
            if not match:
                raise ServiceError("Релиз", "формат для Jellyfin не подтверждён или раздача больше не доступна")
            if source == "indexers":
                await self.prowlarr.grab(args["indexer"], args["guid"])
            else:
                await self.arr[source].write("POST", "release", json={"indexerId": args["indexer"], "guid": args["guid"]})
        elif name == "upload":
            payload, category, hosts = self.resolve(actor, "upload", args["token"])
            if category not in await self.upload_categories(actor):
                raise ServiceError("qBittorrent", "категория больше недоступна")
            await check_source_addresses(hosts)
            await self.qb.add(**payload, category=category)
            return f"Торрент отправлен в qBittorrent · {category}."
        elif name == "torrent_action":
            p = m.TorrentAction.model_validate(args)
            field = {"delete": {"deleteFiles": str(p.delete_files).lower()},
                     "force": {"value": str(p.enabled).lower()}, "category": {"category": p.value},
                     "tag": {"tags": p.value}, "download_limit": {"limit": p.limit}, "upload_limit": {"limit": p.limit}}
            await self.qb.act(p.operation, p.target, **field.get(p.operation, {}))
        elif name == "add_media":
            p = m.AddMedia.model_validate(args)
            return arr_view(await self.arr[p.kind].add(p.external_id, p.profile_id, p.root_id,
                                                       p.monitored, p.season, p.series_type))
        elif name == "media_action":
            return await self.execute_media(m.MediaAction.model_validate(args))
        else:
            raise ServiceError("Бот", "неизвестная операция")
        return "Запрос принят сервисом. Статус можно проверить в очереди."

    async def execute_media(self, p):
        service = self.arr[p.kind]
        movie = p.kind == "movie"
        if p.operation == "delete":
            await service.delete(p.target, p.delete_files)
        elif p.operation == "monitor" and p.episode_id:
            episode = await service.get(f"episode/{p.episode_id}")
            if episode["seriesId"] != p.target:
                raise ServiceError(service.kind, "эпизод относится к другому сериалу")
            await service.write("PUT", "episode/monitor", json={"episodeIds": [p.episode_id], "monitored": p.monitored})
        elif p.operation in {"monitor", "profile"}:
            item = await service.update_item(p.target, p.monitored if p.operation == "monitor" else None,
                                             p.profile_id if p.operation == "profile" else None, p.season,
                                             all_seasons=p.all_seasons)
            if p.all_seasons:
                state = "включён" if p.monitored else "выключен"
                return f"Мониторинг всех обычных сезонов {series_label(item)} {state}."
            return arr_view(item)
        elif p.operation in {"search", "missing"} and p.episode_id:
            return await service.command("EpisodeSearch", episodeIds=[p.episode_id])
        elif p.operation in {"search", "missing"} and p.season is not None:
            return await service.command("SeasonSearch", seriesId=p.target, seasonNumber=p.season)
        elif p.operation == "cutoff":
            target = await service.item(p.target)
            if movie:
                return await service.command("MoviesSearch", movieIds=[p.target])
            ids = []
            for page in range(1, 11):
                episodes = await service.get("wanted/cutoff", page=page, pageSize=100,
                                             sortKey="episodes.airDateUtc", sortDirection="descending")
                ids.extend(row["id"] for row in records(episodes) if row.get("seriesId") == target["id"])
                if episodes.get("totalRecords", 0) <= page * 100:
                    break
            if not ids:
                raise ServiceError(service.kind, "эпизоды сериала ниже профиля не найдены в выборке")
            return await service.command("EpisodeSearch", episodeIds=ids)
        else:
            if movie:
                cmd, key = {"search": ("MoviesSearch", "movieIds"), "missing": ("MoviesSearch", "movieIds"),
                            "refresh": ("RefreshMovie", "movieId"), "rename": ("RenameMovie", "movieIds")}[p.operation]
            else:
                cmd, key = {"search": ("SeriesSearch", "seriesId"), "missing": ("SeriesSearch", "seriesId"),
                            "refresh": ("RefreshSeries", "seriesId"), "rename": ("RenameSeries", "seriesIds")}[p.operation]
            return await service.command(cmd, **{key: [p.target] if key.endswith("Ids") else p.target})
        return "Запрос принят сервисом."
