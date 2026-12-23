import asyncio
import re
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from html import unescape
from textwrap import shorten
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx

from .clients.arr import poster_url
from .clients.http import ServiceError
from .series import title_key

DEFAULT_DAYS = 90
EARLIEST_PREMIERE = date(1800, 1, 1)
MIN_RATING = 7.5
MIN_VOTES = 30
KIND_LABELS = {"movie": "фильм", "series": "сериал"}
YEAR = re.compile(r"\b(?:18|19|20|21)\d{2}\b")
MOVIES = re.compile(r"\b(?:фильм(?:ы|ов|ам|ами|ах)?|кино|мультфильм(?:ы|ов)?)\b")
SHOWS = re.compile(r"\b(?:телесериал|сериал)(?:ы|ов|ам|ами|ах)?\b")
DISCOVERY = re.compile(r"\b(?:новин(?:ки|ок|кам|ками|ках)|"
                       r"(?:новые|свежие|последние) (?:фильмы|сериалы|мультфильмы|премьеры)|"
                       r"что (?:недавно вышло|вышло нового|нового вышло)|последние релизы)\b")
DISCOVERY_RATING = re.compile(r"\b(?:лучш\w+|(?:с\s+)?высок\w+ рейтинг\w*)\b")
DISCOVERY_OPTION = re.compile(
    r"\b(?:(?:в|из) (?:jellyfin|медиатек[еи])|(?:найди|поищи|посоветуй|покажи)(?:те)?|"
    r"пожалуйста|мне|последние|свежие|новые|и|или|неважно|все|за|в|год(?:а|у)?|фильмов|сериалов)\b")
PROVIDERS = {"movie": "tmdb", "series": "tvdb"}
YOUTUBE_ID = re.compile(r"[\w-]{11}", flags=re.ASCII)


@dataclass(frozen=True)
class DiscoveryRequest:
    kinds: tuple[str, ...] = tuple(KIND_LABELS)
    year: int | None = None
    library_only: bool = False


@dataclass(frozen=True)
class MediaCard:
    kind: str
    title: str
    released: date | None
    rating: float | None
    rating_source: str
    identity: str = ""
    overview: str = ""
    remote_poster: str = ""
    jellyfin_poster: str = ""
    jellyfin_id: str = ""
    imdb_id: str = ""
    countries: tuple[str, ...] = ()
    genres: tuple[str, ...] = ()
    minutes: int = 0
    original_title: str = ""
    trailer_id: str = ""
    in_catalog: bool = False
    has_files: bool = False
    year: int | None = None
    cast_match: str = ""

    @property
    def release_year(self):
        return self.year or (self.released.year if self.released else None)

    def label(self):
        parts = [self.title[:185], KIND_LABELS[self.kind]]
        if self.released:
            parts.append(f"{self.released:%d.%m.%Y}")
        elif self.year:
            parts.append(str(self.year))
        if self.rating is not None:
            parts.append(f"{self.rating:.1f}/10 ({self.rating_source})")
        return " · ".join(parts)

    def facts(self):
        country = ", ".join(self.countries)[:90] or "не указана"
        lines = [f"Страна · {country}"]
        service = "Radarr" if self.kind == "movie" else "Sonarr"
        if self.jellyfin_id:
            lines.append("✓ В медиатеке Jellyfin")
        elif self.has_files:
            lines.append("✓ Файл в Radarr" if self.kind == "movie" else "✓ Есть скачанные серии в Sonarr")
        elif self.in_catalog:
            lines.append(f"Добавлено в {service}")
        if self.cast_match:
            lines.append(f"В ролях · {self.cast_match}")
        return lines

    def trailer(self):
        if self.trailer_id:
            return "Трейлер", "https://www.youtube.com/watch?" + urlencode({"v": self.trailer_id})
        year = str(self.release_year) if self.release_year else ""
        query = " ".join(filter(None, ((self.original_title or self.title)[:185], year, "трейлер")))
        return "Найти трейлер", "https://www.youtube.com/results?" + urlencode({"search_query": query})


@dataclass(frozen=True)
class PremiereResults:
    title: str
    items: tuple[MediaCard, ...] = ()
    notes: tuple[str, ...] = ()
    period_start: date | None = None

    def text(self):
        parts = [self.title]
        if self.items:
            parts.append("\n".join(f"• {item.label()}" for item in self.items[:8]))
        elif self.period_start is not None:
            parts.append("В доступных каталогах за этот период подходящих премьер нет.")
        if self.notes:
            parts.append("\n".join(self.notes))
        return "\n\n".join(parts)


def premiere_keys(item):
    keys = {(item.kind, "title", title_key(item.title), item.release_year)}
    if item.identity:
        keys.add((item.kind, "provider", item.identity))
    if item.imdb_id:
        keys.add((item.kind, "imdb", item.imdb_id))
    return keys


def discovery_request(text, target=None):
    if target == "releases":
        return None
    text = " ".join(text.casefold().replace("ё", "е").split())
    years = YEAR.findall(text)
    if len(years) > 1:
        return None
    year = int(years[0]) if years else None
    kinds = tuple(kind for kind, pattern in (("movie", MOVIES), ("series", SHOWS)) if pattern.search(text))
    ranked_year = year and kinds and DISCOVERY_RATING.search(text)
    if not DISCOVERY.search(text) and not ranked_year:
        return None
    remaining = DISCOVERY.sub(" ", text)
    for pattern in (MOVIES, SHOWS, YEAR, DISCOVERY_RATING, DISCOVERY_OPTION):
        remaining = pattern.sub(" ", remaining)
    if re.search(r"\w", remaining):
        return None
    library_only = target == "library-search" or bool(re.search(r"\b(?:в|из) (?:jellyfin|медиатек[еи])\b", text))
    return DiscoveryRequest(kinds or ((target,) if target in KIND_LABELS else tuple(KIND_LABELS)),
                            year, library_only)


def premiere_day(value, zone=None):
    if not isinstance(value, str):
        return None
    try:
        if zone and len(value) > 10:
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo:
                return timestamp.astimezone(zone).date()
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def movie_release_day(row):
    return min((value for field in ("inCinemas", "digitalRelease", "physicalRelease")
                if (value := premiere_day(row.get(field)))), default=None)


def premiere(kind, title, released, year, rating, rating_source, identity=None, *, overview=None, **metadata):
    if (isinstance(title, str) and title.strip() and released
            and (not year or released.year == year)
            and type(rating) in (float, int) and MIN_RATING <= rating <= 10):
        return MediaCard(kind, " ".join(title.split()), released, rating, rating_source,
                        str(identity) if identity else "", clean_overview(overview), **metadata)
    return None


def clean_overview(value):
    description = re.sub(r"<[^>]*>", " ", unescape(value)) if isinstance(value, str) else ""
    return shorten(description, width=950, placeholder="…")


def russian_overview(value):
    words = re.findall(r"[^\W\d_]+", value.casefold())
    russian = sum(re.fullmatch(r"[а-яё]+", word) is not None for word in words)
    return russian > len(words) / 2 and not re.search(r"[іїєґўјљњћђџ]", value, flags=re.I)


def text_values(values):
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


def youtube_id(value):
    if not isinstance(value, str):
        return ""
    if YOUTUBE_ID.fullmatch(value):
        return value
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.scheme != "https":
        return ""
    video = ""
    if url.netloc in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        video = parse_qs(url.query).get("v", [""])[0]
    elif url.netloc == "youtu.be":
        video = url.path.removeprefix("/")
    return video if YOUTUBE_ID.fullmatch(video) else ""


def arr_metadata(row):
    return dict(remote_poster=poster_url(row), countries=text_values(row.get("countries") or row.get("country")),
                genres=text_values(row.get("genres")), minutes=row.get("runtime") or 0,
                original_title=row.get("originalTitle") or "", imdb_id=row.get("imdbId") or "",
                trailer_id=youtube_id(row.get("youTubeTrailerId")))


def library_identity(row, kind):
    ids = {key.casefold(): value for key, value in (row.get("ProviderIds") or {}).items()}
    return ids.get(PROVIDERS[kind]), ids.get("imdb", "")


def library_metadata(row):
    trailers = row.get("RemoteTrailers") or []
    trailer_id = next((video for entry in trailers if (video := youtube_id(entry.get("Url")))), "")
    item_id = row.get("Id") or ""
    ticks = row.get("RunTimeTicks") or 0
    return dict(jellyfin_id=item_id, countries=text_values(row.get("ProductionLocations")),
                jellyfin_poster=item_id if (row.get("ImageTags") or {}).get("Primary") else "",
                genres=text_values(row.get("Genres")), minutes=ticks // 600_000_000, trailer_id=trailer_id,
                original_title=row.get("OriginalTitle") or "")


def movie_candidates(rows):
    for row in rows:
        ratings = row.get("ratings") or {}
        for provider, label in (("imdb", "IMDb"), ("tmdb", "TMDB"), ("trakt", "Trakt")):
            votes = (ratings.get(provider) or {}).get("votes")
            if type(votes) is int and votes >= MIN_VOTES:
                rating = ratings[provider].get("value")
                break
        else:
            continue
        released = movie_release_day(row)
        item = premiere("movie", row.get("title"), released, row.get("year"), rating, label, row.get("tmdbId"),
                        overview=row.get("overview"), **arr_metadata(row))
        if item:
            yield item


def series_candidates(rows):
    for row in rows:
        rating = row.get("ratings") or {}
        votes = rating.get("votes")
        if type(votes) is not int or votes < MIN_VOTES:
            continue
        item = premiere("series", row.get("title"), premiere_day(row.get("firstAired")), row.get("year"),
                        rating.get("value"), "TVDB", row.get("tvdbId"), overview=row.get("overview"),
                        **arr_metadata(row))
        if item:
            yield item


def library_candidates(rows, zone):
    for row in rows:
        kind = {"Movie": "movie", "Series": "series"}.get(row.get("Type"))
        if not kind:
            continue
        identity, imdb = library_identity(row, kind)
        item = premiere(kind, row.get("Name"), premiere_day(row.get("PremiereDate"), zone),
                        row.get("ProductionYear"), row.get("CommunityRating"), "Jellyfin", identity,
                        overview=row.get("Overview"), imdb_id=imdb, **library_metadata(row))
        if item:
            yield item


def ranked_premieres(items, request, start, end):
    selected, identities, titles, imdb_ids = [], {}, {}, {}
    eligible = (item for item in items if item.kind in request.kinds and start <= item.released <= end)
    for item in sorted(eligible, key=lambda value: (value.released, value.rating), reverse=True):
        identity = (item.kind, item.identity)
        title = (item.kind, title_key(item.title), item.released.year)
        imdb_id = (item.kind, item.imdb_id)
        index = identities.get(identity, imdb_ids.get(imdb_id, titles.get(title)))
        if index is not None:
            match = selected[index]
            if not (item.identity and match.identity and item.identity != match.identity):
                selected[index] = replace(match, **{key: getattr(match, key) or getattr(item, key) for key in
                                          ("identity", "overview", "remote_poster", "jellyfin_poster", "jellyfin_id",
                                           "imdb_id", "countries", "genres", "minutes", "original_title", "trailer_id")})
                if item.identity:
                    identities[identity] = index
                if item.imdb_id:
                    imdb_ids[imdb_id] = index
            continue
        if item.identity:
            identities[identity] = len(selected)
        if item.imdb_id:
            imdb_ids[imdb_id] = len(selected)
        titles[title] = len(selected)
        selected.append(item)
    return tuple(selected)


def apply_catalog_status(items, catalog_movies, catalog_shows, library):
    catalog = {("movie", str(row["tmdbId"])): row for row in catalog_movies if row.get("tmdbId")}
    catalog.update({("series", str(row["tvdbId"])): row for row in catalog_shows if row.get("tvdbId")})
    local = {}
    for row in library:
        kind = {"Movie": "movie", "Series": "series"}.get(row.get("Type"))
        if not kind:
            continue
        external, imdb = library_identity(row, kind)
        if external:
            local[(kind, str(external))] = row
        if imdb:
            local[(kind, imdb)] = row
    for item in items:
        key = (item.kind, item.identity)
        row = catalog.get(key)
        if row:
            has_files = (row.get("hasFile") is True if item.kind == "movie" else
                         ((row.get("statistics") or {}).get("episodeFileCount") or 0) > 0)
            item = replace(item, in_catalog=True, has_files=has_files)
        match = local.get(key) or local.get((item.kind, item.imdb_id))
        if match:
            item = replace(item, **{field: value if value and field.startswith("jellyfin_") else
                                    getattr(item, field) or value for field, value in library_metadata(match).items()})
            local_overview = clean_overview(match.get("Overview"))
            if local_overview and (not item.overview or russian_overview(local_overview) and not russian_overview(item.overview)):
                item = replace(item, overview=local_overview)
        yield item


async def recent_premieres(ops, actor, request, *, before=None, catalogs=None):
    zone = ZoneInfo(ops.c.timezone)
    today = datetime.now(zone).date()
    if request.year and request.year > today.year:
        return PremiereResults(f"Премьеры {request.year} года ещё не начались.")
    if request.year:
        start, end = date(request.year, 1, 1), min(today, date(request.year, 12, 31))
        interval = f"{request.year} год"
    else:
        end = before - timedelta(days=1) if before is not None else today
        start = max(EARLIEST_PREMIERE, end - timedelta(days=DEFAULT_DAYS - 1))
        interval = f"{start:%d.%m.%Y} – {end:%d.%m.%Y}" if before is not None else f"последние {DEFAULT_DAYS} дней"
    radarr, sonarr = ops.arr["movie"], ops.arr["series"]
    sources = []
    if not request.library_only and "movie" in request.kinds and ops.c.radarr.url:
        sources.extend((
            ("Radarr Discover", lambda: radarr.get("importlist/movie", includeTrending="true", includePopular="true"),
             movie_candidates),
            ("Каталог Radarr", radarr.collection, movie_candidates),
        ))
    if not request.library_only and "series" in request.kinds and ops.c.sonarr.url:
        sources.append(("Sonarr", sonarr.collection, series_candidates))
    if ops.c.jellyfin.url:
        sources.append(("Jellyfin", lambda: ops.jelly.premieres(actor.user, start, end, request.kinds, zone),
                        lambda rows: library_candidates(rows, zone)))

    async def read(name, fetch):
        use_cache = catalogs is not None and name != "Jellyfin"
        cached = catalogs.get(name) if use_cache else None
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            async with asyncio.timeout(9):
                rows = await fetch()
                if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                    if use_cache:
                        catalogs[name] = (time.monotonic() + 120, rows)
                    return rows
        except (ServiceError, TimeoutError):
            return None

    if not sources:
        return PremiereResults("Подключите каталог фильмов или сериалов, чтобы искать новинки.")
    results = await asyncio.gather(*(read(name, fetch) for name, fetch, _ in sources))
    failed = [name for (name, _, _), result in zip(sources, results, strict=True) if result is None]
    available = [name for (name, _, _), result in zip(sources, results, strict=True) if result is not None]
    if not available:
        return PremiereResults("Каталоги новинок сейчас недоступны.")
    selected = ranked_premieres((item for (_, _, convert), rows in zip(sources, results, strict=True)
                                 for item in convert(rows or [])), request, start, end)
    rows_by_source = {name: rows or [] for (name, _, _), rows in zip(sources, results, strict=True)}
    selected = tuple(apply_catalog_status(selected, rows_by_source.get("Каталог Radarr", []),
                                         rows_by_source.get("Sonarr", []), rows_by_source.get("Jellyfin", [])))
    title = f"Новинки · {interval} · от {MIN_RATING:g}/10"
    notes = ["Проверено · " + ", ".join(available)]
    if failed:
        notes.append("Недоступно · " + ", ".join(failed))
    return PremiereResults(title, selected, tuple(notes), start)


async def wikidata_rows(http, query, *, timeout):
    try:
        async with asyncio.timeout(timeout):
            response = await http.get("https://query.wikidata.org/sparql", params={"query": query, "format": "json"},
                                      headers={"User-Agent": "MediaBot/1.0 (https://github.com/BAzeRlok/mediabot)"},
                                      timeout=timeout)
            response.raise_for_status()
            rows = response.json()["results"]["bindings"]
            return rows if isinstance(rows, list) else None
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
        return None


async def wikidata_labels(http, indexed_items, body, *, timeout=4):
    indexed_items = dict(indexed_items)
    ids = {"P4947": [], "P4835": [], "P345": []}
    for index, item in indexed_items.items():
        if re.fullmatch(r"[1-9][0-9]{0,11}", item.identity):
            ids["P4947" if item.kind == "movie" else "P4835"].append((item.identity, index))
        if re.fullmatch(r"tt[0-9]{5,12}", item.imdb_id):
            ids["P345"].append((item.imdb_id, index))
    branches = []
    for prop, entries in ids.items():
        if entries:
            values = " ".join(f'("{value}" {index})' for value, index in entries)
            branches.append(f"{{ VALUES (?id ?index) {{ {values} }} ?item wdt:{prop} ?id. }}")
    if not branches:
        return {}
    query = "SELECT DISTINCT ?index ?name WHERE { " + " UNION ".join(branches) + " " + body + " } LIMIT 50"
    rows = await wikidata_rows(http, query, timeout=timeout)
    if rows is None:
        return None
    try:
        names = {}
        for row in rows:
            index = int(row["index"]["value"])
            if index in indexed_items:
                names.setdefault(index, []).append(row["name"]["value"])
        return {index: text_values(labels) for index, labels in names.items()}
    except (ValueError, KeyError, TypeError):
        return None


async def premiere_countries(http, items):
    missing = ((index, item) for index, item in enumerate(items) if not item.countries)
    return await wikidata_labels(http, missing,
                                 '?item wdt:P495 ?country. ?country rdfs:label ?name. FILTER(LANG(?name) = "ru")') or {}


async def premiere_poster(ops, item):
    if item.jellyfin_poster:
        try:
            async with asyncio.timeout(3):
                return await ops.jelly.poster(item.jellyfin_poster)
        except (ServiceError, TimeoutError):
            pass
    if item.remote_poster:
        try:
            async with asyncio.timeout(4):
                return await ops.arr[item.kind].poster_image(item.remote_poster)
        except (ServiceError, TimeoutError):
            pass
    return None
