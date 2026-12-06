import asyncio
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from html import unescape
from textwrap import shorten
from zoneinfo import ZoneInfo

from .clients.arr import poster_url
from .clients.http import ServiceError
from .series import title_key

DEFAULT_DAYS = 90
MIN_RATING = 7.5
MIN_VOTES = 30
KIND_LABELS = {"movie": "фильм", "series": "сериал"}
YEAR = re.compile(r"\b(?:18|19|20|21)\d{2}\b")
MOVIES = re.compile(r"\b(?:фильм(?:ы|ов|ам|ами|ах)?|кино|мультфильм(?:ы|ов)?)\b")
SHOWS = re.compile(r"\b(?:телесериал|сериал)(?:ы|ов|ам|ами|ах)?\b")
DISCOVERY = re.compile(r"\b(?:новин(?:ки|ок|кам|ками|ках)|"
                       r"(?:новые|свежие|последние) (?:фильмы|сериалы|мультфильмы|премьеры)|"
                       r"что (?:недавно вышло|вышло нового|нового вышло)|последние релизы)\b")


@dataclass(frozen=True)
class DiscoveryRequest:
    kinds: tuple[str, ...]
    year: int | None
    library_only: bool


@dataclass(frozen=True)
class Premiere:
    kind: str
    title: str
    released: date
    rating: float
    rating_source: str
    identity: str = ""
    overview: str = ""
    remote_poster: str = ""
    jellyfin_poster: str = ""

    def label(self):
        return (f"{self.title[:185]} · {KIND_LABELS[self.kind]} · {self.released:%d.%m.%Y}"
                f" · {self.rating:.1f}/10 ({self.rating_source})")


@dataclass(frozen=True)
class PremiereResults:
    title: str
    items: tuple[Premiere, ...] = ()
    notes: tuple[str, ...] = ()

    def text(self):
        parts = [self.title]
        if self.items:
            parts.append("\n".join(f"• {item.label()}" for item in self.items))
        if self.notes:
            parts.append("\n".join(self.notes))
        return "\n\n".join(parts)


def discovery_request(text, target=None):
    if target == "releases":
        return None
    text = " ".join(text.casefold().replace("ё", "е").split())
    year = YEAR.search(text)
    kinds = tuple(kind for kind, pattern in (("movie", MOVIES), ("series", SHOWS)) if pattern.search(text))
    ranked_year = year and kinds and re.search(r"\b(?:лучш\w+|высок\w+ рейтинг\w*)\b", text)
    if not DISCOVERY.search(text) and not ranked_year:
        return None
    library_only = target == "library-search" or bool(re.search(r"\b(?:в|из) (?:jellyfin|медиатек[еи])\b", text))
    return DiscoveryRequest(kinds or ((target,) if target in KIND_LABELS else tuple(KIND_LABELS)),
                            int(year[0]) if year else None, library_only)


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


def premiere(kind, title, released, year, rating, rating_source, identity=None, *,
             overview=None, remote_poster="", jellyfin_poster=""):
    if (isinstance(title, str) and title.strip() and released
            and (not year or released.year == year)
            and type(rating) in (float, int) and MIN_RATING <= rating <= 10):
        description = re.sub(r"<[^>]*>", " ", unescape(overview)) if isinstance(overview, str) else ""
        return Premiere(kind, " ".join(title.split()), released, rating, rating_source,
                        str(identity) if identity else "", shorten(description, width=280, placeholder="…"),
                        remote_poster, jellyfin_poster)
    return None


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
        released = min((value for field in ("inCinemas", "digitalRelease", "physicalRelease")
                        if (value := premiere_day(row.get(field)))), default=None)
        item = premiere("movie", row.get("title"), released, row.get("year"), rating, label, row.get("tmdbId"),
                        overview=row.get("overview"), remote_poster=poster_url(row))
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
                        remote_poster=poster_url(row))
        if item:
            yield item


def library_candidates(rows, zone):
    for row in rows:
        kind = {"Movie": "movie", "Series": "series"}.get(row.get("Type"))
        if not kind:
            continue
        ids = {key.casefold(): value for key, value in (row.get("ProviderIds") or {}).items()}
        identity = ids.get("tmdb" if kind == "movie" else "tvdb")
        image_id = row.get("Id") if (row.get("ImageTags") or {}).get("Primary") else ""
        item = premiere(kind, row.get("Name"), premiere_day(row.get("PremiereDate"), zone),
                        row.get("ProductionYear"), row.get("CommunityRating"), "Jellyfin", identity,
                        overview=row.get("Overview"), jellyfin_poster=image_id or "")
        if item:
            yield item


def ranked_premieres(items, request, start, end):
    selected, identities, titles = [], {}, {}
    eligible = (item for item in items if item.kind in request.kinds and start <= item.released <= end)
    for item in sorted(eligible, key=lambda value: (value.released, value.rating), reverse=True):
        identity = (item.kind, item.identity)
        title = (item.kind, title_key(item.title), item.released.year)
        index = identities.get(identity, titles.get(title))
        if index is not None:
            match = selected[index]
            if not (item.identity and match.identity and item.identity != match.identity):
                selected[index] = replace(match, identity=match.identity or item.identity,
                                          overview=match.overview or item.overview,
                                          remote_poster=match.remote_poster or item.remote_poster,
                                          jellyfin_poster=match.jellyfin_poster or item.jellyfin_poster)
                if item.identity:
                    identities[identity] = index
            continue
        if item.identity:
            identities[identity] = len(selected)
        titles[title] = len(selected)
        selected.append(item)
    return tuple(selected[:8])


async def recent_premieres(ops, actor, request):
    zone = ZoneInfo(ops.c.timezone)
    today = datetime.now(zone).date()
    if request.year and request.year > today.year:
        return PremiereResults(f"Премьеры {request.year} года ещё не начались.")
    start = date(request.year, 1, 1) if request.year else today - timedelta(days=DEFAULT_DAYS - 1)
    end = min(today, date(request.year, 12, 31)) if request.year else today
    radarr, sonarr = ops.arr["movie"], ops.arr["series"]
    sources = []
    if not request.library_only and "movie" in request.kinds and ops.c.radarr.url:
        sources.extend((
            ("Radarr Discover", lambda: radarr.get("importlist/movie", includeTrending="true", includePopular="true"),
             movie_candidates),
            ("Календарь Radarr", lambda: radarr.calendar(start, end), movie_candidates),
        ))
    if not request.library_only and "series" in request.kinds and ops.c.sonarr.url:
        sources.append(("Sonarr", sonarr.collection, series_candidates))
    if ops.c.jellyfin.url:
        sources.append(("Jellyfin", lambda: ops.jelly.premieres(actor.user, start, end, request.kinds, zone),
                        lambda rows: library_candidates(rows, zone)))

    async def read(fetch, convert):
        try:
            async with asyncio.timeout(9):
                rows = await fetch()
                if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                    return list(convert(rows))
        except (ServiceError, TimeoutError):
            return None

    if not sources:
        return PremiereResults("Подключите каталог фильмов или сериалов, чтобы искать новинки.")
    results = await asyncio.gather(*(read(fetch, convert) for _, fetch, convert in sources))
    failed = [name for (name, _, _), result in zip(sources, results, strict=True) if result is None]
    available = [name for (name, _, _), result in zip(sources, results, strict=True) if result is not None]
    if not available:
        return PremiereResults("Каталоги новинок сейчас недоступны.")
    selected = ranked_premieres((item for rows in results if rows for item in rows), request, start, end)
    interval = f"{request.year} год" if request.year else f"последние {DEFAULT_DAYS} дней"
    title = f"Новинки · {interval} · от {MIN_RATING:g}/10"
    if not selected:
        title += "\n\nВ доступных каталогах за этот период подходящих премьер нет."
    notes = ["Проверено · " + ", ".join(available)]
    if failed:
        notes.append("Недоступно · " + ", ".join(failed))
    return PremiereResults(title, selected, tuple(notes))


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
