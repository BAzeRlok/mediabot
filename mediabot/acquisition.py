import asyncio
import html
import re
import time
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit

import httpx

from . import metrics, models as m
from .clients.arr import records
from .clients.http import ServiceError
from .clients.prowlarr import LEGACY_IMPORT_CATEGORY, describe_release, preferred_group, release_preference_rejection
from .quality import HDR_FORMAT, quality_rank, video_range
from .series import catalog_titles, localized_series_id, series_label, title_key
from .voiceovers import MEDIA_MARKER, identify_voiceovers, title_voiceovers, voiceover_rank

ACQUISITION = (r"(?:(?:нужно|надо|хочу)\s+)?(?:найди|найти|поискать)\s+и\s+(?:скачай|скачать|загрузи|загрузить)|"
               r"нужно скачать|надо скачать|хочу скачать|"
               r"скачай|докачай|загрузи|поставь на загрузку")
RELEASE_SEARCH = (r"(?:найди(?:те)?|поищи(?:те)?|ищи|найти|покажи(?:те)?)\s+(?:мне\s+)?"
                  r"(?:торрент(?:ы)?|раздач[уи]|релиз(?:ы)?)(?:\s+(?:для|на|с))?")
DOWNLOAD_COMMAND = re.compile(rf"^(?:пожалуйста[, ]+)?(?:{ACQUISITION}|{RELEASE_SEARCH})\s+", re.I)
REDOWNLOAD = re.compile(r"(?:^|[,;]\s*|\s+и\s+)(?:пожалуйста[, ]+)?"
                        r"(?:(?:я\s+)?(?:хочу|хотел[аи]?|надо|нужно|давай)\s+)?"
                        r"(?:перекача(?:й(?:те)?|ть)|скача(?:й(?:те)?|ть)(?:\s+(?:его|е[её]|их|это))?\s+(?:заново|повторно))(?!\w)\s*", re.I)
OTHER_QUALITY = re.compile(r"\bв\s+(?:другом|новом|ином)\s+качестве\b", re.I)
SAME_MEDIA = re.compile(r"(?:его|е[её]|их|это|этот фильм|этот сериал|этот мультфильм)", re.I)
PREFIX = re.compile(rf"^(?:пожалуйста[, ]+)?(?:{ACQUISITION}|{RELEASE_SEARCH}|найди|поищи|ищи|"
                    rf"(?:(?:нужно|надо|хочу)\s+)?найти|поискать)(?: мне)?\s+", re.I)
KIND = re.compile(r"^(?:(?:советский|российский)\s+)?(мультфильм|сериал|фильм)(?:а|ом)?\s+", re.I)
ROOT = re.compile(r"(?:\s+и\s+(?:положи|сохрани|помести|закинь)(?:\s+(?:его|её|их))?)?"
                  r"\s+в\s+(?:(?:каталог|папку|директорию)\s+)?(?P<root>/[\w/ .-]+|мультфильмы|мультики|фильмы|сериалы)\s*$", re.I)
NAMED_ROOT = re.compile(r"\s+в\s+(?:каталог|папку|директорию)\s+(.+)$", re.I)
ROOT_ALIASES = {"мультфильмы": "mult", "мультики": "mult", "фильмы": "movies", "сериалы": "tv"}
YEAR = re.compile(r"(?:\s+|\s*\()((?:19|20)\d{2})(?:\s*г(?:од(?:а)?)?\.?)?\)?\s*$", re.I)
ANIMATED_SUFFIX = re.compile(r"\s+(?:советский\s+)?мультфильм\s*$", re.I)
YEAR_REPLY = re.compile(r"((?:18|19|20)\d{2}|\d{2})(?:\s*(г(?:од(?:а|у|е)?)?\.?))?", re.I)
DOWNLOAD_REPLY = re.compile(r"(?:(?:нужно|надо|хочу|давай|попробуй)\s+)?(?:скачай|скачать|скачаем|загрузи|загрузить)"
                            r"(?:\s+(?:его|е[её]|их|это|этот фильм|этот сериал|этот мультфильм))?", re.I)
SEASON = re.compile(r"\b(?:сезон\s+(\d{1,2})|(\d{1,2})\s+сезон)\b", re.I)
SEASON_NUMBER = r"[1-9]\d?"
SEASON_TERM = rf"{SEASON_NUMBER}(?:\s*[-–—]\s*{SEASON_NUMBER})?"
SEASON_SELECTION = re.compile(rf"(?:(сезон(?:ы|ов|а)?)\s*:?\s*)?({SEASON_TERM}"
                              rf"(?:\s*(?:[,;]|\bи\b)\s*{SEASON_TERM})*)(?:\s+(сезон(?:ы|ов|а)?))?", re.I)
MISSING_SEASON_WORDS = r"(?:остальные|оставшиеся|недостающие|пропущенные|отсутствующие|нескачанные)"
MISSING_SEASONS = re.compile(rf"(?:все\s+)?{MISSING_SEASON_WORDS}\s+сезоны"
                             r"(?:\s+(?:сериала\s+)?(.+))?", re.I)
ALL_SEASONS = re.compile(r"все\s+сезоны(?:\s+(?:сериала\s+)?(.+))?", re.I)
MONITOR_SEASONS = re.compile(r"(?:пожалуйста[, ]+)?(включи|включите|включить|отключи|отключите|отключить|"
                             r"выключи|выключите|выключить)\s+мониторинг\s+"
                             r"(?:всех сезонов|для всех сезонов|во всех сезонах)(?:\s+(?:сериала\s+)?(.+))?", re.I)
RESOLUTION = re.compile(r"\b(2160|1440|1080|720|576|480)[pр]?\b|\b([24])\s*[kк]\b", re.I)
QUALITY_PREFERENCE = re.compile(r"\b(?:желательно|предпочтительно|лучше|по возможности)\b", re.I)
NO_HDR = re.compile(r"\bбез\s+(?:hdr(?:10\+?)?|dolby[ ._-]*vision|dovi|dv)|\b(?:только\s+)?sdr\b", re.I)
ALLOW_HDR = re.compile(r"\b(?:с\s+hdr|hdr\s+(?:можно|не важен|подойдёт|подойдет))\b", re.I)
FORMAT = {
    "MKV": r"(?<!\w)(?:mkv|matroska)(?!\w)", "MP4": r"(?<!\w)(?:mp4|m4v|mov)(?!\w)",
    "AVI": r"(?<!\w)avi(?!\w)", "WebM": r"(?<!\w)webm(?!\w)", "MPEG-TS": r"(?<!\w)(?:m2ts|mpeg-ts)(?!\w)",
    "H.264": r"(?<!\w)(?:[hx][. _-]?264|avc)(?!\w)", "HEVC": r"(?<!\w)(?:[hx][. _-]?265|hevc)(?!\w)",
    "AV1": r"(?<!\w)av1(?!\w)", "VP9": r"(?<!\w)vp9(?!\w)", "MPEG-4": r"(?<!\w)(?:xvid|divx)(?!\w)",
    "VP8": r"(?<!\w)vp8(?!\w)", "MPEG-2": r"(?<!\w)mpeg[ ._-]?2(?!\w)",
}
VIDEO_CONTAINERS = {"MKV", "MP4", "AVI", "WebM", "MPEG-TS"}
RU = r"(?<!\w)(?:rus|russian|рус(?:ский|ская|ское)?)(?!\w)"
OTHER_AUDIO = re.compile(r"\b(?:eng|english|англ\w*|ukr|ukrainian|украинск\w*)\b", re.I)
ORIGINAL_AUDIO = re.compile(r"(?<!\w)(?:original(?:[ ._-]+audio)?|оригинал(?:ьн\w*(?:[ ._-]+(?:звук|дорожк\w*))?)?)(?!\w)", re.I)
AUDIO_LINE = re.compile(r"(?:^|\n)\s*(?:[аa]удио(?:дорожк[аи])?(?:\s*#?\s*\d+)?|audio(?:\s*#?\s*\d+)?|звук|озвучка|перевод|язык)"
                        r"\s*[:–—-]\s*([^\n]{1,250})", re.I)
MEDIA_SECTION = re.compile(r"^[ \t]*(General|Общее|Video|Видео|Audio|Аудио|Text|Текст|Menu|Меню)"
                           r"(?:[ \t]*#?[ \t]*\d+)?[ \t]*$", re.I | re.M)
AUDIO_LANGUAGE = re.compile(r"^[ \t]*(?:Language|Язык)[ \t]*[:–—-][ \t]*([^\n]+)", re.I | re.M)
AUDIO_TRACK_TITLE = re.compile(r"^[ \t]*(?:Title|Название|Заголовок)[ \t]*[:–—-][ \t]*([^\n]+)", re.I | re.M)
VIDEO_HEIGHT = re.compile(r"^[ \t]*(?:Height|Высота)[ \t]*:[ \t]*(\d[ \u00a0]?\d{3}|\d{3})(?!\d)", re.I | re.M)
AUDIO_TYPES = {
    "дубляж": r"\b(?:дубляж|дублированн\w*|dub)\b",
    "многоголосый перевод": r"\bмногоголос\w*\b",
    "двухголосый перевод": r"\bдвухголос\w*\b",
    "одноголосый перевод": r"\bодноголос\w*\b",
}
SUBTITLES = r"(?:субтитр\w*|subtitles?|subs?)(?:\s*[:=–—-]?\s*)"
ARCHIVE = re.compile(r"(?<!\w)(?:bdmv|video_ts|dvd[59]|iso|rar|zip|7z)(?!\w)", re.I)
PACK = re.compile(r"(?:\bs(\d{1,2})\b|\b(?:сезон|season)\s*(\d{1,2})\b|\b(\d{1,2})\s+сезон\b)", re.I)
PACK_RANGE = re.compile(r"\bs(?P<season>\d{1,2})[ ._-]*e0{0,2}1\s*[-–—]\s*"
                        r"(?:s(?P<last_season>\d{1,2})[ ._-]*)?e?(?P<last>\d{1,3})\b"
                        r"(?:\s*(?:of|из)\s*(?P<total>\d{1,3})\b)?", re.I)
EPISODE = re.compile(r"\bs\d{1,2}[ ._-]*e\d{1,3}\b|\b\d{1,2}x\d{2,3}\b|\b(?:серии|эпизоды)\s*[:№]?\s*\d", re.I)
MULTISEASON = re.compile(r"(?:сезон\w*|seasons?|(?<!\w)s)\s*\d{1,2}\s*[-–—+]\s*s?\d{1,2}", re.I)
COLLECTION = re.compile(r"\b(?:сборник|коллекция|collection)\b|(?<!\d)(?:19|20)\d{2}\s*[-–—]\s*(?:19|20)\d{2}", re.I)
UNKNOWN_QUALITY = "Unknown is not wanted in profile"
MINIMUM_SEEDERS = re.compile(r"Not enough seeders: \d+\. Minimum seeders: (\d+)", re.I)
ALREADY_DOWNLOADED = "Уже скачан."
ALREADY_QUEUED = "Уже в очереди загрузки."
RELEASE_CACHE_SECONDS = 45
SONARR_HEAD_START_SECONDS = 1.5


class SubmissionUncertain(ServiceError):
    pass


@dataclass(frozen=True)
class Request:
    title: str
    kind: str | None = None
    year: int | None = None
    season: int | None = None
    root: str = ""
    profile: str = ""
    quality: str = ""
    animated: bool = False
    soviet: bool = False
    missing_seasons: bool = False
    monitor_seasons: bool | None = None
    auto_seasons: bool = False
    seasons: tuple[int, ...] = ()
    redownload: bool = False
    preferred_quality: str = ""
    no_hdr: bool = False
    monitor_download: bool = False


@dataclass(frozen=True)
class ReleaseOffer:
    text: str
    plan: m.AcquisitionStep


@dataclass(frozen=True)
class ReleaseMetadata:
    audio: str
    video: str
    quality: str
    voiceovers: tuple[str, ...]
    named_voiceovers: tuple[str, ...]
    original: str = ""
    audio_types: tuple[str, ...] = ()
    dynamic_range: str = ""

    @property
    def audio_summary(self):
        labels = [", ".join(self.voiceovers)] if self.voiceovers else []
        if self.named_voiceovers:
            names = ", ".join(self.named_voiceovers)
            labels.append(f"{names} (по названию)" if self.audio == "по метаданным" else names)
        if self.audio:
            labels.insert(0, f"Русская озвучка — {self.audio}")
            if self.audio_types:
                labels.append(", ".join(self.audio_types))
            if not (self.voiceovers or self.named_voiceovers):
                labels.append("Студия неизвестна")
        if self.original:
            labels.append(f"Оригинальная дорожка — {self.original}")
        return " · ".join(labels)


@dataclass(frozen=True)
class ReleaseDetail:
    title: str
    indexer: str
    size: int
    seeds: int | None
    audio: str
    video: str
    quality: str
    status: str
    offer: ReleaseOffer | None = None
    source: str = ""
    dynamic_range: str = ""


@dataclass(frozen=True)
class SearchResult:
    text: str
    releases: tuple[ReleaseDetail, ...] = ()
    proposal: str | None = None
    preferred: ReleaseOffer | None = None
    can_redownload: bool = False
    monitoring: ReleaseOffer | None = None


@dataclass(frozen=True)
class SearchInputs:
    collection: list
    roots: list
    profiles: list
    indexers: list
    preferences: dict
    prowlarr_import: tuple[str, str] | None = None
    sonarr_gate: asyncio.Lock | None = None
    queue: tuple[dict, ...] = ()


def resolution_name(match):
    if match[1]:
        return f"{match[1]}p"
    return "1440p" if match[2] == "2" else "2160p"


def request_from_text(text, force=False):
    text = " ".join(text.strip().split()).strip(" ?.!")
    if DOWNLOAD_REPLY.fullmatch(text):
        return None
    auto = bool(re.search(r"\bавтоматически\b", text, re.I))
    if auto and re.search(rf"\b(?:все|{MISSING_SEASON_WORDS})\s+сезоны\b", text, re.I):
        text = re.sub(r"\bавтоматически\b\s*", "", text, flags=re.I).strip()
    monitor = MONITOR_SEASONS.fullmatch(text)
    prefix = PREFIX.match(text)
    if monitor:
        text = monitor[2] or ""
    elif prefix:
        text = text[prefix.end():]
    elif not season_selection(text):
        # Bare titles are accepted in the search menu and for names with no question or command.
        if re.match(r"^(?:что такое|кто так(?:ой|ая|ие)|можно ли|можешь|можете|подскажи(?:те)?|"
                    r"посоветуй(?:те)?|порекомендуй(?:те)?|"
                    r"хочу (?:узнать|посмотреть)|не помню)\b", text, re.I):
            return None
        if not force and (not re.fullmatch(r"[\w«»'’ .:\-–—()]{2,100}", text)
                          or len(text.split()) > 7 or text.isdecimal()
                          or re.match(r"^(?:что|сколько|где|покажи|какие|как|когда|почему|посмотри|проверь|"
                                      r"это|да|нет|привет|спасибо|давай|добавь|запусти|обнови|отмена|"
                                      r"профиль|сезон|кто|зачем)\b", text, re.I)):
            return None
    if not monitor and (seasons := season_selection(text)):
        return Request("", kind="series", seasons=seasons)
    root_match = ROOT.search(text) or NAMED_ROOT.search(text)
    root = root_match[1].strip(" «»\"'") if root_match else ""
    if root_match:
        text = re.sub(r"\s+и\s+(?:положи|сохрани|помести|закинь)(?:\s+(?:его|её|их))?\s*$",
                      "", text[:root_match.start()], flags=re.I)
    all_seasons = ALL_SEASONS.fullmatch(text)
    missing = MISSING_SEASONS.fullmatch(text) or all_seasons
    if missing:
        text = missing[1] or ""
        if re.fullmatch(r"(?:(?:этого|того|данного)\s+)?сериала", text, re.I):
            text = ""
    animated = bool(re.search(r"\bмультфильм\b", text, re.I) or title_key(root.split("/")[-1]) in
                    {"mult", "мультфильмы", "мультики"})
    soviet = bool(re.search(r"\bсоветск\w*\b", text, re.I))
    kind_match = KIND.match(text)
    kind = ("series" if kind_match[1].casefold() == "сериал" else "movie") if kind_match else (
        "movie" if animated else None)
    if kind_match:
        animated = animated or kind_match[1].casefold() == "мультфильм"
        text = text[kind_match.end():]
    if missing or monitor:
        kind = "series"
    text = ANIMATED_SUFFIX.sub("", text)
    text = re.sub(r"\s+(?:с\s+русск\w*\s+(?:озвучкой|дорожкой|звуком)|на\s+русском(?:\s+языке)?)\b",
                  "", text, flags=re.I)
    quality = RESOLUTION.search(text)
    preferred_quality = bool(quality and QUALITY_PREFERENCE.search(text))
    no_hdr = bool(NO_HDR.search(text))
    if quality:
        text = re.sub(r"\s+(?:(?:желательно|предпочтительно|лучше|по возможности)\s+)?(?:в\s+)?" +
                      re.escape(quality[0]) + r"\b", "", text, flags=re.I)
    if no_hdr:
        text = NO_HDR.sub("", text)
        text = re.sub(r"\s+(?:и|но)\s*$", "", text, flags=re.I)
    season = SEASON.search(text)
    if season:
        kind = "series"
        text = text[:season.start()] + text[season.end():]
    year = YEAR.search(text)
    if year:
        text = ANIMATED_SUFFIX.sub("", text[:year.start()])
    if kind is None and (suffix := re.search(r"\s+(сериал|фильм)$", text.rstrip(), re.I)):
        kind = "series" if suffix[1].casefold() == "сериал" else "movie"
        text = text[:suffix.start()]
    title = text.strip(" ,.!«»\"'")
    if (not title and not (missing or monitor)) or len(title) > 180:
        return None
    return Request(title, kind, int(year[1]) if year else None,
                   int(season[1] or season[2]) if season else None, root,
                   quality=resolution_name(quality) if quality and not preferred_quality else "",
                   preferred_quality=resolution_name(quality) if preferred_quality else "", no_hdr=no_hdr,
                   animated=animated, soviet=soviet,
                   missing_seasons=bool(missing), monitor_seasons=monitor[1].casefold().startswith("включ") if monitor else None,
                   auto_seasons=bool(all_seasons or missing and auto))


def redownload_from_text(text):
    text = " ".join(text.strip().split()).strip(" ?.!")
    command = REDOWNLOAD.search(text)
    if not command:
        return None
    tail = OTHER_QUALITY.sub("", text[command.end():]).strip(" ,.")
    if head := text[:command.start()].strip():
        request = request_from_text(head)
        if not request:
            return None
        return replace(refine(request, tail) or request, redownload=True)
    if not tail or SAME_MEDIA.fullmatch(tail):
        return Request("", redownload=True)
    if filters := refine(Request("", redownload=True), tail):
        return filters
    if request := request_from_text(tail, force=True):
        return replace(request, redownload=True)


def season_selection(text, *, allow_bare=False):
    match = SEASON_SELECTION.fullmatch(text.strip(" ?.!"))
    if not match or not (allow_bare or match[1] or match[3]):
        return ()
    numbers = []
    for term in re.split(r"\s*(?:[,;]|\bи\b)\s*", match[2], flags=re.I):
        first, *end = map(int, re.split(r"\s*[-–—]\s*", term))
        if end:
            numbers.extend(range(min(first, end[0]), max(first, end[0]) + 1))
        else:
            numbers.append(first)
    unique = tuple(dict.fromkeys(numbers))
    return unique if len(unique) > 1 else ()


def refine(request, text, years=()):
    text = text.strip(" ?.!")
    kind = re.fullmatch(r"(?:это\s+)?(сериал|фильм|мультфильм)", text, re.I)
    if kind:
        name = kind[1].casefold()
        return replace(request, kind="series" if name == "сериал" else "movie", year=None,
                       season=None, animated=name == "мультфильм")
    year = YEAR_REPLY.fullmatch(text)
    if year and len(year[1]) == 4:
        return replace(request, year=int(year[1]))
    if year and (year[2] or request.kind != "series"):
        short = int(year[1])
        matched = {candidate for candidate in (*years, request.year) if candidate and candidate % 100 == short}
        if len(matched) == 1:
            return replace(request, year=matched.pop())
        if not matched and request.soviet and 22 <= short <= 91:
            return replace(request, year=1900 + short)
    season = SEASON.fullmatch(text)
    if season:
        number = int(season[1] or season[2])
        return replace(request, season=number, redownload=request.redownload and request.season in {None, number})
    if request.kind == "series" and re.fullmatch(r"[1-9]\d?", text):
        number = int(text)
        return replace(request, season=number, redownload=request.redownload and request.season in {None, number})
    profile = re.search(r"\bпрофиль\s+(?:используй\s+)?([\w .+/-]{1,40})$", text, re.I)
    if profile:
        value = profile[1].strip()
        quality = RESOLUTION.fullmatch(value)
        return replace(request, profile=f"HD-{resolution_name(quality)}" if quality else value,
                       quality=resolution_name(quality) if quality else "", preferred_quality="")
    quality = RESOLUTION.search(text)
    no_hdr, allow_hdr = NO_HDR.search(text), ALLOW_HDR.search(text)
    if quality or no_hdr or allow_hdr:
        remainder = PREFIX.sub("", RESOLUTION.sub("", text))
        for pattern in (NO_HDR, ALLOW_HDR, QUALITY_PREFERENCE):
            remainder = pattern.sub("", remainder)
        remainder = re.sub(r"\b(?:ищи|поищи|найди|покажи|давай|пожалуйста|в|и|но|а|только|качество|"
                           r"разрешение|релизы|варианты|его|е[её]|их|это|этот фильм|этот сериал|этот мультфильм)\b|[, .-]",
                           "", remainder, flags=re.I).strip()
        if not remainder:
            preferred = bool(quality and QUALITY_PREFERENCE.search(text))
            return replace(request, no_hdr=False if allow_hdr else bool(no_hdr) or request.no_hdr,
                           quality=("" if preferred else resolution_name(quality)) if quality else request.quality,
                           preferred_quality=(resolution_name(quality) if preferred else "") if quality
                           else request.preferred_quality)
    root = ROOT.search(" " + text) or NAMED_ROOT.search(" " + text)
    if root:
        return replace(request, root=root[1].strip())
    return None


def words(value):
    return " ".join(re.findall(r"[^\W_]+", value.casefold().replace("ё", "е")))


def same_title(query, title):
    if title_key(query) == title_key(title):
        return True
    entered, actual = words(query).split(), words(title).split()
    endings = {"у": "а", "ю": "я"}
    return bool(entered) and len(entered) == len(actual) and all(
        left == right or len(left) >= 4 and right == left[:-1] + endings.get(left[-1], left[-1])
        for left, right in zip(entered, actual))


def partial_title(query, title):
    phrase = words(query)
    return bool(phrase and f" {phrase} " in f" {words(title)} ")


def nominative_query(query):
    endings = {"у": "а", "ю": "я"}
    return " ".join(word[:-1] + endings[word[-1]] if len(word) >= 4 and word[-1] in endings else word
                    for word in words(query).split())


def same_indexer(value):
    return title_key(re.sub(r"\s*\(Prowlarr\)\s*$", "", value, flags=re.I))


def season_episode_total(media, season):
    return next(((row.get("statistics") or {}).get("totalEpisodeCount") for row in media.get("seasons") or []
                 if row.get("seasonNumber") == season), None)


def season_pack(title, season, episode_total=None):
    found = {int(next(group for group in match.groups() if group)) for match in PACK.finditer(title)}
    if MULTISEASON.search(title):
        return False
    if match := PACK_RANGE.search(title):
        last, total = int(match["last"]), int(match["total"] or 0)
        outside = title[:match.start()] + " " + title[match.end():]
        return (int(match["season"]) == season and int(match["last_season"] or season) == season
                and (not found or found == {season}) and not EPISODE.search(outside) and not PACK_RANGE.search(outside)
                and last > 0 and bool(total or episode_total) and all(last == count for count in (total, episode_total) if count))
    return found == {season} and not EPISODE.search(title)


def matching_release(row, media, kind, season):
    title = row.get("title") or ""
    if kind == "movie" and (COLLECTION.search(title) or not re.search(
            rf"(?<!\d){media.get('year')}(?!\d)", title) and media.get("year")):
        return False
    if kind == "series" and not season_pack(title, season, season_episode_total(media, season)):
        return False
    if kind == "series" and media.get("id") and row.get("mappedSeriesId") == media["id"]:
        return True
    padded = f" {words(title)} "
    for name in catalog_titles(media):
        key = words(name)
        if key and (f" {key} " in padded or key.startswith("the ") and f" {key[4:]} " in padded):
            return True
    return False


def sonarr_queue_title(title, media, season):
    local, separator, original = title.partition(" / ")
    if not separator or not re.search(r"[а-яё]", local, re.I):
        return ""
    while True:
        local, separator, rest = original.partition(" / ")
        if not separator or not re.search(r"[а-яё]", local, re.I) or re.search(r"[a-z]", local, re.I):
            break
        original = rest
    if not matching_release({"title": original}, media, "series", season):
        return ""
    original = PACK_RANGE.sub(f"S{season:02d}", original, count=1)
    original = re.sub(r"\s*/\s+(?=S\d{1,2}\b)", " ", original, flags=re.I)
    return re.sub(r"\[S(\d{1,2})\]\s*(?:\((?:19|20)\d{2}\)\s*)?",
                  lambda match: f"S{int(match[1]):02d} ", original, flags=re.I).strip()


def public_topic(row):
    raw = row.get("infoUrl") or ""
    if not isinstance(raw, str) or len(raw) > 400:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.fragment:
        return None
    indexer = same_indexer(row.get("indexer") or "")
    if (indexer == "rutor" and parsed.netloc == "rutor.info" and not parsed.query
            and re.fullmatch(r"/torrent/\d{1,12}(?:/[A-Za-z0-9._%~-]+)?/?", parsed.path)):
        return "https://rutor.info" + parsed.path
    if indexer == "rutracker" and parsed.netloc in {"rutracker.net", "rutracker.org"} and parsed.path == "/forum/viewtopic.php":
        params = parse_qs(parsed.query)
        if set(params) == {"t"} and len(params["t"]) == 1 and re.fullmatch(r"\d{1,12}", params["t"][0]):
            return f"https://{parsed.netloc}/forum/viewtopic.php?t=" + params["t"][0]
    return None


async def topic_description(http, address):
    try:
        async with http.stream("GET", address, headers={"Accept": "text/html"}) as response:
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                return ""
            data = bytearray()
            async for chunk in response.aiter_bytes(16384):
                data.extend(chunk)
                if len(data) >= 384_000:
                    break
            contents = data.decode(response.encoding or "utf-8", errors="replace")
    except (httpx.RequestError, LookupError):
        return ""
    if address.startswith("https://rutor.info/"):
        section = re.search(r'<(?:div|table)[^>]+id=["\']?details\b[^>]*>', contents, re.I)
    else:
        section = re.search(r'<div[^>]+class=["\'][^"\']*\bpost_body\b[^"\']*["\'][^>]*>', contents, re.I)
    return contents[section.end():section.end() + 12000] if section else ""


def release_metadata(row, *, topic=""):
    title = row.get("title") or ""
    descriptions = []
    for value in (row.get("description"), topic):
        if value:
            description = re.sub(r"<br\s*/?>|</(?:p|li|div|tr)>", "\n", str(value)[:12000], flags=re.I)
            descriptions.append(re.sub(r"<[^>]*>", "", html.unescape(description)))
    tags = row.get("audioLanguages") or row.get("languages") or []
    if isinstance(tags, str):
        tags = [tags]
    languages = [str(tag.get("name") or "") if isinstance(tag, dict) else str(tag) for tag in tags]
    labelled, video_heights, video_sections = [], [], []
    for description in descriptions:
        release_notes = MEDIA_SECTION.split(description, maxsplit=1)[0]
        labelled.extend(re.split(SUBTITLES, line, maxsplit=1, flags=re.I)[0] for line in AUDIO_LINE.findall(release_notes))
        parts = MEDIA_SECTION.split(description)
        for section, content in zip(parts[1::2], parts[2::2], strict=True):
            if section.casefold() in {"audio", "аудио"}:
                labels = AUDIO_LANGUAGE.findall(content)
                labelled.append(" | ".join(labels + AUDIO_TRACK_TITLE.findall(content)))
            elif section.casefold() in {"video", "видео"}:
                video_heights.extend(VIDEO_HEIGHT.findall(content))
                video_sections.append(content)

    audio_labels = [line for line in labelled if not OTHER_AUDIO.search(line) or re.search(RU, line, re.I)]
    audio_text = " | ".join(audio_labels)
    voiceovers = identify_voiceovers(audio_text)
    named_voiceovers = tuple(name for name in title_voiceovers(title) if name not in voiceovers)
    if voiceovers or any(value.casefold() in {"ru", "rus", "ru-ru"} or re.search(RU, value, re.I)
                         for value in [*languages, *audio_labels]):
        audio = "по метаданным"
    else:
        audio_title = re.sub(RU + r"\s+" + SUBTITLES, "", title, flags=re.I)
        audio_title = re.sub(SUBTITLES + r"[^|\]\[;]*", "", audio_title, flags=re.I)
        audio = "по названию релиза" if named_voiceovers or re.search(RU, audio_title, re.I) else ""
    format_text = " ".join([title, *(str(row.get(k) or "") for k in ("container", "videoCodec")),
                            *re.findall(r"(?:^|\n)\s*(?:формат|видео|video|format)\s*[:–—-]\s*([^\n]{1,180})",
                                        "\n".join(descriptions), re.I)])
    video = [name for name, regex in FORMAT.items() if re.search(regex, format_text, re.I)]
    view = describe_release(row)
    quality = next(iter(view.get("разрешение_по_названию", [])), "")
    if not quality and (frame := re.search(r"(?<!\d)\d{3,4}\s*[xх×]\s*(\d{3,4})(?!\d)", format_text, re.I)):
        quality = frame[1] + "p"
    if not quality and video_heights:
        quality = re.sub(r"\s+", "", video_heights[0]) + "p"
    if not quality and (q := re.search(r"(?<!\d)(2160|1440|1080|720|576|480)p", str(view.get("качество") or ""), re.I)):
        quality = q[0].lower()
    if not quality and re.search(r"(?<!\w)dvd[ ._-]?rip", title, re.I):
        quality = "SD"
    if not quality:
        quality = next(iter(view.get("источник_по_названию", [])), "")
    marker = MEDIA_MARKER.search(title.replace("_", " "))
    title_audio = re.split(SUBTITLES, title[marker.end():], maxsplit=1, flags=re.I)[0] if marker else ""
    original = ("по метаданным" if any(ORIGINAL_AUDIO.search(value) for value in (*languages, *labelled))
                else "по названию релиза" if ORIGINAL_AUDIO.search(title_audio) else "")
    audio_types = tuple(name for name, pattern in AUDIO_TYPES.items()
                        if re.search(pattern, audio_text, re.I))
    dynamic_range = video_range(title) or video_range(" ".join([format_text, *video_sections]))
    return ReleaseMetadata(audio, " / ".join(video), quality, voiceovers, named_voiceovers, original, audio_types,
                           dynamic_range)


def arr_quality_name(row):
    quality = row.get("quality") or {}
    quality = quality.get("quality") or {} if isinstance(quality, dict) else {}
    return quality.get("name") if isinstance(quality, dict) else None


def disc_or_archive(row):
    return (arr_quality_name(row) == "DVD-R" or
            bool(ARCHIVE.search(" ".join(str(row.get(key) or "") for key in ("title", "container")))))


def jellyfin_format(row, proof=None):
    if disc_or_archive(row):
        return False
    codec = str(row.get("videoCodec") or "").strip()
    if codec.casefold() not in {"", "unknown", "n/a"} and not any(
            re.search(pattern, codec, re.I) for name, pattern in FORMAT.items() if name not in VIDEO_CONTAINERS):
        return False
    return bool((proof or release_metadata(row)).video)


def evidence(row):
    if row.get("protocol") != "torrent" or disc_or_archive(row):
        return None
    proof = release_metadata(row)
    return (proof.audio, proof.video, proof.quality) if proof.audio and proof.video else None


def rejected(row):
    return bool(row.get("rejected") or row.get("approved") is False)


def profile_quality_rejection(row, *, replace_movie=False):
    if not rejected(row) or not (reasons := row.get("rejections")):
        return ""
    name = arr_quality_name(row)
    quality_reasons = {UNKNOWN_QUALITY}
    if name:
        quality_reasons.add(f"{name} is not wanted in profile")
    if len(reasons) == 1 and reasons[0] in quality_reasons:
        return reasons[0]
    if replace_movie and all(reason in quality_reasons or reason.startswith("Existing file meets cutoff: ")
                             or reason == "Not an upgrade for existing movie file(s)" for reason in reasons):
        return reasons[0]
    return ""


def already_queued(row, hashes, titles, media, kind, season):
    if info_hash := row.get("infoHash"):
        return info_hash.casefold() in hashes
    if row["title"].casefold() in titles:
        return True
    return kind == "series" and bool(titles) and sonarr_queue_title(row["title"], media, season).casefold() in titles


def seed_rejection_minimum(row):
    reasons = row.get("rejections") or []
    if rejected(row) and len(reasons) == 1 and (match := MINIMUM_SEEDERS.fullmatch(reasons[0])):
        return int(match[1])
    return 0


def release_detail(row, proof, excluded, chosen, service, offer=None, seed_warning=""):
    reasons = row.get("rejections") or []
    if offer and seed_warning:
        status = "Ручной выбор · " + seed_warning
    elif offer and rejected(row):
        status = "Доступна ручная загрузка" + (" · выбран" if chosen else "")
    elif chosen:
        status = "Выбран для загрузки"
    elif rejected(row):
        reason = " · ".join(reasons)[:180]
        status = f"{service} отклонил" + (f" · {reason}" if reason else "")
        if excluded:
            status += f"\n{excluded}"
    else:
        status = excluded or ("Вариант для загрузки" if offer else "Загрузка недоступна")
    return ReleaseDetail(row["title"], row["indexer"], row["size"], row.get("seeders"),
                         proof.audio_summary, proof.video, proof.quality, status, offer, service, proof.dynamic_range)


def merge_release_results(result, previous):
    releases = list(result.releases)
    positions = {(same_indexer(row.indexer), row.title): i for i, row in enumerate(releases)}
    for row in previous:
        if row.status == "Выбран для загрузки":
            row = replace(row, status="Вариант для загрузки")
        elif row.status == "Доступна ручная загрузка · выбран":
            row = replace(row, status="Доступна ручная загрузка")
        identity = same_indexer(row.indexer), row.title
        if identity not in positions:
            positions[identity] = len(releases)
            releases.append(row)
        elif row.offer and not releases[positions[identity]].offer:
            releases[positions[identity]] = row
    return replace(result, releases=tuple(releases))


def quality_score(wanted, actual):
    if not wanted:
        return 0
    return -abs(int(wanted[:-1]) - int(actual[:-1])) if re.fullmatch(r"\d+p", actual) else -10_000


def quality_rules_for(request, preferences):
    resolution = request.quality or request.preferred_quality
    return [rule for rule in preferences.get("quality_priority") or []
            if (not resolution or rule.partition(" ")[0] == resolution) and (not request.no_hdr or not rule.endswith(" HDR"))]


def monitoring_needed(kind, existing, season):
    if existing is None or existing.get("monitored") is False:
        return True
    return kind == "series" and any(row.get("monitored") is False and row.get("seasonNumber", 0) > 0
                                    and (season is None or row["seasonNumber"] == season)
                                    for row in existing.get("seasons") or [])


def target_queued(kind, existing, season, queue):
    if not existing:
        return False
    field = "movieId" if kind == "movie" else "seriesId"
    return any(row.get(field) == existing["id"] and (season is None or row.get("seasonNumber") == season
               or (row.get("episode") or {}).get("seasonNumber") == season) for row in queue)


def preferred_quality_found(result, wanted, rules=()):
    if not result.preferred:
        return False
    release = result.releases[0]
    return (not wanted or release.quality == wanted) and quality_rank(rules, release.quality, release.dynamic_range) == len(rules)


def combine_search_results(primary, fallback, wanted, rules=()):
    if isinstance(fallback, ServiceError):
        if isinstance(primary, ServiceError) or not primary.releases:
            raise fallback
        return primary
    if isinstance(primary, ServiceError):
        return fallback

    def rank(result):
        if result.preferred:
            release = result.releases[0]
            return (2, quality_score(wanted, release.quality), quality_rank(rules, release.quality, release.dynamic_range),
                    not result.preferred.plan.manual_quality)
        return int(any(row.offer for row in result.releases)), 0, 0, False

    if rank(primary) >= rank(fallback) and primary.releases:
        return merge_release_results(primary, fallback.releases)
    return merge_release_results(fallback, primary.releases)


class Acquisition:
    def __init__(self, ops):
        self.ops = ops
        self.lock = asyncio.Lock()
        self.sonarr_retry_at = 0.0
        self.release_cache = {}
        self.topic_cache = {}

    async def lookup(self, request):
        known_series = localized_series_id(request.title) if request.kind != "movie" else None
        kinds = ["series"] if known_series else [request.kind] if request.kind else ["series", "movie"]
        alternative = nominative_query(request.title)

        async def catalogue(kind):
            service = self.ops.arr[kind]
            if known_series:
                return [row for row in await service.lookup(f"tvdb:{known_series}") if row.get("tvdbId") == known_series]
            rows = await service.lookup(request.title)
            if alternative == words(request.title) or any(
                    same_title(request.title, title) for row in rows
                    if (not request.year or row.get("year") == request.year)
                    and (not request.soviet or 1922 <= (row.get("year") or 0) <= 1991)
                    for title in catalog_titles(row)):
                return rows
            extra = await service.lookup(alternative)
            seen = {row.get(service.external) for row in rows}
            return rows + [row for row in extra if row.get(service.external) not in seen]

        results = await asyncio.gather(*(catalogue(k) for k in kinds), return_exceptions=True)
        if all(isinstance(rows, BaseException) for rows in results):
            raise results[0]
        exact, similar = [], []
        for kind, rows in zip(kinds, results):
            if isinstance(rows, BaseException):
                continue
            for row in rows:
                if not row.get(self.ops.arr[kind].external):
                    continue
                year = row.get("year") or 0
                genres = row.get("genres") or []
                if request.year and request.year != year or request.soviet and not 1922 <= year <= 1991:
                    continue
                if request.animated and genres and "animation" not in {str(g).casefold() for g in genres}:
                    continue
                bucket = exact if any(same_title(request.title, name) for name in catalog_titles(row)) else similar
                bucket.append((kind, row))
        return exact[:4], similar[:3]

    @staticmethod
    def destination(request, kind, media, roots, existing):
        roots = [r for r in roots if r.get("accessible") is not False]
        wanted = request.root.casefold().rstrip("/")
        if wanted:
            matches = [r for r in roots if r["path"].casefold().rstrip("/") == wanted
                       or PurePosixPath(r["path"]).name.casefold() == ROOT_ALIASES.get(wanted, wanted)]
        elif existing:
            path = PurePosixPath(existing.get("path") or "/")
            matches = sorted((r for r in roots if path.is_relative_to(r["path"])),
                             key=lambda r: len(r["path"]), reverse=True)[:1]
        else:
            animated = request.animated or "Animation" in (media.get("genres") or [])
            preferred = ("mult", "movies") if kind == "movie" and animated else ("movies",) if kind == "movie" else ("tv",)
            priority = {name: index for index, name in enumerate(preferred)}
            matches = sorted((r for r in roots if PurePosixPath(r["path"]).name.casefold() in priority),
                             key=lambda r: priority[PurePosixPath(r["path"]).name.casefold()])[:1]
            if not matches and len(roots) == 1:
                matches = roots
        if len(matches) != 1:
            available = ", ".join(r["path"] for r in roots[:5]) or "нет доступных каталогов"
            raise ServiceError("Каталог", f"укажите папку импорта. Доступно: {available}")
        root = matches[0]
        if existing and not PurePosixPath(existing.get("path") or "/").is_relative_to(root["path"]):
            raise ServiceError("Каталог", f"позиция уже использует папку {existing.get('path') or 'в текущем разделе'}")
        return root

    @staticmethod
    def profile(request, profiles, existing, quality):
        if request.profile:
            profile = next((p for p in profiles if title_key(p["name"]) == title_key(request.profile)), None)
            if profile is None:
                raise ServiceError("Профиль", f"«{request.profile}» не найден")
            if existing and existing["qualityProfileId"] != profile["id"]:
                raise ServiceError("Профиль", "позиция уже использует другой профиль качества")
            return profile
        if existing:
            profile = next((p for p in profiles if p["id"] == existing.get("qualityProfileId")), None)
        else:
            prefer = {"2160p": "ultrahd", "1080p": "hd1080p", "720p": "hd720p",
                      "576p": "sd", "480p": "sd", "SD": "sd"}.get(quality, "any")
            profile = next((p for p in profiles if title_key(p["name"]) == prefer), None)
            if profile is None:
                profile = next((p for p in profiles if title_key(p["name"]) == "any"), None)
            if profile is None and len(profiles) == 1:
                profile = profiles[0]
        if profile is None:
            raise ServiceError("Профиль", "укажите профиль качества")
        return profile

    async def propose(self, actor, request, kind, media, *, reuse_releases=False):
        result = await self.preview(actor, request, kind, media, reuse_releases=reuse_releases, monitor_missing=True)
        offer = result.preferred or result.monitoring
        if offer is None:
            return result
        return replace(result, proposal=await self.confirm(actor, offer))

    async def search_inputs(self, actor, kind, *, batch=False, check_queue=False):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Бот", "подтверждать загрузки может администратор")
        service = self.ops.arr[kind]
        requests = [service.collection(), service.roots(), service.profiles(), service.get("indexer"),
                    self.ops.db.preferences(actor.key)]
        if batch and self.ops.c.prowlarr.url:
            requests.append(self.prowlarr_category(kind))
        if check_queue:
            requests.append(self.read_queue(service))
        data = await asyncio.gather(*requests)
        queue = data.pop() if check_queue else ()
        return SearchInputs(*data, sonarr_gate=asyncio.Lock() if batch else None, queue=queue)

    @staticmethod
    async def read_queue(service):
        try:
            async with asyncio.timeout(6):
                return tuple(records(await service.queue(page_size=250, include_unknown=True)))
        except (ServiceError, TimeoutError):
            return ()

    async def prowlarr_category(self, kind):
        try:
            category, _ = await self.ops.import_client(kind)
        except ServiceError as exc:
            return "", str(exc)
        return category, ""

    async def interactive_releases(self, service, item_id, season, available):
        if not available or service.kind == "Sonarr" and time.monotonic() < self.sonarr_retry_at:
            return []
        try:
            return await service.acquisition_releases(item_id, season)
        except ServiceError:
            if service.kind == "Sonarr":
                self.sonarr_retry_at = time.monotonic() + 120
            return []

    async def cached_read(self, cache, key, fetch, *, reuse=True):
        if reuse and (cached := self.cached_value(cache, key)) is not None:
            return cached
        result = await fetch()
        if result:
            if len(cache) >= 96 and key not in cache:
                cache.pop(next(iter(cache)))
            cache[key] = time.monotonic() + RELEASE_CACHE_SECONDS, result
        else:
            cache.pop(key, None)
        return result

    @staticmethod
    def cached_value(cache, key):
        if (cached := cache.get(key)) and cached[0] > time.monotonic():
            return cached[1]

    async def search_prowlarr(self, query, *, retry=True, reuse=False):
        return await self.cached_read(self.release_cache, ("Prowlarr", query),
                                      lambda: self.ops.prowlarr.search(query, retry=retry), reuse=reuse)

    async def search_arr(self, service, item_id, season, available, *, gate=None, reuse=False):
        async def fetch():
            if gate is not None:
                async with gate:
                    return await self.interactive_releases(service, item_id, season, available)
            if self.ops.c.prowlarr.url:
                return await self.interactive_releases(service, item_id, season, available)
            return await service.acquisition_releases(item_id, season)

        return await self.cached_read(self.release_cache, (service.kind, item_id, season), fetch, reuse=reuse)

    async def season_sources(self, sonarr, prowlarr, request, rules=()):
        async def read(fetch):
            try:
                return await fetch()
            except ServiceError as exc:
                return exc

        def result(task):
            return task.result() if task.done() else None

        def found(value):
            return (isinstance(value, SearchResult) and preferred_quality_found(value, request.preferred_quality, rules)
                    and not value.preferred.plan.manual_quality)

        primary = asyncio.create_task(read(sonarr))
        tasks = [primary]
        try:
            done, _ = await asyncio.wait(tasks, timeout=SONARR_HEAD_START_SECONDS)
            if found(result(primary)):
                return result(primary)
            backup = asyncio.create_task(read(prowlarr))
            tasks.append(backup)
            pending = set(tasks) - done
            while pending:
                _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                first, second = result(primary), result(backup)
                if found(first):
                    return merge_release_results(first, second.releases) if isinstance(second, SearchResult) else first
                if found(second) and not (request.quality or request.preferred_quality or rules):
                    return merge_release_results(second, first.releases) if isinstance(first, SearchResult) else second
            return combine_search_results(first, second, request.preferred_quality, rules)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def monitoring_offer(self, request, kind, media, inputs, existing, root, text):
        service = self.ops.arr[kind]
        profile = self.profile(request, inputs.profiles, existing, request.quality or request.preferred_quality)
        path = existing["path"] if existing else root["path"]
        note = "Включить мониторинг" if existing else "Добавить и включить мониторинг"
        season = f" · сезон {request.season}" if request.season is not None else ""
        offer = f"{text}\n{note} в {service.kind}{season}.\nИмпорт в {path} · профиль {profile['name']}."
        return ReleaseOffer(offer, m.MonitoringPlan(kind=kind, external_id=media[service.external], root_id=root["id"],
                            root_path=root["path"], profile_id=profile["id"], season=request.season,
                            item_id=existing["id"] if existing else None, monitor_only=True))

    async def preview(self, actor, request, kind, media, *, inputs=None, reuse_releases=False, monitor_missing=False):
        metrics.route("release_preview", default=True)
        inputs = inputs or await self.search_inputs(actor, kind, check_queue=request.monitor_download)
        service = self.ops.arr[kind]
        external = media[service.external]
        existing = next((r for r in inputs.collection if r.get(service.external) == external), None)
        if monitor_missing and existing and not request.redownload and monitoring_needed(kind, existing, request.season):
            request = replace(request, monitor_download=True)
            inputs = replace(inputs, queue=await self.read_queue(service))
        root = self.destination(request, kind, media, inputs.roots, existing)
        if request.redownload and (existing is None or kind == "series" and request.season is None):
            prompt = ("выберите фильм, добавленный в Radarr" if kind == "movie"
                      else "выберите сезон уже добавленного сериала")
            raise ServiceError(service.kind, prompt)
        can_monitor = not request.redownload and monitoring_needed(kind, existing, request.season)

        def watch(result, *, only_if_requested=False):
            if not can_monitor or not (request.monitor_download or monitor_missing and not only_if_requested):
                return result
            offer = self.monitoring_offer(request, kind, media, inputs, existing, root, result.text)
            return replace(result, text=offer.text, monitoring=offer)

        if existing:
            if kind == "movie" and existing.get("hasFile") and not request.redownload:
                quality = arr_quality_name(existing.get("movieFile") or {})
                current = f"\nТекущее качество · {quality}" if quality else ""
                result = SearchResult(f"«{series_label(media)}» уже есть в {existing['path']}.{current}", can_redownload=True)
                return watch(result, only_if_requested=True)
            if (kind == "series" and not request.redownload
                    and await self.ops.series_season_complete(existing, request.season)):
                result = SearchResult(f"Сезон {request.season} «{series_label(media)}» уже скачан.", can_redownload=True)
                return watch(result, only_if_requested=True)
            if not request.redownload and target_queued(kind, existing, request.season, inputs.queue):
                return watch(SearchResult(ALREADY_QUEUED))
        if kind == "series" and request.season is None and request.monitor_download:
            return watch(SearchResult("В Sonarr пока нет данных о сезонах."))
        try:
            result = await self.find_releases(request, kind, media, inputs, service, existing, root, reuse_releases)
        except ServiceError as exc:
            if not can_monitor or not (monitor_missing or request.monitor_download):
                raise
            result = SearchResult(str(exc))
        return result if result.preferred else watch(result)

    async def find_releases(self, request, kind, media, inputs, service, existing, root, reuse_releases):
        available = {same_indexer(r["name"]) for r in inputs.indexers if r.get("enableInteractiveSearch") is True
                     and r.get("protocol") == "torrent"}
        rules = quality_rules_for(request, inputs.preferences)
        term = media["title"]
        if kind == "series":
            term += f" S{request.season:02d}"
        elif media.get("year"):
            term += f" {media['year']}"
        async def evaluate(rows, fallback_query=None, backup_query=None):
            return await self.evaluate_releases(request, kind, media, inputs, service, existing, root,
                                                available, rows, fallback_query, backup_query)

        async def arr_result():
            rows = await self.search_arr(service, existing["id"], request.season, available, gate=inputs.sonarr_gate,
                                         reuse=reuse_releases)
            return await evaluate(rows)

        backup_result = None

        async def prowlarr_result():
            nonlocal backup_result
            if backup_result is None:
                rows = await self.search_prowlarr(term, retry=inputs.sonarr_gate is None and kind != "series",
                                                  reuse=reuse_releases)
                backup_result = await evaluate(rows, fallback_query=term)
            return backup_result

        if kind == "series" and request.redownload and self.ops.c.prowlarr.url:
            return await prowlarr_result()
        if existing and self.ops.c.prowlarr.url:
            if kind == "series":
                if (reuse_releases and not (request.quality or request.preferred_quality or rules)
                        and self.cached_value(self.release_cache, ("Prowlarr", term)) is not None
                        and self.cached_value(self.release_cache, (service.kind, existing["id"], request.season)) is None):
                    result = await prowlarr_result()
                    if result.preferred:
                        return result
                return await self.season_sources(arr_result, prowlarr_result, request, rules)
            primary = await arr_result()
            if (preferred_quality_found(primary, request.preferred_quality, rules)
                    and (request.redownload or not primary.preferred.plan.manual_quality)) or (
                    request.redownload and not (request.quality or request.preferred_quality)
                    and any(row.offer for row in primary.releases)):
                return primary
            try:
                fallback = await prowlarr_result()
            except ServiceError as exc:
                fallback = exc
            return combine_search_results(primary, fallback, request.preferred_quality, rules)
        if existing:
            if not available:
                raise ServiceError(service.kind, "нет торрентовых индексаторов для поиска")
            return await arr_result()
        # Inspect the indexer results before creating a catalogue entry.
        if not self.ops.c.prowlarr.url and not available:
            raise ServiceError(service.kind, "нет торрентовых индексаторов для поиска")
        rows = await self.search_prowlarr(term, reuse=reuse_releases)
        if not rows and term != media["title"]:
            term = media["title"]
            rows = await self.search_prowlarr(term, reuse=reuse_releases)
        if not available:
            return await evaluate(rows, fallback_query=term)
        primary = await evaluate(rows, backup_query=term)
        if primary.preferred or not any(row.get("indexerId") for row in rows):
            return primary
        return combine_search_results(primary, await evaluate(rows, fallback_query=term), request.preferred_quality, rules)

    async def queued_releases(self):
        torrents = await self.ops.qb.list() if self.ops.c.qb_url else []
        hashes = {torrent["hash"].casefold() for torrent in torrents if torrent.get("hash")}
        titles = {torrent["name"].casefold() for torrent in torrents if torrent.get("name")}
        return hashes, titles

    async def evaluate_releases(self, request, kind, media, inputs, service, existing, root, available, rows, fallback_query,
                                backup_query=None):
        eligible = []
        prefs = {"audio_preference": "ru", **inputs.preferences}
        minimum = max(1, prefs.get("min_seeds") or 0)
        episode_count = (season_episode_total(existing or media, request.season) or 0) if kind == "series" else None
        import_category, client_error = "", ""
        if rows and (fallback_query or backup_query and any(row.get("indexerId") for row in rows)):
            import_category, import_error = inputs.prowlarr_import or await self.prowlarr_category(kind)
            if fallback_query:
                client_error = import_error
        queued_hashes, queued_titles = set(), set()
        if request.redownload and rows and self.ops.c.qb_url:
            try:
                queued_hashes, queued_titles = await self.queued_releases()
            except ServiceError:
                pass
        for row in rows:
            if (not row.get("indexer") or (not fallback_query and same_indexer(row["indexer"]) not in available)
                    or (fallback_query and not row.get("indexerId"))
                    or not row.get("guid") or not row.get("size") or row.get("protocol") != "torrent"
                    or not (matching_release(row, media, kind, request.season)
                            or existing and matching_release(row, existing, kind, request.season))):
                continue
            eligible.append((row, release_metadata(row)))
        missing = [(row, address) for row, proof in eligible if not disc_or_archive(row)
                   and (not proof.voiceovers or not proof.video or proof.named_voiceovers)
                   and (address := public_topic(row))][:6]
        topics = {}
        if missing:
            async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as http:
                addresses = tuple(dict.fromkeys(address for _, address in missing))
                descriptions = await asyncio.gather(*(self.cached_read(self.topic_cache, address,
                    lambda address=address: topic_description(http, address)) for address in addresses))
            by_address = dict(zip(addresses, descriptions, strict=True))
            topics = {id(row): by_address[address] for row, address in missing if by_address[address]}
        checked = []
        folder = existing["path"] if existing else root["path"]
        free = root.get("freeSpace")
        for row, proof in eligible:
            topic = topics.get(id(row), "")
            if topic:
                proof = release_metadata(row, topic=topic)
            seeders = row.get("seeders")
            seed_limit = max(minimum, seed_rejection_minimum(row))
            seed_warning = ""
            if seeders is None:
                seed_warning = "Число сидов неизвестно. Загрузка может не начаться."
            elif seeders == 0:
                seed_warning = "Сидов нет. Загрузка может не начаться."
            elif seeders < seed_limit:
                seed_warning = f"Сидов {seeders}, минимум для автоподбора — {seed_limit}."
            if client_error:
                excluded = client_error
            elif disc_or_archive(row):
                excluded = "Архив или образ диска"
            elif request.redownload and already_queued(row, queued_hashes, queued_titles, media, kind, request.season):
                excluded = "Раздача уже есть в qBittorrent"
            elif isinstance(free, int) and row["size"] > free:
                excluded = "На диске недостаточно места"
            elif request.no_hdr and HDR_FORMAT.search(" ".join((row["title"], str(row.get("description") or ""), topic))):
                excluded = "HDR или Dolby Vision"
            elif request.quality and proof.quality != request.quality:
                excluded = f"Требуется {request.quality}"
            elif (kind == "series" and existing and not fallback_query and row.get("fullSeason") is False
                  and not PACK_RANGE.search(row["title"])):
                excluded = "Sonarr не распознал полный сезон"
            else:
                count = episode_count
                if count == 0 and (pack := PACK_RANGE.search(row["title"])) and pack["total"]:
                    count = int(pack["total"])
                excluded = release_preference_rejection(row, prefs, episode_count=count,
                                                        russian=bool(proof.audio), original=bool(proof.original))
                if (kind == "series" and fallback_query and proof.video
                        and excluded == "Не хватает сведений о русской озвучке"
                        and not OTHER_AUDIO.search(row["title"])):
                    excluded = ""
                    if seed_warning:
                        seed_warning += " "
                    seed_warning += "Русская озвучка не подтверждена."
                if not excluded and not jellyfin_format(row, proof):
                    excluded = "Не хватает сведений о формате видео для Jellyfin"
            checked.append((row, proof, excluded, seed_warning))
        verified = [(row, proof, warning) for row, proof, excluded, warning in checked if not excluded]
        approved = [(row, proof, warning) for row, proof, warning in verified if not rejected(row)]
        replace_movie = kind == "movie" and request.redownload and bool(existing and existing.get("hasFile"))
        manual = [(row, proof, warning) for row, proof, warning in verified
                  if (warning and seed_rejection_minimum(row))
                  or ((replace_movie or "по метаданным" in (proof.audio, proof.original))
                      and profile_quality_rejection(row, replace_movie=replace_movie))]
        candidates = approved + manual
        source = "Prowlarr" if fallback_query or not existing else service.kind
        if not candidates:
            details = tuple(release_detail(row, proof, excluded, False, source) for row, proof, excluded, _ in checked)
            if verified and existing:
                profile = self.profile(request, inputs.profiles, existing, "")
                row, proof, _ = verified[0]
                reason = ("качество распознано как неизвестное" if profile_quality_rejection(row) == UNKNOWN_QUALITY
                          else "раздача отклонена правилами сервиса")
                return SearchResult(f"«{series_label(media)}» · {proof.quality} · {proof.video}.\n"
                                    f"{service.kind} отклонил релиз в профиле {profile['name']}: {reason}.", details)
            reach = f" в {request.quality}" if request.quality else ""
            season = f" · сезон {request.season}" if request.season is not None else ""
            note = ""
            if fallback_query:
                note = f"\n{client_error}" if client_error else "\nДополнительно проверил Prowlarr."
            message = f"Нет подходящей раздачи{reach}."
            if details:
                message += " Причины указаны в «Релизах»."
            return SearchResult(f"«{series_label(media)}»{season}\n{message}{note}", details)

        voiceovers = prefs.get("preferred_voiceovers") or []

        def make_offer(row, proof, seed_warning):
            quality = proof.quality
            profile = self.profile(request, inputs.profiles, existing, quality)
            size = row["size"] / 1000**3
            size_text = f"{size:.1f} ГБ" if size >= 1 else f"{row['size'] / 1000**2:.0f} МБ"
            season = f" · сезон {request.season}" if request.season is not None else ""
            manual_quality = bool(profile_quality_rejection(row, replace_movie=replace_movie)) or (
                not existing and "по метаданным" in (proof.audio, proof.original))
            note = f"Поиск через {service.kind}.\n" if existing else (
                f"Предпросмотр через Prowlarr · проверка в {service.kind} при подтверждении.\n")
            if fallback_query:
                note = f"Через Prowlarr · категория qBittorrent «{import_category}» для импорта в {service.kind}.\n"
            elif manual_quality:
                note += (f"Ручная загрузка · {service.kind} отклонил качество в профиле.\n" if existing else
                         f"Ручная загрузка возможна, если {service.kind} отклонит только качество.\n")
                note += "Если автоимпорт отклонит файл, потребуется ручной импорт.\n"
            backup = bool(backup_query and import_category and row.get("indexerId"))
            if backup:
                note += f"При отказе {service.kind} бот проверит отправку через Prowlarr в «{import_category}».\n"
            if request.monitor_download and monitoring_needed(kind, existing, request.season):
                note += "После подтверждения будет включён мониторинг.\n"
            if request.preferred_quality and quality != request.preferred_quality:
                note += f"Предпочтительное разрешение — {request.preferred_quality}.\n"
            if request.redownload:
                note += f"Повторная загрузка. Импорт новой версии зависит от профиля {service.kind}.\n"
            audio = proof.audio_summary or "Озвучка не указана"
            match = voiceover_rank(voiceovers, proof.voiceovers + proof.named_voiceovers)
            if match:
                index = len(voiceovers) - match
                audio += f"\nСовпадение с приоритетом озвучек — №{index + 1} {voiceovers[index]}"
            elif voiceovers and (proof.voiceovers or proof.named_voiceovers):
                audio += "\nПо списку приоритетов — без совпадений"
            picture = " ".join(filter(None, (quality, proof.dynamic_range))) or "качество не указано"
            title = (f"«{series_label(media)}»{season}\n{picture} · {proof.video} · {size_text}\n"
                     f"{audio}\nИмпорт в {folder} · профиль {profile['name']}\n"
                     f"Релиз {row['title'][:210]}\n{note}"
                     + (seed_warning + "\n" if seed_warning else "") + "\nСкачать?")
            info_hash = row.get("infoHash")
            queue_title = sonarr_queue_title(row["title"], media, request.season) if kind == "series" else ""
            plan = m.AcquisitionPlan(kind=kind, external_id=media[service.external], root_id=root["id"], root_path=root["path"],
                                     profile_id=profile["id"], season=request.season, item_id=existing["id"] if existing else None,
                                     release_guid=row["guid"], indexer=row["indexer"], release_title=row["title"], size=row["size"],
                                     manual_quality=manual_quality, release_topic=public_topic(row) if manual_quality else None,
                                     manual_seeds=row.get("seeders") is None or row["seeders"] < max(minimum, seed_rejection_minimum(row)),
                                     redownload=request.redownload,
                                     quality=request.quality or None, no_hdr=request.no_hdr,
                                     prowlarr_indexer_id=row.get("indexerId") if fallback_query or backup else None,
                                     prowlarr_query=fallback_query or (backup_query if backup else None),
                                     import_category=import_category if fallback_query or backup else None,
                                     arr_first=backup, monitor=request.monitor_download,
                                     queue_title=queue_title or None,
                                     info_hash=info_hash if isinstance(info_hash, str)
                                     and re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", info_hash) else None)
            return ReleaseOffer(title, plan)

        offers = {}
        blocked = {}
        for row, proof, warning in candidates:
            try:
                offers[id(row)] = make_offer(row, proof, warning)
            except ServiceError as exc:
                blocked[id(row)] = str(exc)

        default_rank = {"1080p": 5, "1440p": 4, "720p": 4, "2160p": 3, "576p": 2, "480p": 2, "SD": 1}
        rules = quality_rules_for(request, prefs)
        preferences = [term.casefold() for term in prefs.get("preferred") or []]

        def rank(pick):
            row, proof, _ = pick
            metadata = f"{row['title']} {proof.video} {proof.quality}".casefold()
            return (quality_score(request.preferred_quality, proof.quality),
                    quality_rank(rules, proof.quality, proof.dynamic_range),
                    voiceover_rank(voiceovers, proof.voiceovers + proof.named_voiceovers),
                    sum(term in metadata for term in preferences) + 2 * preferred_group(row, prefs),
                    default_rank.get(proof.quality, 0),
                    proof.audio == "по метаданным", row.get("seeders") or 0)

        choose_quality = kind == "movie" and request.redownload and not (request.quality or request.preferred_quality)
        picks = [] if choose_quality else [pick for pick in candidates if not pick[2] and id(pick[0]) in offers]
        best_row = max(picks, default=(None, None, ""), key=lambda pick: (
            bool(request.preferred_quality and pick[1].quality == request.preferred_quality),
            not rejected(pick[0]), rank(pick)))[0]
        preferred = offers.get(id(best_row))
        ordered = sorted(candidates, key=lambda pick: (not pick[2], rank(pick)), reverse=True)
        order = {id(row): index for index, (row, _, _) in enumerate(ordered)}
        details = tuple(release_detail(row, proof, excluded or blocked.get(id(row), ""), row is best_row,
                                       source, offers.get(id(row)), warning)
                        for row, proof, excluded, warning in
                        sorted(checked, key=lambda item: (item[0] is not best_row, id(item[0]) not in offers,
                                                         order.get(id(item[0]), len(order)))))
        if preferred:
            text = preferred.text
        elif choose_quality and offers:
            current = arr_quality_name(existing.get("movieFile") or {})
            quality = f"\nТекущее качество · {current}" if current else ""
            text = f"«{series_label(media)}»{quality}\nВыберите разрешение, напишите его или откройте «Релизы»."
        else:
            note = "Откройте «Релизы» для ручного выбора." if offers else "Причины отказа указаны в «Релизах»."
            text = f"«{series_label(media)}»\n{note}"
        return SearchResult(text, details, preferred=preferred)

    async def preview_seasons(self, actor, request, media, seasons, *, reuse_releases=False):
        if not seasons:
            return []
        inputs = await self.search_inputs(actor, "series", batch=True)
        slots = asyncio.Semaphore(2)

        async def preview_one(season):
            async with slots:
                try:
                    result = await self.preview(actor, replace(request, season=season), "series", media, inputs=inputs,
                                                reuse_releases=reuse_releases)
                except ServiceError as exc:
                    return season, None, exc
                release = result.releases[0] if result.preferred else None
                return season, release, result

        return await asyncio.gather(*(preview_one(season) for season in seasons))

    async def validate_batch(self, plans, pending_size):
        first = plans[0]
        seasons = {plan.season for plan in plans}
        if None in seasons or len(seasons) != len(plans) or any(
                plan.kind != "series" or plan.redownload or plan.external_id != first.external_id or plan.root_id != first.root_id
                or plan.root_path != first.root_path for plan in plans):
            raise ServiceError("Sonarr", "пакет должен содержать разные сезоны одного сериала и каталога")
        roots = await self.ops.arr["series"].roots()
        root = next((item for item in roots if item["id"] == first.root_id and item["path"] == first.root_path), None)
        free = root.get("freeSpace") if root else None
        if isinstance(free, int) and free < pending_size:
            raise ServiceError("Sonarr", "на диске недостаточно места для всех выбранных сезонов")

    async def validate_media_list(self, plans):
        targets = {(plan.kind, plan.external_id, plan.season) for plan in plans}
        new_folders = {PurePosixPath(plan.root_path) for plan in plans if plan.item_id is None}
        downloads = [plan for plan in plans if isinstance(plan, m.AcquisitionPlan)]
        if len(targets) != len(plans) or len(new_folders) > 1 or any(
                plan.redownload or (plan.kind == "series") != (plan.season is not None) for plan in downloads):
            raise ServiceError("Список", "проверьте позиции и выбранный каталог импорта")
        kinds = sorted({plan.kind for plan in plans})
        roots = await asyncio.gather(*(self.ops.arr[kind].roots() for kind in kinds))
        available = {(kind, row["id"], row["path"]): row for kind, rows in zip(kinds, roots, strict=True)
                     for row in rows if row.get("accessible") is not False}
        sizes = {}
        for plan in downloads:
            path = PurePosixPath(plan.root_path)
            sizes[path] = sizes.get(path, 0) + plan.size
        for key in {(plan.kind, plan.root_id, plan.root_path) for plan in plans}:
            if key not in available:
                raise ServiceError("Каталог", "выбранная папка недоступна. Повторите подбор")
            free = available[key].get("freeSpace")
            if isinstance(free, int) and free < sizes.get(PurePosixPath(key[2]), 0):
                raise ServiceError("Каталог", "на диске недостаточно места для всего списка")

    async def confirm(self, actor, offer):
        result = await self.ops.propose(actor, "guided_download", offer.plan.model_dump(), offer.text)
        return result["подтверждение"]

    async def verify_release_filters(self, plan, row, service):
        description = str(row.get("description") or "")
        topic = ""
        proof = release_metadata(row)
        if (not proof.video or plan.no_hdr or plan.quality and proof.quality != plan.quality) and (address := public_topic(row)):
            async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as http:
                topic = await topic_description(http, address)
            proof = release_metadata(row, topic=topic)
        if not jellyfin_format(row, proof):
            raise ServiceError(service, "формат подтверждённой раздачи не подходит для Jellyfin или неизвестен")
        if (plan.no_hdr and HDR_FORMAT.search(" ".join((row["title"], description, topic))) or
                plan.quality and proof.quality != plan.quality):
            raise ServiceError(service, "параметры подтверждённой раздачи изменились. Повторите поиск")

    async def execution_target(self, plan, *, accept_existing):
        service = self.ops.arr[plan.kind]
        collection, roots, profiles = await asyncio.gather(service.collection(), service.roots(), service.profiles())
        existing = next((r for r in collection if r.get(service.external) == plan.external_id), None)
        root = next((r for r in roots if r["id"] == plan.root_id and r["path"] == plan.root_path
                     and r.get("accessible") is not False), None)
        if not root or not any(p["id"] == plan.profile_id for p in profiles):
            raise ServiceError(service.kind, "каталог или профиль изменились. Повторите поиск")
        if (existing["id"] if existing else None) != plan.item_id and not (accept_existing and plan.item_id is None):
            raise ServiceError(service.kind, "состояние каталога изменилось. Повторите поиск")
        if existing and (existing.get("qualityProfileId") != plan.profile_id or
                         not PurePosixPath(existing.get("path") or "/").is_relative_to(plan.root_path)):
            raise ServiceError(service.kind, "расположение или профиль изменились. Повторите поиск")
        return service, existing, root

    @staticmethod
    async def prepare_catalog_entry(service, plan, existing, *, monitor):
        if existing is None:
            existing = await service.add(plan.external_id, plan.profile_id, plan.root_id, monitored=monitor, season=plan.season)
        if not PurePosixPath(existing.get("path") or "/").is_relative_to(plan.root_path):
            raise ServiceError(service.kind, "путь записи отличается от согласованной папки")
        return existing

    @staticmethod
    async def enable_monitoring(service, plan, existing):
        if monitoring_needed(plan.kind, existing, plan.season):
            await service.update_item(existing["id"], monitored=True, season=plan.season,
                                      all_seasons=plan.kind == "series" and plan.season is None)

    async def execute_monitoring(self, plan):
        async with self.lock:
            service, existing, _ = await self.execution_target(plan, accept_existing=True)
            if existing:
                await self.enable_monitoring(service, plan, existing)
            else:
                await self.prepare_catalog_entry(service, plan, None, monitor=True)
            return f"Мониторинг включён в {service.kind}."

    async def send_prowlarr(self, plan, existing):
        expected = plan.import_category or LEGACY_IMPORT_CATEGORY[plan.kind]
        client = await self.ops.import_client(plan.kind, expected)
        return await self.execute_prowlarr(plan, existing, *client)

    async def execute(self, plan, *, accept_existing=False):
        async with self.lock:
            service, existing, root = await self.execution_target(plan, accept_existing=accept_existing)
            free = root.get("freeSpace")
            if isinstance(free, int) and free < plan.size:
                raise ServiceError(service.kind, "на диске недостаточно места")
            if existing and plan.monitor:
                await self.enable_monitoring(service, plan, existing)
            if existing and plan.kind == "movie" and existing.get("hasFile") and not plan.redownload:
                if accept_existing:
                    return ALREADY_DOWNLOADED
                raise ServiceError(service.kind, "файл уже импортирован")
            if (existing and plan.kind == "series" and plan.season is not None and not plan.redownload
                    and await self.ops.series_season_complete(existing, plan.season)):
                return ALREADY_DOWNLOADED
            if existing and plan.monitor and target_queued(plan.kind, existing, plan.season, await self.read_queue(service)):
                return ALREADY_QUEUED
            existing = await self.prepare_catalog_entry(service, plan, existing, monitor=plan.monitor)
            if (accept_existing or plan.monitor) and self.ops.c.qb_url:
                try:
                    hashes, titles = await self.queued_releases()
                except ServiceError:
                    pass
                else:
                    row = {"infoHash": plan.info_hash, "title": plan.release_title}
                    if already_queued(row, hashes, titles, existing, plan.kind, plan.season):
                        return ALREADY_QUEUED
            if plan.prowlarr_query and plan.prowlarr_indexer_id and not plan.arr_first:
                return await self.send_prowlarr(plan, existing)
            added = "Позиция добавлена без автопоиска. " if plan.item_id is None else ""
            try:
                rows = await service.acquisition_releases(existing["id"], plan.season)
            except ServiceError as exc:
                if plan.arr_first:
                    return await self.send_prowlarr(plan, existing)
                raise ServiceError(service.kind, added + "Не удалось повторно найти подтверждённый релиз", exc.status) from None
            matches = [r for r in rows if r.get("title") == plan.release_title and r.get("size") == plan.size
                       and same_indexer(r.get("indexer") or "") == same_indexer(plan.indexer)
                       and r.get("guid") and r.get("indexerId") and r.get("protocol") == "torrent"
                       and (not ((plan.manual_quality or plan.manual_seeds) and plan.item_id) or r["guid"] == plan.release_guid)
                       and not disc_or_archive(r)
                       and (plan.season is None or r.get("fullSeason") is not False
                            or PACK_RANGE.search(r["title"]) and matching_release(r, existing, plan.kind, plan.season))]
            exact = [r for r in matches if r["guid"] == plan.release_guid]
            matches = exact or matches
            if not matches and plan.arr_first:
                return await self.send_prowlarr(plan, existing)
            if len(matches) != 1:
                raise ServiceError(service.kind, added + "Подтверждённый релиз недоступен или отклонён профилем")
            row = matches[0]
            try:
                await self.verify_release_filters(plan, row, service.kind)
            except ServiceError:
                if plan.arr_first:
                    return await self.send_prowlarr(plan, existing)
                raise
            replace_movie = plan.redownload and plan.kind == "movie" and existing.get("hasFile")
            if plan.arr_first and profile_quality_rejection(row, replace_movie=replace_movie):
                return await self.send_prowlarr(plan, existing)
            manual_quality = plan.manual_quality and profile_quality_rejection(row, replace_movie=replace_movie) and (
                row["guid"] == plan.release_guid or plan.item_id is None and plan.release_topic
                and public_topic(row) == plan.release_topic)
            manual_seeds = plan.manual_seeds and row["guid"] == plan.release_guid and seed_rejection_minimum(row)
            manual = rejected(row) and (manual_quality or manual_seeds)
            if rejected(row) and not manual:
                raise ServiceError(service.kind, added + "Подтверждённый релиз недоступен или отклонён профилем")
            await self.verify_movie_redownload(plan, row, existing)
            payload = {"indexerId": row["indexerId"], "guid": row["guid"]}
            if manual:
                payload["movieId" if plan.kind == "movie" else "seriesId"] = existing["id"]
            try:
                await service.write("POST", "release", json=payload)
            except ServiceError as exc:
                error = SubmissionUncertain if exc.status is None or exc.status >= 500 else ServiceError
                raise error(service.kind, added + "Отправка релиза не подтверждена сервисом. Проверьте очередь",
                            exc.status) from None
            return f"Релиз отправлен в очередь. Импорт в {existing.get('path') or plan.root_path}."

    async def verify_movie_redownload(self, plan, row, media):
        if plan.kind == "movie" and plan.redownload:
            try:
                hashes, titles = await self.queued_releases()
            except ServiceError:
                return
            if already_queued(row, hashes, titles, media, plan.kind, plan.season):
                raise ServiceError("qBittorrent", "раздача уже есть в очереди")

    async def execute_prowlarr(self, plan, media, category, client_id):
        service = self.ops.prowlarr
        rows = await service.search(plan.prowlarr_query)
        match = next((row for row in rows if row.get("guid") == plan.release_guid
                      and row.get("indexerId") == plan.prowlarr_indexer_id
                      and same_indexer(row.get("indexer") or "") == same_indexer(plan.indexer)
                      and row.get("title") == plan.release_title and row.get("size") == plan.size
                      and row.get("protocol") == "torrent" and not rejected(row) and not disc_or_archive(row)
                      and (plan.manual_seeds or (row.get("seeders") or 0) > 0)
                      and matching_release(row, media, plan.kind, plan.season)), None)
        if not match:
            raise ServiceError("Prowlarr", "подтверждённая раздача изменилась или недоступна")
        await self.verify_release_filters(plan, match, "Prowlarr")
        await self.verify_movie_redownload(plan, match, media)
        name = sonarr_queue_title(plan.release_title, media, plan.season) if plan.kind == "series" else ""
        pending_rename, previous = False, set()
        if name:
            try:
                sonarr = self.ops.arr["series"]
                original = await sonarr.get("parse", title=plan.release_title) or {}
                pending_rename = (original.get("series") or {}).get("id") != media["id"]
                if pending_rename:
                    parsed = await sonarr.get("parse", title=name) or {}
                    if ((parsed.get("series") or {}).get("id") != media["id"]
                            or (parsed.get("parsedEpisodeInfo") or {}).get("seasonNumber") != plan.season):
                        name = ""
                    else:
                        previous = {torrent["hash"] for torrent in await self.ops.qb.list(category=category)}
            except ServiceError:
                name, pending_rename = "", True

        try:
            await service.grab(plan.prowlarr_indexer_id, plan.release_guid, client_id=client_id)
        except ServiceError as exc:
            if exc.status is None or exc.status >= 500:
                raise SubmissionUncertain("Prowlarr", "отправка релиза не подтверждена. Проверяю очередь",
                                          exc.status) from None
            raise
        result = f"Отправлено через Prowlarr в qBittorrent · категория «{category}»."
        if pending_rename:
            if name and await self.rename_download(category, plan.release_title, name, previous):
                return result + " Имя в очереди приведено к названию Sonarr."
            return result + " Проверьте сопоставление названия в очереди Sonarr."
        return result

    async def rename_download(self, category, old_name, new_name, previous):
        try:
            for delay in (0, 1, 2):
                if delay:
                    await asyncio.sleep(delay)
                matches = [torrent["hash"] for torrent in await self.ops.qb.list(category=category)
                           if torrent.get("category") == category and torrent.get("name") == old_name
                           and torrent.get("hash") and torrent["hash"] not in previous]
                if len(matches) > 1:
                    return False
                if matches:
                    await self.ops.qb.rename(matches[0], new_name)
                    return True
        except ServiceError:
            return False
        return False

    async def normalize_queued_season(self, plan, hash_):
        if not (plan.queue_title and plan.prowlarr_query and plan.item_id):
            return
        sonarr = self.ops.arr["series"]
        original = await sonarr.get("parse", title=plan.release_title) or {}
        if (original.get("series") or {}).get("id") == plan.item_id:
            return
        parsed = await sonarr.get("parse", title=plan.queue_title) or {}
        if ((parsed.get("series") or {}).get("id") == plan.item_id
                and (parsed.get("parsedEpisodeInfo") or {}).get("seasonNumber") == plan.season):
            torrents = await self.ops.qb.list(hashes=hash_)
            if any(row.get("hash") == hash_ and row.get("category") == (
                    plan.import_category or LEGACY_IMPORT_CATEGORY["series"])
                   and row.get("name") == plan.release_title for row in torrents):
                await self.ops.qb.rename(hash_, plan.queue_title)
