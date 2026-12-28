import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)

from . import models as m
from .clients.arr import records
from .clients.http import ServiceError
from .operations import Actor, torrent_step
from .tracking import update_tracking

log = logging.getLogger(__name__)

CATEGORIES = ("downloads", "imports", "episodes", "library", "disk", "services", "indexers", "ai", "summary")
LABELS = dict(zip(CATEGORIES, ("Загрузки", "Импорт", "Новые серии", "Jellyfin", "Диски", "Сервисы",
                               "Индексаторы", "AI", "Сводки")))
SNAPSHOTS = {"downloads": ("torrents",), "imports": ("import:movie", "import:series"),
             "episodes": ("aired", "jelly:Episode"), "library": ("jelly:Movie",),
             "disk": ("disk:v3",), "services": ("status",), "indexers": ("indexers",)}


def quiet(prefs, hour):
    start, end = prefs.get("quiet_from", 23), prefs.get("quiet_to", 8)
    if start == end:
        return False
    return start <= hour < end if start < end else hour >= start or hour < end


class Notifications:
    def __init__(self, ops, bot, redact):
        self.ops, self.bot, self.db, self.c, self.redact = ops, bot, ops.db, ops.c, redact
        self.service_status = {}
        self.subscribed = None
        self.delivery_lock = asyncio.Lock()
        self.delivery_paused_until = 0.0

    async def users(self, category):
        for uid in self.c.allowed:
            key = f"tg:{uid}"
            prefs = await self.db.preferences(key)
            if category in prefs.get("notifications", []):
                yield key

    async def changes(self, kind, current, tag, transform):
        old = await self.db.snapshot(kind)
        events = []
        if old is not None:
            async for actor in self.users(tag):
                for key, value in current.items():
                    if old.get(key) != value:
                        message = transform(key, value, old.get(key))
                        if message:
                            events.append((actor, tag, self.redact.text(message)[:800]))
        await self.db.record_events(kind, current, events)

    async def poll_torrents(self):
        if not (self.c.qb_url and self.c.qb_password):
            return
        torrents = await self.ops.qb.list()
        current = {row["hash"]: [torrent_step(row), row["name"][:220]] for row in torrents}
        steps = {"загружается": "Загрузка началась", "завершена": "Загрузка завершена",
                 "остановлена": "Загрузка остановилась", "ошибка": "Ошибка загрузки"}
        await self.changes("torrents", current, "downloads", lambda _, now, old:
                           f"{steps[now[0]]} · {now[1]}" if (old and old[0] != now[0]) or
                           (not old and now[0] != "завершена") else None)

    async def poll_status(self):
        status = await self.ops.status()
        current = {name: not value.startswith(name + ":") for name, value in status.items() if value != "не настроен"}
        for name, value in status.items():
            state = "not_configured" if name not in current else "available" if current[name] else "unavailable"
            if self.service_status.get(name) == value:
                log.debug("service_status service=%s state=%s", name, state)
            elif state == "unavailable":
                log.warning("service_status service=%s state=%s reason=%s",
                            name, state, self.redact.text(value.partition(": ")[2]))
            else:
                log.info("service_status service=%s state=%s detail=%s", name, state, self.redact.text(value))
        self.service_status = status
        await self.changes("status", current, "services", lambda name, state, old:
                           f"{name} снова доступен" if state and old is False else
                           f"{name} недоступен" if not state else None)

    async def poll_imports(self, kind):
        service = self.ops.arr[kind]
        if not service.endpoint.url:
            return
        rows = records(await service.history(1, eventType=3))
        new = {str(row["id"]): row.get("sourceTitle", "Релиз")[:220] for row in rows
               if row.get("eventType") in {"downloadFolderImported", 3}}
        old = await self.db.snapshot("import:" + kind)
        merged = dict(list((new | {k: v for k, v in (old or {}).items() if k not in new}).items())[:250])
        await self.changes("import:" + kind, merged, "imports",
                           lambda _, title, previous: f"{service.kind} импортировал · {title}" if previous is None else None)

    async def poll_jelly(self, kind, tag, label):
        if not self.c.jellyfin.url:
            return
        result = await self.ops.jelly.items(0, "recent", kind)
        fresh = {row["Id"]: (row.get("SeriesName", "") + " · " if row.get("SeriesName") else "") + row["Name"]
                 for row in result}
        old = await self.db.snapshot("jelly:" + kind)
        merged = dict(list((fresh | {k: v for k, v in (old or {}).items() if k not in fresh}).items())[:250])
        await self.changes("jelly:" + kind, merged, tag,
                           lambda _, title, previous: f"{label} · {title}" if previous is None else None)

    async def poll_air(self):
        if not self.c.sonarr.url:
            return
        now = datetime.now(ZoneInfo(self.c.timezone))
        rows = await self.ops.arr["series"].calendar(now.date() - timedelta(days=1), now.date())
        current = {}
        for row in rows:
            if row.get("airDateUtc") and datetime.fromisoformat(row["airDateUtc"]) <= now:
                current[str(row["id"])] = f"{(row.get('series') or {}).get('title', 'Сериал')} · {row.get('title', '')}"
        await self.changes("aired", current, "episodes",
                           lambda _, value, old: f"Вышла серия · {value}" if old is None else None)

    async def poll_disk(self):
        report = await self.ops.catalog_disks(with_sizes=False)
        key = "disk:v3"
        previous = await self.db.snapshot(key)
        current = dict(previous or {})
        alerts = []
        for disk in report["disks"]:
            mounts = disk["mounts"]
            low = disk["free_bytes"] < self.c.low_disk_gib * 1024**3
            if previous is not None and low and not any(previous.get(mount) for mount in mounts):
                alerts.append(f"Мало места · {disk['label']}, ниже {self.c.low_disk_gib} ГиБ")
            for mount in mounts:
                current.pop(mount, None)
                current[mount] = low
        if current == previous:
            return
        events = []
        if alerts:
            async for actor in self.users("disk"):
                events.extend((actor, "disk", self.redact.text(message)[:800]) for message in alerts)
        await self.db.record_events(key, dict(list(current.items())[-256:]), events)

    async def poll_indexers(self):
        if not self.c.prowlarr.url:
            return
        rows = await self.ops.prowlarr.get("health")
        current = {str(row.get("source")) + ":" + str(i): str(row.get("message", ""))[:180]
                   for i, row in enumerate(rows) if "index" in str(row.get("source", "")).casefold()}
        await self.changes("indexers", current, "indexers", lambda _, value, old: f"Prowlarr · {value}")

    async def digests(self, now, preferences):
        active = None
        for uid, prefs in preferences.items():
            actor = f"tg:{uid}"
            if "summary" not in prefs.get("notifications", []):
                continue
            if now.weekday() == 0 and prefs.get("weekly_hour", -1) == now.hour:
                periods = [(now.date().isoformat() + ":week", 7)]
            elif prefs.get("daily_hour", -1) == now.hour:
                periods = [(now.date().isoformat() + ":day", 1)]
            else:
                continue
            for key, days in periods:
                if await self.db.rows("SELECT 1 FROM digests WHERE actor=? AND period=?", (actor, key)):
                    continue
                calendar = await self.ops.calendar(Actor(actor, uid), m.Calendar(days=days))
                rows = [r for result in calendar.values() if isinstance(result, list) for r in result]
                if active is None:
                    torrents = await self.db.snapshot("torrents")
                    if torrents is None and self.c.qb_url and self.c.qb_password:
                        try:
                            torrents = {row["hash"]: (torrent_step(row),) for row in await self.ops.qb.list()}
                        except ServiceError:
                            pass
                    active = sum(row[0] == "загружается" for row in torrents.values()) if torrents is not None else "нет данных"
                titles = "\n".join(f"• {row.get('сериал') or row.get('title', '—')}" for row in rows[:8])
                text = f"Сводка на {days} дн.\nАктивных загрузок {active}.\nБлижайшие релизы\n{titles or 'Нет данных'}"
                await self.db.digest(actor, key, self.redact.text(text))

    async def deliver(self, hour):
        async with self.delivery_lock:
            if time.monotonic() < self.delivery_paused_until:
                return
            rows = await self.db.pending_events(int(time.time()))
            per_user, preferences = {}, {}
            for row in rows:
                actor, category, event_id = row["actor"], row["category"], row["id"]
                uid = int(actor.removeprefix("tg:"))
                if actor not in preferences:
                    preferences[actor] = await self.db.preferences(actor)
                prefs = preferences[actor]
                if uid not in self.c.allowed or category not in prefs.get("notifications", []):
                    await self.db.finish_event(event_id)
                    continue
                if quiet(prefs, hour) or per_user.get(uid, 0) >= 5:
                    continue
                try:
                    await self.bot.send_message(uid, row["message"])
                except TelegramRetryAfter as exc:
                    delay = max(1, exc.retry_after)
                    self.delivery_paused_until = time.monotonic() + delay
                    await self.db.defer_event(event_id, int(time.time()) + delay)
                    return
                except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError) as exc:
                    await self.db.defer_event(event_id, int(time.time()) + 60)
                    log.info("notification_retry type=%s", type(exc).__name__)
                    return
                except (TelegramBadRequest, TelegramForbiddenError) as exc:
                    await self.db.finish_event(event_id)
                    log.info("notification_undeliverable type=%s", type(exc).__name__)
                else:
                    await self.db.finish_event(event_id)
                    per_user[uid] = per_user.get(uid, 0) + 1
                    await asyncio.sleep(0.35)

    async def poll_cycle(self, cycle, now):
        users = tuple(self.c.allowed)
        values = await asyncio.gather(*(self.db.preferences(f"tg:{uid}") for uid in users))
        preferences = dict(zip(users, values, strict=True))
        subscribed = {tag for prefs in values for tag in prefs.get("notifications", [])}
        previous = self.subscribed
        stopped = (set(SNAPSHOTS) if previous is None else previous) - subscribed
        if stale := [name for tag in stopped for name in SNAPSHOTS.get(tag, ())]:
            await self.db.clear_snapshots(stale)
        self.subscribed = subscribed
        jobs = [update_tracking(self.ops, self.bot, self.redact), self.ops.guided_jobs.poll(self.bot, self.redact)]
        if "downloads" in subscribed:
            jobs.append(self.poll_torrents())
        due = subscribed if cycle % 4 == 0 else subscribed - (previous or set())
        if "services" in due and (cycle or not self.service_status):
            jobs.append(self.poll_status())
        if "disk" in due:
            jobs.append(self.poll_disk())
        if "indexers" in due:
            jobs.append(self.poll_indexers())
        if "episodes" in due:
            jobs.extend((self.poll_air(), self.poll_jelly("Episode", "episodes", "В Jellyfin появилась серия")))
        if "imports" in due:
            jobs.extend(self.poll_imports(kind) for kind in ("movie", "series"))
        if "library" in due:
            jobs.append(self.poll_jelly("Movie", "library", "В Jellyfin появился фильм"))
        for result in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(result, Exception) and not isinstance(result, ServiceError):
                log.info("notification_poll_failed type=%s", type(result).__name__)
        if "summary" in subscribed:
            await self.digests(now, preferences)
        await self.deliver(now.hour)
        if cycle % 10 == 0:
            await self.db.cleanup()

    async def run(self):
        cycle = 0
        while True:
            try:
                await self.poll_cycle(cycle, datetime.now(ZoneInfo(self.c.timezone)))
            except Exception as exc:
                log.info("scheduler_failed type=%s", type(exc).__name__)
            cycle += 1
            await asyncio.sleep(self.c.poll_seconds)
