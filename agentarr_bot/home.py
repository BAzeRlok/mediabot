import asyncio
import secrets
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from . import models as m
from .clients.http import ServiceError
from .operations import Actor
from .security import RateLimit
from .telegram_ui import render


class Question(m.Model):
    text: Annotated[str, Field(min_length=1, max_length=1500)]


def create_app(ops, assistant, live):
    app = FastAPI(title="MediaBot", docs_url=None, redoc_url=None, openapi_url=None)
    actor = Actor(f"ha:{ops.c.ha_user}", ops.c.ha_user)
    rate = RateLimit()

    async def authorize(authorization: str = Header(default="")):
        token = ops.c.ha_token
        if not token or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "Требуется токен Home Assistant")
        if not rate.allow("ha", 30, 60):
            raise HTTPException(429, "Лимит запросов исчерпан")

    protected = [Depends(authorize)]

    @app.exception_handler(ServiceError)
    async def upstream_error(request: Request, error: ServiceError):
        return JSONResponse(status_code=502, content={"detail": str(error)})

    @app.middleware("http")
    async def limits(request, call_next):
        if request.method == "POST":
            length = request.headers.get("content-length", "")
            if not length.isascii() or not length.isdecimal():
                return JSONResponse(status_code=411, content={"detail": "Требуется Content-Length"})
            if int(length) > 8192:
                return JSONResponse(status_code=413, content={"detail": "Запрос слишком большой"})
        try:
            return await call_next(request)
        except TimeoutError:
            return JSONResponse(status_code=504, content={"detail": "Сервис отвечает слишком долго"})

    @app.get("/health")
    async def health():
        await ops.db.rows("SELECT 1")
        if not live["ready"]:
            return JSONResponse(status_code=503, content={"status": "starting"})
        return {"status": "ok", "telegram": live["telegram"]}

    @app.get("/v1/status", dependencies=protected)
    async def status():
        return {"services": await ops.status()}

    @app.get("/v1/downloads", dependencies=protected)
    async def downloads():
        rows, speed = await asyncio.gather(ops.qb.list(), ops.downloads(actor, m.Downloads(view="speed")))
        return {"active": sum(row.get("progress", 1) < 1 and row.get("state") not in
                              {"error", "missingFiles", "pausedDL", "stoppedDL"} for row in rows),
                "total": len(rows), "download_bytes_per_second": speed.get("dl_info_speed"),
                "upload_bytes_per_second": speed.get("up_info_speed")}

    @app.get("/v1/disk", dependencies=protected)
    async def disk():
        return {"disks": await ops.server(actor, m.Server(view="disk"))}

    @app.get("/v1/recent", dependencies=protected)
    async def recent(days: Annotated[int, Field(ge=1, le=31)] = 7):
        result = await ops.library(actor, m.Library(mode="recent", kind="Movie", days=days))
        return {"items": result, "text": "\n".join(row["Name"] for row in result) or "За этот период фильмов нет."}

    @app.get("/v1/calendar", dependencies=protected)
    async def calendar(offset: Annotated[int, Field(ge=0, le=60)] = 0, days: Annotated[int, Field(ge=1, le=31)] = 7):
        data = await ops.calendar(actor, m.Calendar(kind="series", offset=offset, days=days))
        episodes = data.get("series")
        if isinstance(episodes, dict):
            raise ServiceError("Sonarr", "календарь недоступен")
        return {"items": episodes, "text": "\n".join(
            f"{row.get('сериал', 'Сериал')} · {row.get('title', 'серия')}" for row in episodes[:8]
        ) or "Серий в календаре на эти даты нет."}

    @app.get("/v1/search", dependencies=protected)
    async def search(q: Annotated[str, Field(min_length=1, max_length=220)]):
        result = await ops.library(actor, m.Library(query=q, kind="Movie"))
        return {"items": result, "text": "\n".join(row["Name"] for row in result[:8]) or "Фильмы не найдены."}

    @app.get("/v1/recommend", dependencies=protected)
    async def recommend():
        result = await ops.library(actor, m.Library(mode="recommend", kind="Movie"))
        return {"items": result, "text": "\n".join(row["Name"] for row in result) or "Рекомендации пока недоступны."}

    @app.post("/v1/ask", dependencies=protected)
    async def ask(question: Question):
        if not rate.allow("ha-ai", 5, 90):
            raise HTTPException(429, "Лимит запросов к AI исчерпан")
        result = await assistant.ask(actor, question.text)
        return {"text": result.text}

    @app.get("/v1/summary", dependencies=protected)
    async def summary():
        disk_data, torrent_data = await asyncio.gather(disk(), downloads())
        lines = [f"Активных загрузок {torrent_data['active']}."]
        lines.extend(f"{row['раздел']}: свободно {row['свободно_ГиБ']} ГиБ." for row in disk_data["disks"])
        return dict(text=" ".join(lines), downloads=torrent_data, disk=disk_data["disks"])

    return app
