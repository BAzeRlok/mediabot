import re

from .http import API, ServiceError
from ..voiceovers import identify_voiceovers, title_voiceovers, voiceover_rank


IMPORT_CATEGORY = {"series": "sonarr", "movie": "radarr"}


KEYS = {
    "разрешение": {"2160p": r"(?<!\w)(?:2160p|4k)(?!\w)", "1080p": r"1080[pi]",
                   "720p": r"720p", "480p": r"480p"},
    "кодек": {"HEVC": r"(?:hevc|[xh][. ]?265)", "H.264": r"(?:avc|[xh][. ]?264)", "AV1": r"\bav1\b"},
    "видео": {"HDR10+": r"hdr10\+|hdr10plus", "HDR": r"\bhdr(?:10)?\b",
              "Dolby Vision": r"(?<!\w)(?:dolby[ ._-]*vision|dovi|dv)(?!\w)"},
    "источник": {"WEB-DL": r"web[ ._-]?dl", "WEBRip": r"web[ ._-]?rip", "BluRay": r"blu[ ._-]?ray",
                  "Remux": r"remux"},
    "язык": {"русский": r"(?<!\w)(?:rus|russian|рус(?:ский)?)(?!\w)",
             "английский": r"(?<!\w)(?:eng|english|англ)(?!\w)"},
    "озвучка": {"дубляж": r"(?<!\w)(?:dub|дубляж|дублированный)(?!\w)"},
}


def describe_release(row):
    title = row.get("title") or ""
    markers = {key: [k for k, regex in options.items() if re.search(regex, title, re.I)]
               for key, options in KEYS.items()}
    markers["озвучка"].extend(title_voiceovers(title))
    result = {
        "название": title, "байты": row.get("size"), "индексатор": row.get("indexer"),
        "раздают": row.get("seeders"), "принимают": row.get("leechers"),
        "группа": row.get("releaseGroup"), "формат_оценка": row.get("customFormatScore"),
        "разрешён": row.get("approved"), "отклонён": row.get("rejected"),
        "причины": row.get("rejections", [])[:4],
    }
    quality = row.get("quality")
    if isinstance(quality, dict):
        result["качество"] = (quality.get("quality") or {}).get("name")
    languages = row.get("languages")
    if languages:
        result["языки_по_метаданным"] = [lang.get("name") for lang in languages if isinstance(lang, dict)]
    result.update({key + "_по_названию": values for key, values in markers.items() if values})
    return {key: value for key, value in result.items() if value is not None}


def filter_releases(rows, filters, prefs):
    result = []
    terms = [getattr(filters, key, None) for key in ("resolution", "codec", "language", "video", "source")]
    requested_voices = identify_voiceovers(filters.audio) if filters.audio else ()
    priority = prefs.get("preferred_voiceovers") or []
    for index, row in enumerate(rows):
        view = describe_release(row)
        title = view["название"].casefold()
        audio_meta = view.get("языки_по_метаданным", [])
        combined = " ".join((title, str(view.get("качество") or ""), *map(str, audio_meta),
                             *(word for key, words in view.items() if key.endswith("_по_названию") for word in words))).casefold()
        minimum = filters.min_seeds if filters.min_seeds is not None else prefs.get("min_seeds", 0)
        if minimum and (row.get("seeders") is None or row["seeders"] < minimum):
            continue
        maximum = filters.max_gib or prefs.get("max_episode_gib" if filters.episode else "max_movie_gib")
        if maximum and (not row.get("size") or row["size"] > maximum * 1024**3):
            continue
        if any(term and term.casefold() not in combined for term in terms):
            continue
        voices = view.get("озвучка_по_названию", [])
        if filters.audio and (not all(voice in voices for voice in requested_voices) if requested_voices
                              else filters.audio.casefold() not in combined):
            continue
        group = (row.get("releaseGroup") or "").casefold()
        if group and group in {x.casefold() for x in prefs.get("avoid_groups", [])}:
            continue
        preferred = prefs.get("preferred", [])
        score = sum(term.casefold() in combined for term in preferred)
        score += 2 * (bool(group) and group in {x.casefold() for x in prefs.get("preferred_groups", [])})
        if prefs.get("audio_preference") == "ru":
            score += 2 * bool("русский" in combined or "russian" in combined)
        if prefs.get("audio_preference") == "original":
            score += 2 * bool(re.search(r"(?<!\w)(?:original|оригинал)(?!\w)", combined))
        seeds = row.get("seeders") or 0
        order = (seeds, score, -index) if filters.sort == "seeders" else (
            not bool(row.get("rejected")), score, row.get("customFormatScore") or 0, -index, seeds)
        result.append(((voiceover_rank(priority, voices), *order), row, view))
    return [(row, view) for _, row, view in sorted(result, reverse=True, key=lambda x: x[0])]


class Prowlarr(API):
    async def get(self, route, **params):
        return await self.request("GET", "/api/v1/" + route, params=params)

    async def search(self, query, *, retry=True):
        return await self.request("GET", "/api/v1/search", retry=retry,
                                  params={"query": query, "type": "search", "limit": 100})

    async def import_client(self, kind):
        category = IMPORT_CATEGORY[kind]
        for client in await self.get("downloadclient"):
            if (client.get("enable") and client.get("protocol") == "torrent" and client.get("id")
                    and client.get("implementation") == "QBittorrent" and not client.get("categories")
                    and any(field.get("name") == "category" and field.get("value") == category
                            for field in client.get("fields") or [])):
                return client["id"]
        raise ServiceError(self.service, f"настройте отдельный клиент qBittorrent с категорией «{category}»")

    async def grab(self, indexer_id, guid, *, client_id=None):
        payload = {"indexerId": indexer_id, "guid": guid}
        if client_id is not None:
            payload["downloadClientId"] = client_id
        return await self.request("POST", "/api/v1/search", json=payload)
