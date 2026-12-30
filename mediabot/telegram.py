import asyncio
import io
import logging
import re
import secrets
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from textwrap import shorten
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import BotCommand, BufferedInputFile, CallbackQuery, InputMediaPhoto, LinkPreviewOptions, Message
from pydantic import ValidationError

from . import metrics, models as m
from .acquisition import (DOWNLOAD_COMMAND, DOWNLOAD_REPLY, YEAR_REPLY, ReleaseDetail, ReleaseOffer, Request,
                          SearchResult, arr_quality_name, partial_title, redownload_from_text, refine, request_from_text,
                          same_title, season_selection)
from .availability import is_availability_question
from .clients.http import ServiceError
from .cloud_voice import priority as voice_priority, sources as voice_sources, speech_request, voice_key
from .dialogue import (CORRECTION, FOLLOW_UP, INSTALL_MEDIA, MOVIE_LOOKUP, MOVIE_SUBJECT, RELEASE_QUESTION, SERVICE_REQUEST,
                       WINDOWS, WINDOWS_DOWNLOAD, MediaReference, sequel_title)
from .discovery import (EARLIEST_PREMIERE, PROVIDERS, DiscoveryRequest, PremiereResults, discovery_request,
                        premiere_countries, premiere_day, premiere_keys, premiere_poster, recent_premieres)
from .media_list import LIST_PROMPT, MediaLists, parse_media_list
from .media_cards import overview, poster_grid, with_overview
from .notifications import CATEGORIES, LABELS
from .security import RateLimit, magnet_link, torrent_file
from .semantic_search import description_search
from .series import catalog_titles, contextual_season_question, series_label, title_and_year
from .settings_menu import (OPTIONS, PRESETS, SCHEDULE, SPEECH_LANGUAGES, parent as settings_parent, preference_input,
                            preference_prompt, preset_screen, screen as settings_screen, setting_button,
                            wants_voiceover_list)
from .telegram_ui import (COMMANDS, back, button, disk_overview, disk_size, history_preview, keys, label, menu, preview,
                          release_summary, render, view_time)
from .voiceovers import UnknownVoiceovers
from .voice import MAX_AUDIO, MAX_SECONDS, available_voices, synthesize, transcribe

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
SEARCH = {"movie", "series", "search", "releases", "library-search"}
POSTER_REPLY = re.compile(r"(?:(?:покажи(?:те)?|пришли(?:те)?|отправь(?:те)?|можно)\s+)?"
                          r"(?:все\s+)?постеры?(?:\s+вариантов)?(?:,?\s+пожалуйста)?")
MORE_PREMIERES = {"еще", "покажи еще", "искать еще", "найди еще", "следующая страница"}
RELEASE_REPLY = re.compile(r"(?:(?:найди|поищи|покажи)\s+)?(?:релизы|раздачи|торренты?)")
RELEASE_FOLLOW_UP = re.compile(r"\b(?:качеств\w*|разрешени\w*|раздач\w*|релиз\w*|вариант\w*|формат\w*|озвучк\w*|"
                               r"дорожк\w*|дубляж|hdr|sdr|full[ -]?hd|фулл[ -]?хд|фхд|uhd|сид\w*|"
                               r"поменьше|побольше|тяжелее|полегче)\b", re.I)
PREMIERE_PAGE_SIZE = 4
PREMIERE_SESSION_SECONDS = 600
DIRECT = {
    "movies": ("manage_catalog", {"kind": "movie", "view": "list"}, "Каталог фильмов", "movie"),
    "tv": ("manage_catalog", {"kind": "series", "view": "list"}, "Каталог сериалов", "series"),
    "downloads": ("downloads", {}, "Загрузки", "downloads"),
    "speed": ("downloads", {"view": "speed"}, "Скорость и статистика", "downloads"),
    "recent": ("library", {"mode": "recent", "days": 7}, "Медиатека за неделю", "jelly"),
    "recommend": ("library", {"mode": "recommend", "kind": "Movie"}, "Что посмотреть в Jellyfin", "jelly"),
    "calendar": ("calendar", {}, "Календарь на неделю", "calendar"),
    "files": ("server", {"view": "files"}, "Самые большие фильмы и сериалы", "server"),
    "organize": ("server", {"view": "unimported"}, "Проверка импорта в Sonarr и Radarr", "server"),
    "disk": ("server", {"view": "disk_summary"}, "Сводка диска", "server"),
    "status": ("server", {}, "Состояние сервисов", "server"),
    "indexers": ("server", {"view": "indexers"}, "Индексаторы", "server"),
    "schedule": ("calendar", {"days": 1, "offset": 1}, "Календарь на завтра", "calendar"),
}
LIBRARY_MODES = {"history": "Последние просмотры", "resume": "Недосмотренное", "next": "Следующие серии",
                 "favorites": "Избранное", "sessions": "Мои активные сессии"}
ARR_MODES = {"queue": "Очередь и ошибки", "history": "История", "missing": "Отсутствующее",
             "cutoff": "Ниже профиля", "profiles": "Профили качества", "roots": "Корневые каталоги"}
HELP = """Отправьте название, голосовое сообщение или обычный запрос, например «Какие серии выйдут завтра?».
/movie Интерстеллар — поиск фильма
/series Чернобыль — поиск сериала
/search Dune — найти фильм или сериал для загрузки
/batch — загрузить список, по одному названию на строку
/releases Dune — ручной поиск по индексаторам
/downloads, /speed, /disk, /status — состояние сервера
/movies, /tv, /missing, /calendar — коллекции и календарь
/recent, /recommend, /files, /organize — медиатека и файлы
/scan — сканирование Jellyfin
/settings, /notifications — настройки
/cancel — отмена ожидающих действий, /reset — очистка памяти
Загрузки, изменения каталога и другие операции администратора требуют подтверждения."""


@dataclass
class VersionCards:
    message_ids: set[int] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def remember(self, message):
        message_id = getattr(message, "message_id", None)
        if isinstance(message_id, int) and message_id > 0:
            self.message_ids.add(message_id)


@dataclass
class SearchDraft:
    request: Request
    selected: tuple | None = None
    proposal: str | None = None
    choices: tuple[tuple[str, dict], ...] = ()
    offer: str = ""
    offer_expires: float = 0
    releases: tuple[ReleaseDetail, ...] = ()
    poster_ids: set[tuple[str, int]] = field(default_factory=set)
    version_cards: VersionCards = field(default_factory=VersionCards)
    missing_seasons: tuple[int, ...] = ()
    searching_all: bool = False
    can_redownload: bool = False
    batch_results: dict[int, SearchResult] = field(default_factory=dict)
    batch_choices: dict[int, ReleaseDetail] = field(default_factory=dict)
    topic: str = ""
    revision: str = field(default_factory=lambda: secrets.token_urlsafe(7))
    reuse_releases: bool = False
    monitor_only: bool = False


@dataclass
class PremierePager:
    request: DiscoveryRequest | None
    results: PremiereResults
    expires: float
    offset: int = 0
    page: int = 0
    seen: set[tuple] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    catalogs: dict = field(default_factory=dict)

    @property
    def can_expand(self):
        start = self.results.period_start
        return self.request is not None and self.request.year is None and start is not None and start > EARLIEST_PREMIERE


class Guard(BaseMiddleware):
    def __init__(self, ops, rate):
        self.ops, self.rate = ops, rate

    async def __call__(self, handler, event, data):
        user = event.from_user
        origin = event.message if isinstance(event, CallbackQuery) else event
        actor = self.ops.actor(user.id) if user and origin and origin.chat.type == "private" else None
        if not actor:
            if isinstance(event, CallbackQuery):
                await event.answer("Доступ закрыт.", show_alert=True)
            return
        if not self.rate.allow(actor.key, 16, 60):
            if isinstance(event, CallbackQuery):
                await event.answer("Слишком много запросов. Подождите.", show_alert=True)
            return
        data["actor"] = actor
        source = "callback" if isinstance(event, CallbackQuery) else "voice" if getattr(event, "voice", None) else "message"
        with metrics.trace_request(source):
            return await handler(event, data)


class Telegram:
    def __init__(self, ops, assistant):
        self.ops, self.ai = ops, assistant
        self.cloud_voice = ops.cloud_voice
        self.bot = Bot(ops.c.telegram)
        self.dp = Dispatcher()
        self.rate = RateLimit()
        self.waiting = {}
        self.guides = {}
        self.media_lists = MediaLists(self)
        self.premiere_pagers = {}
        self.guard = Guard(ops, self.rate)
        self.dp.message.outer_middleware(self.guard)
        self.dp.callback_query.outer_middleware(self.guard)
        self.dp.message.register(self.command, F.text.startswith("/"))
        self.dp.message.register(self.message, F.text)
        self.dp.message.register(self.voice, F.voice)
        self.dp.message.register(self.document, F.document)
        self.dp.callback_query.register(self.callback, F.data)

    async def start(self):
        try:
            await self.bot.set_my_commands([BotCommand(command=k, description=COMMANDS[k]) for k in
                                            ("start", "search", "batch", "downloads", "disk", "settings", "help", "cancel")])
        except Exception as exc:
            log.info("telegram_commands type=%s", type(exc).__name__)
        await self.dp.start_polling(self.bot, handle_signals=False, close_bot_session=False,
                                    tasks_concurrency_limit=12, allowed_updates=self.dp.resolve_used_update_types())

    async def display(self, message, text, markup=None):
        text = self.ai.redact.text(text)[:3800] or "Нет данных"
        with metrics.stage("telegram_display", "Telegram"):
            try:
                return await message.edit_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).casefold():
                    return await message.answer(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
                return message

    async def initial(self, message, text="Проверяю…"):
        with metrics.stage("telegram_acknowledge", "Telegram"):
            return await message.answer(text, link_preview_options=NO_PREVIEW)

    async def dismiss_card(self, actor, message_id):
        if message_id:
            try:
                await self.bot.delete_message(chat_id=actor.user, message_id=message_id, request_timeout=5)
            except TelegramAPIError as exc:
                log.info("media_card_cleanup_failed type=%s", type(exc).__name__)

    async def progress_card(self, msg, text):
        if not getattr(msg, "photo", None):
            return await self.display(msg, text)
        try:
            return await msg.edit_caption(caption=self.ai.redact.text(text)[:1000], reply_markup=None)
        except TelegramAPIError as exc:
            log.info("media_card_progress_failed type=%s", type(exc).__name__)

    async def media_card(self, msg, actor, text, markup=None, posters=()):
        if msg is not None and posters:
            caption = self.ai.redact.text(text)[:1000]
            if len(posters) == 1 and posters[0][0] is None:
                photo = posters[0][1].model_copy(update={"caption": caption})
            else:
                grid = await asyncio.to_thread(poster_grid, [(number, photo.media.data) for number, photo in posters])
                photo = InputMediaPhoto(media=BufferedInputFile(grid, "posters.jpg"), caption=caption) if grid else None
            if photo:
                try:
                    return await msg.edit_media(photo, reply_markup=markup)
                except TelegramBadRequest as exc:
                    if "message is not modified" in str(exc).casefold():
                        return msg
                except TelegramAPIError as exc:
                    log.info("media_card_edit_failed type=%s", type(exc).__name__)
                try:
                    shown = await msg.answer_photo(photo.media, caption=caption, reply_markup=markup, disable_notification=True)
                    await self.dismiss_card(actor, msg.message_id)
                    return shown
                except TelegramAPIError as exc:
                    log.info("media_card_delivery_failed type=%s", type(exc).__name__)
        shown = await self.display(msg, text, markup)
        if getattr(msg, "photo", None) and getattr(shown, "message_id", None) != msg.message_id:
            await self.dismiss_card(actor, msg.message_id)
        return shown

    def option(self, actor, label_, action, value):
        guided = action.startswith("guided-")
        token = self.ops.store(actor, "ui", (action, value), ttl=None if guided else 600)
        return button(label_, f"g:{value[0].revision}:{token}" if guided else "u:" + token)

    async def command(self, message: Message, actor):
        command, *args = message.text[1:].split(maxsplit=1) or [""]
        target = command.partition("@")[0].lower()
        msg = await self.initial(message)
        await self.safe(msg, actor, self.route(msg, actor, target, args[0].strip() if args else ""))

    async def safe(self, message, actor, coro):
        try:
            await coro
        except ServiceError as exc:
            metrics.failure(type(exc).__name__)
            log.debug("telegram_request_failed service=%s status=%s", exc.service, exc.status)
            await self.display(message, str(exc), keys([[back()]]))
        except (ValidationError, ValueError):
            metrics.failure("invalid_request")
            await self.display(message, "Проверьте параметры запроса.", keys([[back()]]))
        except TimeoutError:
            metrics.failure("timeout")
            await self.display(message, "Сервис отвечает слишком долго. Проверьте очередь, если запрос уже принят.",
                               keys([[back()]]))
        except Exception as exc:
            metrics.failure(type(exc).__name__)
            log.warning("telegram_operation_failed type=%s actor=%s", type(exc).__name__, actor.key)
            await self.display(message, "Не удалось получить ответ сервиса.", keys([[back()]]))

    async def route(self, msg, actor, target, value=""):
        metrics.route("command_" + target if target in DIRECT or target in COMMANDS else "command")
        self.waiting.pop(actor.key, None)
        if target == "start":
            return await self.display(msg, "MediaBot · напишите название фильма или сериала.", menu())
        if target == "help":
            return await self.display(msg, HELP, menu())
        if target == "premieres":
            return await self.show_premieres(msg, actor, DiscoveryRequest())
        if target == "assistant":
            return await self.display(msg, "Напишите запрос или пришлите голосовое сообщение. "
                                      "Например, «Что появилось в медиатеке за неделю?»", keys([[back()]]))
        if target == "cancel":
            await self.media_lists.clear(actor)
            await self.clear_search_context(actor, clear_focus=True)
            await self.ops.db.cancel(actor.key)
            return await self.display(msg, "Ожидающие подтверждения отменены.", menu())
        if target == "reset":
            await self.media_lists.clear(actor)
            await self.clear_search_context(actor)
            self.premiere_pagers.pop(actor.key, None)
            await self.ops.db.reset(actor.key)
            return await self.display(msg, "История диалога очищена.", menu())
        if target == "batch":
            if value:
                return await self.media_lists.start(msg, actor, parse_media_list(value, explicit=True))
            if actor.admin:
                self.waiting[actor.key] = ("batch", time.monotonic() + 180)
            else:
                return await self.display(msg, "Загрузку списка может подтвердить администратор Telegram.")
            return await self.display(msg, LIST_PROMPT)
        if target in SEARCH:
            if value:
                return await self.search(msg, actor, target, value)
            self.waiting[actor.key] = (target, time.monotonic() + 180)
            more = [[button("Индексаторы", "m:indexers")]] if target == "releases" else []
            return await self.display(msg, "Введите название или часть названия.", keys(more + [[back()]]))
        if target == "scan":
            return await self.confirmation(msg, await self.ops.call(actor, "scan_library", {}, can_propose=True))
        if target == "settings":
            return await self.settings(msg, actor, "main")
        if target == "notifications":
            return await self.notifications(msg, actor)
        if target == "library":
            rows = [[button("Искать в медиатеке", "m:library-search"), button("Недавно добавленное", "m:recent")]]
            rows += [[button(title, "l:" + name)] for name, title in LIBRARY_MODES.items()]
            return await self.display(msg, "Медиатека Jellyfin", keys(rows + [[back()]]))
        if target == "missing":
            return await self.display(msg, "Выберите каталог", keys([
                [button("Фильмы", "a:movie:missing"), button("Сериалы", "a:series:missing")], [back()]]))
        if target == "recommend" and (request := discovery_request(value)):
            return await self.show_premieres(msg, actor, request)
        if target in DIRECT:
            tool, args, title, kind = DIRECT[target]
            action = ("query", (tool, args, title, kind, target))
            return await self.query(msg, actor, action[1])
        if await self.media_lists.text(msg, actor, f"/{target} {value}".strip(), folder_only=True):
            return
        return await self.display(msg, "Команда недоступна. /help покажет список команд.", menu())

    async def search(self, msg, actor, target, value):
        if is_availability_question(value):
            return await self.ask_text(msg, actor, value)
        if target == "search" and (parsed := parse_media_list(value)) is not None:
            return await self.media_lists.start(msg, actor, parsed)
        if target == "search" and (DOWNLOAD_COMMAND.match(value.strip()) or redownload_from_text(value)):
            return await self.process_text(msg, actor, value)
        if request := discovery_request(value, target):
            return await self.show_premieres(msg, actor, request)
        if request := description_search(value, target):
            return await self.show_description_search(msg, actor, request, value)
        if target == "search":
            request = request_from_text(value, force=True)
            if request:
                if MOVIE_LOOKUP.match(value) and request.kind == "movie" and not request.root and not request.quality:
                    return await self.lookup_movie(msg, actor, request, value)
                return await self.guided(msg, actor, request, fallback=(value, False))
            return await self.ask_text(msg, actor, value)
        if target == "releases":
            return await self.query(msg, actor, ("find_releases", {"kind": "indexers", "query": value},
                                                 "Релизы Prowlarr", "release", target))
        if target == "library-search":
            return await self.query(msg, actor, ("library", {"query": value}, "Результаты Jellyfin", "jelly", target))
        if request_from_text(value, force=True) is None:
            return await self.ask_text(msg, actor, value, media_kind=target)
        args = {"kind": target, "query": value}
        match = re.fullmatch(r"(.+?)\s+\(?(18\d\d|19\d\d|20\d\d|21\d\d)\)?", value)
        if match:
            args.update(query=match[1], year=int(match[2]))
        return await self.query(msg, actor, ("search_media", args, "Результаты поиска", "find-" + target, target))

    async def lookup_movie(self, msg, actor, request, text, *, dialogue=None, voice=False):
        metrics.route("movie_catalog")
        dialogue = dialogue or await self.ops.db.start_dialogue(actor.key, "media")
        exact, similar = await self.ops.acquisition.lookup(request)
        # A partial title can surface a confirmed catalogue card. It cannot itself select a download.
        found = exact or [(kind, row) for kind, row in similar if any(
            partial_title(request.title, name) for name in catalog_titles(row))]
        if not found:
            resolved, related = await self.resolve_catalogue_title(msg, request, similar)
            latest = await self.ops.db.dialogue(actor.key)
            if not latest or latest.topic != dialogue.topic:
                return
            found = resolved or [(kind, row) for kind, row in related if kind == "movie"]
            if not found:
                reply = "Не удалось подтвердить фильм в Radarr. Уточните название или год выпуска."
                await self.ops.db.remember(actor.key, self.ai.redact.text(text), reply, topic=dialogue.topic)
                shown = await self.display(msg, reply, keys([[back()]]))
                await self.speak_reply(msg, actor, reply, voice=voice)
                return shown
            if not resolved:
                return await self.movie_choices(msg, actor, [row for _, row in found], "Подтвердите фильм")
            exact = resolved
        if len(found) == 1:
            return await self.show_catalog_movie(msg, actor, dialogue, found[0][1],
                                                 intro="" if exact else "Близкое совпадение", user_text=text, voice=voice)
        return await self.movie_choices(msg, actor, [row for _, row in found], "Выберите фильм")

    async def resolve_catalogue_title(self, msg, request, nearby):
        related = []
        if request.kind != "series" and (sequel := sequel_title(request.title)):
            base, year = sequel
            base_year = year or request.year
            matches, _ = await self.ops.movie_sequels(base, base_year)
            if matches:
                return list({movie["tmdbId"]: ("movie", movie) for _, movie in matches}.values())[:4], []
            base_title = f"{base} ({base_year})" if base_year else base
            request = replace(request, title=f"продолжение фильма {base_title}", kind="movie", year=None)
        if request.kind != "series" and (subject := MOVIE_SUBJECT.fullmatch(request.title)):
            exact, similar = await self.ops.acquisition.lookup(replace(request, title=subject[1], kind="movie"))
            related = [(kind, row) for kind, row in (*exact, *similar) if any(
                partial_title(subject[1], name) for name in catalog_titles(row))]
        if not self.ai.configured:
            return [], related
        await self.display(msg, "Уточняю название через нейросеть…")
        question = m.MediaTitle(query=request.title, year=request.year)
        titles = await self.ai.corrected_titles(question, request.kind, [series_label(row) for _, row in related or nearby],
                                               for_search=True)
        lookups = await asyncio.gather(*(self.ops.acquisition.lookup(replace(request, title=title)) for title in titles),
                                       return_exceptions=True)
        anchors = {(kind, row[self.ops.arr[kind].external]) for kind, row in related}
        found = {}
        for result in lookups:
            if isinstance(result, ServiceError):
                continue
            if isinstance(result, BaseException):
                raise result
            exact, _ = result
            for kind, row in exact:
                key = kind, row[self.ops.arr[kind].external]
                if not anchors or key in anchors:
                    found[key] = (kind, row)
        return list(found.values())[:4], related

    async def movie_choices(self, msg, actor, movies, title):
        choices = [(movie, reference) for movie in movies if (reference := self.ops.media_reference("movie", movie))]
        rows = [[self.option(actor, series_label(movie)[:60], "catalog-movie", reference)]
                for movie, reference in choices]
        pictures = []
        if msg is not None and hasattr(msg, "edit_media"):
            posters = await asyncio.gather(*(self.search_poster("movie", movie) for movie, _ in choices))
            pictures = [(number, poster) for number, poster in enumerate(posters, 1) if poster]
        if pictures:
            lines = [f"{number}. {series_label(movie)}" for number, (movie, _) in enumerate(choices, 1)]
            title = "\n".join([title, *lines])
        return await self.media_card(msg, actor, title, keys(rows + [[back()]]), pictures)

    def movie_monitor_button(self, actor, movie):
        enabled = bool(movie.get("monitored"))
        return self.option(actor, "Выключить мониторинг" if enabled else "Включить мониторинг", "media",
                           {"kind": "movie", "target": movie["id"], "operation": "monitor", "monitored": not enabled})

    async def show_catalog_movie(self, msg, actor, dialogue, movie, *, intro="", user_text="", voice=False):
        reference = self.ops.media_reference("movie", movie)
        if reference:
            await self.ops.db.set_dialogue_media(actor.key, dialogue.topic, reference)
        lines = [*([intro] if intro else []), series_label(movie)]
        today = datetime.now(ZoneInfo(self.ops.c.timezone)).date()
        for field, name in (("inCinemas", "В кино"), ("digitalRelease", "Цифровой релиз"),
                            ("physicalRelease", "На носителях")):
            if day := premiere_day(movie.get(field)):
                scheduled = " (запланировано)" if day > today else ""
                lines.append(f"{name} · {day:%d.%m.%Y}{scheduled}")
        if movie.get("id"):
            lines.append("Radarr · файл импортирован" if movie.get("hasFile") else "Radarr · в каталоге, файла нет")
            if quality := arr_quality_name(movie.get("movieFile") or {}):
                lines.append(f"Текущее качество · {quality}")
            lines.append("Мониторинг включён" if movie.get("monitored") else "Мониторинг выключен")
        elif reference:
            lines.append("Источник · каталог Radarr / TMDB")
        text = "\n".join(lines)
        if user_text:
            await self.ops.db.remember(actor.key, self.ai.redact.text(user_text), self.ai.redact.text(text),
                                       topic=dialogue.topic)
        rows = [[back()]]
        if reference:
            rows.insert(0, [button("TMDB", url=f"https://www.themoviedb.org/movie/{reference.external_id}")])
            if actor.admin:
                if reference.item_id:
                    rows.insert(0, [self.movie_monitor_button(actor, movie)])
                label, action = ("Скачать заново", "catalog-redownload") if movie.get("hasFile") else (
                    "Найти релизы", "catalog-releases")
                rows.insert(0, [self.option(actor, label, action, reference)])
        poster = await self.search_poster("movie", movie) if msg is not None and hasattr(msg, "edit_media") else None
        shown = await self.media_card(msg, actor, with_overview(text, movie), keys(rows), [(None, poster)] if poster else ())
        await self.speak_reply(msg, actor, text, voice=voice)
        return shown

    async def show_sequel(self, msg, actor, title, year, text, *, voice=False):
        metrics.route("movie_sequel")
        dialogue = await self.ops.db.start_dialogue(actor.key, "media")
        matches, available = await self.ops.movie_sequels(title, year)
        if len(matches) == 1:
            base, movie = matches[0]
            return await self.show_catalog_movie(msg, actor, dialogue, movie,
                intro=f"Продолжение «{series_label(base)}» по данным коллекции Radarr", user_text=text, voice=voice)
        if matches:
            movies = list({movie["tmdbId"]: movie for _, movie in matches}.values())
            return await self.movie_choices(msg, actor, movies[:8], "Более поздние фильмы из той же коллекции")
        message = (f"В доступной коллекции Radarr нет подтверждённого продолжения для «{title}». "
                   "Если известно его название, напишите его." if available else
                   "Radarr сейчас недоступен. Повторите поиск продолжения позже.")
        await self.ops.db.remember(actor.key, self.ai.redact.text(text), message, topic=dialogue.topic)
        shown = await self.display(msg, message, keys([[back()]]))
        await self.speak_reply(msg, actor, message, voice=voice)
        return shown

    async def check_catalog_title(self, msg, actor, dialogue, reference, *, text="", voice=False):
        metrics.route("verify_catalog")
        item = await self.ops.refresh_media(reference)
        if item is None:
            return await self.display(msg, f"Не удалось подтвердить «{reference.title}» в каталоге. Укажите точное название.")
        if reference.kind == "movie":
            return await self.show_catalog_movie(msg, actor, dialogue, item, user_text=text, voice=voice)
        if current := self.ops.media_reference("series", item):
            await self.ops.db.set_dialogue_media(actor.key, dialogue.topic, current)
        lines = [series_label(item)]
        if item.get("id"):
            for season in await self.ops.series_file_counts(item):
                lines.append(f"Сезон {season['number']} · файлов {season['episodes_with_file']} из {season['total_episodes']}")
        reply = "\n".join(lines)
        shown = await self.display(msg, reply, keys([[back()]]))
        await self.speak_reply(msg, actor, reply, voice=voice)
        return shown

    async def show_premieres(self, msg, actor, request):
        metrics.route("premieres")
        dialogue = await self.ops.db.start_dialogue(actor.key, "media")
        catalogs = {}
        results = await recent_premieres(self.ops, actor, request, catalogs=catalogs)
        return await self.show_cards(msg, actor, results, request, catalogs=catalogs, dialogue=dialogue)

    async def show_description_search(self, msg, actor, request, text, *, voice=False):
        if request.kind == "movie" and len(request.query) <= 180 and MOVIE_SUBJECT.fullmatch(request.query.strip(" .!?")):
            title, year = title_and_year(request.query)
            return await self.lookup_movie(msg, actor, Request(title, "movie", year), text, voice=voice)
        if request.kind is None:
            dialogue = await self.ops.db.start_dialogue(actor.key, "media") if " с " in request.query.casefold() else None
            return await self.ask_text(msg, actor, text, voice=voice, dialogue=dialogue)
        metrics.route("description_search")
        dialogue = await self.ops.db.start_dialogue(actor.key, "media")
        await self.display(msg, "Уточняю название и проверяю каталоги…")
        results = await self.ai.find_by_description(actor, request)
        return await self.show_cards(msg, actor, results, dialogue=dialogue)

    async def show_cards(self, msg, actor, results, request=None, *, catalogs=None, dialogue=None):
        if dialogue and len(results.items) == 1:
            item = results.items[0]
            if item.identity.isascii() and item.identity.isdecimal() and int(item.identity) > 0:
                await self.ops.db.set_dialogue_media(actor.key, dialogue.topic, MediaReference(
                    item.kind, int(item.identity), item.title, item.release_year))
        pager = PremierePager(request, results, time.monotonic() + PREMIERE_SESSION_SECONDS, catalogs=catalogs or {})
        if not results.items and not pager.can_expand:
            self.premiere_pagers.pop(actor.key, None)
            return await self.display(msg, results.text(), keys([[back()]]))
        self.premiere_pagers[actor.key] = pager
        return await self.next_premieres(msg, actor, pager)

    def premiere_more(self, actor, pager, label="Искать ещё"):
        return self.option(actor, label, "premiere-more", (pager, pager.page + 1))

    async def next_premieres(self, msg, actor, pager, expected_page=None):
        async with pager.lock:
            current = self.premiere_pagers.get(actor.key)
            if current is not pager or time.monotonic() >= pager.expires:
                if expected_page is None:
                    notice = ("Подборка устарела. Спросите о новинках ещё раз." if pager.request else
                              "Подборка устарела. Повторите запрос.")
                    return await self.display(msg, notice)
                return
            if expected_page is not None and pager.page != expected_page:
                return
            exhausted = pager.page > 0 and pager.offset >= len(pager.results.items)
            if exhausted and not pager.can_expand:
                notice = ("Все подходящие новинки уже показаны." if pager.request else
                          "Все подходящие варианты уже показаны.")
                return await self.display(msg, notice, keys([[back()]]))
            if expected_page is not None:
                msg = await self.initial(msg)
            if exhausted:
                older = await recent_premieres(self.ops, actor, pager.request, before=pager.results.period_start,
                                               catalogs=pager.catalogs)
                if older.period_start is None:
                    more = self.premiere_more(actor, pager, "Повторить поиск")
                    await self.display(msg, older.text(), keys([[more, back()]]))
                    pager.page += 1
                    pager.expires = time.monotonic() + PREMIERE_SESSION_SECONDS
                    return
                pager.seen.update(key for item in pager.results.items for key in premiere_keys(item))
                new_items = tuple(item for item in older.items if pager.seen.isdisjoint(premiere_keys(item)))
                pager.results = replace(older, items=new_items)
                pager.offset = 0
            await self.premiere_page(msg, actor, pager)
            pager.page += 1
            pager.expires = time.monotonic() + PREMIERE_SESSION_SECONDS

    def premiere_buttons(self, actor, item, *, details=True):
        trailer, link = item.trailer()
        rows = [[self.option(actor, "Подробнее", "premiere-details", item)] if details else []]
        rows[0].append(button(trailer, url=link))
        actions = []
        if item.identity.isascii() and item.identity.isdecimal() and self.ops.arr[item.kind].endpoint.url:
            if actor.admin and not (item.in_catalog or item.jellyfin_id):
                actions.append(self.option(actor, "Добавить", "choose-profile", (item.kind, int(item.identity), False)))
            actions.append(self.option(actor, "Найти релизы", "premiere-releases", item))
        if actions:
            rows.append(actions)
        if not details and item.jellyfin_id and (link := self.ops.jelly.link(item.jellyfin_id)):
            rows.append([button("Открыть в Jellyfin", url=link)])
        return rows

    async def premiere_page(self, msg, actor, pager):
        results, offset = pager.results, pager.offset
        items = results.items[offset:offset + PREMIERE_PAGE_SIZE]
        if not items:
            rows = [[self.premiere_more(actor, pager)]] if pager.can_expand else []
            return await self.display(msg, results.text(), keys(rows + [[back()]]))
        posters, countries, translations = await asyncio.gather(
            asyncio.gather(*(premiere_poster(self.ops, item) for item in items)),
            premiere_countries(self.ops.jelly.http, items),
            self.ai.translate_overviews(item.overview for item in items),
        )
        for index, (item, poster) in enumerate(zip(items, posters, strict=True)):
            item = replace(item, countries=item.countries or countries.get(index, ()),
                           overview=translations.get(item.overview, item.overview))
            first = index == 0
            last = index == len(items) - 1
            heading = f"{results.title} · стр. {pager.page + 1}" if pager.page else results.title
            parts = [heading] if first else []
            parts.append("\n".join([item.label(), *item.facts()]))
            if item.overview:
                parts.append(shorten(item.overview, width=280, placeholder="…"))
            if last and offset == 0 and results.notes:
                parts.append("\n".join(results.notes))
            caption = self.ai.redact.text("\n\n".join(parts))
            buttons = self.premiere_buttons(actor, item)
            if last and (offset + len(items) < len(results.items) or pager.can_expand):
                buttons.append([self.premiere_more(actor, pager)])
            markup = keys(buttons)
            if poster:
                image = BufferedInputFile(poster, filename="poster.jpg")
                try:
                    if first:
                        await msg.edit_media(InputMediaPhoto(media=image, caption=caption), reply_markup=markup)
                    else:
                        await msg.answer_photo(image, caption=caption, reply_markup=markup, disable_notification=True)
                except TelegramAPIError as exc:
                    log.info("premiere_poster_delivery_failed type=%s", type(exc).__name__)
                else:
                    pager.offset += 1
                    continue
            if first:
                await self.display(msg, caption, markup)
            else:
                await msg.answer(caption, reply_markup=markup, link_preview_options=NO_PREVIEW,
                                 disable_notification=True)
            pager.offset += 1

    async def premiere_details(self, msg, actor, item):
        lines = [item.label(), *item.facts()]
        if item.original_title and item.original_title != item.title:
            lines.append(f"Оригинальное название · {item.original_title[:185]}")
        if item.genres:
            lines.append("Жанры · " + ", ".join(item.genres)[:180])
        if item.minutes:
            lines.append(f"Длительность · {item.minutes} мин")
        if item.overview:
            lines.extend(("", item.overview))
        return await msg.answer(self.ai.redact.text("\n".join(lines)),
                                reply_markup=keys(self.premiere_buttons(actor, item, details=False)),
                                link_preview_options=NO_PREVIEW)

    async def premiere_releases(self, msg, actor, item):
        service = self.ops.arr[item.kind]
        rows = await service.lookup(f"{PROVIDERS[item.kind]}:{item.identity}")
        match = next((row for row in rows if str(row.get(service.external)) == item.identity), None)
        if not match:
            raise ServiceError(service.kind, "позиция не найдена в каталоге")
        request = Request(item.title, item.kind, item.release_year)
        return await self.guided(await self.initial(msg), actor, request, (item.kind, match))

    @staticmethod
    def pack_release(release):
        data = asdict(release)
        if release.offer:
            data["offer"]["plan"] = release.offer.plan.model_dump(mode="json")
        return data

    @staticmethod
    def restore_release(data):
        data = dict(data)
        if offer := data.get("offer"):
            data["offer"] = ReleaseOffer(offer["text"], m.AcquisitionPlan.model_validate(offer["plan"]))
        return ReleaseDetail(**data)

    async def save_search_context(self, actor, draft):
        if self.guides.get(actor.key) is not draft:
            return
        await self.ops.db.save_search_context(actor.key, {
            "request": asdict(draft.request),
            "selected": draft.selected,
            "proposal": draft.proposal,
            "offer": draft.offer,
            "releases": [self.pack_release(row) for row in draft.releases],
            "missing_seasons": draft.missing_seasons,
            "batch_results": {n: [self.pack_release(row) for row in result.releases]
                              for n, result in draft.batch_results.items()},
            "batch_choices": {n: self.pack_release(row) for n, row in draft.batch_choices.items()},
            "choices": draft.choices,
            "can_redownload": draft.can_redownload,
            "monitor_only": draft.monitor_only,
            "version_messages": sorted(draft.version_cards.message_ids),
            "topic": draft.topic,
            "revision": draft.revision,
        })

    async def current_search_context(self, actor):
        draft = self.guides.get(actor.key)
        if draft is not None:
            return draft
        saved = await self.ops.db.search_context(actor.key)
        if saved is None:
            return None
        fields = saved["request"]
        fields["seasons"] = tuple(fields.get("seasons") or ())
        selected = tuple(saved["selected"]) if saved.get("selected") else None
        request = Request(**fields)
        if not selected and not request.redownload and (repeat := redownload_from_text(request.title)):
            request = replace(request, title=repeat.title, redownload=True)
        draft = SearchDraft(request, selected, topic=saved.get("topic", ""), revision=saved.get("revision", ""))
        draft.proposal = saved.get("proposal")
        draft.offer = saved.get("offer", "")
        draft.releases = tuple(map(self.restore_release, saved.get("releases", ())))
        draft.missing_seasons = tuple(saved.get("missing_seasons", ()))
        draft.batch_results = {int(n): SearchResult("", tuple(map(self.restore_release, rows)))
                               for n, rows in saved.get("batch_results", {}).items()}
        draft.batch_choices = {int(n): self.restore_release(row) for n, row in saved.get("batch_choices", {}).items()}
        draft.choices = tuple(tuple(row) for row in saved.get("choices", ()))
        draft.can_redownload = bool(saved.get("can_redownload"))
        draft.monitor_only = bool(saved.get("monitor_only"))
        draft.version_cards.message_ids.update(saved.get("version_messages", ()))
        if draft.proposal:
            expires = await self.ops.db.pending_confirmation(actor.key, draft.proposal)
            if expires is not None:
                draft.offer_expires = time.monotonic() + max(0, expires - time.time())
        return self.guides.setdefault(actor.key, draft)

    async def clear_search_context(self, actor, *, clear_focus=False):
        self.guides.pop(actor.key, None)
        await self.ops.db.clear_search_context(actor.key)
        dialogue = await self.ops.db.dialogue(actor.key)
        if dialogue and dialogue.mode == "guide":
            if dialogue.media and not clear_focus:
                await self.ops.db.start_dialogue(actor.key, "media", topic=dialogue.topic, media=dialogue.media)
            else:
                await self.ops.db.start_dialogue(actor.key, "general")

    async def activate_guide(self, actor, draft):
        dialogue = await self.ops.db.dialogue(actor.key)
        if draft.topic and dialogue and dialogue.topic == draft.topic and dialogue.mode == "guide":
            return False
        reference = self.ops.media_reference(*draft.selected) if draft.selected else None
        dialogue = await self.ops.db.start_dialogue(actor.key, "guide", topic=draft.topic, media=reference)
        draft.topic = dialogue.topic
        if not draft.revision:
            draft.revision = secrets.token_urlsafe(7)
        return True

    async def guided(self, msg, actor, request, selected=None, *, fallback=None, resolve_title=False,
                     reuse_releases=False, intro="", user_text=""):
        old = await self.current_search_context(actor)
        library_action = request.missing_seasons or request.monitor_seasons is not None or bool(request.seasons)
        matches = None
        if (fallback and not resolve_title and request.kind != "movie" and selected is None and request.title
                and request.season is None and self.ai.configured):
            focus = await self.ops.db.dialogue(actor.key)
            try:
                if library_action:
                    series = await self.ops.find_library_series(request.title, request.year)
                    matches = ([("series", row) for row in series[:4]], [])
                else:
                    matches = await self.ops.acquisition.lookup(request)
            except ServiceError:
                pass
            if self.guides.get(actor.key) is not old:
                return
            latest = await self.ops.db.dialogue(actor.key)
            if (focus.topic if focus else None) != (latest.topic if latest else None):
                return await self.display(msg, "Начат другой диалог. Повторите поиск, чтобы вернуться к нему.")
            if not matches or not matches[0]:
                nearby = [(kind, row) for kind, row in (matches[1] if matches else ())
                          if row.get(self.ops.arr[kind].external) and any(
                              partial_title(request.title, name) for name in catalog_titles(row))]
                if nearby:
                    matches = ([], nearby)
                else:
                    text, voice = fallback
                    return await self.ask_text(msg, actor, text, voice=voice, media_kind=request.kind)
        metrics.route("guided_download")
        if library_action and not request.title:
            last = await self.ops.db.last_series(actor.key)
            if old and old.selected and old.selected[0] == "series" and (
                    not last or same_title(last["title"], old.selected[1]["title"])):
                selected = old.selected
                request = replace(request, title=selected[1]["title"], year=selected[1].get("year"),
                                  root=request.root or old.request.root, profile=request.profile or old.request.profile,
                                  quality=request.quality or ("" if request.preferred_quality else old.request.quality),
                                  preferred_quality=request.preferred_quality or ("" if request.quality else old.request.preferred_quality),
                                  no_hdr=request.no_hdr or old.request.no_hdr)
            elif request.missing_seasons and old and old.request.missing_seasons and old.request.title and not old.selected:
                request = replace(request, title=old.request.title, year=old.request.year)
            elif last:
                request = replace(request, title=last["title"], year=last["year"])
        draft = SearchDraft(request, selected, reuse_releases=reuse_releases)
        if old and (old.selected and old.selected == selected or same_title(old.request.title, request.title)
                    or request.redownload and old.request.redownload and not old.request.title):
            draft.poster_ids = old.poster_ids
            draft.version_cards = old.version_cards
            draft.topic = old.topic
        if selected and (reference := self.ops.media_reference(*selected)):
            focus = await self.ops.db.dialogue(actor.key)
            if focus and focus.media and (focus.media.kind, focus.media.external_id) == (reference.kind, reference.external_id):
                draft.topic = focus.topic
        if old and draft.version_cards is not old.version_cards:
            await self.clear_version_cards(actor, old, keep=getattr(msg, "message_id", None))
        self.guides[actor.key] = draft
        await self.activate_guide(actor, draft)
        if old and old.proposal:
            await self.ops.db.cancel(actor.key, old.proposal)
        await self.save_search_context(actor, draft)
        if selected is not None and library_action and selected[0] == "series":
            current = await self.ops.arr["series"].collection()
            actual = next((row for row in current if row.get("tvdbId") == selected[1].get("tvdbId")), None)
            if actual is None:
                selected = None
            else:
                selected = ("series", actual)
        if selected is None:
            if request.redownload and not request.title:
                prompt = "Какой фильм или сериал перекачать? Напишите название и желаемое разрешение."
                if user_text:
                    await self.ops.db.remember(actor.key, self.ai.redact.text(user_text), prompt, topic=draft.topic)
                return await self.display(msg, prompt)
            if matches is not None:
                exact, similar = matches
            elif library_action:
                if not request.title:
                    if request.monitor_seasons is not None:
                        prompt = "Для какого сериала изменить мониторинг? Напишите название."
                    elif request.seasons:
                        prompt = "У какого сериала искать эти сезоны? Напишите название."
                    else:
                        prompt = "У какого сериала найти недостающие сезоны? Напишите название."
                    return await self.display(msg, prompt)
                series = await self.ops.find_library_series(request.title, request.year, allow_suggestions=True)
                exact, similar = [("series", row) for row in series[:4]], []
            else:
                exact, similar = await self.ops.acquisition.lookup(request)
            if self.guides.get(actor.key) is not draft:
                return
            if not exact and not library_action and (resolve_title or request.kind == "movie"):
                exact, related = await self.resolve_catalogue_title(msg, request, similar)
                latest = await self.ops.db.dialogue(actor.key)
                if self.guides.get(actor.key) is not draft or not latest or latest.topic != draft.topic:
                    return
                similar = related or similar
            choices = exact or similar
            if not choices:
                if library_action:
                    return await self.display(msg, f"Не нашёл «{request.title}» среди сериалов в Sonarr. Уточните название.")
                return await self.display(msg, "Не нашёл название. Попробуйте указать оригинал или год.")
            if len(exact) != 1:
                draft.choices = tuple(choices)
                await self.save_search_context(actor, draft)
                return await self.choose_version(msg, actor, draft)
            selected = exact[0]
        kind, item = selected
        request = replace(request, title=item["title"] if kind == "movie" else request.title,
                          kind=kind, year=item.get("year") or None)
        draft.request, draft.selected = request, selected
        await self.save_search_context(actor, draft)
        if reference := self.ops.media_reference(kind, item):
            await self.ops.db.set_dialogue_media(actor.key, draft.topic, reference)
        if kind == "series":
            await self.ops.db.remember_series(actor.key, item)
        return await self.finish_guided(msg, actor, draft, intro=intro, user_text=user_text)

    async def finish_guided(self, msg, actor, draft, *, intro="", user_text=""):
        await self.clear_version_cards(actor, draft, keep=getattr(msg, "message_id", None))
        if self.guides.get(actor.key) is not draft:
            return
        kind, item = draft.selected
        request = draft.request
        if not actor.admin:
            text = f"{series_label(item)}. Загрузки подтверждает администратор."
            return await self.show_selected(msg, actor, draft, text)
        if request.monitor_seasons is not None:
            proposal = await self.ops.call(actor, "media_action",
                                           {"kind": "series", "target": item["id"], "operation": "monitor",
                                            "all_seasons": True, "monitored": request.monitor_seasons},
                                           can_propose=True)
            token = proposal["подтверждение"]
            if self.guides.get(actor.key) is not draft:
                await self.ops.db.cancel(actor.key, token)
                return
            draft.proposal, draft.offer = token, proposal["действие"]
            draft.offer_expires = time.monotonic() + self.ops.c.confirmation_seconds
            await self.save_search_context(actor, draft)
            return await self.show_search_result(msg, actor, draft)
        if request.seasons:
            known = {row["seasonNumber"] for row in item.get("seasons") or [] if row["seasonNumber"] > 0}
            invalid = [str(n) for n in request.seasons if known and n not in known]
            if invalid:
                return await self.display(msg, f"{series_label(item)}\nВ Sonarr отсутствуют сезоны " + ", ".join(invalid) + ".")
            return await self.find_all_seasons(msg, actor, draft)
        if request.missing_seasons and request.season is None:
            return await self.show_missing_seasons(msg, actor, draft, item)
        if kind == "series":
            seasons = sorted({s["seasonNumber"] for s in item.get("seasons") or [] if s["seasonNumber"] > 0})
            if request.season is None and not seasons:
                request = replace(request, monitor_download=True)
                draft.request = request
            elif request.season is None and len(seasons) == 1:
                request = replace(request, season=seasons[0])
                draft.request = request
                await self.save_search_context(actor, draft)
            elif request.season is None or seasons and request.season not in seasons:
                buttons = [self.option(actor, str(season), "guided-season", (draft, season))
                           for season in seasons] if len(seasons) <= 6 else []
                rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
                known = " Доступны " + ", ".join(map(str, seasons)) + "." if len(seasons) > 6 else ""
                return await self.show_selected(msg, actor, draft,
                                                f"{item['title']} · напишите номер или перечислите сезоны.{known}",
                                                keys(rows) if rows else None)
        await self.progress_card(msg, f"Ищу раздачу для «{item['title']}»…")
        result = await self.ops.acquisition.propose(actor, request, kind, item, reuse_releases=draft.reuse_releases)
        if self.guides.get(actor.key) is not draft:
            if result.proposal:
                await self.ops.db.cancel(actor.key, result.proposal)
            return
        draft.proposal = result.proposal
        draft.monitor_only = result.preferred is None and result.monitoring is not None
        draft.offer = result.text
        draft.releases = result.releases
        draft.can_redownload = result.can_redownload
        draft.offer_expires = time.monotonic() + self.ops.c.confirmation_seconds
        await self.save_search_context(actor, draft)
        if user_text:
            await self.ops.db.remember(actor.key, self.ai.redact.text(user_text), self.ai.redact.text(result.text),
                                       topic=draft.topic)
        return await self.show_search_result(msg, actor, draft, intro=intro)

    async def show_missing_seasons(self, msg, actor, draft, series, *, notice=""):
        stats = await self.ops.series_file_counts(series)
        if self.guides.get(actor.key) is not draft:
            return
        title = series_label(series)
        if not stats:
            return await self.display(msg, f"{title}\nSonarr пока не вернул данные о файлах сезонов.")
        missing = [season for season in stats if season["episodes_with_file"] < season["total_episodes"]]
        draft.missing_seasons = tuple(season["number"] for season in missing)
        await self.save_search_context(actor, draft)
        if not missing:
            return await self.display(msg, f"{title}\nВсе сезоны уже скачаны.")
        if draft.request.auto_seasons and not notice:
            return await self.find_all_seasons(msg, actor, draft)
        empty = ", ".join(str(s["number"]) for s in missing if not s["episodes_with_file"])
        partial = ", ".join(f'{s["number"]} ({s["episodes_with_file"]} из {s["total_episodes"]})'
                            for s in missing if s["episodes_with_file"])
        lines = [title]
        if empty:
            lines.append(f"Сезоны без файлов — {empty}.")
        if partial:
            lines.append(f"Частично скачаны — {partial}.")
        if notice:
            lines.append(notice)
        lines.append("Для ручного поиска выберите сезон. Автоподбор проверит все недостающие сезоны.")
        buttons = [self.option(actor, str(number), "guided-season", (draft, number))
                   for number in draft.missing_seasons] if len(missing) <= 12 else []
        if not buttons:
            lines.append("Для ручного поиска напишите номер сезона.")
        rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
        rows.append([self.option(actor, "Автоподбор всех сезонов", "guided-auto", (draft, None))])
        await self.ops.db.remember(actor.key, f"Найти недостающие сезоны {title}", "\n".join(lines), topic=draft.topic)
        return await self.display(msg, "\n".join(lines), keys(rows))

    async def find_all_seasons(self, msg, actor, draft):
        if draft.searching_all:
            return await self.display(msg, "Автоподбор уже выполняется.")
        if draft.proposal and draft.offer_expires > time.monotonic():
            return await self.show_search_result(msg, actor, draft)
        draft.searching_all = True
        draft.request = replace(draft.request, auto_seasons=True)
        await self.save_search_context(actor, draft)
        series = draft.selected[1]
        seasons = draft.request.seasons or draft.missing_seasons
        scope = "сезонов " + ", ".join(map(str, seasons)) if draft.request.seasons else "недостающих сезонов"
        try:
            await self.progress_card(msg, f"Ищу раздачи {scope} «{series_label(series)}»…")
            if draft.reuse_releases:
                results = await self.ops.acquisition.preview_seasons(actor, draft.request, series, seasons, reuse_releases=True)
            else:
                results = await self.ops.acquisition.preview_seasons(actor, draft.request, series, seasons)
            if self.guides.get(actor.key) is not draft:
                return
            draft.batch_results = {season: result for season, _, result in results
                                   if isinstance(result, SearchResult) and result.releases}
            draft.batch_choices = {season: release for season, release, _ in results if release}
            by_error = {}
            for season, _, reason in results:
                if isinstance(reason, ServiceError):
                    by_error.setdefault(str(reason), []).append(str(season))
            errors = [f"Сезоны {', '.join(numbers)} · {reason}" for reason, numbers in by_error.items()]
            if not draft.batch_choices and not draft.batch_results:
                status = "\n".join(errors)
                if draft.request.seasons:
                    status = status or f"Подходящих раздач для {scope} не найдено."
                    draft.offer = f"«{series_label(series)}»\n{status}"
                    return await self.show_search_result(msg, actor, draft)
                return await self.show_missing_seasons(msg, actor, draft, series,
                                                      notice=status or "Автоподбор не нашёл подходящих раздач.")
            return await self.show_batch_result(msg, actor, draft, errors=errors)
        finally:
            draft.searching_all = False

    async def show_batch_result(self, msg, actor, draft, *, errors=()):
        series = draft.selected[1]
        found = sorted(draft.batch_choices.items())
        plans = [release.offer.plan for _, release in found]
        lines = [series_label(series), f"Медиатека · {series.get('path') or 'Sonarr'}",
                 f"Подобрано сезонов · {len(plans)} · {disk_size(sum(p.size for p in plans))}"]
        for season, release in found:
            lines.append(f"Сезон {season} · {release.quality or 'качество не указано'} · {disk_size(release.size)}"
                         f" · {release.indexer} · {release.title[:100]}")
            if release.status.startswith("Ручной выбор"):
                lines.append(release.status)
        unavailable = [str(n) for n in (draft.request.seasons or draft.missing_seasons)
                       if n not in draft.batch_choices]
        if unavailable:
            lines.append("Подходящие раздачи не найдены для сезонов " + ", ".join(unavailable) + ".")
        lines.extend(errors)
        categories = dict.fromkeys(plan.import_category for plan in plans if plan.import_category)
        if categories:
            names = ", ".join(f"«{name}»" for name in categories)
            lines.append(f"Загрузки через Prowlarr получат категорию qBittorrent {names}.")
        if draft.batch_results:
            lines.append("Откройте сезон для ручного выбора раздачи.")
        previous = draft.proposal
        if previous:
            await self.ops.db.cancel(actor.key, previous)
        if self.guides.get(actor.key) is not draft or draft.proposal != previous:
            return
        draft.proposal, draft.offer, draft.monitor_only = None, "\n".join(lines), False
        if plans:
            proposal = await self.ops.propose(actor, "guided_batch", {"plans": [plan.model_dump() for plan in plans]},
                                              draft.offer)
            if self.guides.get(actor.key) is not draft:
                await self.ops.db.cancel(actor.key, proposal["подтверждение"])
                return
            draft.proposal = proposal["подтверждение"]
            draft.offer_expires = time.monotonic() + self.ops.c.confirmation_seconds
        await self.save_search_context(actor, draft)
        return await self.show_search_result(msg, actor, draft)

    async def search_poster(self, kind, item):
        try:
            async with asyncio.timeout(6):
                data = await self.ops.arr[kind].poster(item)
        except (ServiceError, TimeoutError):
            return
        caption = self.ai.redact.text(series_label(item))[:1000]
        return InputMediaPhoto(media=BufferedInputFile(data, filename="poster.jpg"), caption=caption)

    def poster_identity(self, kind, item):
        return kind, item[self.ops.arr[kind].external]

    async def show_search_poster(self, msg, actor, draft, *, repeat=False, text=None, markup=None):
        if self.guides.get(actor.key) is not draft or not draft.selected:
            return False
        identity = self.poster_identity(*draft.selected)
        if not repeat and identity in draft.poster_ids:
            return False
        poster = await self.search_poster(*draft.selected)
        if not poster or self.guides.get(actor.key) is not draft or not repeat and identity in draft.poster_ids:
            return False
        if text:
            caption = self.ai.redact.text(text)
            if len(caption) > 1000:
                return False
            poster.caption = caption
        try:
            await msg.edit_media(poster, reply_markup=markup)
        except TelegramAPIError as exc:
            log.info("search_poster_delivery_failed type=%s", type(exc).__name__)
            return False
        draft.poster_ids.add(identity)
        return True

    async def show_selected(self, msg, actor, draft, text, markup=None):
        if not draft.selected:
            return await self.media_card(msg, actor, text, markup)
        kind, item = draft.selected
        title = series_label(item)
        if title not in text:
            text = f"«{title}»\n{text}"
        poster = await self.search_poster(kind, item) if msg is not None and hasattr(msg, "edit_media") else None
        if self.guides.get(actor.key) is draft:
            return await self.media_card(msg, actor, with_overview(text, item), markup, [(None, poster)] if poster else ())

    async def choose_version(self, msg, actor, draft, *, requested=False):
        posters = await asyncio.gather(*(self.search_poster(*choice) for choice in draft.choices)) if msg is not None else ()
        async with draft.version_cards.lock:
            if self.guides.get(actor.key) is not draft:
                return
            lines = [f"«{draft.request.title}» · выберите версию или напишите год выпуска."]
            rows = []
            for number, (kind, item) in enumerate(draft.choices, 1):
                label_ = f"{number}. {series_label(item)} · {'сериал' if kind == 'series' else 'фильм'}"
                rows.append([self.option(actor, label_, "guided-choice", (draft, (kind, item)))])
                lines.append(label_[:95])
                if synopsis := overview(item, width=115):
                    lines.append(synopsis)
            pictures = [(number, poster) for number, poster in enumerate(posters, 1) if poster]
            if requested and not pictures:
                lines.append("Постеры пока недоступны.")
            card = await self.media_card(msg, actor, "\n".join(lines), keys(rows), pictures)
            draft.version_cards.remember(card)
            if isinstance(current := getattr(card, "message_id", None), int):
                await self.remove_version_cards(actor, draft.version_cards, keep=current)
            await self.save_search_context(actor, draft)

    async def clear_version_cards(self, actor, draft, *, keep):
        cards = draft.version_cards
        async with cards.lock:
            if self.guides.get(actor.key) is not draft:
                return
            await self.remove_version_cards(actor, cards, keep=keep)

    async def remove_version_cards(self, actor, cards, *, keep):
        message_ids = sorted(cards.message_ids - {keep})
        for start in range(0, len(message_ids), 100):
            batch = message_ids[start:start + 100]
            try:
                await self.bot.delete_messages(chat_id=actor.user, message_ids=batch, request_timeout=5)
            except TelegramAPIError as exc:
                log.info("version_card_cleanup_failed type=%s", type(exc).__name__)
            else:
                cards.message_ids.difference_update(batch)

    async def show_search_result(self, msg, actor, draft, *, intro=""):
        metrics.route("guide_result", default=True)
        rows = []
        if draft.proposal:
            if draft.offer_expires <= time.monotonic():
                if draft.batch_choices:
                    return await self.show_batch_result(msg, actor, draft)
                selected_offer = next((release.offer for release in draft.releases if release.offer
                                       and release.offer.text == draft.offer), None)
                if selected_offer:
                    return await self.choose_release(msg, actor, draft, selected_offer)
                return await self.guided(msg, actor, draft.request, draft.selected)
            label_ = "Включить мониторинг" if draft.monitor_only else (
                "Подтвердить" if draft.request.monitor_seasons is not None else "Скачать")
            rows.append([button(label_, "c:" + draft.proposal), button("Отмена", "x:" + draft.proposal)])
        if draft.request.redownload and draft.request.kind == "movie" and not draft.proposal and not (
                draft.request.quality or draft.request.preferred_quality):
            qualities = list(dict.fromkeys(release.quality for release in draft.releases
                                           if release.offer and re.fullmatch(r"\d+p", release.quality)))
            buttons = [self.option(actor, quality, "guided-quality", (draft, quality)) for quality in qualities]
            rows.extend(buttons[index:index + 4] for index in range(0, len(buttons), 4))
        if draft.releases:
            rows.append([self.option(actor, f"Релизы · {len(draft.releases)}", "guided-releases", (draft, 0))])
        if draft.batch_results:
            buttons = [self.option(actor, f"Релизы · сезон {season}", "guided-batch-releases", (draft, (season, 0)))
                       for season in draft.batch_results]
            rows.extend([buttons[i:i + 2] for i in range(0, len(buttons), 2)])
        if draft.can_redownload:
            rows.append([self.option(actor, "Скачать заново", "guided-redownload", (draft, None))])
        if actor.admin and draft.selected and draft.selected[0] == "movie" and draft.selected[1].get("id") and not draft.monitor_only:
            rows.append([self.movie_monitor_button(actor, draft.selected[1])])
        markup = keys(rows) if rows else None
        text = f"{intro}\n\n{draft.offer}" if intro else draft.offer
        if draft.selected:
            return await self.show_selected(msg, actor, draft, text, markup)
        return await self.display(msg, text, markup)

    async def show_releases(self, msg, actor, draft, page, *, season=None):
        metrics.route("guide_releases", default=True)
        page_size = 2
        start = page * page_size
        catalog = draft.batch_results[season].releases if season is not None else draft.releases
        releases = catalog[start:start + page_size]
        if not releases:
            return await self.display(msg, "Подробностей о раздачах пока нет.")
        title = f"Релизы · {draft.request.title}"
        if season is not None:
            title += f" · сезон {season}"
        body = "\n\n".join(release_summary(release, n) for n, release in enumerate(releases, start + 1))
        nav = []
        nav_action = "guided-releases" if season is None else "guided-batch-releases"
        if page:
            nav.append(self.option(actor, "‹", nav_action, (draft, page - 1 if season is None else (season, page - 1))))
        if start + page_size < len(catalog):
            nav.append(self.option(actor, "Дальше ›", nav_action, (draft, page + 1 if season is None else (season, page + 1))))
        direct = season is None and actor.admin and (await self.ops.db.preferences(actor.key)).get("direct_release") is True
        verb, action = ("Скачать №", "guided-release-now") if direct else ("Выбрать ", "guided-release")
        if season is not None:
            buttons = [self.option(actor, f"Выбрать {n}", "guided-batch-choice", (draft, (season, release)))
                       for n, release in enumerate(releases, start + 1) if release.offer]
        else:
            buttons = [self.option(actor, f"{verb}{n}", action, (draft, release.offer))
                       for n, release in enumerate(releases, start + 1) if release.offer]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        return await self.show_selected(msg, actor, draft, title + "\n\n" + body, keys(rows + [
            nav, [self.option(actor, "‹ Назад к результату", "guided-result", (draft, None))],
        ]))

    async def choose_release(self, msg, actor, draft, offer, *, download=False):
        download = download and actor.admin and (await self.ops.db.preferences(actor.key)).get("direct_release") is True
        if self.guides.get(actor.key) is not draft:
            return
        if draft.offer == offer.text and draft.proposal and draft.offer_expires > time.monotonic():
            if download:
                return await self.handle_callback(msg, actor, "c:" + draft.proposal)
            return await self.show_search_result(msg, actor, draft)
        previous = draft.proposal
        proposal = await self.ops.acquisition.confirm(actor, offer)
        if self.guides.get(actor.key) is not draft or draft.proposal != previous:
            await self.ops.db.cancel(actor.key, proposal)
            return
        draft.proposal, draft.offer = proposal, offer.text
        draft.monitor_only = False
        draft.offer_expires = time.monotonic() + self.ops.c.confirmation_seconds
        if previous:
            await self.ops.db.cancel(actor.key, previous)
        await self.save_search_context(actor, draft)
        if self.guides.get(actor.key) is draft:
            if download:
                return await self.handle_callback(msg, actor, "c:" + proposal)
            await self.show_search_result(msg, actor, draft)

    async def query(self, msg, actor, plan):
        tool, args, title, kind, target = plan
        result = await self.ops.call(actor, tool, args)
        if kind == "calendar" and isinstance(result, dict):
            if any(isinstance(v, dict) for v in result.values()):
                return await self.display(msg, title + "\n\n" + render(result),
                                          keys([[button("Завтра", "m:schedule"), back()]]))
            result = [row for rows in result.values() for row in rows]
            result.sort(key=lambda row: row.get("airDateUtc") or row.get("digitalRelease") or row.get("physicalRelease") or "")
        if isinstance(result, list):
            token = self.ops.store(actor, "page", (title, kind, result, plan))
            return await self.page(msg, actor, token, 0)
        rows = [[self.option(actor, "Обновить", "query", plan), back()]]
        if target == "status":
            rows.insert(0, [button("Диски", "m:disk"), button("Индексаторы", "m:indexers")])
        if target == "files":
            rows.insert(0, [button("Проверить импорт", "m:organize"), button("Диски", "m:disk")])
        if target == "disk":
            content = disk_overview(result)
        elif target == "status":
            content = "\n".join(f"{name} · {value.removeprefix(name + ': ')}" for name, value in result.items())
        else:
            content = render(result)
        return await self.display(msg, title + "\n\n" + content, keys(rows))

    async def page(self, msg, actor, token, page):
        title, kind, items, plan = self.ops.resolve(actor, "page", token)
        chunk = items[page*5:page*5+5]
        format_row = history_preview if kind == "jelly-history" else preview
        text = title + "\n\n" + ("\n\n".join(format_row(row, page*5+i+1) for i, row in enumerate(chunk)) or
                                  "Ничего не найдено.")
        detail = [button(f"Подробнее {page*5+i+1}", f"d:{token}:{page*5+i}") for i, row in enumerate(chunk)
                  if isinstance(row, dict)]
        rows = [detail[i:i+2] for i in range(0, len(detail), 2)]
        if page or (page+1)*5 < len(items):
            rows.append(([button("‹", f"p:{token}:{page-1}")] if page else [])
                        + ([button("Другие варианты ›", f"p:{token}:{page+1}")] if (page+1)*5 < len(items) else []))
        if plan:
            tool, args, _, _, target = plan
            rows.append([self.option(actor, "Обновить", "query", plan), back()])
            if kind in {"movie", "series"} and tool == "manage_catalog":
                rows.append([button(ARR_MODES[view], f"a:{kind}:{view}") for view in ("queue", "history", "missing")])
                rows.append([button(ARR_MODES[view], f"a:{kind}:{view}") for view in ("cutoff", "profiles", "roots")])
                rows.append([button("Искать в каталоге", "m:" + kind)])
                if args.get("view") in {"list", "queue", "history", "missing", "cutoff"}:
                    current = args.get("page", 1)
                    nav = []
                    if current > 1:
                        nav.append(self.option(actor, "Предыдущая страница", "query",
                                               (tool, args | {"page": current-1}, title, kind, target)))
                    if len(items) >= 25 and current < 100:
                        nav.append(self.option(actor, "Следующая страница", "query",
                                               (tool, args | {"page": current+1}, title, kind, target)))
                    rows.append(nav)
            if target == "downloads":
                rows.append([button("Скорость", "m:speed"), self.option(actor, "Ошибки", "query",
                             ("downloads", {"view": "errors"}, "Ошибки загрузок", "downloads", ""))])
            if target in {"calendar", "schedule"}:
                rows.append([button("Завтра", "m:schedule"), button("Неделя", "m:calendar")])
        else:
            rows.append([back()])
        return await self.display(msg, text, keys(rows))

    async def details(self, msg, actor, token, index):
        _, kind, rows, _ = self.ops.resolve(actor, "page", token)
        if not 0 <= index < len(rows):
            raise ServiceError("Бот", "позиция отсутствует")
        data = rows[index]
        if kind == "find-movie" and data.get("id") and data.get("tmdbId"):
            kind = "movie"
        detail_buttons = []
        footer = [button("‹ К списку", f"p:{token}:{index // 5}"), back()]
        if data.get("Id") and data.get("SupportsRemoteControl") and actor.admin:
            detail_buttons.append([self.option(actor, name, "play", (data["Id"], cmd))
                                   for name, cmd in (("Пауза", "Pause"), ("Продолжить", "Unpause"), ("Стоп", "Stop"))])
        if data.get("Id") and data.get("Name"):
            last_played = (data.get("просмотр") or {}).get("LastPlayedDate")
            data = await self.ops.call(actor, "library", {"mode": "detail", "target": data["Id"]})
            if kind == "jelly-history" and last_played:
                data.setdefault("просмотр", {})["LastPlayedDate"] = view_time(last_played)
            item_id = data["Id"]
            if data.get("ссылка"):
                detail_buttons.append([button("Открыть в Jellyfin", url=data["ссылка"])])
            detail_buttons.append([self.option(actor, "Похожие", "query", (
                "library", {"mode": "similar", "target": item_id}, "Похожие в Jellyfin", "jelly", ""))])
            detail_buttons.append([self.option(actor, "Постер", "poster", item_id)])
        if data.get("выбор") and actor.admin:
            detail_buttons.append([self.option(actor, "Добавить в очередь", "grab", data["выбор"])])
        if data.get("hash") and actor.admin:
            detail_buttons.append([self.option(actor, "Пауза", "torrent", (data["hash"], "pause")),
                                   self.option(actor, "Продолжить", "torrent", (data["hash"], "resume")),
                                   self.option(actor, "Проверить", "torrent", (data["hash"], "recheck"))])
        if kind in {"find-movie", "find-series"} and actor.admin:
            k = kind.removeprefix("find-")
            ext = data.get("tmdbId" if k == "movie" else "tvdbId")
            if ext:
                detail_buttons.append([self.option(actor, "Выбрать качество и добавить", "choose-profile", (k, ext, True))])
        catalog_kind = kind.removeprefix("find-")
        if catalog_kind in {"movie", "series"}:
            external = data.get("tmdbId" if catalog_kind == "movie" else "tvdbId")
            if external:
                detail_buttons.append([self.option(actor, "Постер", "arr-poster", (catalog_kind, external))])
        if kind == "movie" and data.get("id") and (reference := self.ops.media_reference("movie", data)):
            actions = [self.option(actor, "Найти релизы", "query",
                                   ("find_releases", {"kind": "movie", "target": data["id"]}, "Релизы Radarr", "release", ""))]
            if actor.admin and data.get("hasFile"):
                actions.append(self.option(actor, "Скачать заново", "catalog-redownload", reference))
            detail_buttons.append(actions)
        if kind == "series" and data.get("id") and data.get("tvdbId"):
            detail_buttons.append([self.option(actor, "Серии", "query",
                                   ("manage_catalog", {"kind": "series", "view": "episodes", "target": data["id"]},
                                    "Эпизоды", "episode", ""))])
        if kind == "episode" and data.get("id"):
            detail_buttons.append([self.option(actor, "Найти релизы", "query",
                                   ("find_releases", {"kind": "series", "target": data["id"]}, "Релизы Sonarr", "release", ""))])
        if actor.admin and kind in {"movie", "series"} and data.get("id") and (
                data.get("tmdbId") if kind == "movie" else data.get("tvdbId")):
            item = data["id"]
            action = {"kind": kind, "target": item}
            monitoring = self.movie_monitor_button(actor, data) if kind == "movie" else self.option(
                actor, "Изменить мониторинг", "media", action | {"operation": "monitor", "monitored": not data.get("monitored", True)})
            detail_buttons += [
                [self.option(actor, "Запустить поиск", "media", action | {"operation": "search"}),
                 self.option(actor, "Обновить метаданные", "media", action | {"operation": "refresh"})],
                [self.option(actor, "Сменить профиль", "change-profile", (kind, item)),
                 self.option(actor, "Удаление…", "media-delete", action)],
                [monitoring],
            ]
            if kind == "series" and data.get("seasons"):
                detail_buttons.append([self.option(actor, "Сезоны", "seasons", (item, data["seasons"]))])
        if actor.admin and data.get("hash"):
            detail_buttons.append([self.option(actor, "Принудительный старт", "torrent", (data["hash"], "force")),
                                   self.option(actor, "Удаление…", "torrent-delete", data["hash"])])
        return await self.display(msg, render(data), keys(detail_buttons + [footer]))

    async def ui(self, msg, actor, token):
        action, value = self.ops.resolve(actor, "ui", token)
        if action in {"guided-choice", "guided-season", "guided-releases", "guided-result", "guided-release",
                      "guided-release-now", "guided-batch-releases", "guided-batch-choice",
                      "guided-auto", "guided-redownload", "guided-quality"}:
            draft, selected = value
            if self.guides.get(actor.key) is not draft:
                raise ServiceError("Поиск", "выбор устарел. Повторите запрос")
            if await self.activate_guide(actor, draft):
                await self.save_search_context(actor, draft)
            if action == "guided-choice":
                return await self.guided(msg, actor, draft.request, selected)
            if action == "guided-result":
                return await self.show_search_result(msg, actor, draft)
            if action == "guided-releases":
                return await self.show_releases(msg, actor, draft, selected)
            if action == "guided-batch-releases":
                season, page = selected
                return await self.show_releases(msg, actor, draft, page, season=season)
            if action == "guided-batch-choice":
                season, release = selected
                draft.batch_choices[season] = release
                return await self.show_batch_result(msg, actor, draft)
            if action in {"guided-release", "guided-release-now"}:
                return await self.choose_release(msg, actor, draft, selected, download=action == "guided-release-now")
            if action == "guided-auto":
                return await self.find_all_seasons(msg, actor, draft)
            if action == "guided-redownload":
                return await self.guided(msg, actor, replace(draft.request, redownload=True), draft.selected)
            if action == "guided-quality":
                request = replace(draft.request, quality=selected, preferred_quality="")
                return await self.guided(msg, actor, request, draft.selected, reuse_releases=True)
            redownload = draft.request.redownload and draft.request.season in {None, selected}
            return await self.guided(msg, actor, replace(draft.request, season=selected, seasons=(), redownload=redownload),
                                     draft.selected)
        if action == "query":
            return await self.query(msg, actor, value)
        if action in {"catalog-movie", "catalog-releases", "catalog-redownload"}:
            if action != "catalog-movie":
                request = Request(value.title, value.kind, value.year, redownload=action == "catalog-redownload")
                return await self.download_reference(msg, actor, value, request=request)
            dialogue = await self.ops.db.start_dialogue(actor.key, "media", media=value)
            return await self.check_catalog_title(msg, actor, dialogue, value)
        if action == "premiere-more":
            await self.next_premieres(msg, actor, *value)
            if msg.reply_markup:
                rows = [[entry for entry in row if entry.callback_data != "u:" + token]
                        for row in msg.reply_markup.inline_keyboard]
                try:
                    await msg.edit_reply_markup(reply_markup=keys(rows))
                except TelegramBadRequest as exc:
                    log.info("premiere_page_button_update_failed type=%s", type(exc).__name__)
            return
        if action == "premiere-details":
            return await self.premiere_details(msg, actor, value)
        if action == "premiere-releases":
            return await self.premiere_releases(msg, actor, value)
        if action == "voice-models":
            return await self.voice_models(msg, actor, *value)
        if action == "voice-model":
            backend, voice = value
            if backend not in voice_sources(self.ops.c, "tts"):
                return await self.settings(msg, actor, "voice")
            key = voice_key(self.ops.c, backend)
            settings = m.Preferences.model_validate({key: voice})
            await self.ops.db.update_preferences(actor.key, settings.model_dump(exclude_unset=True))
            return await self.settings(msg, actor, "voice")
        if action == "jelly-profiles":
            return await self.jelly_profiles(msg, actor, page=value)
        if action == "jelly-profile":
            if value != "default" and not any(uid == value for uid, _ in await self.ops.jelly.user_profiles(refresh=True)):
                return await self.jelly_profiles(msg, actor, notice="Профиль больше недоступен.")
            await self.ops.db.update_preferences(actor.key, {"jellyfin_user": value})
            return await self.jelly_profiles(msg, actor)
        if action == "upload-categories":
            draft, offset = value
            return await self.upload_categories(msg, actor, draft, offset)
        if action == "upload-category":
            draft, category = value
            return await self.confirmation(msg, await self.ops.prepare_upload(actor, draft, category))
        if action == "import-page":
            kind, offset = value
            return await self.import_settings(msg, actor, kind, offset)
        if action == "import-category":
            kind, category = value
            await self.ops.set_import_category(actor, kind, category)
            return await self.import_settings(msg, actor, kind)
        if action == "poster":
            item = m.Library(mode="detail", target=value).target
            data = await self.ops.jelly.poster(item)
            await msg.answer_photo(BufferedInputFile(data, filename="poster.jpg"))
            return
        if action == "arr-poster":
            kind, external = value
            data = await self.ops.arr_poster(kind, external)
            await msg.answer_photo(BufferedInputFile(data, filename="poster.jpg"))
            return
        if action == "grab":
            result = await self.ops.call(actor, "grab_release", {"token": value}, can_propose=True)
        elif action == "torrent":
            hash_, op = value
            result = await self.ops.call(actor, "torrent_action", {"target": hash_, "operation": op}, can_propose=True)
        elif action == "play":
            session, cmd = value
            result = await self.ops.call(actor, "playback", {"session": session, "command": cmd}, can_propose=True)
        elif action == "media":
            result = await self.ops.call(actor, "media_action", value, can_propose=True)
        elif action == "media-delete":
            return await self.display(msg, "Что удалить?", keys([
                [self.option(actor, "Запись в каталоге", "media", value | {"operation": "delete"})],
                [self.option(actor, "Запись и файлы", "media", value | {"operation": "delete", "delete_files": True})],
                [back()],
            ]))
        elif action == "torrent-delete":
            return await self.display(msg, "Что удалить?", keys([
                [self.option(actor, "Торрент", "torrent-remove", {"target": value, "operation": "delete"})],
                [self.option(actor, "Торрент и файлы", "torrent-remove",
                             {"target": value, "operation": "delete", "delete_files": True})],
                [back()],
            ]))
        elif action == "torrent-remove":
            result = await self.ops.call(actor, "torrent_action", value, can_propose=True)
        elif action == "change-profile":
            kind, target = value
            profiles = await self.ops.call(actor, "manage_catalog", {"kind": kind, "view": "profiles"})
            return await self.display(msg, "Выберите профиль качества", keys([
                [self.option(actor, row["name"], "media",
                             {"kind": kind, "target": target, "operation": "profile", "profile_id": row["id"]})]
                for row in profiles[:20]] + [[back()]]))
        elif action == "seasons":
            target, seasons = value
            return await self.display(msg, "Управление сезонами", keys([
                [self.option(actor, f"Действия · сезон {row['seasonNumber']}", "season-options", (target, row))]
                for row in seasons[:30]] + [[back()]]))
        elif action == "season-options":
            target, row = value
            season = row["seasonNumber"]
            vals = {"kind": "series", "target": target, "season": season}
            return await self.display(msg, f"Сезон {season}", keys([
                [self.option(actor, "Показать серии", "query", (
                    "manage_catalog", vals | {"view": "episodes"}, "Эпизоды", "episode", ""))],
                [self.option(actor, "Запустить поиск", "media", vals | {"operation": "search"})],
                [self.option(actor, "Изменить мониторинг", "media", vals |
                             {"operation": "monitor", "monitored": not row.get("monitored", True)})],
                [back()],
            ]))
        elif action == "choose-profile":
            kind, ext, monitored = value
            profiles = await self.ops.call(actor, "manage_catalog", {"kind": kind, "view": "profiles"})
            rows = [[self.option(actor, row["name"], "choose-root", (kind, ext, row["id"], monitored))]
                    for row in profiles[:20]]
            return await self.display(msg, "Выберите профиль качества", keys(rows + [[back()]]))
        elif action == "choose-root":
            kind, ext, profile, monitored = value
            roots = await self.ops.call(actor, "manage_catalog", {"kind": kind, "view": "roots"})
            rows = [[self.option(actor, row["path"], "add-media", (kind, ext, profile, row["id"], monitored))]
                    for row in roots[:20] if row.get("accessible") is not False]
            return await self.display(msg, "Выберите корневой каталог", keys(rows + [[back()]]))
        elif action == "add-media":
            kind, ext, profile, root, monitored = value
            result = await self.ops.call(actor, "add_media", {"kind": kind, "external_id": ext, "profile_id": profile,
                                                             "root_id": root, "monitored": monitored}, can_propose=True)
        else:
            raise ServiceError("Бот", "действие недоступно")
        return await self.confirmation(msg, result)

    async def confirmation(self, msg, proposal, intro=""):
        second = "повторить" in proposal
        token = proposal.get("подтверждение") or proposal["повторить"]
        title = "Подтвердите удаление физических файлов" if second else "Действие ожидает подтверждения"
        text = (intro + "\n\n" if intro else "") + title + "\n\n" + proposal["действие"]
        return await self.display(msg, text, keys([[button("Удалить файлы" if second else "Подтвердить",
                                                            ("y:" if second else "c:") + token),
                                                   button("Отменить", ("x2:" if second else "x:") + token)]]))

    async def settings(self, msg, actor, section):
        if section == "schedule":
            return await self.notifications(msg, actor)
        prefs = await self.ops.db.preferences(actor.key)
        speech = {mode: voice_sources(self.ops.c, mode) for mode in ("stt", "tts")}
        order = voice_priority(speech["tts"], prefs.get("tts_priority"))
        backend = order[0] if order else "local"
        default = self.cloud_voice.default_voice() if backend == "api" else self.ops.c.tts_voice
        active = prefs.get(voice_key(self.ops.c, backend)) or default
        title, markup = settings_screen(prefs, section, speech=speech, active_voice=active,
                                        language=self.ops.c.language, jellyfin_configured=bool(self.ops.c.jellyfin.url),
                                        admin=actor.admin, upload_default=self.ops.c.qb_upload,
                                        import_kinds=tuple(kind for kind, service in self.ops.arr.items()
                                                           if self.ops.c.prowlarr.url and service.endpoint.url))
        return await self.display(msg, title, markup)

    async def import_settings(self, msg, actor, kind, offset=0):
        if not (actor.telegram and actor.admin):
            raise ServiceError("Бот", "категории импорта настраивает администратор")
        categories = sorted(await self.ops.import_choices(kind), key=lambda name: (name.casefold(), name))
        saved = (await self.ops.db.preferences("app:import")).get(kind)
        active = saved if saved in categories else categories[0] if len(categories) == 1 else None
        service = self.ops.arr[kind].kind
        rows = [[self.option(actor, ("✓ " if name == active else "") + name, "import-category", (kind, name))]
                for name in categories[offset:offset + 12]]
        navigation = [self.option(actor, text, "import-page", (kind, index))
                      for text, index in (("‹", offset - 12), ("›", offset + 12)) if 0 <= index < len(categories)]
        if navigation:
            rows.append(navigation)
        title = f"Категория импорта · {service}"
        if not categories:
            title += "\nЗадайте одну и ту же категорию qBittorrent в Prowlarr и " + service + "."
        return await self.display(msg, title, keys(rows + [[button("‹ Торренты", "s:torrents")]]))

    async def jelly_profiles(self, msg, actor, *, page=0, notice=""):
        profiles = await self.ops.jelly.user_profiles()
        if not profiles:
            return await self.display(msg, "Нет активных пользователей Jellyfin.", keys([[button("‹ Медиа", "s:media")]]))
        prefs = await self.ops.db.preferences(actor.key)
        choice = prefs.get("jellyfin_user")
        current = (await self.ops.jelly.user(actor.user)).get("userId")
        auto = choice == "default" or (choice is None and not self.ops.c.jellyfin_users.get(actor.user))
        rows = [[self.option(actor, ("✓ " if auto else "") + "По умолчанию · " + profiles[0][1][:45],
                             "jelly-profile", "default")]]
        first = page * 12
        rows.extend([self.option(actor, ("✓ " if not auto and current == uid else "") + name[:60], "jelly-profile", uid)]
                    for uid, name in profiles[first:first + 12])
        nav = []
        if page:
            nav.append(self.option(actor, "‹", "jelly-profiles", page - 1))
        if first + 12 < len(profiles):
            nav.append(self.option(actor, "›", "jelly-profiles", page + 1))
        rows.extend((nav, [button("‹ Медиа", "s:media")]))
        return await self.display(msg, "Профиль Jellyfin" + ("\n\n" + notice if notice else ""), keys(rows))

    async def voice_models(self, msg, actor, backend=None, models=None, page=0):
        configured = voice_sources(self.ops.c, "tts")
        prefs = await self.ops.db.preferences(actor.key)
        if backend is None:
            backend = next(iter(voice_priority(configured, prefs.get("tts_priority"))), None)
        if backend not in configured:
            return await self.settings(msg, actor, "voice")
        notice = ""
        if models is None:
            try:
                language = prefs.get("stt_language") or self.ops.c.language
                voices = await (self.cloud_voice.voices(language) if backend == "api" else available_voices(self.ops.c))
                models = tuple(voices.items())
            except ServiceError:
                models = ()
                notice = "Список голосов сейчас недоступен."
            if not models and not notice:
                notice = "Сервер синтеза не сообщил установленные голоса."
        selected = prefs.get(voice_key(self.ops.c, backend))
        default = self.cloud_voice.default_voice() if backend == "api" else self.ops.c.tts_voice
        label = "По умолчанию" + (f" · {default[:48]}" if default else "")
        rows = [[self.option(actor, ("✓ " if not selected else "") + label, "voice-model", (backend, None))]]
        first = page * 12
        rows.extend([self.option(actor, ("✓ " if name == selected else "") + label[:70], "voice-model", (backend, name))]
                    for name, label in models[first:first + 12])
        nav = []
        if page:
            nav.append(self.option(actor, "‹", "voice-models", (backend, models, page - 1)))
        if first + 12 < len(models):
            nav.append(self.option(actor, "›", "voice-models", (backend, models, page + 1)))
        if nav:
            rows.append(nav)
        rows.append([button("‹ Голос", "s:voice")])
        text = f"Голос для ответов · {configured[backend]}"
        return await self.display(msg, text + ("\n\n" + notice if notice else ""), keys(rows))

    async def change_setting(self, msg, actor, action):
        self.waiting.pop(actor.key, None)
        page, _, value = action.partition(":")
        if page == "edit" and value in OPTIONS:
            return await self.prompt_for_setting(msg, actor, value)
        if page == "presets" and value in PRESETS:
            prefs = await self.ops.db.preferences(actor.key)
            return await self.display(msg, *preset_screen(value, prefs))
        if page == "pick":
            field, _, choice = value.partition(":")
            return await self.pick_preference(msg, actor, field, choice)
        if page == "import" and value in self.ops.arr:
            return await self.import_settings(msg, actor, value)
        if page == "audio" and value == "list":
            return await self.prompt_for_setting(msg, actor, "preferred_voiceovers", show_voiceovers=True)
        if page == "audio" and value in {"ru", "original", "any"}:
            await self.save_preferences(actor, {"audio_preference": value})
        if page == "voice" and value == "list":
            return await self.voice_models(msg, actor)
        if page == "voice" and value in {"list-local", "list-api"}:
            return await self.voice_models(msg, actor, value.removeprefix("list-"))
        if page == "voice" and (match := re.fullmatch(r"(stt|tts)-(local|api)", value)):
            mode, backend = match.groups()
            if len(voice_sources(self.ops.c, mode)) == 2:
                await self.ops.db.update_preferences(actor.key, {mode + "_priority": backend})
        if page == "voice" and value == "toggle":
            prefs = await self.ops.db.preferences(actor.key)
            await self.ops.db.update_preferences(actor.key, {"voice_reply": not prefs.get("voice_reply", False)})
        if page in {"voice", "voice-language"} and value in SPEECH_LANGUAGES:
            await self.ops.db.update_preferences(actor.key, {"stt_language": value})
            return await self.settings(msg, actor, "voice-language")
        if page == "jellyfin":
            return await self.jelly_profiles(msg, actor)
        if page == "confirmation":
            if not (actor.telegram and actor.admin):
                raise ServiceError("Бот", "подтверждения настраивает администратор")
            if value in {"enable", "disable"}:
                await self.ops.db.update_preferences(actor.key, {"direct_release": value == "disable"})
        if page == "torrents":
            if not (actor.telegram and actor.admin):
                raise ServiceError("Бот", "прямую загрузку настраивает администратор")
            if value in {"enable", "disable"}:
                await self.ops.db.update_preferences(actor.key, {"qb_upload": value == "enable"})
        if page in {"main", "media", "video", "advanced", "schedule", "favorites", "audio", "voice", "voice-language",
                    "assistant", "confirmation", "torrents"}:
            return await self.settings(msg, actor, page)
        return await self.settings(msg, actor, "main")

    async def pick_preference(self, msg, actor, field, choice):
        if field not in PRESETS or len(choice) > 5:
            return await self.settings(msg, actor, "main")
        prefs = await self.ops.db.preferences(actor.key)
        selected = list(prefs.get(field) or [])
        if choice == "clear":
            selected = []
        elif choice.isascii() and choice.isdigit() and int(choice) < len(PRESETS[field]):
            item = PRESETS[field][int(choice)]
            if item in selected:
                selected.remove(item)
            elif len(selected) < 15:
                selected.append(item)
        prefs = await self.save_preferences(actor, {field: selected})
        return await self.display(msg, *preset_screen(field, prefs))

    async def prompt_for_setting(self, msg, actor, field, *, notice="", show_voiceovers=False):
        self.waiting[actor.key] = ("pref:" + field, time.monotonic() + 180)
        return await self.display(msg, *preference_prompt(field, notice=notice, show_voiceovers=show_voiceovers))

    async def setting_value(self, msg, actor, field, text):
        if field == "preferred_voiceovers" and wants_voiceover_list(text):
            return await self.prompt_for_setting(msg, actor, field, show_voiceovers=True)
        try:
            values = preference_input(field, text)
        except UnknownVoiceovers as exc:
            names = ", ".join(exc.names)[:180]
            return await self.prompt_for_setting(msg, actor, field, notice=f"Не удалось распознать «{names}».")
        except (ValueError, ValidationError):
            return await self.prompt_for_setting(msg, actor, field, notice="Проверьте значение.")
        await self.save_preferences(actor, values)
        return await self.settings(msg, actor, settings_parent(field))

    async def save_preferences(self, actor, values):
        prefs = await self.ops.db.update_preferences(actor.key, values)
        if values.keys() & {"preferred_voiceovers", "audio_preference", "preferred", "quality_priority", "min_seeds", "max_movie_gib",
                            "max_episode_gib", "preferred_groups", "avoid_groups"}:
            await self.media_lists.expire_review(actor)
            draft = await self.current_search_context(actor)
            if draft and draft.request.monitor_seasons is None:
                if draft.proposal:
                    await self.ops.db.cancel(actor.key, draft.proposal)
                updated = SearchDraft(draft.request, draft.selected)
                self.guides[actor.key] = updated
                await self.save_search_context(actor, updated)
        return prefs

    async def notifications(self, msg, actor, toggle=None):
        self.waiting.pop(actor.key, None)
        prefs = await self.ops.db.preferences(actor.key)
        enabled = set(prefs.get("notifications", []))
        if toggle in CATEGORIES:
            enabled.symmetric_difference_update({toggle})
            await self.ops.db.update_preferences(actor.key, {"notifications": sorted(enabled)})
        buttons = [button(("✓ " if item in enabled else "○ ") + LABELS[item], "n:" + item) for item in CATEGORIES]
        rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        rows.extend([setting_button(field, prefs)] for field in SCHEDULE)
        return await self.display(msg, "Уведомления", keys(rows + [[button("‹ Настройки", "s:main")]]))

    async def callback(self, event: CallbackQuery, actor):
        msg = event.message
        if not isinstance(msg, Message):
            await event.answer("Сообщение недоступно.")
            return
        await event.answer()
        await self.safe(msg, actor, self.handle_callback(msg, actor, event.data))

    async def handle_callback(self, msg, actor, data):
        action, _, value = data.partition(":")
        metrics.route("callback_" + action if action in {"m", "s", "n", "l", "a", "u", "g", "b", "p", "d", "x", "x2", "c", "y"}
                      else "callback")
        if action == "m":
            return await self.route(msg, actor, value)
        if action == "s":
            return await self.change_setting(msg, actor, value)
        if action == "n":
            return await self.notifications(msg, actor, value)
        if action == "b":
            return await self.media_lists.callback(msg, actor, value)
        if action == "l" and value in LIBRARY_MODES:
            kind = "jelly-history" if value == "history" else "jelly"
            return await self.query(msg, actor, ("library", {"mode": value}, LIBRARY_MODES[value], kind, ""))
        if action == "a":
            kind, _, view = value.partition(":")
            if view in ARR_MODES:
                return await self.query(msg, actor, ("manage_catalog", {"kind": kind, "view": view}, ARR_MODES[view], kind, ""))
        if action in {"u", "g"}:
            if action == "g":
                revision, separator, token = value.partition(":")
                if not separator:
                    revision, token = "", revision
                try:
                    self.ops.resolve(actor, "ui", token)
                except ServiceError:
                    draft = await self.current_search_context(actor)
                    if draft and draft.revision == revision:
                        if await self.activate_guide(actor, draft):
                            await self.save_search_context(actor, draft)
                        if draft.offer:
                            return await self.show_search_result(msg, actor, draft)
                        if draft.choices:
                            return await self.choose_version(msg, actor, draft)
                        return await self.guided(msg, actor, draft.request, draft.selected)
                    raise
                return await self.ui(msg, actor, token)
            return await self.ui(msg, actor, value)
        if action in {"p", "d"}:
            token, _, index = value.partition(":")
            if index.isdigit() and int(index) < 200:
                return await (self.page if action == "p" else self.details)(msg, actor, token, int(index))
        if action in {"x", "x2"}:
            draft = await self.current_search_context(actor)
            if draft and draft.proposal == value:
                await self.clear_search_context(actor)
            await self.ops.db.cancel(actor.key, value)
            return await self.media_card(msg, actor, "Подтверждение отменено.", keys([[back()]]))
        if action in {"c", "y"}:
            draft = await self.current_search_context(actor)
            guided = draft and draft.proposal == value
            if guided:
                metrics.route("confirm_download" if draft.request.monitor_seasons is None else "confirm_monitoring")
            if guided and draft.offer_expires <= time.monotonic():
                return await self.show_search_result(msg, actor, draft)
            if not guided and await self.media_lists.show_expired(msg, actor, value):
                return
            if getattr(msg, "photo", None):
                photo_message = msg
                msg = await self.initial(photo_message)
                await self.dismiss_card(actor, photo_message.message_id)
            await self.display(msg, "Проверяю подтверждение и отправляю запрос…")
            result = await self.ops.approve(actor, value, second=action == "y", message_id=msg.message_id)
            await self.media_lists.clear(actor, proposal=value, keep_message=msg.message_id)
            if "повторить" in result:
                return await self.confirmation(msg, result)
            if guided and self.guides.get(actor.key) is draft:
                await self.clear_search_context(actor)
            if result.get("отслеживание"):
                accepted = result["принято"]
                return await self.display(msg, (accepted if isinstance(accepted, str) else render(accepted)) +
                                          "\n\nЭтапы загрузки и импорта появятся здесь.")
            if guided:
                if draft.request.monitor_seasons is not None:
                    return await self.display(msg, result["принято"])
                return await self.display(msg, result["принято"], keys([[button("Загрузки", "m:downloads")]]))
            return await self.display(msg, render(result), keys([[button("Загрузки", "m:downloads"), back()]]))
        return await self.display(msg, "Кнопка устарела. Откройте раздел заново.", menu())

    async def message(self, message: Message, actor):
        msg = await self.initial(message, "Анализирую запрос…")
        await self.safe(msg, actor, self.process_text(msg, actor, message.text))

    async def download_reference(self, msg, actor, reference, *, request=None, user_text=""):
        match = await self.ops.refresh_media(reference)
        if not match:
            return await self.display(msg, f"Не удалось найти «{reference.title}» по ID каталога. Укажите название.")
        request = request or Request(reference.title, reference.kind, reference.year)
        if reference.kind == "movie" and match.get("hasFile") and (request.quality or request.preferred_quality or request.no_hdr):
            request = replace(request, redownload=True)
        return await self.guided(msg, actor, request, (reference.kind, match), user_text=user_text)

    async def repeat_download(self, msg, actor, request, draft, reference, text):
        if request.title:
            return await self.guided(msg, actor, request, resolve_title=True, user_text=text)
        if draft and draft.selected:
            kind, item = draft.selected
            request = replace(request, title=item["title"], kind=kind, year=item.get("year"),
                              season=draft.request.season, root=draft.request.root, profile=draft.request.profile,
                              no_hdr=request.no_hdr or draft.request.no_hdr)
            return await self.guided(msg, actor, request, draft.selected, reuse_releases=True, user_text=text)
        if reference:
            request = replace(request, title=reference.title, kind=reference.kind, year=reference.year)
            return await self.download_reference(msg, actor, reference, request=request, user_text=text)
        return await self.guided(msg, actor, request, user_text=text)

    async def release_dialogue(self, msg, actor, draft, text, *, voice=False):
        request = draft.request
        context = {
            "позиция": request.title, "год": request.year, "тип": request.kind, "сезон": request.season,
            "запрошенное разрешение": request.quality or request.preferred_quality, "без HDR": request.no_hdr,
            "качество текущего файла": arr_quality_name(draft.selected[1].get("movieFile") or {}),
            "повторная загрузка": request.redownload, "есть подтверждение": bool(draft.proposal),
            "раздачи": [{"разрешение": release.quality, "озвучка": release.audio, "видео": release.video,
                         "байты": release.size, "сиды": release.seeds, "статус": release.status}
                        for release in draft.releases[:8]],
        }
        reply = await self.ai.clarify_release(actor, text, draft.topic, context)
        focus = await self.ops.db.dialogue(actor.key)
        if self.guides.get(actor.key) is not draft or not focus or focus.mode != "guide" or focus.topic != draft.topic:
            return
        if reply is None:
            return await self.show_search_result(msg, actor, draft, intro="Укажите разрешение или выберите вариант кнопкой.")
        await self.ops.db.remember(actor.key, self.ai.redact.text(text), reply.text, topic=draft.topic)
        updated = request
        if reply.quality:
            updated = replace(updated, quality="" if reply.preferred else reply.quality,
                              preferred_quality=reply.quality if reply.preferred else "")
        if reply.no_hdr is not None:
            updated = replace(updated, no_hdr=reply.no_hdr)
        if updated != request:
            if draft.can_redownload and request.kind == "movie":
                updated = replace(updated, redownload=True)
            return await self.guided(msg, actor, updated, draft.selected, reuse_releases=True, intro=reply.text)
        if draft.offer:
            await self.show_search_result(msg, actor, draft, intro=reply.text)
        else:
            await self.display(msg, reply.text)
        return await self.speak_reply(msg, actor, reply.text, voice=voice)

    async def process_text(self, msg, actor, text, voice=False):
        metrics.begin_routing()
        waiting = self.waiting.get(actor.key)
        now = time.monotonic()
        target = waiting[0] if waiting and waiting[1] > now else None
        if target and target.startswith("pref:"):
            metrics.route("preference")
            self.waiting.pop(actor.key, None)
            return await self.setting_value(msg, actor, target.removeprefix("pref:"), text)
        raw_magnet = text.strip()
        if raw_magnet[:7].casefold() == "magnet:":
            metrics.route("magnet")
            if not await self.ops.upload_allowed(actor):
                raise ServiceError("qBittorrent", "прямую загрузку включает администратор в «Настройки → Медиа → Торренты»")
            hosts = magnet_link(raw_magnet)
            return await self.show_upload(msg, actor, {"magnet": raw_magnet}, "magnet-ссылка", hosts)
        self.waiting.pop(actor.key, None)
        if (parsed := parse_media_list(text, explicit=target == "batch")) is not None:
            metrics.route("guided_list")
            return await self.media_lists.start(msg, actor, parsed)
        if await self.media_lists.text(msg, actor, text):
            metrics.route("guided_list")
            return
        answer = " ".join(text.strip(" .!?").casefold().split())
        dialogue = await self.ops.db.dialogue(actor.key)
        reference = dialogue.media if dialogue else None
        if WINDOWS.search(text) and INSTALL_MEDIA.search(text):
            metrics.route("official_download")
            dialogue = await self.ops.db.start_dialogue(actor.key, "general")
            reply = "Актуальный ISO Windows 11 и Media Creation Tool доступны на странице Microsoft."
            await self.ops.db.remember(actor.key, self.ai.redact.text(text), reply + "\n" + WINDOWS_DOWNLOAD,
                                       topic=dialogue.topic)
            shown = await self.display(msg, reply, keys([[button("Скачать Windows 11 · Microsoft", url=WINDOWS_DOWNLOAD)],
                                                        [back()]]))
            await self.speak_reply(msg, actor, reply, voice=voice)
            return shown
        if sequel := sequel_title(text):
            return await self.show_sequel(msg, actor, *sequel, text, voice=voice)
        if release := RELEASE_QUESTION.fullmatch(text.strip(" .!?")):
            title = release["title"]
            if reference and reference.kind == "movie" and (not title or partial_title(title, reference.title)):
                return await self.check_catalog_title(msg, actor, dialogue, reference, text=text, voice=voice)
            if title:
                title, year = title_and_year(title)
                return await self.lookup_movie(msg, actor, Request(title, "movie", year), text, voice=voice)
            return await self.display(msg, "Укажите название фильма, чтобы проверить дату выхода.")
        if CORRECTION.fullmatch(answer):
            if reference:
                return await self.check_catalog_title(msg, actor, dialogue, reference, text=text, voice=voice)
            if dialogue and dialogue.mode != "guide":
                return await self.ask_text(msg, actor, text, voice=voice, dialogue=dialogue)
            return await self.display(msg, "Какой факт нужно перепроверить?")
        if is_availability_question(text):
            return await self.ask_text(msg, actor, text, voice=voice, dialogue=dialogue if contextual_season_question(text) else None)
        if answer.replace("ё", "е") in MORE_PREMIERES and (pager := self.premiere_pagers.get(actor.key)):
            return await self.next_premieres(msg, actor, pager)
        draft = await self.current_search_context(actor) if dialogue is None or dialogue.mode == "guide" else None
        if draft and dialogue and draft.topic != dialogue.topic:
            draft = None
        if repeat := redownload_from_text(text):
            return await self.repeat_download(msg, actor, repeat, draft, reference, text)
        request = request_from_text(text, force=target == "search")
        if draft and draft.request.redownload and not draft.request.title:
            if updated := refine(draft.request, text):
                return await self.guided(msg, actor, updated, user_text=text)
            if request:
                if not (request.quality or request.preferred_quality):
                    request = replace(request, quality=draft.request.quality, preferred_quality=draft.request.preferred_quality)
                request = replace(request, redownload=True, no_hdr=request.no_hdr or draft.request.no_hdr)
                return await self.repeat_download(msg, actor, request, draft, reference, text)
        selected_series = draft and draft.selected and draft.selected[0] == "series"
        numbers = request.seasons if request and request.seasons else (
            season_selection(text, allow_bare=True) if selected_series else ())
        if numbers:
            request = Request("", kind="series", seasons=numbers)
            if selected_series:
                item = draft.selected[1]
                request = replace(request, title=item["title"], year=item.get("year"), root=draft.request.root,
                                  profile=draft.request.profile, quality=draft.request.quality,
                                  preferred_quality=draft.request.preferred_quality, no_hdr=draft.request.no_hdr)
            return await self.guided(msg, actor, request, draft.selected if selected_series else None)
        if request and (request.missing_seasons or request.monitor_seasons is not None):
            if dialogue and not draft and not request.title:
                if reference and reference.kind == "series":
                    request = replace(request, title=reference.title, year=reference.year)
                else:
                    return await self.display(msg, "Укажите название сериала.")
            if request.missing_seasons and request.title and draft and draft.selected and draft.selected[0] == "series" and any(
                    same_title(request.title, name) for name in catalog_titles(draft.selected[1])):
                previous = draft.request
                request = replace(request, root=request.root or previous.root, profile=request.profile or previous.profile,
                                  quality=request.quality or ("" if request.preferred_quality else previous.quality),
                                  preferred_quality=request.preferred_quality or ("" if request.quality else previous.preferred_quality),
                                  no_hdr=request.no_hdr or previous.no_hdr)
                return await self.guided(msg, actor, request, draft.selected)
            return await self.guided(msg, actor, request)
        direct_download = request and DOWNLOAD_COMMAND.match(text.strip())
        if not direct_download:
            if premieres := discovery_request(text, target):
                return await self.show_premieres(msg, actor, premieres)
            if description := description_search(text, target):
                return await self.show_description_search(msg, actor, description, text, voice=voice)
            if target and target != "search":
                return await self.search(msg, actor, target, text)
            if request and request.kind == "movie" and MOVIE_LOOKUP.match(text.strip()) and not (
                    request.root or request.quality or request.no_hdr or request.preferred_quality):
                return await self.lookup_movie(msg, actor, request, text, voice=voice)
        if draft and (draft.request.missing_seasons or draft.request.monitor_seasons is not None):
            correction = re.fullmatch(r"нет\s*[,—–-]\s*(.+)", text.strip(), re.I)
            if correction and (corrected := request_from_text(correction[1], force=True)):
                return await self.guided(msg, actor, replace(corrected, kind="series",
                    missing_seasons=draft.request.missing_seasons, monitor_seasons=draft.request.monitor_seasons,
                    auto_seasons=draft.request.auto_seasons))
        if draft and draft.selected and (draft.request.missing_seasons or draft.request.seasons) and answer in {
                "авто", "автоматически", "подбери все"}:
            if draft.request.season is None and (draft.missing_seasons or draft.request.seasons):
                return await self.find_all_seasons(msg, actor, draft)
            return await self.guided(msg, actor, replace(draft.request, season=None, auto_seasons=True), draft.selected)
        if draft and (draft.request.missing_seasons or draft.request.seasons) and draft.selected and answer in {"вручную", "ручной режим"}:
            request = replace(draft.request, season=None, seasons=(), missing_seasons=True, auto_seasons=False,
                              redownload=False)
            return await self.guided(msg, actor, request, draft.selected)
        if POSTER_REPLY.fullmatch(answer):
            if not draft:
                return await self.display(msg, "Сначала напишите название фильма или сериала.")
            if draft.choices:
                return await self.choose_version(msg, actor, draft, requested=True)
            shown = await self.show_search_poster(msg, actor, draft, repeat=True)
            if not shown and self.guides.get(actor.key) is draft:
                return await self.display(msg, "Для текущего поиска доступных постеров нет.")
            return
        if DOWNLOAD_REPLY.fullmatch(answer):
            if not draft or dialogue is None and not (draft.selected or draft.choices):
                if reference:
                    return await self.download_reference(msg, actor, reference)
                metrics.route("clarify_download")
                return await self.display(msg, "Какой фильм или сериал скачать? Напишите название.")
            if draft.request.monitor_seasons is not None:
                return await self.guided(msg, actor, replace(draft.request, monitor_seasons=None, missing_seasons=True))
            if draft.proposal:
                return await self.show_search_result(msg, actor, draft)
            if draft.choices and not draft.selected:
                return await self.choose_version(msg, actor, draft)
            if draft.request.missing_seasons and draft.request.season is None and draft.selected:
                return await self.guided(msg, actor, replace(draft.request, auto_seasons=True), draft.selected)
            return await self.guided(msg, actor, draft.request, draft.selected)
        if not draft and reference and reference.kind == "movie":
            if RELEASE_REPLY.fullmatch(answer):
                return await self.download_reference(msg, actor, reference)
            base = Request(reference.title, reference.kind, reference.year)
            refined = refine(base, text)
            if refined and (refined.quality or refined.preferred_quality or refined.no_hdr):
                return await self.download_reference(msg, actor, reference, request=refined)
        if draft:
            if draft.proposal and answer in {"да", "давай", "качаем", "подтверждаю"}:
                return await self.show_search_result(msg, actor, draft)
            if RELEASE_REPLY.fullmatch(answer) or answer in {"подробнее", "подробности релизов", "подробности"}:
                if draft.releases:
                    return await self.show_releases(msg, actor, draft, 0)
                if draft.batch_results:
                    return await self.show_search_result(msg, actor, draft)
                return await self.guided(msg, actor, draft.request, draft.selected)
            if answer in {"да", "давай", "качаем", "подтверждаю"}:
                return await self.display(msg, "Подтверждать пока нечего. Можете указать год, сезон или качество.")
            if answer in {"нет", "отмена", "отмени"}:
                await self.clear_search_context(actor, clear_focus=True)
                if draft.proposal:
                    await self.ops.db.cancel(actor.key, draft.proposal)
                return await self.display(msg, "Поиск отменён.")
            years = [item.get("year") for _, item in draft.choices]
            if updated := refine(draft.request, text, years):
                if draft.can_redownload and draft.request.kind == "movie" and (
                        updated.quality or updated.preferred_quality or updated.no_hdr):
                    updated = replace(updated, redownload=True)
                if updated == draft.request and draft.offer:
                    return await self.show_search_result(msg, actor, draft)
                reuse_releases = updated == replace(draft.request, quality=updated.quality,
                    preferred_quality=updated.preferred_quality, no_hdr=updated.no_hdr)
                if updated.season is not None:
                    updated = replace(updated, seasons=())
                elif updated.missing_seasons and updated.monitor_seasons is None and (
                        updated.quality, updated.preferred_quality, updated.no_hdr) != (
                        draft.request.quality, draft.request.preferred_quality, draft.request.no_hdr):
                    updated = replace(updated, auto_seasons=True)
                if draft.missing_seasons and updated.season is not None and updated.season not in draft.missing_seasons:
                    numbers = ", ".join(map(str, draft.missing_seasons))
                    return await self.display(msg, f"В списке недостающих сезонов — {numbers}. Укажите один из них.")
                selected = draft.selected if (updated.kind, updated.year) == (draft.request.kind, draft.request.year) else None
                return await self.guided(msg, actor, updated, selected, reuse_releases=reuse_releases)
            if draft.selected and self.ai.configured and not direct_download and (
                    RELEASE_FOLLOW_UP.search(text) or FOLLOW_UP.match(text.strip())
                    or draft.request.redownload and not request):
                return await self.release_dialogue(msg, actor, draft, text, voice=voice)
        if (year_reply := YEAR_REPLY.fullmatch(answer)) and year_reply[2]:
            return await self.display(msg, "Укажите год четырьмя цифрами." if draft else "Напишите название вместе с годом.")
        if request:
            if draft and not draft.selected and (draft.request.missing_seasons or draft.request.seasons or draft.request.monitor_seasons is not None):
                return await self.guided(msg, actor, replace(request, kind="series",
                    missing_seasons=draft.request.missing_seasons, monitor_seasons=draft.request.monitor_seasons,
                    auto_seasons=draft.request.auto_seasons, seasons=draft.request.seasons),
                    fallback=None if direct_download else (text, voice))
            if draft and (same_title(request.title, draft.request.title) or draft.selected and any(
                    same_title(request.title, name) for name in catalog_titles(draft.selected[1]))):
                previous = draft.request
                request = replace(previous, kind=request.kind or previous.kind, year=request.year or previous.year,
                                  season=request.season if request.season is not None else previous.season,
                                  root=request.root or previous.root,
                                  quality=request.quality or ("" if request.preferred_quality else previous.quality),
                                  preferred_quality=request.preferred_quality or ("" if request.quality else previous.preferred_quality),
                                  no_hdr=request.no_hdr or previous.no_hdr,
                                  profile=request.profile or previous.profile, soviet=request.soviet or previous.soviet,
                                  animated=request.animated or previous.animated)
                if request.season is not None:
                    request = replace(request, seasons=())
                if (request.kind, request.year) == (previous.kind, previous.year):
                    if request == previous and draft.proposal and draft.offer_expires > now:
                        return await self.show_search_result(msg, actor, draft)
                    return await self.guided(msg, actor, request, draft.selected, resolve_title=bool(direct_download))
            return await self.guided(msg, actor, request, fallback=None if direct_download else (text, voice),
                                     resolve_title=bool(direct_download))
        return await self.ask_text(msg, actor, text, voice=voice)

    async def ask_text(self, msg, actor, text, *, voice=False, media_kind=None, dialogue=None):
        availability = is_availability_question(text)
        if not availability and not self.rate.allow("ai:" + actor.key, 6, 90):
            raise ServiceError("AI", "лимит запросов исчерпан. Попробуйте через минуту")
        if dialogue is None:
            mode = "media" if (availability or media_kind or SERVICE_REQUEST.search(text)) else "general"
            previous = await self.ops.db.dialogue(actor.key)
            if previous and (previous.mode == mode or previous.mode == "guide" and mode == "media") and FOLLOW_UP.match(text.strip()):
                dialogue = previous
            else:
                dialogue = await self.ops.db.start_dialogue(actor.key, mode)
        metrics.route("availability" if availability else "ai_media" if dialogue.mode != "general" else "ai_general")
        last, last_text = 0.0, ""

        async def progress(stage):
            nonlocal last, last_text
            if stage != last_text and time.monotonic() - last > 1.4:
                await self.display(msg, stage)
                last, last_text = time.monotonic(), stage

        try:
            result = await self.ai.ask(actor, text, progress, media_kind=media_kind, dialogue=dialogue)
        except (ServiceError, TimeoutError):
            prefs = await self.ops.db.preferences(actor.key)
            if "ai" in prefs.get("notifications", []) and self.rate.allow("ai-error:" + actor.key, 1, 1800):
                await self.ops.db.enqueue(actor.key, "ai", "AI не ответил на запрос. Проверьте доступность провайдера.")
            raise
        if result.media:
            await self.ops.db.set_dialogue_media(actor.key, dialogue.topic, result.media)
        if result.proposals:
            return await self.confirmation(msg, result.proposals[0], result.text[:900])
        if result.cards is not None:
            return await self.show_cards(msg, actor, result.cards, dialogue=dialogue)
        rows = []
        if result.results and all(isinstance(row, dict) for row in result.results):
            kind = "jelly" if result.results[0].get("Id") else "release" if "название" in result.results[0] else (
                "find-movie" if "tmdbId" in result.results[0] else "find-series")
            token = self.ops.store(actor, "page", ("Найденные варианты", kind, result.results, None))
            rows.append([button("Подробнее", f"p:{token}:0")])
        await self.display(msg, result.text, keys(rows + [[back()]]))
        await self.speak_reply(msg, actor, result.text, voice=voice)

    async def speak_reply(self, msg, actor, text, *, voice=False):
        configured = voice_sources(self.ops.c, "tts")
        if configured and (voice or not voice_sources(self.ops.c, "stt")):
            prefs = await self.ops.db.preferences(actor.key)
            if prefs.get("voice_reply"):
                try:
                    with metrics.stage("tts"):
                        audio = await speech_request(
                            configured, prefs.get("tts_priority"),
                            lambda: synthesize(self.ops.c, text, voice=prefs.get("tts_voice")),
                            lambda: self.cloud_voice.synthesize(text, prefs.get(voice_key(self.ops.c, "api"))),
                        )
                    with metrics.stage("telegram_voice", "Telegram"):
                        await msg.answer_voice(BufferedInputFile(audio, filename="reply.ogg"))
                except ServiceError as exc:
                    log.warning("tts_failed service=%s reason=%s", exc.service, self.ai.redact.text(exc.reason))
                except TimeoutError:
                    log.warning("tts_failed reason=timeout")

    async def voice(self, message: Message, actor):
        if message.voice.duration > MAX_SECONDS or (message.voice.file_size or MAX_AUDIO+1) > MAX_AUDIO:
            return await message.answer("Поддерживаются голосовые сообщения до 90 секунд и 3 МиБ.")
        msg = await self.initial(message, "Распознаю голос…")
        await self.safe(msg, actor, self.process_voice(msg, actor, message.voice.file_id))

    async def process_voice(self, msg, actor, file_id):
        configured = voice_sources(self.ops.c, "stt")
        if not configured:
            raise ServiceError("Голос", "распознавание не настроено")
        with metrics.stage("telegram_download_voice", "Telegram"):
            f = await self.bot.download(file_id, destination=io.BytesIO(), timeout=12)
        prefs = await self.ops.db.preferences(actor.key)
        language = prefs.get("stt_language") or self.ops.c.language
        ogg = f.getvalue()
        with metrics.stage("stt"):
            text = await speech_request(configured, prefs.get("stt_priority"),
                                        lambda: transcribe(replace(self.ops.c, language=language), ogg),
                                        lambda: self.cloud_voice.transcribe(ogg, language))
        await self.display(msg, "Распознано\n" + text)
        await self.process_text(msg, actor, text, voice=True)

    async def document(self, message: Message, actor):
        doc = message.document
        if not await self.ops.upload_allowed(actor):
            if actor.admin and (doc.file_name or "").casefold().endswith(".torrent"):
                return await message.answer("Прямое добавление включается в «Настройки → Медиа → Торренты».")
            return
        if not (doc.file_name or "").casefold().endswith(".torrent") or (doc.file_size or 1_000_001) > 1_000_000:
            return await message.answer("Поддерживаются файлы .torrent размером до 1 МБ.")
        msg = await self.initial(message, "Проверяю торрент-файл…")
        await self.safe(msg, actor, self.process_document(msg, actor, doc.file_id))

    async def process_document(self, msg, actor, file_id):
        f = await self.bot.download(file_id, destination=io.BytesIO(), timeout=12)
        data = f.getvalue()
        if len(data) > 1_000_000:
            raise ServiceError("qBittorrent", "слишком большой файл")
        title, hosts = torrent_file(data)
        await self.show_upload(msg, actor, {"data": data}, title, hosts)

    async def show_upload(self, msg, actor, payload, title, hosts):
        draft = self.ops.store(actor, "upload-draft", (payload, title, hosts))
        await self.upload_categories(msg, actor, draft)

    async def upload_categories(self, msg, actor, draft, offset=0):
        _, title, _ = self.ops.resolve(actor, "upload-draft", draft)
        categories = await self.ops.upload_categories(actor)
        if not categories:
            return await self.display(msg, "В qBittorrent пока нет категорий. Создайте нужную категорию и повторите отправку.",
                                      keys([[back()]]))
        if offset >= len(categories):
            offset = 0
        rows = [[self.option(actor, category[:60], "upload-category", (draft, category))]
                for category in categories[offset:offset + 12]]
        nav = []
        if offset:
            nav.append(self.option(actor, "‹", "upload-categories", (draft, offset - 12)))
        if offset + 12 < len(categories):
            nav.append(self.option(actor, "›", "upload-categories", (draft, offset + 12)))
        return await self.display(msg, f"«{title}»\nВыберите категорию qBittorrent.", keys(rows + [nav, [back()]]))
