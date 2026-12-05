import asyncio
import json
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .clients.arr import records
from .clients.http import ServiceError


async def tracker_state(ops, user_id, row, queue):
    service = ops.arr[row["kind"]]
    if row["kind"] == "movie":
        movie = await service.item(row["target"])
        imported = (movie.get("movieFile") or {}).get("id") or 0
        related = [q for q in queue if q.get("movieId") == row["target"]]
    else:
        episode = await service.get("episode/" + str(row["episode"]))
        imported = episode.get("episodeFileId") or 0
        related = [q for q in queue if q.get("episodeId") == row["episode"]]
    if imported and imported != row["initial"]:
        try:
            item = await ops.jelly.provider_item(user_id, row["kind"], row["external"], row["library_title"])
            if item and (row["kind"] == "movie" or await ops.jelly.episode_exists(
                    user_id, item["Id"], row["season"], row["number"])):
                return "Доступно в Jellyfin", True
        except ServiceError:
            pass
        return "Импорт завершён. Ожидаю появления в Jellyfin.", False
    if not related:
        return None, False
    active = related[0]
    state = active.get("trackedDownloadState")
    if active.get("trackedDownloadStatus") in {"warning", "error"}:
        return "Очередь сообщает о проблеме. Подробности доступны в Sonarr или Radarr.", False
    if state in {"importPending", "importing", "imported"}:
        return "Загрузка готова. Проверяю импорт.", False
    size, left = active.get("size"), active.get("sizeleft")
    if isinstance(size, (int, float)) and size > 0 and isinstance(left, (int, float)) and 0 <= left < size:
        percentage = min(99, int((size - left) * 100 / size))
        return f"Загрузка · {percentage}%", False
    if active.get("status") == "completed":
        return "Загрузка готова. Проверяю импорт.", False
    return "Позиция в очереди загрузки.", False


async def update_tracking(ops, bot, redact):
    rows = await ops.db.rows("SELECT * FROM tracking WHERE expires>? ORDER BY expires LIMIT 48", (int(time.time()),))
    if not rows:
        return

    async def queue(kind):
        try:
            return records(await ops.arr[kind].queue())
        except ServiceError:
            return []

    grouped = {kind: result for kind, result in zip(ops.arr, await asyncio.gather(*(queue(k) for k in ops.arr)))}
    for entry in rows:
        actor, message_id = entry["actor"], entry["message_id"]
        user_id = int(actor.removeprefix("tg:"))
        if user_id not in ops.c.allowed:
            await ops.db.update_track(actor, message_id, "", True)
            continue
        data = json.loads(entry["data"])
        try:
            async with asyncio.timeout(8):
                stage, done = await tracker_state(ops, user_id, data, grouped[data["kind"]])
        except (ServiceError, TimeoutError):
            continue
        if not stage or stage == entry["stage"]:
            continue
        try:
            await bot.edit_message_text(chat_id=user_id, message_id=message_id,
                                        text=redact.text(f"{data['name']}\n\n{stage}")[:1500])
        except TelegramRetryAfter:
            return
        except (TelegramBadRequest, TelegramForbiddenError):
            done = True
        await ops.db.update_track(actor, message_id, stage, done)
