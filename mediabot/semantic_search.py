import asyncio
import json
import re
from dataclasses import dataclass, replace

from pydantic import Field, ValidationError

from .availability import jellyfin_title, same_media
from .discovery import (MediaCard, PremiereResults, apply_catalog_status, arr_metadata, clean_overview,
                        library_metadata, premiere_day, premiere_keys, wikidata_labels)
from .models import Kind, Model, Query, Short, Year
from .series import matching_series, title_key

MEDIA_WORD = r"(?:фильм(?:ы|ах)?|кино|мультфильм(?:ы|ах)?|сериал(?:ы|ах)?)"
SEARCH_PREFIX = re.compile(
    rf"^(?:пожалуйста[, ]+)?(?:(?:можешь|можете)\s+(?:найти|поискать|подобрать|посоветовать|порекомендовать|показать)|"
    rf"(?:найди|поищи|подбери|посоветуй|порекомендуй|покажи)(?:те)?|"
    rf"ищу|хочу (?:найти|посмотреть)|что посмотреть|(?:в )?(?:каки[ех]|какой)(?=\s+{MEDIA_WORD}\b))"
    r"(?:\s+мне)?[\s,:-]+", re.I)
MEDIA_PREFIX = re.compile(rf"^({MEDIA_WORD})\b[\s,:-]+", re.I)
DOWNLOAD_PREFIX = re.compile(r"^и (?:скачай(?:те)?|загрузи(?:те)?)\b", re.I)
DESCRIPTION = re.compile(r"(?:\bс\s+(?!(?:[\w-]+\s+){0,2}(?:озвучкой|дубляжом|дорожкой|звуком|субтитрами)\b)|"
                         r"\b(?:где|про|сюжет|акт[её]р\w*)\s+|\b(?:снимал(?:ся|ась|ись)|игра(?:л[аи]?|ет|ют))\b|"
                         r"\b(?:по (?:(?:текстовому )?описанию|сюжету)|в (?:котором|которой|которых)|"
                         r"о том,? как|в главн\w+ рол\w*|похож\w* на)\b)", re.I)


@dataclass(frozen=True)
class DescriptionSearch:
    kind: Kind | None
    query: str


class SuggestedMedia(Model):
    title: Query
    alternate: Query | None = None
    year: Year | None = None
    kind: Kind | None = None


class SearchSuggestions(Model):
    actors: list[Short] = Field(default_factory=list, max_length=4)
    matches: list[SuggestedMedia] = Field(default_factory=list, max_length=4)


def parse_search_suggestions(content):
    start = content.find("{") if isinstance(content, str) else -1
    if start < 0:
        raise ValueError("Missing suggestion object")
    data, _ = json.JSONDecoder().raw_decode(content, start)
    if not isinstance(data.get("matches"), list):
        raise ValueError("Missing matches list")
    actors = data.get("actors", [])
    matches = []
    for row in data["matches"]:
        try:
            if isinstance(row, dict) and isinstance(row.get("year"), str) and re.fullmatch(r"[0-9]{4}", row["year"]):
                row = {**row, "year": int(row["year"])}
            matches.append(SuggestedMedia.model_validate(row, extra="ignore"))
        except ValidationError:
            continue
        if len(matches) == 4:
            break
    if data["matches"] and not matches:
        raise ValueError("No valid matches")
    return SearchSuggestions(actors=[name.strip() for name in actors if isinstance(name, str)
                                     and 0 < len(name.strip()) <= 128][:4]
                             if isinstance(actors, list) else [], matches=matches)


def description_search(text, target=None):
    if target not in {None, "search", "movie", "series"}:
        return None
    query = " ".join(text.split())
    prefix = SEARCH_PREFIX.match(query)
    if prefix:
        query = query[prefix.end():]
        if DOWNLOAD_PREFIX.match(query):
            return None
    kind = target if target in {"movie", "series"} else None
    if media := MEDIA_PREFIX.match(query):
        kind = "series" if media[1].casefold().startswith("сериал") else "movie"
        query = query[media.end():]
    elif not prefix and kind is None:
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


async def cards_for_kind(ops, actor, kind, guesses):
    service = ops.arr[kind]
    names = tuple(dict.fromkeys(title for _, titles, _ in guesses for title in titles))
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
    ranks, cards, seen = [], [], set()
    for rank, titles, year in guesses:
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
                ranks.append(rank)
                cards.append(card)
                seen.update(keys)
    catalog_rows = catalog or []
    cards = apply_catalog_status(cards, catalog_rows if kind == "movie" else [],
                                 catalog_rows if kind == "series" else [], jelly_rows.values())
    return list(zip(ranks, cards, strict=True)), {key: row.get("People") or [] for key, row in jelly_rows.items()}


async def catalog_search_cards(ops, actor, request, suggestions):
    if not suggestions.matches:
        return PremiereResults("По описанию пока не удалось подобрать варианты. Добавьте деталь сюжета или название.")
    by_kind = {}
    for rank, item in enumerate(suggestions.matches):
        kind = request.kind or item.kind
        titles = tuple(dict.fromkeys(filter(None, (item.title, item.alternate))))
        for candidate_kind in (kind,) if kind else ops.arr:
            by_kind.setdefault(candidate_kind, []).append((rank, titles, item.year))
    sources = await asyncio.gather(*(cards_for_kind(ops, actor, kind, guesses)
                                     for kind, guesses in by_kind.items()))
    ranked = [result for rows, _ in sources for result in rows]
    cards = tuple(card for _, card in sorted(ranked, key=lambda result: result[0])[:8])
    if not cards:
        return PremiereResults("Подходящие названия не подтвердились в доступных каталогах.")
    people = {key: entries for _, local in sources for key, entries in local.items()}
    matches, cast_available = await checked_cast(ops.jelly.http, cards, suggestions.actors, people)
    if matches:
        return PremiereResults("Результаты поиска", matches)
    if not cast_available:
        return PremiereResults("Найденные варианты · актёрский состав пока не подтверждён", cards)
    return PremiereResults("В доступных каталогах не удалось подтвердить совпадение с этим актёром.")
