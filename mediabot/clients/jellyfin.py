import time
from datetime import datetime, time as clock, timezone
from urllib.parse import urlencode

from .http import API, ServiceError

FIELDS = "Overview,Genres,People,MediaStreams,ProviderIds,DateCreated"


def played_at(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)


class Jellyfin(API):
    def __init__(self, http, settings):
        super().__init__(http, "Jellyfin", settings.jellyfin)
        key = settings.jellyfin.key
        if key and any(ord(c) < 33 or c in '"\\' for c in key):
            raise ValueError("Недопустимый формат ключа Jellyfin")
        self.headers = {"Authorization": f'MediaBrowser Token="{key}"'} if key else {}
        self.users, self.public = settings.jellyfin_users, settings.jellyfin_public
        self.posters = {}

    def user(self, user_id, required=False):
        value = self.users.get(user_id)
        if required and not value:
            raise ServiceError(self.service, "Jellyfin User ID для этого пользователя ещё не настроен")
        return {"userId": value} if value else {}

    async def get(self, path, **params):
        return await self.request("GET", path, params=params)

    async def items(self, user_id, mode="search", kind=None, query=None, genre=None, person=None):
        personal = mode in {"resume", "next", "history", "favorites"}
        params = self.user(user_id, personal)
        common = dict(limit=25, fields=FIELDS, enableTotalRecordCount="false")
        if kind:
            common["includeItemTypes"] = kind
        if mode == "resume":
            return (await self.get("/UserItems/Resume", **params, **common))["Items"]
        if mode == "next":
            return (await self.get("/Shows/NextUp", **params, **common))["Items"]
        if mode == "recent":
            common.update(sortBy="DateCreated", sortOrder="Descending")
        if mode == "history":
            types = {"Movie": "Movie", "Series": "Episode"}
            common.update(includeItemTypes=types.get(kind, "Movie,Episode"), enableUserData="true",
                          sortBy="DatePlayed", sortOrder="Descending")
        if mode == "favorites":
            common["filters"] = "IsFavorite"
        if mode == "recommend":
            common.update(sortBy="CommunityRating", sortOrder="Descending")
            if params:
                common["filters"] = "IsUnplayed"
        if query:
            common["searchTerm"] = query
        if genre:
            common["genres"] = genre
        if person:
            people = (await self.get("/Persons", searchTerm=person, limit=8)).get("Items", [])
            matches = [row for row in people if row.get("Name", "").casefold() == person.casefold()]
            if len(matches) != 1:
                return []
            common["personIds"] = matches[0]["Id"]
        common.setdefault("includeItemTypes", "Movie,Series")
        rows = (await self.get("/Items", recursive="true", **params, **common)).get("Items", [])
        if mode == "history":
            dated = [(when, row) for row in rows if (when := played_at((row.get("UserData") or {}).get("LastPlayedDate")))]
            dated.sort(key=lambda entry: entry[0], reverse=True)
            return [row for _, row in dated]
        return rows

    async def detail(self, user_id, item_id):
        return await self.get(f"/Items/{item_id}", **self.user(user_id))

    async def premieres(self, user_id, start, end, kinds, zone):
        types = {"movie": "Movie", "series": "Series"}
        first = datetime.combine(start, clock.min, zone).astimezone(timezone.utc)
        last = datetime.combine(end, clock.max, zone).astimezone(timezone.utc)
        response = await self.get("/Items", **self.user(user_id), recursive="true", limit=150,
                                  includeItemTypes=",".join(types[kind] for kind in kinds),
                                  fields="ProviderIds,Overview,Genres,ProductionLocations,RemoteTrailers,OriginalTitle",
                                  minPremiereDate=first.isoformat(), maxPremiereDate=last.isoformat(),
                                  enableTotalRecordCount="false",
                                  sortBy="PremiereDate", sortOrder="Descending")
        if not isinstance(response, dict):
            raise ServiceError(self.service, "неожиданный формат ответа")
        return response.get("Items", [])

    async def similar(self, user_id, item_id):
        result = await self.get(f"/Items/{item_id}/Similar", **self.user(user_id), limit=12, fields=FIELDS)
        return result.get("Items", [])

    async def poster(self, item_id):
        cached = self.posters.get(item_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        if len(self.posters) >= 64:
            self.posters.pop(next(iter(self.posters)))
        result = await self.request("GET", f"/Items/{item_id}/Images/Primary", params={"maxWidth": 480},
                                    raw=True, retry=False)
        if len(result.content) > 400_000 or not result.headers.get("content-type", "").startswith("image/"):
            raise ServiceError(self.service, "недопустимый формат постера")
        self.posters[item_id] = (time.monotonic() + 1800, result.content)
        return result.content

    def link(self, item_id):
        if self.public:
            return self.public + "/web/index.html#!/details?" + urlencode({"id": item_id})
        return None

    async def provider_item(self, user_id, kind, external, title):
        media_type = "Movie" if kind == "movie" else "Series"
        provider = "Tmdb" if kind == "movie" else "Tvdb"
        result = await self.get("/Items", **self.user(user_id), recursive="true", includeItemTypes=media_type,
                                searchTerm=title, fields="ProviderIds", limit=25)
        return next((row for row in result.get("Items", []) if
                     any(key.casefold() == provider.casefold() and str(value) == str(external)
                         for key, value in (row.get("ProviderIds") or {}).items())), None)

    async def find_title(self, user_id, kind, title):
        types = {"movie": "Movie", "series": "Series"}
        response = await self.get("/Items", **self.user(user_id), recursive="true",
                                  includeItemTypes=types[kind], searchTerm=title, limit=25,
                                  fields="ProviderIds,OriginalTitle", enableImages="false",
                                  enableUserData="false", enableTotalRecordCount="false")
        return response.get("Items") if isinstance(response, dict) else None

    async def series_episodes(self, user_id, series_id):
        episodes = []
        size = 250
        while True:
            response = await self.get(f"/Shows/{series_id}/Episodes", **self.user(user_id), isMissing="false",
                                      startIndex=len(episodes), limit=size, enableImages="false",
                                      enableUserData="false", enableTotalRecordCount="true")
            page = response.get("Items") if isinstance(response, dict) else None
            if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
                raise ServiceError(self.service, "неожиданный формат списка эпизодов")
            episodes.extend(page)
            total = response.get("TotalRecordCount")
            if len(page) < size or type(total) is int and len(episodes) >= total:
                return episodes

    async def episode_exists(self, user_id, series_id, season, number):
        rows = (await self.get(f"/Shows/{series_id}/Episodes", **self.user(user_id),
                               season=season, limit=500)).get("Items", [])
        return any(row.get("IndexNumber") == number for row in rows)

    async def scan(self):
        await self.request("POST", "/Library/Refresh")

    async def sessions(self, user_id):
        params = self.user(user_id, True)
        result = await self.get("/Sessions")
        return [row for row in result if row.get("UserId") == params["userId"]]

    async def playback(self, user_id, session_id, command):
        session = next((row for row in await self.sessions(user_id) if row.get("Id") == session_id), None)
        if session is None or not session.get("SupportsRemoteControl"):
            raise ServiceError(self.service, "совместимая сессия пользователя отсутствует")
        await self.request("POST", f"/Sessions/{session_id}/Playing/{command}")
