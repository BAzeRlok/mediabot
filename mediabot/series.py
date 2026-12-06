import re
from collections import Counter
from unicodedata import normalize

from .models import SeriesDownloads


REQUEST_PREFIX = r"(?:(?:скажи|подскажи|проверь)(?:\s*,\s*|\s+))?"
TITLE = r"(?:(?:у\s+)?сериала\s+)?(?P<title>[^?\r\n]+?)"
QUESTIONS = tuple(re.compile(REQUEST_PREFIX + question + r"\s*\?*", re.I) for question in (
    r"сколько\s+(?:уже\s+)?(?:скачано|загружено)\s+сезонов\s+" + TITLE,
    r"сколько\s+сезонов\s+" + TITLE + r"\s+(?:уже\s+)?(?:скачано|загружено)",
    r"какие\s+сезоны\s+" + TITLE + r"\s+(?:уже\s+)?(?:скачаны|загружены)",
))
CONTEXT_QUESTION = re.compile(REQUEST_PREFIX + r"(?:какие(?:\s+сезоны)?\s+(?:уже\s+)?(?:скачаны|загружены)|"
                              r"сколько\s+сезонов\s+(?:уже\s+)?(?:скачано|загружено))\s*[?!.]*", re.I)
# TVDB identity is stable even when Sonarr omits the localized titles.
LOCALIZED_TITLES = {77398: ("Секретные материалы", "Секретных материалов")}


def season_question(text):
    for pattern in QUESTIONS:
        match = pattern.fullmatch(text.strip())
        if match is None:
            continue
        query = match["title"].strip(" .!\"'«»“”")
        year = re.fullmatch(r"(.+?)\s+\(([12]\d{3})\)", query)
        if year and 1880 <= int(year[2]) <= 2200:
            return SeriesDownloads(query=year[1], year=int(year[2])) if len(year[1]) <= 220 else None
        if 0 < len(query) <= 220 and not re.fullmatch(
                r"(?:(?:у меня|в медиатеке)|(?:этого|того|данного|сериала)(?:\s+сериала)?)", query, re.I):
            return SeriesDownloads(query=query)
    return None


def contextual_season_question(text):
    return bool(CONTEXT_QUESTION.fullmatch(text.strip()))


def is_season_question(text):
    return contextual_season_question(text) or season_question(text) is not None


def title_key(title):
    words = normalize("NFKC", title).casefold().replace("ё", "е").removeprefix("the ")
    return "".join(char for char in words if char.isalnum())


def localized_series_id(title):
    key = title_key(title)
    return next((external for external, titles in LOCALIZED_TITLES.items()
                 if any(key == title_key(alias) for alias in titles)), None)


def catalog_titles(row):
    titles = [row.get("title"), row.get("originalTitle")]
    titles.extend(alias.get("title") for alias in row.get("alternateTitles") or [])
    titles.extend(LOCALIZED_TITLES.get(row.get("tvdbId"), ()))
    return [title for title in titles if isinstance(title, str) and title]


def matching_series(rows, query, year):
    key = title_key(query)
    if not key:
        return []
    matches = []
    for row in rows:
        if year is not None and row.get("year") != year:
            continue
        if any(title_key(title) == key for title in catalog_titles(row)):
            matches.append(row)
    return matches


def season_statistics(seasons):
    result = []
    for season in seasons:
        number = season["seasonNumber"]
        if number <= 0:
            continue
        stats = season.get("statistics") or {}
        files = stats.get("episodeFileCount")
        total = stats.get("totalEpisodeCount")
        if not isinstance(files, int) or not isinstance(total, int) or not 0 <= files <= total:
            return []
        if total:
            result.append({"number": number, "episodes_with_file": files, "total_episodes": total})
    return sorted(result, key=lambda season: season["number"])


def episode_statistics(episodes, present_files=None):
    totals, files = Counter(), Counter()
    for episode in episodes:
        season = episode["seasonNumber"]
        if season <= 0:
            continue
        has_file = (episode.get("episodeFileId") in present_files if present_files is not None
                    else episode.get("hasFile"))
        if not isinstance(has_file, bool):
            file_id = episode.get("episodeFileId")
            if not isinstance(file_id, int) or file_id < 0:
                return []
            has_file = file_id > 0
        totals[season] += 1
        if has_file:
            files[season] += 1
    return [{"number": season, "episodes_with_file": files[season], "total_episodes": totals[season]}
            for season in sorted(totals)]


def series_label(row):
    return f'{row["title"]} ({row["year"]})' if row.get("year") else row["title"]


def format_season_downloads(result):
    if result["status"] == "not_found":
        return "В Sonarr не нашёл сериал с таким названием. Попробуйте указать оригинальное название или год."
    if result["status"] == "ambiguous":
        titles = "\n".join(f"• {series_label(row)}" for row in result["matches"])
        return "Нашёл несколько сериалов. Укажите нужное название и год.\n" + titles
    title = series_label(result["series"])
    if result["status"] == "unavailable":
        return f"Для «{title}» в Sonarr пока нет данных об эпизодах."
    seasons = result["seasons"]
    completed = [str(n) for n in result["complete"]]
    empty = [str(n) for n in result["without_files"]]
    partial = [f'{s["number"]} ({s["episodes_with_file"]} из {s["total_episodes"]} серий)'
               for s in seasons if 0 < s["episodes_with_file"] < s["total_episodes"]]
    lines = [f"{title}", f"Скачано полностью {len(completed)} из {len(seasons)} сезонов."]
    if completed:
        lines.append("Полностью скачаны сезоны " + ", ".join(completed) + ".")
    if partial:
        lines.append("Частично скачаны сезоны " + ", ".join(partial) + ".")
    if empty:
        lines.append("Сезоны без файлов — " + ", ".join(empty) + ".")
    return "\n".join(lines)
