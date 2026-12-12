import argparse
import asyncio
import logging
import os
import signal
from contextlib import AsyncExitStack, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx
from dotenv import load_dotenv

from .assistant import Assistant
from .clients.http import ServiceError
from .config import Settings, WyomingConfigError
from .db import Database
from .health import HEARTBEAT, keep_healthy
from .notifications import Notifications
from .operations import Operations
from .telegram import Telegram

log = logging.getLogger("mediabot")


def image_version():
    try:
        return Path(__file__).with_name("_build_version").read_text(encoding="utf-8").strip() or "dev"
    except FileNotFoundError:
        return "dev"


async def probe(ops, assistant, include_ai):
    data = {"services": await ops.status()}
    if ops.qb.last_login:
        data["qb_login"] = ops.qb.last_login
        try:
            data["qb_api"] = (await ops.qb.api("app/webapiVersion", raw=True)).text.strip()
        except ServiceError as exc:
            data["qb_api"] = str(exc)
    if ops.c.stt_host:
        data["whisper"] = data["services"]["Whisper"] == "доступен"
    if include_ai:
        try:
            data["ai_tools"] = await assistant.probe()
        except ServiceError as exc:
            data["ai_tools"] = str(exc)
    from json import dumps
    print(dumps(data, ensure_ascii=False, indent=2))


async def preflight_telegram(settings, ops, assistant, stack):
    if not (settings.telegram and settings.allowed):
        log.error("service_status service=Telegram state=not_configured reason=token_or_allowed_users_missing")
        return None
    try:
        telegram = Telegram(ops, assistant)
        stack.push_async_callback(telegram.bot.session.close)
        webhook = await telegram.bot.get_webhook_info(request_timeout=12)
        if webhook.url:
            log.error("service_status service=Telegram state=unavailable reason=active_webhook")
            return None
    except Exception as exc:
        log.error("service_status service=Telegram state=unavailable reason=%s", type(exc).__name__)
        return None
    log.info("service_status service=Telegram state=available")
    return telegram


async def run(settings, args):
    if not args.probe:
        log.info("mediabot_starting version=%s", image_version())
        HEARTBEAT.unlink(missing_ok=True)
    timeout = httpx.Timeout(18, connect=5, pool=5)
    limits = httpx.Limits(max_connections=18, max_keepalive_connections=12)
    async with AsyncExitStack() as stack:
        def http():
            return httpx.AsyncClient(timeout=timeout, limits=limits, follow_redirects=False, trust_env=False)

        client = await stack.enter_async_context(http())
        qb = await stack.enter_async_context(http())
        ai = await stack.enter_async_context(http())
        database = await stack.enter_async_context(Database(settings.data / "bot.sqlite3"))
        ops = Operations(client, qb, settings, database, ai_http=ai)
        assistant = Assistant(ops)
        if args.probe:
            await probe(ops, assistant, args.ai)
            return
        notifications = Notifications(ops, None, assistant.redact)
        tg, status_error = await asyncio.gather(preflight_telegram(settings, ops, assistant, stack),
                                                notifications.poll_status(), return_exceptions=True)
        if isinstance(status_error, Exception):
            log.warning("startup_service_checks_failed type=%s", type(status_error).__name__)
        if isinstance(tg, Exception):
            log.error("telegram_preflight_failed type=%s", type(tg).__name__)
            raise SystemExit(2)
        if tg is None:
            raise SystemExit(2)
        notifications.bot = tg.bot
        loop = asyncio.get_running_loop()
        stopping = asyncio.Event()
        loop.add_signal_handler(signal.SIGTERM, stopping.set)
        stop = asyncio.create_task(stopping.wait())
        telegram = asyncio.create_task(tg.start(), name="telegram")
        jobs = {telegram,
                asyncio.create_task(notifications.run(), name="notifications"),
                asyncio.create_task(keep_healthy(), name="healthcheck")}
        try:
            done, _ = await asyncio.wait(jobs | {stop}, return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                log.info("mediabot_stopping")
            else:
                for task in done:
                    error = None if task.cancelled() else task.exception()
                    log.error("background_exit task=%s type=%s", task.get_name(), type(error).__name__)
                raise SystemExit(1)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            for job in (jobs - {telegram}) | {stop}:
                job.cancel()
            HEARTBEAT.unlink(missing_ok=True)
            if not telegram.done():
                with suppress(RuntimeError, TimeoutError):
                    async with asyncio.timeout(5):
                        await tg.dp.stop_polling()
                telegram.cancel()
            await asyncio.gather(*jobs, stop, return_exceptions=True)


def configure_logging(settings, *, probe):
    handlers = [logging.StreamHandler()]
    file_error = None
    if not probe:
        log_dir = settings.data / "logs"
        try:
            log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            handlers.append(RotatingFileHandler(log_dir / "mediabot.log", encoding="utf-8",
                                                maxBytes=5 * 1024 * 1024, backupCount=3))
        except OSError as exc:
            file_error = type(exc).__name__
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", handlers=handlers)
    for name in ("httpx", "httpcore", "aiohttp", "aiogram", "aiosqlite"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    if file_error:
        log.warning("log_file_unavailable type=%s", file_error)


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
    except WyomingConfigError as exc:
        print(f"MediaBot {image_version()} · Некорректная конфигурация Wyoming. {exc}")
        raise SystemExit(2) from None
    except Exception as exc:
        print(f"MediaBot {image_version()} · Некорректная конфигурация ({type(exc).__name__})")
        raise SystemExit(2) from None
    configure_logging(settings, probe=args.probe)
    try:
        asyncio.run(run(settings, args))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log.error("process_exit type=%s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
