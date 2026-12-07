import re
from collections import defaultdict
from difflib import SequenceMatcher

from .models import MediaTitle
from .series import (REQUEST_PREFIX, catalog_titles, format_availability_failure, is_season_question,
                     series_label, title_and_year, title_key)

MOVIE_QUESTIONS = tuple(re.compile(REQUEST_PREFIX + question + r"\s*[?!.]*", re.I) for question in (
    r"(?:скачан|загружен)(?:\s+ли)?\s+(?:фильм\s+)?(?P<title>[^?\r\n]+?)",
    r"(?:есть|доступен)(?:\s+ли)?(?:\s+(?:у меня|в медиатеке|в jellyfin))?\s+фильм\s+(?P<title>[^?\r\n]+?)",
    r"фильм\s+(?P<title>[^?\r\n]+?)\s+(?:уже\s+)?(?:скачан|загружен|есть в медиатеке|есть в jellyfin)",
))


def movie_question(text):
    for pattern in MOVIE_QUESTIONS:
        if match := pattern.fullmatch(text.strip()):
            title = re.sub(r"\s+в\s+(?:медиатеке|jellyfin|radarr)$", "", match["title"], flags=re.I)
            query, year = title_and_year(title)
            if 0 < len(query) <= 220 and not re.match(r"^(?:сериал|сезон|эпизод|торрент)\b", query, re.I):
                return MediaTitle(query=query, year=year)
    return None


def is_availability_question(text):
    return is_season_question(text) or movie_question(text) is not None


def jellyfin_title(row):
    if not row.get("Id") or not row.get("Name") or row.get("LocationType") == "Virtual":
        return None
    ids = {key.casefold(): value for key, value in (row.get("ProviderIds") or {}).items()}
    return {
        "Id": row["Id"], "title": row["Name"], "originalTitle": row.get("OriginalTitle"),
        "year": row.get("ProductionYear"), "imdbId": ids.get("imdb"),
        "tvdbId": positive_id(ids.get("tvdb")), "tmdbId": positive_id(ids.get("tmdb")),
    }


def positive_id(value):
    text = str(value)
    return int(text) if re.fullmatch(r"[1-9][0-9]{0,11}", text) else None


def same_media(first, second, external):
    common = [(str(first[key]), str(second[key])) for key in (external, "imdbId")
              if first.get(key) and second.get(key)]
    if common:
        return all(left == right for left, right in common)
    years = first.get("year"), second.get("year")
    if all(years) and years[0] != years[1]:
        return False
    return bool({title_key(title) for title in catalog_titles(first)}
                & {title_key(title) for title in catalog_titles(second)})


def nearby_titles(rows, query, year):
    key = title_key(query)
    if len(key) < 4:
        return []
    scores = {}
    for row in rows:
        if year is not None and row.get("year") != year:
            continue
        for title in catalog_titles(row):
            ratio = SequenceMatcher(None, key, title_key(title), autojunk=False).ratio()
            if ratio >= 0.82:
                scores[title] = max(scores.get(title, 0), ratio)
    return sorted(scores, key=scores.get, reverse=True)[:3]


def jellyfin_episodes(rows):
    seasons = defaultdict(set)
    for row in rows:
        if row.get("LocationType") == "Virtual":
            continue
        season, first = row.get("ParentIndexNumber"), row.get("IndexNumber")
        if type(season) is not int or season <= 0 or type(first) is not int or first <= 0:
            continue
        last = row.get("IndexNumberEnd")
        last = last if type(last) is int and first <= last <= first + 100 else first
        seasons[season].update(range(first, last + 1))
    return {season: len(numbers) for season, numbers in sorted(seasons.items())}


def format_movie_downloads(result):
    if result["status"] != "found":
        return format_availability_failure(result)
    lines = [series_label(result["movie"])]
    if result.get("catalog") == "found":
        lines.append("Radarr · фильм скачан и импортирован." if result["has_file"] else
                     "Radarr · фильм добавлен, файл пока не импортирован.")
    elif result.get("catalog") == "not_found":
        lines.append("Radarr · фильм отсутствует в коллекции.")
    elif result.get("catalog") == "unavailable":
        lines.append("Radarr · данные сейчас недоступны.")
    if result.get("jellyfin") == "found":
        lines.append("Jellyfin · фильм доступен в медиатеке.")
    elif result.get("jellyfin") == "not_found":
        lines.append("Jellyfin · фильма в медиатеке нет.")
    elif result.get("jellyfin") == "unavailable":
        lines.append("Jellyfin · данные сейчас недоступны.")
    return "\n".join(lines)
