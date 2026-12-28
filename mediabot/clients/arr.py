import time
from datetime import date, datetime
from urllib.parse import urlsplit

import httpx

from .http import API, ServiceError


def records(data):
    return data.get("records", []) if isinstance(data, dict) else (data or [])


def poster_url(item):
    return item.get("remotePoster") or next((image.get("remoteUrl", "") or "" for image in item.get("images") or []
                                            if image.get("coverType") == "poster"), "")


class Arr(API):
    def __init__(self, http, kind, endpoint):
        super().__init__(http, kind, endpoint)
        self.kind = kind
        self.entity = "movie" if kind == "Radarr" else "series"
        self.external = "tmdbId" if self.entity == "movie" else "tvdbId"
        self.cache = {}
        self.posters = {}

    async def get(self, route, **params):
        return await self.request("GET", "/api/v3/" + route, params=params)

    async def write(self, method, route, **kwargs):
        return await self.request(method, "/api/v3/" + route, **kwargs)

    async def lookup(self, term, *, refresh=False):
        key = term.casefold()
        cached = self.cache.get(key)
        if not refresh and cached and cached[0] > time.monotonic():
            return cached[1]
        result = await self.get(self.entity + "/lookup", term=term)
        if len(self.cache) >= 128:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (time.monotonic() + 300, result)
        return result

    async def poster(self, item):
        return await self.poster_image(poster_url(item))

    async def poster_image(self, remote):
        try:
            parsed = urlsplit(remote)
        except ValueError:
            raise ServiceError(self.kind, "для этой позиции нет доступного постера") from None
        if (parsed.scheme != "https" or parsed.netloc not in {"image.tmdb.org", "artworks.thetvdb.com"}
                or parsed.query or parsed.fragment or not parsed.path.startswith("/") or len(remote) > 400):
            raise ServiceError(self.kind, "для этой позиции нет доступного постера")
        if parsed.netloc == "image.tmdb.org" and parsed.path.startswith("/t/p/original/"):
            path = parsed.path.replace("/t/p/original/", "/t/p/w500/", 1)
            remote = parsed._replace(path=path).geturl()
        cached = self.posters.get(remote)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            async with self.http.stream("GET", remote, headers={"Accept": "image/*"}) as response:
                if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/"):
                    raise ServiceError(self.kind, "постер недоступен")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 900_000:
                        raise ServiceError(self.kind, "постер превышает допустимый размер")
        except httpx.RequestError:
            raise ServiceError(self.kind, "постер недоступен") from None
        if len(self.posters) >= 24:
            self.posters.pop(next(iter(self.posters)))
        self.posters[remote] = (time.monotonic() + 1800, bytes(data))
        return self.posters[remote][1]

    async def item(self, item_id):
        return await self.get(f"{self.entity}/{item_id}")

    async def collection(self):
        return await self.get(self.entity)

    async def profiles(self):
        return await self.get("qualityprofile")

    async def roots(self):
        return await self.get("rootfolder")

    async def disk_space(self):
        return await self.get("diskspace")

    async def queue(self, page=1, *, page_size=25, include_unknown=False):
        params = dict(page=page, pageSize=page_size, sortKey="timeleft", sortDirection="ascending")
        if self.entity == "movie":
            params["includeMovie"] = "true"
            if include_unknown:
                params["includeUnknownMovieItems"] = "true"
        else:
            params.update(includeSeries="true", includeEpisode="true")
            if include_unknown:
                params["includeUnknownSeriesItems"] = "true"
        return await self.get("queue", **params)

    async def history(self, page=1, *, page_size=25, **params):
        return await self.get("history", page=page, pageSize=page_size, sortKey="date", sortDirection="descending", **params)

    async def missing(self, page=1, cutoff=False):
        return await self.get("wanted/cutoff" if cutoff else "wanted/missing", page=page, pageSize=25,
                              sortKey="id", sortDirection="descending")

    async def calendar(self, start: date | datetime, end: date | datetime):
        return await self.get("calendar", start=start.isoformat(), end=end.isoformat(), unmonitored="true",
                              **({"includeSeries": "true"} if self.entity == "series" else {}))

    async def releases(self, target):
        param = "movieId" if self.entity == "movie" else "episodeId"
        return await self.get("release", **{param: target})

    async def acquisition_releases(self, target, season):
        if self.entity == "movie":
            return await self.releases(target)
        return await self.request("GET", "/api/v3/release", params={"seriesId": target, "seasonNumber": season},
                                  retry=False, timeout=httpx.Timeout(15, connect=5, pool=5))

    async def command(self, name, **fields):
        result = await self.write("POST", "command", json={"name": name, **fields})
        return {"id": (result or {}).get("id"), "status": (result or {}).get("status")}

    async def add(self, external_id, profile_id, root_id, monitored=True, season=None, series_type=None):
        prefix = "tmdb" if self.entity == "movie" else "tvdb"
        candidates = await self.lookup(f"{prefix}:{external_id}")
        row = next((item for item in candidates if item.get(self.external) == external_id), None)
        if not row:
            raise ServiceError(self.kind, "указанный каталоговый ID не найден")
        existing = await self.collection()
        if any(item.get(self.external) == external_id for item in existing):
            raise ServiceError(self.kind, "позиция уже добавлена")
        profile = next((item for item in await self.profiles() if item["id"] == profile_id), None)
        root = next((item for item in await self.roots() if item["id"] == root_id), None)
        if not profile or not root:
            raise ServiceError(self.kind, "профиль или корневой каталог отсутствует")
        fields = {k: row[k] for k in ("title", "year", "images", "titleSlug", self.external) if k in row}
        fields.update(qualityProfileId=profile_id, rootFolderPath=root["path"], monitored=monitored)
        if self.entity == "movie":
            fields.update(minimumAvailability="released", addOptions={"searchForMovie": False})
        else:
            seasons = row.get("seasons", [])
            if season is not None and not any(s.get("seasonNumber") == season for s in seasons):
                raise ServiceError(self.kind, "указанный сезон отсутствует")
            fields.update(seasonFolder=True, seriesType=series_type or row.get("seriesType", "standard"),
                          seasons=[{**s, "monitored": monitored and
                                    (s["seasonNumber"] == season if season is not None else s["seasonNumber"] > 0)}
                                   for s in seasons],
                          addOptions={"monitor": "none", "searchForMissingEpisodes": False,
                                      "searchForCutoffUnmetEpisodes": False})
            # Sonarr's monitor option is applied during creation. "skip" preserves the supplied seasons.
            fields["addOptions"]["monitor"] = "skip"
        return await self.write("POST", self.entity, json=fields)

    async def update_item(self, item_id, monitored=None, profile=None, season=None, *, all_seasons=False):
        item = await self.item(item_id)
        if profile is not None:
            if not any(row["id"] == profile for row in await self.profiles()):
                raise ServiceError(self.kind, "профиль качества отсутствует")
            item["qualityProfileId"] = profile
        if monitored is not None:
            if season is None:
                item["monitored"] = monitored
                if all_seasons:
                    for target in item.get("seasons", []):
                        if target["seasonNumber"] > 0:
                            target["monitored"] = monitored
            else:
                target = next((row for row in item.get("seasons", []) if row["seasonNumber"] == season), None)
                if target is None:
                    raise ServiceError(self.kind, "сезон отсутствует")
                target["monitored"] = monitored
                if monitored:
                    item["monitored"] = True
        return await self.write("PUT", f"{self.entity}/{item_id}", json=item)

    async def delete(self, target, files):
        await self.write("DELETE", f"{self.entity}/{target}",
                         params={"deleteFiles": str(files).lower(), "addImportExclusion": "false"})
