import asyncio

import httpx

from agentarr_bot.config import Endpoint


class ServiceError(Exception):
    def __init__(self, service: str, reason: str, status: int | None = None):
        super().__init__(f"{service}: {reason}")
        self.status = status


class API:
    def __init__(self, http: httpx.AsyncClient, service: str, endpoint: Endpoint, header: str = "X-Api-Key"):
        self.http, self.service, self.endpoint = http, service, endpoint
        self.headers = {header: endpoint.key} if endpoint.key else {}

    def address(self, path: str) -> str:
        if not self.endpoint.url:
            raise ServiceError(self.service, "адрес не настроен")
        if not path.startswith("/") or path.startswith("//") or ".." in path.split("/"):
            raise ValueError("Недопустимый маршрут API")
        return self.endpoint.url + path

    async def request(self, method: str, path: str, *, raw=False, retry=None, headers=None, **kwargs):
        retry = method == "GET" if retry is None else retry
        for attempt in range(3 if retry else 1):
            try:
                response = await self.http.request(
                    method, self.address(path), headers={**self.headers, **(headers or {})}, **kwargs
                )
            except httpx.RequestError:
                if not retry or attempt == 2:
                    raise ServiceError(self.service, "нет ответа вовремя или соединение прервано") from None
            else:
                status = response.status_code
                if status < 200 or status >= 300:
                    if not retry or status not in {429, 500, 502, 503, 504} or attempt == 2:
                        raise ServiceError(self.service, f"HTTP {status}", status)
                elif raw:
                    return response
                elif not response.content:
                    return None
                else:
                    try:
                        return response.json()
                    except (ValueError, UnicodeError):
                        raise ServiceError(self.service, "неожиданный формат ответа") from None
            await asyncio.sleep(0.35 * 2 ** attempt)
