import re

from .http import API, ServiceError
from ..voiceovers import identify_voiceovers, title_voiceovers, voiceover_rank


LEGACY_IMPORT_CATEGORY = {"series": "sonarr", "movie": "radarr"}


def qb_client_categories(rows, field_name):
    categories = {}
    for row in rows:
        if (row.get("enable") and row.get("protocol") == "torrent" and type(row.get("id")) is int
                and row["id"] > 0 and str(row.get("implementation") or "").casefold() == "qbittorrent"):
            category = next((field.get("value") for field in row.get("fields") or []
                             if field.get("name") == field_name), None)
            if isinstance(category, str) and category.strip() and len(category) <= 220:
                categories.setdefault(category, []).append(row["id"])
    return categories


KEYS = {
    "разрешение": {"2160p": r"(?<!\w)(?:2160p|4k)(?!\w)", "1440p": r"(?<![^\W_])(?:1440[pр]|2[ \t]*[kк])(?![^\W_])", "1080p": r"1080[pi]",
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


def in_release_groups(row, groups):
    group = str(row.get("releaseGroup") or "").strip().casefold()
    if group:
        return any(group == name.casefold() for name in groups)
    title = str(row.get("title") or "").strip().casefold()
    return any(title.endswith("-" + name.casefold()) or title.endswith("[" + name.casefold() + "]") for name in groups)


def release_preference_rejection(row, prefs, *, episode_count=None, russian=False, original=False, max_gib=None):
    if in_release_groups(row, prefs.get("avoid_groups") or []):
        return "Релиз-группа исключена в настройках"
    maximum = max_gib or prefs.get("max_movie_gib" if episode_count is None else "max_episode_gib")
    if maximum:
        if episode_count == 0:
            return "Для проверки лимита размера серии нужно знать число эпизодов"
        size = row.get("size")
        if not isinstance(size, (int, float)) or not 0 < size <= maximum * 1024**3 * (episode_count or 1):
            return "Превышено ограничение размера" if size else "Размер релиза не указан"
    if prefs.get("audio_preference") == "ru" and not russian:
        return "Не хватает сведений о русской озвучке"
    if prefs.get("audio_preference") == "original" and not original:
        return "Оригинальная дорожка не указана"
    return ""


def preferred_group(row, prefs):
    return in_release_groups(row, prefs.get("preferred_groups") or [])


def filter_releases(rows, filters, prefs, *, proof_for=None):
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
        proof = proof_for(row) if proof_for else None
        russian = bool(proof.audio) if proof else bool(re.search(KEYS["язык"]["русский"], combined))
        original = bool(proof.original) if proof else bool(re.search(r"(?<!\w)(?:original|оригинал)(?!\w)", combined))
        if release_preference_rejection(row, prefs, episode_count=1 if filters.episode else None,
                                        russian=russian, original=original, max_gib=filters.max_gib):
            continue
        if any(term and term.casefold() not in combined for term in terms):
            continue
        voices = proof.voiceovers + proof.named_voiceovers if proof else view.get("озвучка_по_названию", [])
        if filters.audio and (not all(voice in voices for voice in requested_voices) if requested_voices
                              else filters.audio.casefold() not in combined):
            continue
        if proof and (audio := proof.audio_summary):
            view["озвучка"] = audio
        preferred = prefs.get("preferred") or []
        score = sum(term.casefold() in combined for term in preferred)
        score += 2 * preferred_group(row, prefs)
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

    async def import_clients(self):
        rows = await self.get("downloadclient")
        # A client with media categories can be rejected by Prowlarr for a particular release.
        eligible = (row for row in rows if not row.get("categories"))
        return {name: clients[0] for name, clients in qb_client_categories(eligible, "category").items()
                if len(clients) == 1}

    async def grab(self, indexer_id, guid, *, client_id=None):
        payload = {"indexerId": indexer_id, "guid": guid}
        if client_id is not None:
            payload["downloadClientId"] = client_id
        return await self.request("POST", "/api/v1/search", json=payload)
