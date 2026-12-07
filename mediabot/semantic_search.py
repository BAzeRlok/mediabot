import asyncio
import json
import re
from dataclasses import dataclass, replace

from pydantic import Field

from .availability import jellyfin_title, same_media
from .discovery import (MediaCard, PremiereResults, apply_catalog_status, arr_metadata, clean_overview,
                        library_metadata, premiere_day, premiere_keys, wikidata_labels)
from .models import Model, Query, Short, Year
from .series import matching_series, title_key

EXPLICIT_SEARCH = re.compile(r"^(?:(?:найди(?:те)?|поищи(?:те)?|подбери(?:те)?|ищу)(?:\s+мне)?\s+)?"
                             r"(фильм|кино|мультфильм|сериал)\b[\s,:-]*(.+)$", re.I)
DESCRIPTION = re.compile(r"(?:\b(?:с|где|про|сюжет|акт[её]р\w*)\s+|"
                         r"\b(?:по (?:(?:текстовому )?описанию|сюжету)|в (?:котором|которой|которых)|"
                         r"о том,? как)\b)", re.I)


@dataclass(frozen=True)
class DescriptionSearch:
    kind: str
    query: str


class SuggestedMedia(Model):
    title: Query
    alternate: Query | None = None
    year: Year | None = None


class SearchSuggestions(Model):
    actors: list[Short] = Field(default_factory=list, max_length=4)
    matches: list[SuggestedMedia] = Field(default_factory=list, max_length=4)


def description_search(text, target=None):
    if target not in {None, "search", "movie", "series"}:
        return None
    text = " ".join(text.strip().split())
    if match := EXPLICIT_SEARCH.fullmatch(text):
        kind = "series" if match[1].casefold() == "сериал" else "movie"
        query = match[2]
    elif target in {"movie", "series"}:
        kind, query = target, text
    else:
        return None
    return DescriptionSearch(kind, query[:1200]) if DESCRIPTION.search(query) else None


def arr_card(row, kind, external):
    release = premiere_day(row.get("firstAired") if kind == "series" else row.get("inCinemas"))
    return MediaCard(kind, row["title"], release, None, "", str(row.get(external) or ""),
                     clean_overview(row.get("overview")), year=row.get("year"), **arr_metadata(row))


def local_card(row, kind, external):
    title = jellyfin_title(row)
    return MediaCard(kind, title["title"], premiere_day(row.get("PremiereDate")), None, "",
                     str(title.get(external) or ""), clean_overview(row.get("Overview")),
                     imdb_id=title.get("imdbId") or "", year=title.get("year"), **library_metadata(row))


async def checked_cast(http, cards, actors, local_people):
    if not actors:
        return cards, True
    names = {title_key(name) for name in actors}
    confirmed = {}
    for index, card in enumerate(cards):
        for person in local_people.get(card.jellyfin_id, ()):
            name = person.get("Name") or ""
            if person.get("Type") == "Actor" and title_key(name) in names:
                confirmed[index] = name
                break
    pending = [(index, item) for index, item in enumerate(cards) if index not in confirmed]
    values = ", ".join(json.dumps(name.casefold(), ensure_ascii=False) for name in actors)
    body = (f"?item wdt:P161 ?actor. ?actor rdfs:label ?name. "
            f'FILTER(LANG(?name) IN ("en", "ru")) FILTER(LCASE(STR(?name)) IN ({values}))')
    labels = await wikidata_labels(http, pending, body, timeout=12)
    for index, found in (labels or {}).items():
        if found:
            confirmed[index] = next((name for name in found if re.search(r"[а-яё]", name, re.I)), found[0])
    matches = tuple(replace(card, cast_match=confirmed[index]) for index, card in enumerate(cards) if index in confirmed)
    return matches, labels is not None


async def catalog_search_cards(ops, actor, request, suggestions):
    kind = request.kind
    service = ops.arr[kind]
    guesses = [(tuple(dict.fromkeys(filter(None, (item.title, item.alternate)))), item.year)
               for item in suggestions.matches]
    names = tuple(dict.fromkeys(title for titles, _ in guesses for title in titles))
    if not names:
        return PremiereResults("По описанию пока не удалось подобрать варианты. Добавьте деталь сюжета или название.")
    read = ops.availability_rows
    jelly_kind = "Movie" if kind == "movie" else "Series"
    catalog, found, library = await asyncio.gather(
        read(service.collection) if service.endpoint.url else asyncio.sleep(0, result=None),
        asyncio.gather(*(read(service.lookup, title) for title in names)) if service.endpoint.url
        else asyncio.sleep(0, result=[]),
        asyncio.gather(*(read(ops.jelly.items, actor.user, kind=jelly_kind, query=title) for title in names))
        if ops.c.jellyfin.url else asyncio.sleep(0, result=[]),
    )
    arr_rows = [*(catalog or []), *(row for rows in found for row in rows or [])]
    jelly_rows = {row["Id"]: row for rows in library for row in rows or [] if jellyfin_title(row)}
    local_titles = {key: jellyfin_title(row) for key, row in jelly_rows.items()}
    cards, seen = [], set()
    for titles, year in guesses:
        arr_matches = [row for title in titles for row in matching_series(arr_rows, title, year)]
        local_matches = [row for title in titles for row in matching_series(local_titles.values(), title, year)]
        for row in local_matches:
            if not any(same_media(row, entry, service.external) for entry in arr_matches):
                arr_match = next((entry for entry in arr_rows if same_media(row, entry, service.external)), None)
                if arr_match:
                    arr_matches.append(arr_match)
        matches = [arr_card(row, kind, service.external) for row in arr_matches]
        matches.extend(local_card(jelly_rows[row["Id"]], kind, service.external) for row in local_matches
                       if not any(same_media(row, entry, service.external) for entry in arr_matches))
        for card in matches:
            keys = premiere_keys(card)
            if seen.isdisjoint(keys):
                cards.append(card)
                seen.update(keys)
    if not cards:
        return PremiereResults("Подходящие названия не подтвердились в доступных каталогах.")
    catalog_rows = catalog or []
    cards = tuple(apply_catalog_status(cards[:8], catalog_rows if kind == "movie" else [],
                                       catalog_rows if kind == "series" else [], jelly_rows.values()))
    matches, cast_available = await checked_cast(ops.jelly.http, cards, suggestions.actors,
                                                 {key: row.get("People") or [] for key, row in jelly_rows.items()})
    if matches:
        return PremiereResults("Результаты поиска", matches)
    if not cast_available:
        return PremiereResults("Найденные варианты · актёрский состав пока не подтверждён", cards)
    return PremiereResults("В доступных каталогах не удалось подтвердить совпадение с этим актёром.")
