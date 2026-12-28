import re


NAMES = {
    "Red Head Sound": r"red[ ._-]*head[ ._-]*sound|rhs",
    "ТВ-3": r"(?:тв|tv)[ ._–—-]*3",
    "НТВ": r"нтв|ntv",
    "TVShows": r"tv[ ._-]*shows|тв[ ._-]*шоу",
    "LostFilm": r"lost[ ._-]*film",
    "Jaskier": r"jaskier",
    "NewStudio": r"new[ ._-]*studio",
    "HDRezka Studio": r"hd[ ._-]*rezka(?:[ ._-]*studio)?",
    "Кубик в Кубе": r"кубик[ ._-]+в[ ._-]+кубе",
    "Кураж-Бамбей": r"кураж[ ._–—-]+ба[мй]бей",
    "BaibaKo": r"baiba[ ._-]*ko",
    "AlexFilm": r"alex[ ._-]*film",
    "ColdFilm": r"cold[ ._-]*film",
    "IdeaFilm": r"idea[ ._-]*film",
    "Amedia": r"амедиа|amedia(?:teka)?|амедиатека",
    "Кравец": r"кравец|kravec|kravets",
    "ОРТ": r"орт|первый[ ._-]+канал",
    "РЕН ТВ": r"(?:рен|ren)[ ._-]*(?:тв|tv)",
    "СТС": r"стс",
    "Невафильм": r"нева[ ._-]*фильм|neva[ ._-]*film",
    "Мосфильм-Мастер": r"мосфильм[ ._–—-]*мастер|mosfilm[ ._-]*master",
    "Пифагор": r"пифагор|pifagor",
    "Кипарис": r"кипарис|kiparis",
    "AniLibria": r"ani[ ._-]*libria|анилибрия",
    "AniDub": r"ani[ ._-]*dub|анидаб",
    "Movie Dubbing": r"movie[ ._-]+dubbing",
}

VOICEOVER_PATTERNS = {
    name: re.compile(rf"(?<![^\W_])(?:{pattern})(?![^\W_])", re.I) for name, pattern in NAMES.items()
}
MEDIA_MARKER = re.compile(r"(?<![^\W_])(?:\d{3,4}[piр]|[24][ \t]*[kк])(?![^\W_])|"
                          r"(?<!\d)\d{3,4}[ \t]*[xх×][ \t]*\d{3,4}(?!\d)|\b(?:web[ ._-]?(?:dl|rip)|"
                          r"(?:dvd|bd|hd|br)[ ._-]?rip|blu[ ._-]?ray|remux|hdtv|avc|hevc|"
                          r"[hx][. ]?26[45]|mkv|avi|mp4)\b", re.I)
SUBTITLE = re.compile(r"\b(?:субтитр\w*|subtitles?|subs?)\b", re.I)


class UnknownVoiceovers(ValueError):
    def __init__(self, names):
        self.names = tuple(names)
        super().__init__("Неизвестные озвучки")


def identify_voiceovers(text):
    return tuple(name for name, pattern in VOICEOVER_PATTERNS.items() if pattern.search(text))


def title_voiceovers(title):
    marker = MEDIA_MARKER.search(title.replace("_", " "))
    if not marker:
        return ()
    return identify_voiceovers(SUBTITLE.split(title[marker.start():].replace("_", " "), maxsplit=1)[0])


def voiceover_preferences(value):
    names = []
    unknown = []
    for label in value:
        found = next((name for name, pattern in VOICEOVER_PATTERNS.items() if pattern.fullmatch(label)), None)
        if found is None:
            unknown.append(label)
        else:
            names.append(found)
    if unknown:
        raise UnknownVoiceovers(unknown)
    return list(dict.fromkeys(names))


def voiceover_rank(preferences, names):
    return next((len(preferences) - i for i, name in enumerate(preferences) if name in names), 0)
