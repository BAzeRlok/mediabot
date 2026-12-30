import asyncio
import json
import logging
import time
from collections import Counter
from datetime import datetime

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from pydantic import TypeAdapter

from .acquisition import ALREADY_DOWNLOADED, ALREADY_QUEUED, SubmissionUncertain
from .clients.arr import records
from .clients.http import ServiceError
from .clients.prowlarr import LEGACY_IMPORT_CATEGORY
from .models import AcquisitionStep, MonitoringPlan

log = logging.getLogger(__name__)
FINISHED = {"already", "failed", "imported", "monitoring", "queued"}
WAITING = "Ожидает отправки."
UNCERTAIN = "Отправка прервалась. Проверяю очередь. Для новой попытки потребуется подтверждение."
PLAN_ADAPTER = TypeAdapter(AcquisitionStep)


def names(plan):
    return {value.casefold() for value in (plan.release_title, plan.queue_title) if value}


def row_id(row):
    return (row.get("downloadId") or row.get("hash") or "").casefold()


def plan_steps(rows):
    return [(step, PLAN_ADAPTER.validate_json(step["plan"])) for step in rows]


def step_label(plan):
    season = f"Сезон {plan.season}" if plan.season is not None else ""
    return " · ".join(filter(None, (plan.media_title, season))) or "Загрузка"


def list_status(steps):
    states = Counter(step["state"] for step, _ in steps)
    imported = states["already"] + states["imported"]
    queued = states["submitted"] + states["queued"]
    lines = [f"Загрузка списка · в очереди {queued} · скачано {imported} · ошибок {states['failed']}"]
    if states["monitoring"]:
        lines.append(f"Поставлено на мониторинг · {states['monitoring']}")
    if waiting := states["pending"] + states["sending"] + states["uncertain"]:
        lines.append(f"Ожидают отправки или проверки · {waiting}")
    length = sum(map(len, lines)) + len(lines)
    for index, (step, plan) in enumerate(steps):
        line = f"{step_label(plan)} · {step['note'] or WAITING}"
        length += len(line) + 1
        if length > 3600:
            lines.append(f"Ещё {len(steps) - index} позиций. Очередь доступна в /downloads.")
            break
        lines.append(line)
    return "\n".join(lines)


def started_by(row, step):
    observed = row.get("date")
    if not isinstance(observed, str) or not step["started"]:
        return False
    try:
        return datetime.fromisoformat(observed.replace("Z", "+00:00")).timestamp() >= step["started"]
    except ValueError:
        return False


def related_rows(plan, step, rows, *, history=False):
    expected = step["download_id"] or plan.info_hash
    title_names = names(plan)
    for row in rows:
        if history and not started_by(row, step):
            continue
        media_id = row.get("seriesId" if plan.kind == "series" else "movieId")
        if media_id and plan.item_id and media_id != plan.item_id:
            continue
        season = row.get("seasonNumber")
        if plan.season is not None and season and season != plan.season:
            continue
        if expected and row_id(row):
            if row_id(row) == expected.casefold():
                yield row
        elif (row.get("sourceTitle" if history else "title") or "").casefold() in title_names:
            yield row


def torrent_for(plan, step, torrents):
    expected = step["download_id"] or plan.info_hash
    if expected:
        return next((row for row in torrents if row_id(row) == expected.casefold()), None)
    titles = names(plan)
    category = (plan.import_category or LEGACY_IMPORT_CATEGORY[plan.kind]) if plan.prowlarr_query else None
    matches = [row for row in torrents if (row.get("name") or "").casefold() in titles and row_id(row)
               and (category is None or row.get("category") == category)]
    return matches[0] if len(matches) == 1 else None


def queue_message(row):
    state = row.get("trackedDownloadState")
    if row.get("trackedDownloadStatus") in {"warning", "error"} or state == "importBlocked":
        details = [reason for item in row.get("statusMessages") or [] for reason in item.get("messages") or []
                   if isinstance(reason, str)]
        if not details and row.get("errorMessage"):
            details = [row["errorMessage"]]
        return "Проблема импорта" + (" · " + " · ".join(dict.fromkeys(details))[:220] if details else ".")
    if state == "importing":
        return "Импортируется."
    elif state == "importPending" or row.get("status") == "completed":
        return "Загрузка готова. Ожидается импорт."
    total, remaining = row.get("size"), row.get("sizeleft")
    if isinstance(total, (int, float)) and total > 0 and isinstance(remaining, (int, float)) and 0 <= remaining < total:
        return f"Загрузка · {min(99, int((total - remaining) * 100 / total))}%."
    return "Позиция в очереди загрузки."


class GuidedJobs:
    def __init__(self, ops):
        self.ops = ops
        self.lock = asyncio.Lock()

    @property
    def db(self):
        return self.ops.db

    async def submit(self, token, *, media_list=False):
        async with self.lock:
            return await self.send_pending(token, media_list=media_list)

    async def send_pending(self, token, *, recovery=None, media_list=False):
        steps = plan_steps(await self.db.acquisition_steps(token))
        pending = [(step, plan) for step, plan in steps if step["state"] == "pending"]
        if (media_list or len(steps) > 1) and pending:
            try:
                if media_list:
                    await self.ops.acquisition.validate_media_list([plan for _, plan in pending])
                else:
                    await self.ops.acquisition.validate_batch([plan for _, plan in steps], sum(plan.size for _, plan in pending))
            except ServiceError as exc:
                for step, _ in pending:
                    await self.db.update_acquisition_step(step, "failed", str(exc))
                if recovery is None:
                    raise
                pending = []
        for step, plan in pending:
            monitoring = isinstance(plan, MonitoringPlan)
            if recovery is not None and not monitoring:
                queues, _, torrents = recovery
                queue = queues.get(plan.kind)
                if queue is None:
                    continue
                match = next(related_rows(plan, step, queue), None) or torrent_for(plan, step, torrents)
                if match:
                    await self.db.update_acquisition_step(step, "submitted", "Уже в очереди загрузки.",
                                                          download_id=row_id(match) or None, started=int(time.time()))
                    continue
            await self.db.update_acquisition_step(step, "sending", started=int(time.time()))
            try:
                if monitoring:
                    message = await self.ops.acquisition.execute_monitoring(plan)
                else:
                    options = {"accept_existing": True} if media_list else {}
                    message = await self.ops.acquisition.execute(plan, **options)
            except SubmissionUncertain as exc:
                await self.db.update_acquisition_step(step, "uncertain", str(exc))
                if recovery is None and len(steps) == 1 and not media_list:
                    raise
            except ServiceError as exc:
                await self.db.update_acquisition_step(step, "failed", str(exc))
                if recovery is None and len(steps) == 1 and not media_list:
                    raise
            else:
                state = "monitoring" if monitoring else {ALREADY_DOWNLOADED: "already", ALREADY_QUEUED: "queued"}.get(
                    message, "submitted")
                await self.db.update_acquisition_step(step, state, message)
        rows = plan_steps(await self.db.acquisition_steps(token))
        if media_list:
            return list_status(rows)
        return "\n".join(f"Сезон {plan.season} — {step['note'] or WAITING}" if len(rows) > 1
                         else step["note"] or WAITING for step, plan in rows)

    async def read_status(self, kinds):
        async def read(call, *, result=None):
            try:
                async with asyncio.timeout(8):
                    return await call()
            except (ServiceError, TimeoutError):
                return result

        async def arr(kind):
            service = self.ops.arr[kind]
            queue, history = await asyncio.gather(
                read(lambda: service.queue(page_size=250, include_unknown=True)),
                read(lambda: service.history(page_size=250, eventType=3), result=[]))
            return kind, records(queue) if queue is not None else None, records(history)

        def torrents():
            return read(self.ops.qb.list, result=[]) if self.ops.c.qb_url else asyncio.sleep(0, result=[])

        client_rows, *sources = await asyncio.gather(torrents(), *(arr(kind) for kind in kinds))
        return ({kind: queue for kind, queue, _ in sources},
                {kind: history for kind, _, history in sources}, client_rows)

    async def check_step(self, step, plan, snapshot):
        queues, history, torrents = snapshot
        queue = list(related_rows(plan, step, queues.get(plan.kind) or []))
        torrent = torrent_for(plan, step, torrents)
        matched = next((row for row in queue if row_id(row) and torrent and row_id(row) == row_id(torrent)), None)
        matched = matched or (queue[0] if len({row_id(row) for row in queue}) == 1 else None)
        download_id = row_id(matched or torrent or {}) or step["download_id"]
        matched_step = step | {"download_id": download_id}
        imports = [row for row in related_rows(plan, matched_step, history.get(plan.kind, []), history=True)
                   if row.get("eventType") in {"downloadFolderImported", 3}]
        discovered = {row_id(row) for row in imports if row_id(row)}
        if not download_id and len(discovered) == 1:
            download_id = discovered.pop()
        elif not download_id and len(discovered) > 1:
            imports = []
        if any(row.get("trackedDownloadState") == "imported" for row in queue) or (plan.kind == "movie" and imports):
            return "imported", "Импортировано.", download_id
        if torrent and plan.queue_title and torrent.get("name") == plan.release_title and step["started"]:
            if ((torrent.get("added_on") or 0) >= step["started"] and plan.prowlarr_query
                    and torrent.get("category") == (plan.import_category or LEGACY_IMPORT_CATEGORY["series"])):
                try:
                    await self.ops.acquisition.normalize_queued_season(plan, row_id(torrent))
                except ServiceError:
                    pass
        if imports and plan.season is not None:
            imported = {row["episodeId"] for row in imports if row.get("episodeId")}
            series_ids = {row["seriesId"] for row in imports if row.get("seriesId")}
            item_id = plan.item_id or (next(iter(series_ids)) if len(series_ids) == 1 else None)
            try:
                media = await self.ops.arr["series"].item(item_id) if item_id else {}
            except ServiceError:
                media = {}
            total = next(((row.get("statistics") or {}).get("totalEpisodeCount") for row in media.get("seasons", [])
                          if row.get("seasonNumber") == plan.season), None)
            if total and len(imported) >= total:
                return "imported", f"Импортировано серий · {len(imported)}.", download_id
            if imported and not matched:
                return "submitted", f"Импортировано серий · {len(imported)}. Проверяю остальные.", download_id
        if matched:
            return "submitted", queue_message(matched), download_id
        if torrent:
            if torrent.get("state") in {"error", "missingFiles"}:
                return "submitted", "qBittorrent сообщает об ошибке или отсутствующих файлах.", download_id
            progress = torrent.get("progress") or 0
            note = "Загрузка готова. Ожидается импорт." if progress >= 1 else f"Загрузка · {int(progress * 100)}%."
            return "submitted", note, download_id
        if step["state"] == "sending":
            return "uncertain", UNCERTAIN, download_id
        return step["state"], step["note"], download_id

    async def poll(self, bot, redact):
        if self.lock.locked():
            return
        async with self.lock:
            jobs = await self.db.active_acquisitions()
            entries = [(job, plan_steps(await self.db.acquisition_steps(job["id"]))) for job in jobs]
            kinds = {plan.kind for _, steps in entries for step, plan in steps
                     if step["state"] not in FINISHED and not isinstance(plan, MonitoringPlan)}
            if not entries:
                return
            snapshot = await self.read_status(kinds) if kinds else ({}, {}, [])
            for job, steps in entries:
                user = int(job["actor"].removeprefix("tg:"))
                actor = self.ops.actor(user)
                resume = False
                for step, plan in steps:
                    state = step["state"]
                    if state in FINISHED:
                        continue
                    if (state == "pending" or isinstance(plan, MonitoringPlan)) and (not actor or not actor.admin):
                        await self.db.update_acquisition_step(step, "failed", "Право на загрузку отозвано.")
                    elif isinstance(plan, MonitoringPlan):
                        if state != "pending":
                            await self.db.update_acquisition_step(step, "pending")
                        resume = True
                    elif state == "pending":
                        resume = True
                    else:
                        state, note, download_id = await self.check_step(step, plan, snapshot)
                        if (state, note, download_id) != (step["state"], step["note"], step["download_id"]):
                            await self.db.update_acquisition_step(step, state, note, download_id=download_id)
                if resume:
                    await self.send_pending(job["id"], recovery=snapshot, media_list=job["operation"] == "guided_list")
                await self.db.finish_recovered_acquisition(job["id"])
                await self.show_status(bot, redact, job, actor)

    async def show_status(self, bot, redact, job, actor):
        steps = plan_steps(await self.db.acquisition_steps(job["id"]))
        done = all(step["state"] in FINISHED for step, _ in steps)
        if not actor or not job["message_id"]:
            if done:
                await self.db.mark_acquisition_shown(job["id"], "", done)
            return
        if job["operation"] == "guided_list":
            text = list_status(steps)
        else:
            lines = [f"{step_label(plan)} · {step['note'] or WAITING}" for step, plan in steps]
            text = "\n".join([job["title"], *lines])
        text = redact.text(text)[:3800]
        if text != job["shown"]:
            try:
                await bot.edit_message_text(chat_id=actor.user, message_id=job["message_id"], text=text)
            except TelegramRetryAfter:
                return
            except TelegramForbiddenError:
                await self.db.detach_acquisition_message(job["id"])
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).casefold():
                    await self.db.detach_acquisition_message(job["id"])
            except Exception as exc:
                log.info("acquisition_status_delivery_failed type=%s", type(exc).__name__)
                return
        await self.db.mark_acquisition_shown(job["id"], text, done)
