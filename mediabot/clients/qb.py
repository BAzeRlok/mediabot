import asyncio
import re
import time
from urllib.parse import urlsplit

from mediabot.config import Endpoint

from .http import API, ServiceError


class QBittorrent(API):
    def __init__(self, http, settings):
        super().__init__(http, "qBittorrent", Endpoint(settings.qb_url))
        target = urlsplit(settings.qb_url)
        origin = f"{target.scheme}://{target.netloc}"
        self.headers = {"Origin": origin, "Referer": settings.qb_url + "/"}
        self.username, self.password = settings.qb_username, settings.qb_password
        self.generation = 0
        self.lock = asyncio.Lock()
        self.version = ""
        self.last_login = None
        self.blocked_until = 0.0

    async def login(self, generation):
        async with self.lock:
            if generation != self.generation:
                return
            if time.monotonic() < self.blocked_until:
                raise ServiceError(self.service, "повторная авторизация временно отложена")
            if not self.username or not self.password:
                raise ServiceError(self.service, "учётные данные не настроены")
            self.http.cookies.clear()
            try:
                response = await self.request("POST", "/api/v2/auth/login", raw=True,
                                              data={"username": self.username, "password": self.password})
                cookie_names = sorted(cookie.name for cookie in response.cookies.jar if cookie.value)
                if (response.status_code not in {200, 204} or not cookie_names or
                        (response.status_code == 200 and response.text.strip().lower().startswith("fails"))):
                    raise ServiceError(self.service, "сервер не подтвердил авторизацию", response.status_code)
            except ServiceError:
                self.blocked_until = time.monotonic() + 120
                raise
            self.last_login = {"http": response.status_code, "cookie_names": cookie_names}
            self.generation += 1

    async def api(self, route, *, method="GET", raw=False, **kwargs):
        if not self.generation:
            await self.login(0)
        generation = self.generation
        path = "/api/v2/" + route
        try:
            return await self.request(method, path, raw=raw, **kwargs)
        except ServiceError as exc:
            if exc.status not in {401, 403}:
                raise
        await self.login(generation)
        return await self.request(method, path, raw=raw, **kwargs)

    async def status(self):
        result = (await self.api("app/version", raw=True)).text.strip()
        if not re.fullmatch(r"v?\d+(?:\.\d+){1,3}(?:[-+._][\w.-]+)?", result):
            raise ServiceError(self.service, "неожиданный ответ на запрос версии")
        self.version = result
        return result

    async def list(self, **params):
        return await self.api("torrents/info", params=params)

    async def downloaded_bytes(self):
        rows = await self.list()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ServiceError(self.service, "неожиданный формат списка раздач")
        total = 0
        for row in rows:
            if row.get("state") in {"missingFiles", "metaDL", "forcedMetaDL"}:
                continue
            completed = row.get("completed")
            if type(completed) is int and completed >= 0:
                total += completed
                continue
            size, left = row.get("size"), row.get("amount_left")
            if type(size) is not int or type(left) is not int or not 0 <= left <= size:
                raise ServiceError(self.service, "размер загруженных данных недоступен")
            total += size - left
        return total

    async def transfer(self):
        return await self.api("transfer/info")

    async def rename(self, hash_, name):
        await self.api("torrents/rename", method="POST", raw=True, data={"hash": hash_, "name": name})

    async def act(self, action, hash_, **params):
        fixed = {
            "force": "setForceStart", "recheck": "recheck", "delete": "delete",
            "download_limit": "setDownloadLimit", "upload_limit": "setUploadLimit",
            "priority_up": "increasePrio", "priority_down": "decreasePrio",
            "category": "setCategory", "tag": "addTags",
        }
        if action in {"pause", "resume"}:
            version = self.version or await self.status()
            modern = int(version.lstrip("v").split(".")[0]) >= 5
            route = {"pause": "stop", "resume": "start"}[action] if modern else action
        else:
            route = fixed[action]
        await self.api("torrents/" + route, method="POST", raw=True, data={"hashes": hash_, **params})

    async def categories(self):
        data = await self.api("torrents/categories")
        if not isinstance(data, dict):
            raise ServiceError(self.service, "неожиданный формат списка категорий")
        return tuple(sorted((name for name in data if name.strip()), key=str.casefold))

    async def add(self, *, magnet=None, data=None, category=None):
        fields = {"category": category} if category is not None else {}
        if data is not None:
            kwargs = {"files": {"torrents": ("upload.torrent", data, "application/x-bittorrent")}}
        else:
            kwargs = {}
            fields["urls"] = magnet
        answer = await self.api("torrents/add", method="POST", raw=True, data=fields, **kwargs)
        if answer.text.strip().casefold().startswith("fail"):
            raise ServiceError(self.service, "добавление отклонено")
