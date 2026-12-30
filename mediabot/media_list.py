import asyncio
import re
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from textwrap import shorten

from pydantic import Field

from . import models as m
from .acquisition import ALREADY_QUEUED, DOWNLOAD_COMMAND, ROOT_ALIASES, Request, partial_title
from .availability import nearby_titles
from .clients.http import ServiceError
from .dialogue import MediaReference
from .media_cards import overview
from .series import catalog_titles, title_and_year, title_key
from .telegram_ui import button, disk_size, keys


SESSION_SECONDS = 1800
PAGE_SIZE = 12
REVIEW_PAGE_SIZE = 4
MAX_TITLE_CHOICES = 4
LIST_PROMPT = "Пришлите список одним сообщением, по одному названию на строку. Год можно указать в скобках."
LIST_HEADER = re.compile(
    r"(?:(?:скачай(?:те)?|загрузи(?:те)?|добавь(?:те)?(?: и скачай(?:те)?)?|найди и скачай)(?: мне)?\s+)?"
    r"(?:вот\s+)?(?:(?:весь|все|эти|следующие)\s+)?"
    r"(?P<subject>список(?:\s+(?:мультиков|мультфильмов|мультсериалов|фильмов|сериалов))?|"
    r"мультики|мультфильмы|мультсериалы|фильмы|сериалы)"
    r"(?:\s*[,.;!?—–-]\s*вот\s+(?:список|они))?\s*(?::\s*(?P<titles>.*))?", re.I)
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
YEAR_RANGE = re.compile(rf"(?:\s+|\s*\()({YEAR_NUMBER})\s*[-–—]\s*({YEAR_NUMBER}){YEAR_SUFFIX}\)?$", re.I)
PART_TITLE = re.compile(r"(.+?)\s*\(\s*(?:выпуск|часть)\s+(\d{1,2})\s*\)", re.I)


@dataclass(frozen=True)
class MediaListInput:
    titles: tuple[str, ...]
    animated: bool = False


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


def parse_media_list(text, *, explicit=False):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return MediaListInput(()) if explicit else None
    animated = False
    if header := LIST_HEADER.fullmatch(lines[0]):
        intro = header["titles"] or ""
        animated = "мульт" in header["subject"].casefold()
        lines = [*inline_titles(intro), *lines[1:]]
        explicit = explicit or header["titles"] is not None or len(lines) > 1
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
        item = LIST_ITEM.sub("", line).strip().rstrip(" ;,.")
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
    return MediaListInput(tuple(items), animated)


def media_request(query, *, animated=False):
    query = " ".join(query.split()).rstrip(" ;,.")
    kind_match = KIND.match(query)
    kind = None
    if kind_match:
        kind = "series" if kind_match[1].casefold().endswith("сериал") else "movie"
        query = query[kind_match.end():]
    title, year = title_and_year(query)
    if year is None and (match := YEAR_RANGE.search(title) or YEAR.search(title)):
        title, year = title[:match.start()], int(match[1])
    return Request(title.strip(' ,«»"“”'), kind, year,
                   animated=animated or bool(kind_match and kind_match[1].casefold().startswith("мульт")))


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
    animated: bool = False
    revision: str = Field(default_factory=lambda: secrets.token_urlsafe(7))
    folders: list[str] = Field(default_factory=list)
    folder_note: str = ""
    folder: str = ""
    review: list[str] = Field(default_factory=list)
    heading: str = ""
    proposal: str | None = None
    confirm_until: int = 0
    confirm_label: str = "Скачать найденное"
    message_id: int | None = None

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

    async def save(self, actor, draft, *, new_revision=True):
        if new_revision:
            draft.revision = secrets.token_urlsafe(7)
        await self.ops.db.save_media_list(actor.key, draft.model_dump(mode="json"), int(time.time()) + SESSION_SECONDS)

    async def discard(self, actor, draft, *, keep_message=None):
        if draft and draft.proposal:
            await self.ops.db.cancel(actor.key, draft.proposal)
        await self.ops.db.clear_media_list(actor.key)
        if draft and draft.message_id != keep_message:
            await self.tg.dismiss_card(actor, draft.message_id)

    def interrupt(self, actor):
        if pending := self.reads.get(actor.key):
            pending.cancel()

    async def clear(self, actor, *, proposal=None, keep_message=None):
        if proposal is None:
            self.interrupt(actor)
        elif not (draft := await self.load(actor)) or draft.proposal != proposal:
            return
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if proposal is None or (draft and draft.proposal == proposal):
                await self.discard(actor, draft, keep_message=keep_message)

    async def show_expired(self, msg, actor, token):
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if draft and draft.proposal == token and draft.confirm_until <= time.time():
                await self.show(msg, actor, draft)
                return True
        return False

    async def expire_review(self, actor):
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if draft and draft.proposal and draft.confirm_until:
                await self.ops.db.cancel(actor.key, draft.proposal)
                draft.confirm_until = 0
                await self.save(actor, draft, new_revision=False)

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

    async def start(self, msg, actor, parsed):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Список", "подтверждать загрузки может администратор Telegram")
        items = parsed.titles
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
            results = await self.read_many(actor, (self.resolve_entries(query, animated=parsed.animated) for query in queries))
            if results is not None:
                by_query = dict(zip(queries, results, strict=True))
                draft = ListDraft(entries=[entry.model_copy() for query in items for entry in by_query[query]],
                                  animated=parsed.animated)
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

    async def movie_parts(self, request, first_year, last_year):
        service = self.ops.arr["movie"]
        if not service.endpoint.url:
            return []
        try:
            async with self.slots:
                rows = await service.lookup(request.title)
        except ServiceError:
            return []
        title = title_key(request.title)
        matches = {}
        for row in rows:
            release_year = row.get("year")
            if not isinstance(release_year, int) or not first_year <= release_year <= last_year:
                continue
            if request.animated and row.get("genres") and "animation" not in {str(g).casefold() for g in row["genres"]}:
                continue
            part = next((match for alias in catalog_titles(row) if (match := PART_TITLE.fullmatch(alias))
                         and title_key(match[1]) == title), None)
            if part and (ref := self.ops.media_reference("movie", row)):
                matches.setdefault(int(part[2]), {})[ref.external_id] = ref
        numbers = sorted(matches)
        if len(numbers) < 2 or numbers != list(range(1, numbers[-1] + 1)) or any(len(refs) != 1 for refs in matches.values()):
            return []
        refs = [next(iter(matches[number].values())) for number in numbers]
        if refs[0].year != first_year or refs[-1].year != last_year:
            return []
        return [ListEntry(query=media_label(ref), selected=ref) for ref in refs]

    async def resolve_entries(self, query, *, year=None, animated=False):
        request = media_request(query, animated=animated)
        span = YEAR_RANGE.search(title_and_year(query.rstrip(" ;,."))[0])
        if span and year is None and request.kind != "series":
            first, last = map(int, span.groups())
            if first < last and (parts := await self.movie_parts(request, first, last)):
                return parts
        return [await self.resolve(query, request, year=year)]

    async def resolve(self, query, request, *, year=None):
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
            return await self.show(msg, actor, draft)
        targets = defaultdict(set)
        for item in draft.entries:
            if item.selected:
                targets[item.selected.kind].add(item.selected.external_id)
        if not targets:
            draft.heading = "В списке нет подтверждённых названий."
            draft.review = [f"{index}. {item.query} · пропущено" for index, item in enumerate(draft.entries, 1)]
        else:
            draft.folders = []
            try:
                kinds = sorted(targets)
                catalogs = await asyncio.gather(*(self.ops.arr[kind].collection() for kind in kinds))
                kinds = [kind for kind, catalog in zip(kinds, catalogs, strict=True)
                         if targets[kind] - {row.get(self.ops.arr[kind].external) for row in catalog}]
                if not kinds:
                    return await self.prepare(msg, actor, draft, "")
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
        return await self.show(msg, actor, draft)

    def choice(self, draft, label, action, index=0):
        return button(label, f"b:{draft.revision}:{action}:{index}")

    async def card_details(self, refs, *, photos):
        async def load(ref):
            if ref is None:
                return "", None
            try:
                async with asyncio.timeout(8):
                    media = await self.ops.refresh_media(ref)
                    if media:
                        poster = await self.tg.search_poster(ref.kind, media) if photos else None
                        return overview(media, width=85), poster
            except (ServiceError, TimeoutError):
                pass
            return "", None
        return await asyncio.gather(*(load(ref) for ref in refs))

    async def deliver_card(self, msg, actor, draft, text, markup, posters=()):
        shown = await self.tg.media_card(msg, actor, text, markup, posters)
        current = getattr(shown, "message_id", None)
        if type(current) is int and current != draft.message_id:
            previous = draft.message_id
            draft.message_id = current
            await self.save(actor, draft, new_revision=False)
            if previous != getattr(msg, "message_id", None):
                await self.tg.dismiss_card(actor, previous)
        return shown

    async def show(self, msg, actor, draft, page=0):
        cancel = self.choice(draft, "Отмена", "cancel")
        photos = msg is not None and hasattr(msg, "edit_media")
        posters = []
        if pending := draft.unresolved():
            index, item = pending
            resolved = sum(item.selected is not None for item in draft.entries)
            title = shorten(item.query, width=115, placeholder="…")
            text = f"Уточните позицию {index + 1} из {len(draft.entries)} · «{title}»."
            text += f"\nРаспознано позиций · {resolved} из {len(draft.entries)}."
            if item.note:
                text += "\n" + item.note
            text += "\nВыберите вариант или напишите название точнее, можно с годом." if item.choices else (
                "\nНапишите название точнее, можно с годом. Кнопка «Пропустить» продолжит поиск по остальному списку.")
            rows = []
            details = await self.card_details(item.choices, photos=photos)
            for number, (ref, (synopsis, poster)) in enumerate(zip(item.choices, details, strict=True)):
                year = f" ({ref.year})" if ref.year else ""
                kind = "сериал" if ref.kind == "series" else "фильм"
                label = f"{number + 1}. {ref.title[:45]}{year} · {kind}"
                rows.append([self.choice(draft, label, "title", number)])
                text += f"\n{label}" + (f"\n{synopsis}" if synopsis else "")
                if poster:
                    posters.append((number + 1, poster))
            rows.append([self.choice(draft, "Пропустить", "skip"), cancel])
            return await self.deliver_card(msg, actor, draft, text, keys(rows), posters)

        entries = draft.review or draft.folders
        page_size = REVIEW_PAGE_SIZE if draft.review else PAGE_SIZE
        start = min(page, max(0, (len(entries) - 1) // page_size)) * page_size
        page = start // page_size
        stop = start + page_size
        nav = ([self.choice(draft, "‹", "page", page - 1)] if start else []) + (
            [self.choice(draft, "›", "page", page + 1)] if stop < len(entries) else [])
        if draft.review:
            rows = [nav]
            if draft.proposal and draft.confirm_until > time.time():
                rows.append([button(draft.confirm_label, "c:" + draft.proposal)])
            elif any(item.selected for item in draft.entries):
                refresh = [self.choice(draft, "Обновить подбор", "refresh")]
                if draft.folder:
                    refresh.append(self.choice(draft, "Другой каталог", "folders"))
                rows.append(refresh)
            rows.append([cancel])
            refs = [entry.selected for entry in draft.entries[start:stop]]
            details = await self.card_details(refs, photos=photos)
            lines = [draft.heading[:180], f"Позиции {start + 1}–{min(stop, len(entries))} из {len(entries)}", ""]
            for number, (report, (synopsis, poster)) in enumerate(zip(entries[start:stop], details, strict=True), start + 1):
                lines.append(shorten(report, width=106, placeholder="…"))
                if synopsis:
                    lines.append(synopsis)
                if poster:
                    posters.append((number, poster))
            text = "\n".join(lines)
        else:
            rows = [[self.choice(draft, path, "folder", index)] for index, path in enumerate(entries[start:stop], start)]
            rows.append(nav)
            if not entries:
                rows.append([self.choice(draft, "Обновить папки", "folders")])
            rows.append([cancel])
            text = "Выберите папку импорта для всего списка." if entries else draft.folder_note
        return await self.deliver_card(msg, actor, draft, text, keys(rows), posters)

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
                await self.show(msg, actor, draft)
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
                    await self.tg.progress_card(msg, f"Проверяю уточнение к позиции {index + 1}…")
                    result = await self.read_many(actor, [self.resolve_entries(item.query if year else text.strip(),
                                                                               year=year, animated=draft.animated)])
                    if result is None:
                        return True
                    draft.entries[index:index + 1] = result[0]
            await self.advance(msg, actor, draft)
            return True

    async def callback(self, msg, actor, data):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Список", "подтверждать загрузки может администратор Telegram")
        revision, action, number = data.split(":", 2)
        index = int(number)
        async with self.locks[actor.key]:
            draft = await self.load(actor)
            if not draft or index < 0:
                raise ServiceError("Список", "кнопка устарела. Используйте последнее сообщение со списком")
            if revision != draft.revision:
                return await self.show(msg, actor, draft)
            if action == "cancel":
                await self.discard(actor, draft, keep_message=getattr(msg, "message_id", None))
                return await self.tg.media_card(msg, actor, "Загрузка списка отменена.")
            if action == "page":
                return await self.show(msg, actor, draft, index)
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
            if action == "refresh" and draft.review and any(item.selected for item in draft.entries):
                return await self.prepare(msg, actor, draft, draft.folder)
            if not draft.review and action == "folder" and index < len(draft.folders):
                return await self.prepare(msg, actor, draft, draft.folders[index])
            raise ServiceError("Список", "действие недоступно")

    async def prepare(self, msg, actor, draft, path):
        if draft.proposal:
            await self.ops.db.cancel(actor.key, draft.proposal)
        draft.folder, draft.proposal = path, None
        notice = f"Подбираю раздачи для списка. Папка для новых позиций · {path}" if path else "Проверяю позиции в каталогах и очереди."
        await self.tg.progress_card(msg, notice)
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
                snapshot = await self.ops.acquisition.search_inputs(actor, kind, batch=True, check_queue=True)
            except ServiceError as exc:
                return exc
            return snapshot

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
        lines = [f"Папка для новых позиций · {path}" if path else "Импорт в текущие папки каталога."]
        downloads = [plan for plan in plans if isinstance(plan, m.AcquisitionPlan)]
        monitoring = len(plans) - len(downloads)
        draft.confirm_label = ("Подтвердить список" if downloads and monitoring else
                               "Включить мониторинг" if monitoring else "Скачать найденное")
        if len(plans) > m.MAX_ACQUISITION_PLANS:
            lines.append(f"Найдено {len(plans)} действий. Разделите список на пакеты до {m.MAX_ACQUISITION_PLANS} действий.")
        elif plans:
            if downloads:
                lines.append(f"Готово к загрузке · {len(downloads)} раздач · {disk_size(sum(plan.size for plan in downloads))}")
            if monitoring:
                lines.append(f"Действий мониторинга · {monitoring}")
            proposal = await self.ops.propose(actor, "guided_list", {"plans": [plan.model_dump() for plan in plans]},
                                              "Загрузка списка\n" + "\n".join(lines))
            draft.proposal = proposal["подтверждение"]
            draft.confirm_until = await self.ops.db.pending_confirmation(actor.key, draft.proposal) or 0
        else:
            lines.append("Подходящих раздач для загрузки нет.")
        draft.heading = "\n".join(lines)
        await self.save(actor, draft)
        return await self.show(msg, actor, draft)

    async def prepare_entry(self, actor, ref, path, inputs):
        label = media_label(ref)
        if isinstance(inputs, ServiceError):
            return f"{label} · {inputs}", []
        service = self.ops.arr[ref.kind]
        try:
            async with self.slots:
                existing = next((row for row in inputs.collection if row.get(service.external) == ref.external_id), None)
                media = existing or await self.ops.refresh_media(ref)
        except ServiceError as exc:
            return f"{label} · {exc}", []
        if not media:
            return f"{label} · запись больше не найдена в каталоге", []
        if not existing and not path:
            return f"{label} · для добавления требуется папка импорта", []
        if ref.kind == "series":
            seasons = sorted({row["seasonNumber"] for row in media.get("seasons", []) if row["seasonNumber"] > 0})
            if not seasons:
                seasons = [None]
        else:
            seasons = [None]

        async def preview(season):
            request = Request(ref.title, ref.kind, ref.year, season=season, root="" if existing else path,
                              monitor_download=True)
            try:
                async with self.slots:
                    result = await self.ops.acquisition.preview(actor, request, ref.kind, media, inputs=inputs)
            except ServiceError as exc:
                return str(exc), None
            if offer := result.preferred:
                release = next((release for release in result.releases if release.offer == offer), None)
                quality = " ".join(filter(None, (release.quality, release.dynamic_range))) if release else ""
                description = " · ".join(filter(None, ("к загрузке", quality, disk_size(offer.plan.size))))
                return description, offer.plan.model_copy(update={"media_title": label})
            if offer := result.monitoring:
                state = ("уже скачан" if result.can_redownload else "уже в очереди" if result.text.startswith(ALREADY_QUEUED)
                         else "без подходящей раздачи")
                return f"{state} · включим мониторинг" if existing else "добавим для мониторинга", (
                    offer.plan.model_copy(update={"media_title": label}))
            if result.text == ALREADY_QUEUED:
                return "уже в очереди", None
            return ("уже скачан" if result.can_redownload else "подходящей раздачи нет"), None

        results = await asyncio.gather(*(preview(season) for season in seasons))
        plans = [plan for _, plan in results if plan]
        if ref.kind == "movie":
            current = f" · {existing['path']}" if existing and path and not PurePosixPath(existing.get("path") or "/").is_relative_to(path) else ""
            return f"{label} · {results[0][0]}{current}", plans
        notes = defaultdict(list)
        for season, (note, plan) in zip(seasons, results, strict=True):
            notes["к загрузке" if isinstance(plan, m.AcquisitionPlan) else note].append(str(season) if season else "")
        report = "; ".join(f"{note} · сез. {', '.join(numbers)}" if numbers[0] else note
                           for note, numbers in notes.items())
        return f"{label} · {shorten(report, width=190, placeholder='…')}", plans
