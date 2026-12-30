import asyncio
import logging
import re
import secrets
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import PurePosixPath
from textwrap import shorten

from aiogram.exceptions import TelegramAPIError
from pydantic import Field

from . import models as m
from .acquisition import DOWNLOAD_COMMAND, ROOT_ALIASES, Request, partial_title
from .availability import nearby_titles
from .clients.http import ServiceError
from .dialogue import MediaReference
from .series import catalog_titles, title_and_year, title_key
from .telegram_ui import button, disk_size, keys


SESSION_SECONDS = 1800
PAGE_SIZE = 12
MAX_TITLE_CHOICES = 4
log = logging.getLogger(__name__)
LIST_PROMPT = "Пришлите список одним сообщением, по одному названию на строку. Год можно указать в скобках."
LIST_HEADER = re.compile(
    r"(?:(?:скачай(?:те)?|загрузи(?:те)?|добавь(?:те)?(?: и скачай(?:те)?)?|найди и скачай)(?: мне)?\s+)?"
    r"(?:(?:весь|все|эти|следующие)\s+)?"
    r"(?:список(?:\s+(?:мультиков|мультфильмов|мультсериалов|фильмов|сериалов))?|"
    r"мультики|мультфильмы|мультсериалы|фильмы|сериалы)\s*(?::\s*(.*))?", re.I)
LIST_ITEM = re.compile(r"^(?:(?:\d{1,3}[.)]|[-–—•*])\s*)")
INLINE_MARKER = re.compile(r'«[^»]*»|“[^”]*”|"[^"]*"|\([^()]*\)|[,;]')
QUESTION = re.compile(r"^(?:почему|сколько|какие|где|когда|можно ли|как|что|стоит ли)\s", re.I)
FOLLOW_UP = re.compile(r"^(?:в (?:папку|каталог|директорию|\d{3,4}p)|и (?:помести|положи|сохрани)|"
                       r"профиль|качество|без hdr|с озвучкой|сезон(?:ы)?\s+\d+)\b", re.I)
KIND = re.compile(r"^(мультсериал|мультфильм|сериал|фильм)\s+", re.I)
YEAR_NUMBER = r"(?:18[89]\d|(?:19|20|21)\d{2}|2200)"
YEAR_SUFFIX = r"(?:\s*г(?:од(?:а)?)?\.?)?"
YEAR = re.compile(rf"(?:\s+|\s*\()({YEAR_NUMBER}){YEAR_SUFFIX}\)?$", re.I)
YEAR_REPLY = re.compile(rf"({YEAR_NUMBER}){YEAR_SUFFIX}", re.I)


def inline_titles(text):
    separators = [match for match in INLINE_MARKER.finditer(text) if match[0] in {",", ";"}]
    delimiter = ";" if any(match[0] == ";" for match in separators) else ","
    start = 0
    for match in separators:
        if match[0] == delimiter:
            yield text[start:match.start()]
            start = match.end()
    yield text[start:]


def year_only(text):
    match = YEAR_REPLY.fullmatch(text.strip().removeprefix("(").removesuffix(")").strip())
    return int(match[1]) if match else None


def media_list_titles(text, *, explicit=False):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return () if explicit else None
    if header := LIST_HEADER.fullmatch(lines[0]):
        intro = header[1] or ""
        lines = [*inline_titles(intro), *lines[1:]]
        explicit = explicit or bool(header[1]) or len(lines) > 1
    elif len(lines) == 1:
        if not explicit:
            return None
        lines = list(inline_titles(lines[0]))
    elif re.fullmatch(r"(?:скачай|загрузи|добавь)\s*:?", lines[0], re.I):
        lines = lines[1:]
        explicit = True
    elif prefix := DOWNLOAD_COMMAND.match(lines[0]):
        lines[0] = lines[0][prefix.end():]
    items = []
    for line in lines:
        item = LIST_ITEM.sub("", line).strip()
        if not item:
            continue
        year = year_only(item)
        if year and not LIST_ITEM.match(line) and items and not year_only(items[-1]) and not media_request(items[-1]).year:
            items[-1] += f" ({year})"
        else:
            items.append(item)
    if not explicit and (len(items) < 2 or not any(any(char.isalpha() for char in item) for item in items)
                         or any(not LIST_ITEM.match(line) and (line.startswith("/") or FOLLOW_UP.match(line)
                                or QUESTION.match(line) and line.endswith("?")) for line in lines)):
        return None
    return tuple(items)


def media_request(query):
    query = " ".join(query.split())
    kind_match = KIND.match(query)
    kind = None
    if kind_match:
        kind = "series" if kind_match[1].casefold().endswith("сериал") else "movie"
        query = query[kind_match.end():]
    title, year = title_and_year(query)
    if year is None and (match := YEAR.search(title)):
        title, year = title[:match.start()], int(match[1])
    return Request(title.strip(' ,«»"“”'), kind, year,
                   animated=bool(kind_match and kind_match[1].casefold().startswith("мульт")))


def media_label(media):
    year = f" ({media.year})" if media.year else ""
    return media.title[:210] + year


class ListEntry(m.Model):
    query: str
    selected: MediaReference | None = None
    choices: list[MediaReference] = Field(default_factory=list)
    note: str = ""
    skipped: bool = False


class ListDraft(m.Model):
    entries: list[ListEntry]
    revision: str = Field(default_factory=lambda: secrets.token_urlsafe(7))
    folders: list[str] = Field(default_factory=list)
    folder_note: str = ""
    folder: str = ""
    review: list[str] = Field(default_factory=list)
    heading: str = ""
    proposal: str | None = None
    confirm_until: int = 0

    def unresolved(self):
        return next(((index, item) for index, item in enumerate(self.entries) if not item.selected and not item.skipped), None)


class MediaLists:
    def __init__(self, telegram):
        self.tg = telegram
        self.ops = telegram.ops
        self.locks = defaultdict(asyncio.Lock)
        self.reads = {}
        self.slots = asyncio.Semaphore(4)

    async def load(self, actor):
        if saved := await self.ops.db.media_list(actor.key):
            return ListDraft.model_validate_json(saved)

    async def save(self, actor, draft):
        draft.revision = secrets.token_urlsafe(7)
        await self.ops.db.save_media_list(actor.key, draft.model_dump(mode="json"), int(time.time()) + SESSION_SECONDS)

    async def discard(self, actor, draft):
        if draft and draft.proposal:
            await self.ops.db.cancel(actor.key, draft.proposal)
        await self.ops.db.clear_media_list(actor.key)

    def interrupt(self, actor):
        if pending := self.reads.get(actor.key):
            pending.cancel()

    async def clear(self, actor, *, proposal=None):
        if proposal is None:
            self.interrupt(actor)
        elif not (draft := await self.load(actor)) or draft.proposal != proposal:
            return
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if proposal is None or (draft and draft.proposal == proposal):
                await self.discard(actor, draft)

    async def show_expired(self, msg, actor, token):
        draft = await self.load(actor)
        if draft and draft.proposal == token and draft.confirm_until <= time.time():
            await self.show(msg, draft)
            return True
        return False

    async def read_many(self, actor, calls):
        pending = asyncio.gather(*calls)
        self.reads[actor.key] = pending
        try:
            return await pending
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return None
        finally:
            self.reads.pop(actor.key, None)

    async def start(self, msg, actor, items):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Список", "подтверждать загрузки может администратор Telegram")
        if not items:
            return await self.tg.display(msg, LIST_PROMPT)
        if len(items) > m.MAX_ACQUISITION_PLANS:
            return await self.tg.display(msg, f"Разделите список на сообщения по {m.MAX_ACQUISITION_PLANS} названий.")
        if any(len(item) > 220 or not title_key(item) for item in items):
            return await self.tg.display(msg, "Укажите в каждой строке название до 220 знаков.")
        self.interrupt(actor)
        async with self.locks[actor.key]:
            await self.discard(actor, await self.load(actor))
            await self.tg.display(msg, f"Проверяю список в Radarr и Sonarr · {len(items)} поз.")
            queries = dict.fromkeys(items)
            results = await self.read_many(actor, (self.resolve(query) for query in queries))
            if results is not None:
                by_query = dict(zip(queries, results, strict=True))
                draft = ListDraft(entries=[by_query[query].model_copy() for query in items])
                return await self.advance(msg, actor, draft)

    def references(self, rows):
        refs = {}
        for kind, row in rows:
            if media := self.ops.media_reference(kind, row):
                refs.setdefault((media.kind, media.external_id), media)
        return list(refs.values())

    async def verify_candidates(self, request, candidates):
        matches = []
        tried = {(title_key(request.title), request.kind, request.year)}
        for candidate in candidates:
            for name in filter(None, (candidate.title, candidate.alternate)):
                guess = media_request(name)
                kind = request.kind or candidate.kind or guess.kind
                year = request.year or candidate.year or guess.year
                key = (title_key(guess.title), kind, year)
                if not key[0] or key in tried:
                    continue
                tried.add(key)
                try:
                    exact, _ = await self.ops.acquisition.lookup(replace(request, title=guess.title, kind=kind, year=year))
                except ServiceError:
                    continue
                if exact:
                    matches.extend(self.references(exact))
                    break
        return matches

    async def resolve(self, query, *, year=None):
        request = media_request(query)
        if year is not None:
            request = replace(request, year=year)
        entry = ListEntry(query=query)
        if not title_key(request.title):
            return entry
        async with self.slots:
            try:
                exact, similar = await self.ops.acquisition.lookup(request)
            except ServiceError as exc:
                entry.note = str(exc)
                return entry
            exact = self.references(exact)
            if exact:
                if len(exact) == 1:
                    entry.selected = exact[0]
                else:
                    entry.choices = exact[:MAX_TITLE_CHOICES]
                return entry

            similar_names = set(nearby_titles((row for _, row in similar), request.title, request.year))
            close = self.references((kind, row) for kind, row in similar if any(
                title in similar_names or partial_title(request.title, title) for title in catalog_titles(row)))
            suggestions = []
            if self.tg.ai.configured:
                nearby = [media_label(row) for row in self.references(similar)]
                try:
                    candidates = await self.tg.ai.media_candidates(request.title, request.year, request.kind, nearby,
                                                                  animated=request.animated)
                except (ServiceError, TimeoutError, ValueError):
                    entry.note = "Поиск через нейросеть сейчас недоступен."
                else:
                    suggestions = await self.verify_candidates(request, candidates)
                    if suggestions:
                        entry.note = "Нейросеть предложила варианты, подтверждённые в каталоге."
                    else:
                        entry.note = ("Показываю близкие результаты каталога." if close else
                                      "После поиска через нейросеть совпадений в каталоге пока нет.")
            choices = {(row.kind, row.external_id): row for row in [*suggestions, *close]}
            entry.choices = list(choices.values())[:MAX_TITLE_CHOICES]
        return entry

    async def advance(self, msg, actor, draft):
        await self.save(actor, draft)
        if draft.unresolved():
            return await self.show(msg, draft, with_posters=True)
        kinds = sorted({item.selected.kind for item in draft.entries if item.selected})
        if not kinds:
            draft.heading = "В списке нет подтверждённых названий."
            draft.review = [f"{index}. {item.query} · пропущено" for index, item in enumerate(draft.entries, 1)]
        else:
            draft.folders = []
            try:
                roots = await asyncio.gather(*(self.ops.arr[kind].roots() for kind in kinds))
            except ServiceError as exc:
                draft.folder_note = str(exc)
            else:
                paths = [{str(PurePosixPath(row["path"])) for row in rows if row.get("accessible") is not False}
                         for rows in roots]
                draft.folders = sorted(set.intersection(*paths), key=str.casefold)
                if draft.folders:
                    draft.folder_note = ""
                elif len(kinds) > 1:
                    draft.folder_note = ("У Radarr и Sonarr нет общей корневой папки. "
                                         "Настройте общий путь и нажмите «Обновить папки».")
                else:
                    draft.folder_note = f"В {self.ops.arr[kinds[0]].kind} нет доступной корневой папки."
        await self.save(actor, draft)
        return await self.show(msg, draft)

    def choice(self, draft, label, action, index=0):
        return button(label, f"b:{draft.revision}:{action}:{index}")

    async def show_candidate_posters(self, msg, choices):
        async def load(number, ref):
            try:
                async with asyncio.timeout(8):
                    media = await self.ops.refresh_media(ref)
                    poster = await self.tg.search_poster(ref.kind, media) if media else None
            except (ServiceError, TimeoutError):
                return
            if poster:
                poster.caption = self.tg.ai.redact.text(f"{number}. {media_label(ref)}")
                return poster

        posters = [poster for poster in await asyncio.gather(*(load(number, ref) for number, ref in enumerate(choices, 1)))
                   if poster]
        try:
            if len(posters) == 1:
                poster = posters[0]
                await msg.answer_photo(poster.media, caption=poster.caption, disable_notification=True)
            elif posters:
                await msg.answer_media_group(posters, disable_notification=True)
        except TelegramAPIError as exc:
            log.info("list_poster_delivery_failed type=%s", type(exc).__name__)

    async def show(self, msg, draft, page=0, *, with_posters=False):
        cancel = self.choice(draft, "Отмена", "cancel")
        if pending := draft.unresolved():
            index, item = pending
            text = f"Уточните позицию {index + 1} из {len(draft.entries)} · «{item.query}»."
            if item.note:
                text += "\n" + item.note
            text += "\nВыберите вариант или напишите название точнее, можно с годом." if item.choices else (
                "\nНапишите название точнее, можно с годом. Кнопка «Пропустить» продолжит поиск по остальному списку.")
            rows = []
            for number, ref in enumerate(item.choices):
                year = f" ({ref.year})" if ref.year else ""
                kind = "сериал" if ref.kind == "series" else "фильм"
                rows.append([self.choice(draft, f"{number + 1}. {ref.title[:45]}{year} · {kind}", "title", number)])
            shown = await self.tg.display(msg, text, keys(rows + [[self.choice(draft, "Пропустить", "skip"), cancel]]))
            if with_posters and item.choices and hasattr(msg, "answer_photo"):
                await self.show_candidate_posters(msg, item.choices)
            return shown

        entries = draft.review or draft.folders
        start = min(page, max(0, (len(entries) - 1) // PAGE_SIZE)) * PAGE_SIZE
        page = start // PAGE_SIZE
        stop = start + PAGE_SIZE
        nav = ([self.choice(draft, "‹", "page", page - 1)] if start else []) + (
            [self.choice(draft, "›", "page", page + 1)] if stop < len(entries) else [])
        if draft.review:
            rows = [nav]
            if draft.proposal and draft.confirm_until > time.time():
                rows.append([button("Скачать найденное", "c:" + draft.proposal)])
            elif draft.folder:
                rows.append([self.choice(draft, "Обновить подбор", "refresh"),
                             self.choice(draft, "Другой каталог", "folders")])
            rows.append([cancel])
            text = "\n".join([draft.heading, "", *(line[:250] for line in entries[start:stop])])
        else:
            rows = [[self.choice(draft, path, "folder", index)] for index, path in enumerate(entries[start:stop], start)]
            rows.append(nav)
            if not entries:
                rows.append([self.choice(draft, "Обновить папки", "folders")])
            rows.append([cancel])
            text = "Выберите папку импорта для всего списка." if entries else draft.folder_note
        return await self.tg.display(msg, text, keys(rows))

    @staticmethod
    def folder_for_text(draft, answer):
        if draft.review or draft.unresolved():
            return None
        name = answer.strip(" «»\"'").rstrip("/")
        alias = ROOT_ALIASES.get(name, name)
        matches = [path for path in draft.folders if path.casefold().rstrip("/") == name
                   or PurePosixPath(path).name.casefold() == alias]
        return matches[0] if len(matches) == 1 else None

    async def text(self, msg, actor, text, *, folder_only=False):
        if not (actor.telegram and actor.admin) or not (observed := await self.load(actor)):
            return False
        answer = text.strip().casefold()
        if answer == "отмена" and not folder_only:
            await self.clear(actor)
            await self.tg.display(msg, "Загрузка списка отменена.")
            return True
        folder = self.folder_for_text(observed, answer)
        if not folder and (folder_only or not observed.unresolved() and answer not in {
                "да", "подтверждаю", "скачай", "скачать", "давай"}):
            return False
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if not draft:
                return False
            pending = draft.unresolved()
            if folder and draft.revision == observed.revision:
                await self.prepare(msg, actor, draft, folder)
                return True
            if not pending or observed.revision != draft.revision:
                await self.show(msg, draft)
                return True
            index, item = pending
            if answer == "пропустить":
                item.skipped = True
            elif len(text.strip()) <= 220 and title_key(text):
                year = year_only(answer)
                matches = [ref for ref in item.choices if year and ref.year == year]
                if len(matches) == 1:
                    item.selected = matches[0]
                elif matches:
                    item.choices = matches
                else:
                    await self.tg.display(msg, f"Проверяю уточнение к позиции {index + 1}…")
                    result = await self.read_many(actor, [self.resolve(item.query if year else text.strip(), year=year)])
                    if result is None:
                        return True
                    draft.entries[index] = result[0]
            await self.advance(msg, actor, draft)
            return True

    async def callback(self, msg, actor, data):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Список", "подтверждать загрузки может администратор Telegram")
        revision, action, number = data.split(":", 2)
        index = int(number)
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if not draft or revision != draft.revision or index < 0:
                raise ServiceError("Список", "кнопка устарела. Используйте последнее сообщение со списком")
            if action == "cancel":
                await self.discard(actor, draft)
                return await self.tg.display(msg, "Загрузка списка отменена.")
            if action == "page":
                return await self.show(msg, draft, index)
            if pending := draft.unresolved():
                _, item = pending
                if action == "title" and index < len(item.choices):
                    item.selected = item.choices[index]
                elif action == "skip":
                    item.skipped = True
                else:
                    raise ServiceError("Список", "выберите один из показанных вариантов")
                return await self.advance(msg, actor, draft)
            if action == "folders":
                if draft.proposal:
                    await self.ops.db.cancel(actor.key, draft.proposal)
                draft.proposal, draft.review = None, []
                return await self.advance(msg, actor, draft)
            if action == "refresh" and draft.review and draft.folder:
                return await self.prepare(msg, actor, draft, draft.folder)
            if not draft.review and action == "folder" and index < len(draft.folders):
                return await self.prepare(msg, actor, draft, draft.folders[index])
            raise ServiceError("Список", "действие недоступно")

    async def prepare(self, msg, actor, draft, path):
        if draft.proposal:
            await self.ops.db.cancel(actor.key, draft.proposal)
        draft.folder, draft.proposal = path, None
        await self.tg.display(msg, f"Подбираю раздачи для списка. Папка импорта · {path}")
        seen = {}
        reports = {}
        for index, item in enumerate(draft.entries):
            ref = item.selected
            if not ref:
                reports[index] = f"{item.query} · пропущено"
                continue
            identity = (ref.kind, ref.external_id)
            if identity in seen:
                reports[index] = f"{media_label(ref)} · повтор позиции {seen[identity] + 1}"
            else:
                seen[identity] = index

        async def inputs(kind):
            try:
                snapshot = await self.ops.acquisition.search_inputs(actor, kind, batch=True)
            except ServiceError as exc:
                return exc
            return replace(snapshot, roots=[row for row in snapshot.roots if str(PurePosixPath(row["path"])) == path])

        kinds = sorted({kind for kind, _ in seen})
        snapshots = await self.read_many(actor, (inputs(kind) for kind in kinds))
        if snapshots is None:
            return
        by_kind = dict(zip(kinds, snapshots, strict=True))
        results = await self.read_many(actor, (self.prepare_entry(actor, draft.entries[index].selected, path, by_kind[kind])
                                               for (kind, _), index in seen.items()))
        if results is None:
            return
        plans = []
        for index, (report, prepared) in zip(seen.values(), results, strict=True):
            reports[index] = report
            plans.extend(prepared)
        draft.review = [f"{index + 1}. {reports[index]}" for index in range(len(draft.entries))]
        lines = [f"Папка импорта · {path}"]
        if len(plans) > m.MAX_ACQUISITION_PLANS:
            lines.append(f"Найдено {len(plans)} раздач. Разделите список на пакеты по {m.MAX_ACQUISITION_PLANS} раздач.")
        elif plans:
            lines.append(f"Готово к загрузке · {len(plans)} раздач · {disk_size(sum(plan.size for plan in plans))}")
            proposal = await self.ops.propose(actor, "guided_list", {"plans": [plan.model_dump() for plan in plans]},
                                              "Загрузка списка\n" + "\n".join(lines))
            draft.proposal = proposal["подтверждение"]
            draft.confirm_until = await self.ops.db.pending_confirmation(actor.key, draft.proposal) or 0
        else:
            lines.append("Подходящих раздач для загрузки нет.")
        draft.heading = "\n".join(lines)
        await self.save(actor, draft)
        return await self.show(msg, draft)

    async def prepare_entry(self, actor, ref, path, inputs):
        label = media_label(ref)
        if isinstance(inputs, ServiceError):
            return f"{label} · {inputs}", []
        service = self.ops.arr[ref.kind]
        try:
            async with self.slots:
                media = next((row for row in inputs.collection if row.get(service.external) == ref.external_id), None)
                if ref.kind == "movie" and media and media.get("hasFile"):
                    return f"{label} · уже скачан", []
                media = media or await self.ops.refresh_media(ref)
        except ServiceError as exc:
            return f"{label} · {exc}", []
        if not media:
            return f"{label} · запись больше не найдена в каталоге", []
        if ref.kind == "series":
            seasons = sorted({row["seasonNumber"] for row in media.get("seasons", []) if row["seasonNumber"] > 0})
            if not seasons:
                return f"{label} · в Sonarr нет данных о сезонах", []
        else:
            seasons = [None]

        async def preview(season):
            request = Request(ref.title, ref.kind, ref.year, season=season, root=path)
            try:
                async with self.slots:
                    result = await self.ops.acquisition.preview(actor, request, ref.kind, media, inputs=inputs)
            except ServiceError as exc:
                return str(exc), None
            if offer := result.preferred:
                quality = next((release.quality for release in result.releases if release.offer == offer), "")
                description = " · ".join(filter(None, ("к загрузке", quality, disk_size(offer.plan.size))))
                return description, offer.plan.model_copy(update={"media_title": label})
            return ("уже скачан" if result.can_redownload else "подходящей раздачи нет"), None

        results = await asyncio.gather(*(preview(season) for season in seasons))
        plans = [plan for _, plan in results if plan]
        if ref.kind == "movie":
            return f"{label} · {results[0][0]}", plans
        notes = defaultdict(list)
        for season, (note, plan) in zip(seasons, results, strict=True):
            notes["к загрузке" if plan else note].append(str(season))
        report = "; ".join(f"{note} · сез. {', '.join(numbers)}" for note, numbers in notes.items())
        return f"{label} · {shorten(report, width=190, placeholder='…')}", plans
