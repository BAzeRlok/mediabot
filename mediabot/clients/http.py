import asyncio
import logging

import httpx

from mediabot.config import Endpoint
from mediabot.metrics import stage

log = logging.getLogger(__name__)


class ServiceError(Exception):
    def __init__(self, service: str, reason: str, status: int | None = None):
        super().__init__(f"{service}: {reason}")
        self.service = service
        self.reason = reason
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
                with stage("http_" + method.lower(), self.service) as measured:
                    response = await self.http.request(
                        method, self.address(path), headers={**self.headers, **(headers or {})}, **kwargs
                    )
                    if measured is not None:
                        measured.outcome = str(response.status_code)
            except httpx.RequestError as exc:
                level = logging.WARNING if not retry or attempt == 2 else logging.DEBUG
                log.log(level, "http_connection_failed service=%s method=%s attempt=%s error=%s",
                        self.service, method, attempt + 1, type(exc).__name__)
                if not retry or attempt == 2:
                    raise ServiceError(self.service, "нет ответа вовремя или соединение прервано") from None
            else:
                status = response.status_code
                log.debug("http_response service=%s method=%s status=%s", self.service, method, status)
                if status < 200 or status >= 300:
                    if not retry or status not in {429, 500, 502, 503, 504} or attempt == 2:
                        log.warning("http_request_failed service=%s method=%s status=%s", self.service, method, status)
                        raise ServiceError(self.service, f"HTTP {status}", status)
                elif raw:
                    return response
                elif not response.content:
                    return None
                else:
                    try:
                        return response.json()
                    except (ValueError, UnicodeError):
                        log.warning("http_response_invalid service=%s method=%s", self.service, method)
                        raise ServiceError(self.service, "неожиданный формат ответа") from None
            await asyncio.sleep(0.35 * 2 ** attempt)
