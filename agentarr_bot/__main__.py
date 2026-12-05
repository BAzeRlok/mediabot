import argparse
import asyncio
import logging
import os
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import uvicorn
from dotenv import load_dotenv

from .assistant import Assistant
from .clients.http import ServiceError
from .config import Settings
from .db import Database
from .home import create_app
from .notifications import Notifications
from .operations import Operations
from .telegram import Telegram
from .voice import describe

log = logging.getLogger("agentarr_bot")


async def probe(ops, assistant, include_ai):
    data = {"services": await ops.status()}
    if ops.qb.last_login:
        data["qb_login"] = ops.qb.last_login
        try:
            data["qb_api"] = (await ops.qb.api("app/webapiVersion", raw=True)).text.strip()
        except ServiceError as exc:
            data["qb_api"] = str(exc)
    if ops.c.stt_host:
        try:
            data["whisper"] = await describe(ops.c.stt_host, ops.c.stt_port)
        except (OSError, EOFError, ValueError):
            data["whisper"] = False
    if include_ai:
        try:
            data["ai_tools"] = await assistant.probe()
        except ServiceError as exc:
            data["ai_tools"] = str(exc)
    from json import dumps
    print(dumps(data, ensure_ascii=False, indent=2))


async def run(settings, args):
    timeout = httpx.Timeout(18, connect=5, pool=5)
    limits = httpx.Limits(max_connections=18, max_keepalive_connections=12)
    async with AsyncExitStack() as stack:
        def http():
            return httpx.AsyncClient(timeout=timeout, limits=limits, follow_redirects=False, trust_env=False)

        client = await stack.enter_async_context(http())
        qb = await stack.enter_async_context(http())
        ai = await stack.enter_async_context(http())
        database = await stack.enter_async_context(Database(settings.data / "bot.sqlite3"))
        ops = Operations(client, qb, settings, database)
        assistant = Assistant(ops, ai)
        if args.probe:
            await probe(ops, assistant, args.ai)
            return
        live = {"ready": True, "telegram": "disabled"}
        tg = None
        jobs = []
        if settings.telegram and settings.allowed:
            tg = Telegram(ops, assistant)
            stack.push_async_callback(tg.bot.session.close)
            try:
                webhook = await tg.bot.get_webhook_info(request_timeout=12)
                if webhook.url:
                    raise RuntimeError("active webhook")
            except Exception as exc:
                log.error("telegram_preflight_failed type=%s", type(exc).__name__)
                raise SystemExit(2) from None
            live["telegram"] = "polling"
            jobs = [asyncio.create_task(tg.start()),
                    asyncio.create_task(Notifications(ops, tg.bot, assistant.redact).run())]
        elif settings.telegram or settings.allowed:
            log.warning("Telegram requires both token and allowed user IDs")
        else:
            log.info("Telegram disabled; local API available")
        service = uvicorn.Server(uvicorn.Config(create_app(ops, assistant, live), host="0.0.0.0",
                                               port=8077, access_log=False, log_level="warning"))
        server = asyncio.create_task(service.serve())
        try:
            done, _ = await asyncio.wait([server, *jobs], return_when=asyncio.FIRST_COMPLETED)
            if server not in done:
                live["ready"] = False
                service.should_exit = True
                await server
                for task in done:
                    result = task.exception()
                    if result:
                        log.error("background_exit type=%s", type(result).__name__)
                raise SystemExit(1)
            await server
        finally:
            live["ready"] = False
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true", help="Проверить интеграции запросами чтения")
    parser.add_argument("--ai", action="store_true", help="Выполнить один запрос Function Calling к AI")
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.env_file:
        load_dotenv(args.env_file, interpolate=False)
    os.umask(0o077)
    try:
        settings = Settings.load()
    except Exception as exc:
        print(f"Некорректная конфигурация ({type(exc).__name__})")
        raise SystemExit(2) from None
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "aiohttp", "aiogram", "aiosqlite"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    try:
        asyncio.run(run(settings, args))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log.error("process_exit type=%s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
