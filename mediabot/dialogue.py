import re
from dataclasses import dataclass

from .series import title_and_year


SEQUEL = re.compile(r"(?:найди(?:те)?(?: мне)? |поищи(?:те)? |покажи(?:те)? |есть ли )?"
                    r"(?:продолжение|сиквел|вторую часть)\s+(?:фильма\s+)?(.+)", re.I)
MOVIE_LOOKUP = re.compile(r"^(?:найди(?:те)?|поищи(?:те)?|покажи(?:те)?)(?: мне)?\s+фильм\s+", re.I)
MOVIE_SUBJECT = re.compile(r"(?:про|о|об)\s+(\S+(?:\s+\S+)+)", re.I)
RELEASE_QUESTION = re.compile(r"(?:(?:подожди|погоди|но)[\s,]+)?"
                              r"(?:(?:когда\s+(?:вышел|выйдет)|вышел)(?:\s+(?:ли|же|уже))?\s+"
                              r"(?:фильм\s+(?:про\s+)?(?P<title>.+)|(?P<pronoun>он|этот фильм))|"
                              r"(?:он|этот фильм)\s+(?:уже\s+)?вышел)", re.I)
CORRECTION = re.compile(r"(?:(?:ты |вы )?ошиба(?:ешься|етесь)|это неверно|неверно|не так|"
                        r"не то|перепроверь(?:те)?|проверь(?:те)? ещё раз)(?:[,.:—– -]+(.+))?", re.I)
FOLLOW_UP = re.compile(r"^(?:а|и|тогда|уточни(?:те)?|подробнее|объясни(?:те)?|почему)\b", re.I)
SERVICE_REQUEST = re.compile(r"\b(?:sonarr|radarr|prowlarr|jellyfin|qbittorrent|wyoming|медиатек\w*|"
                             r"сериал\w*|фильм\w*|кино|сезон\w*|акт[её]р\w*|мультфильм\w*|"
                             r"диск\w*|сервер\w*|индексатор\w*|торрент\w*|очеред\w*|загруз\w*|скача\w*|"
                             r"релиз\w*|скачив\w*|недосмотр\w*|смотрел\w*|новинк\w*|"
                             r"места\s+(?:осталось|свободно)|что\s+посмотреть)\b", re.I)
WINDOWS = re.compile(r"\b(?:windows|виндоус|виндовс|винда|винды)\s*11\b", re.I)
INSTALL_MEDIA = re.compile(r"\b(?:торрент\w*|iso|дистрибутив\w*|образ\w*|скача\w*|загруз\w*)\b", re.I)
WINDOWS_DOWNLOAD = "https://www.microsoft.com/software-download/windows11"


@dataclass(frozen=True)
class MediaReference:
    kind: str
    external_id: int
    title: str
    year: int | None = None
    item_id: int | None = None


@dataclass(frozen=True)
class Dialogue:
    topic: str
    mode: str
    media: MediaReference | None = None


def sequel_title(text):
    match = SEQUEL.fullmatch(" ".join(text.strip(" ?!.").split()))
    return title_and_year(match[1]) if match else None
