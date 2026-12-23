import re
from collections import Counter
from unicodedata import normalize

from .models import SeriesDownloads


REQUEST_PREFIX = r"(?:(?:скажи|подскажи|проверь)(?:\s*,\s*|\s+))?"
SERIES_TYPE = r"(?:(?:у|в)\s+)?сериал(?:а|е)?\s+"
TITLE = rf"(?:{SERIES_TYPE})?(?P<title>[^?\r\n]+?)"
AMOUNT = r"(?P<unit>серий|эпизодов|сезонов)(?:\s*(?:и|/)\s*(?:серий|эпизодов|сезонов))?"
WHICH = r"(?P<unit>серии|эпизоды|сезоны)"
DOWNLOADED = r"(?:уже\s+)?(?:скач[ае]но|скачалось|загружено)"
FOUND = r"(?:уже\s+)?(?:скач[ае]ны|загружены)"
QUESTIONS = tuple(re.compile(REQUEST_PREFIX + question + r"\s*[?!.]*", re.I) for question in (
    rf"сколько\s+{DOWNLOADED}\s+{AMOUNT}\s+{TITLE}",
    rf"сколько\s+{AMOUNT}\s+{DOWNLOADED}\s+{TITLE}",
    rf"сколько\s+{AMOUNT}\s+{TITLE}\s+{DOWNLOADED}",
    rf"{SERIES_TYPE}(?P<title>[^?\r\n]+?)\s+сколько\s+{AMOUNT}\s+{DOWNLOADED}",
    rf"сколько\s+{DOWNLOADED}\s+{SERIES_TYPE}(?P<title>[^?\r\n]+?)(?:\s+в\s+(?P<unit>сериях|эпизодах|сезонах))?",
    rf"какие\s+{WHICH}\s+{TITLE}\s+{FOUND}",
    rf"какие\s+{FOUND}\s+{WHICH}\s+{TITLE}",
))
CONTEXT_QUESTION = tuple(re.compile(REQUEST_PREFIX + r"(?:а\s+)?" + question + r"\s*[?!.]*", re.I) for question in (
    rf"сколько\s+{AMOUNT}(?:\s+{DOWNLOADED})?",
    rf"сколько\s+{DOWNLOADED}\s+{AMOUNT}",
    rf"какие(?:\s+{WHICH})?\s+{FOUND}",
))
# TVDB identity is stable even when Sonarr omits the localized titles.
LOCALIZED_TITLES = {
    77398: ("Секретные материалы", "Секретных материалов"),
    426606: ("Квест Вижна", "Квест Вижена", "Вижин квест", "Вижен квест", "Вижн квест", "Vision Quest"),
    413215: ("Король Талсы", "Короля Талсы"),
    367506: ("Кольца власти", "Колец власти", "Властелин колец: Кольца власти",
             "Властелин колец Кольца власти", "The Rings of Power"),
}


def title_and_year(text):
    query = text.strip(" ,.!?\"'«»“”")
    match = re.fullmatch(r"(.+?)\s*\(([12]\d{3})\)", query)
    if match and 1880 <= int(match[2]) <= 2200:
        return match[1].strip(" \"'«»“”"), int(match[2])
    return query, None


def question_unit(value):
    return "episodes" if value and not value.casefold().startswith("сезон") else "seasons"


def season_question(text):
    if contextual_season_question(text):
        return None
    for pattern in QUESTIONS:
        match = pattern.fullmatch(text.strip())
        if match is None:
            continue
        query, year = title_and_year(match["title"])
        if 0 < len(query) <= 220 and not re.fullmatch(
                r"(?:(?:у меня|в медиатеке)|(?:этого|того|данного|сериала)(?:\s+сериала)?)", query, re.I):
            return SeriesDownloads(query=query, year=year, unit=question_unit(match["unit"]))
    return None


def contextual_season_question(text):
    for pattern in CONTEXT_QUESTION:
        if match := pattern.fullmatch(text.strip()):
            return question_unit(match["unit"])
    return None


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


def episode_statistics(episodes):
    totals, files = Counter(), Counter()
    for episode in episodes:
        season = episode.get("seasonNumber")
        if type(season) is not int:
            return []
        if season <= 0:
            continue
        has_file = episode.get("hasFile")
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


def format_availability_failure(result):
    if result["status"] == "not_found":
        label = "фильм" if result.get("kind") == "movie" else "сериал"
        return f"В доступных каталогах не нашёл {label}. Попробуйте указать оригинальное название или год."
    if result["status"] == "ambiguous":
        titles = "\n".join(f"• {series_label(row)}" for row in result["matches"])
        return "Нашёл несколько совпадений. Укажите нужное название и год.\n" + titles
    return "Каталоги сейчас недоступны."


def format_season_downloads(result, unit="seasons"):
    if result["status"] != "found":
        return format_availability_failure(result)
    title = series_label(result["series"])
    seasons = result["seasons"]
    completed = [str(n) for n in result["complete"]]
    empty = [str(n) for n in result["without_files"]]
    partial = [f'{s["number"]} ({s["episodes_with_file"]} из {s["total_episodes"]} серий)'
               for s in seasons if 0 < s["episodes_with_file"] < s["total_episodes"]]
    lines = [title]
    if seasons:
        counts = (f"Sonarr · скачано {sum(s['episodes_with_file'] for s in seasons)} из "
                  f"{sum(s['total_episodes'] for s in seasons)} серий.")
        full = f"Скачано полностью {len(completed)} из {len(seasons)} сезонов."
        lines.extend((counts, full) if unit == "episodes" else (full, counts))
    elif result.get("catalog") == "not_found":
        lines.append("Sonarr · сериала нет в коллекции.")
    elif result.get("catalog") in {"found", "unavailable"}:
        lines.append("Sonarr · количество серий сейчас недоступно.")
    if completed:
        lines.append("Полностью скачаны сезоны " + ", ".join(completed) + ".")
    if partial:
        lines.append("Частично скачаны сезоны " + ", ".join(partial) + ".")
    if empty:
        lines.append("Сезоны без файлов — " + ", ".join(empty) + ".")
    if result.get("jellyfin") == "found":
        available = result.get("jellyfin_seasons") or {}
        if available:
            numbers = ", ".join(map(str, available))
            lines.append(f"Jellyfin · доступно серий {sum(available.values())}, сезоны с файлами — {numbers}.")
        else:
            lines.append("Jellyfin · сериал найден, нумерованных серий в обычных сезонах пока нет.")
    elif result.get("jellyfin") == "not_found":
        lines.append("Jellyfin · сериала в медиатеке нет.")
    elif result.get("jellyfin") == "unavailable":
        lines.append("Jellyfin · данные сейчас недоступны.")
    return "\n".join(lines)
