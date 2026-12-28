import json
import re
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

import httpx

from mediabot.assistant import Assistant
from mediabot.config import Endpoint
from mediabot.dialogue import MediaReference
from mediabot.semantic_search import description_search
from mediabot.telegram import Telegram
from test_core import Harness


class December2026(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 6, 20, 58, tzinfo=tz)


def movie(title, released, *, score=8.2, votes=100, tmdb=1, year=2026):
    return {"title": title, "year": year, "tmdbId": tmdb, "inCinemas": released,
            "ratings": {"imdb": {"value": score, "votes": votes}}}


class DescriptionSearchTests(Harness):
    async def set_up_search(self, found=None, *, cast_timeout=False, completion=None, selection=None):
        lookups = {
            "The Batman": [{"title": "Бэтмен", "originalTitle": "The Batman", "year": 2022, "tmdbId": 414906,
                            "overview": "Брюс Уэйн расследует преступления в Готэме."}],
            "The Dark Knight": [{"title": "Тёмный рыцарь", "originalTitle": "The Dark Knight", "year": 2008,
                                 "tmdbId": 155, "overview": "Бэтмен защищает Готэм от Джокера."}],
            "Sherlock": [{"title": "Sherlock", "year": 2010, "tvdbId": 176941,
                          "overview": "Шерлок Холмс расследует загадочные преступления."}],
            "The Witcher": [{"title": "The Witcher", "year": 2019, "tvdbId": 362696,
                             "imdbId": "tt5180504", "overview": "Геральт из Ривии охотится на чудовищ."}],
            "Inception": [{"title": "Начало", "originalTitle": "Inception", "year": 2010, "tmdbId": 27205,
                           "overview": "Люди входят в чужие сны и похищают идеи."}],
            "Swiss Army Man": [{"title": "Человек — швейцарский нож", "originalTitle": "Swiss Army Man",
                                "year": 2016, "tmdbId": 347031, "overview": "История необычной дружбы."}],
            "Recent film": [{"title": "Недавний фильм", "originalTitle": "Recent film",
                             "year": 2025, "inCinemas": "2025-11-29", "tmdbId": 997001}],
        }
        cast = (("414906", "Robert Pattinson"), ("155", "Christian Bale"),
                ("176941", "Benedict Cumberbatch"), ("362696", "Henry Cavill"), ("347031", "Daniel Radcliffe"),
                ("997001", "Daniel Radcliffe"))

        def handler(req):
            if req.url.host == "openrouter.test":
                self.assertEqual(req.method, "POST")
                self.assertEqual(req.url.path, "/api/v1/chat/completions")
                return completion(json.loads(req.content))
            self.assertEqual(req.method, "GET")
            path = req.url.path
            if path == "/Users":
                return httpx.Response(200, json=[])
            if path in {"/api/v3/movie", "/api/v3/series", "/Items"}:
                return httpx.Response(200, json={"Items": []} if path == "/Items" else [])
            if path in {"/api/v3/movie/lookup", "/api/v3/series/lookup"}:
                external = "tmdbId" if path == "/api/v3/movie/lookup" else "tvdbId"
                rows = [row for row in lookups.get(req.url.params["term"], []) if row.get(external)]
                return httpx.Response(200, json=[row | {
                    "remotePoster": "https://image.tmdb.org/t/p/w500/cast.jpg"} for row in rows])
            if path == "/t/p/w500/cast.jpg":
                return httpx.Response(200, content=b"catalog poster", headers={"Content-Type": "image/jpeg"})
            if req.url.host == "query.wikidata.org":
                query = req.url.params["query"]
                if "MIN(?published)" in query:
                    self.assertIn('"Daniel Radcliffe"@en', query)
                    return httpx.Response(200, json={"results": {"bindings": [
                        {"title": {"value": "Recent film"}, "released": {"value": "2025-11-29T00:00:00Z"}},
                    ]}})
                if "P161" in query:
                    self.assertGreater(req.extensions["timeout"]["read"], 7)
                    if cast_timeout:
                        raise httpx.ReadTimeout("catalog timeout")
                rows = [{"index": {"value": record[1]}, "name": {"value": actor}}
                        for provider_id, actor in cast if "P161" in query and actor.casefold() in query
                        and (record := re.search(rf'\("{provider_id}" (\d+)\)', query))]
                return httpx.Response(200, json={"results": {"bindings": rows}})
            self.fail(f"Unexpected catalog request {path}")

        conf = replace(self.config, telegram="12345:mock-token", radarr=Endpoint("http://radarr"),
                       sonarr=Endpoint("http://sonarr"), jellyfin=Endpoint("http://jellyfin"))
        if completion:
            conf = replace(conf, ai_provider="openrouter", model="~deepseek/deepseek-v4-flash-latest",
                           ai=Endpoint("https://openrouter.test/api/v1", "provider-key"))
        ops = await self.ops(handler, conf)
        ai = Assistant(ops, await self.client(handler))
        if not completion:
            async def complete(messages, tools=None, **options):
                if tools:
                    return {"tool_calls": [{"id": "selection", "function": {
                        "name": "select_media", "arguments": json.dumps(selection or {})}}]}
                return {"content": json.dumps(found)}
            ai.complete = AsyncMock(side_effect=complete)
        tg = Telegram(ops, ai)
        msg = Mock(edit_media=AsyncMock(), answer_photo=AsyncMock(), answer=AsyncMock(), display=AsyncMock(),
                   reply_markup=None, photo=None)
        tg.display = msg.display
        self.addAsyncCleanup(tg.bot.session.close)
        return tg, ops.actor(1), msg

    async def test_openrouter_retries_truncated_answer_and_displays_confirmed_films(self):
        calls = []

        def completion(payload):
            calls.append(payload)
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertEqual(payload["reasoning"]["effort"], "low")
            self.assertIn("главная роль", payload["messages"][0]["content"])
            self.assertEqual(json.loads(payload["messages"][-1]["content"]),
                             {"тип": "фильм", "запрос": "с ретклифом в главной роли"})
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "length" if len(calls) == 1 else "stop",
                "message": {"content": None if len(calls) == 1 else 'Варианты: {"actors":["Daniel Radcliffe"],'
                            '"matches":[{"title":null},{"title":"Swiss Army Man","year":"2016"}]}'},
            }]})

        tg, actor, msg = await self.set_up_search(completion=completion)
        await tg.process_text(msg, actor, "Найди фильмы с ретклифом в главной роли")
        self.assertEqual(len(calls), 2)
        self.assertGreater(calls[1]["max_tokens"], calls[0]["max_tokens"])
        msg.edit_media.assert_awaited_once()
        card = msg.edit_media.await_args.args[0].caption
        self.assertIn("Человек — швейцарский нож · фильм · 2016", card)
        self.assertIn("В ролях · Daniel Radcliffe", card)

    def test_free_form_media_queries_keep_type_and_details(self):
        for text, kind, query in (
            ("В каких фильмах Дэниел Рэдклифф снимался?", "movie", "Дэниел Рэдклифф снимался?"),
            ("Посоветуй сериалы про космос", "series", "про космос"),
            ("Можешь найти фильм, где люди входят в чужие сны?", "movie", "где люди входят в чужие сны?"),
        ):
            with self.subTest(text=text):
                request = description_search(text)
                self.assertEqual((request.kind, request.query), (kind, query))

    async def test_nonstandard_question_reaches_assistant_from_chat_and_search(self):
        tg, actor, msg = await self.set_up_search()
        tg.ask_text = AsyncMock()
        question = "Подскажи, почему остановились загрузки"
        await tg.process_text(msg, actor, question)
        tg.ask_text.assert_awaited_once_with(msg, actor, question, voice=False)
        tg.ask_text.reset_mock()
        await tg.search(msg, actor, "search", question)
        tg.ask_text.assert_awaited_once_with(msg, actor, question)

    async def test_recent_films_with_actor_use_ai_and_exclude_old_credits(self):
        tg, actor, msg = await self.set_up_search({"recent": True, "matches": [
            {"title": "Swiss Army Man", "kind": "movie", "year": 2016},
            {"title": "Recent film", "kind": "movie", "year": 2025},
        ]}, selection={"kind": "movie", "recent": True, "actors": ["Daniel Radcliffe"]})
        tg.show_premieres = AsyncMock()
        question = "поищи новые фильмы с ретклифом"
        with patch("mediabot.semantic_search.datetime", December2026):
            await tg.process_text(msg, actor, question)
        tg.show_premieres.assert_not_awaited()
        self.assertIn({"role": "user", "content": question}, tg.ai.complete.await_args_list[0].args[0])
        payload = json.loads(tg.ai.complete.await_args_list[1].args[0][-1]["content"])
        self.assertEqual(payload["запрос"], question)
        self.assertEqual(payload["работы из Wikidata"], [{"title": "Recent film", "year": 2025}])
        msg.edit_media.assert_awaited_once()
        card = msg.edit_media.await_args.args[0].caption
        self.assertIn("Недавний фильм · фильм · 29.11.2025", card)
        self.assertIn("В ролях · Daniel Radcliffe", card)
        msg.answer_photo.assert_not_awaited()

    async def test_general_questions_receive_text_and_unconfirmed_title_matches_do_not_win(self):
        tg, actor, msg = await self.set_up_search()
        tg.ai.complete = AsyncMock(return_value={"content": "Адронный коллайдер — ускоритель частиц."})
        tg.ops.acquisition.lookup = AsyncMock(return_value=([], [("movie", {"title": "Постороннее кино"})]))
        for question in ("что такое адройный колайдер", "поищи где находится коллайдер",
                         "Устройство большого адронного коллайдера"):
            with self.subTest(question=question):
                await tg.process_text(msg, actor, question)
                self.assertIn("ускоритель частиц", tg.display.await_args.args[1])
                self.assertEqual(tg.ai.complete.await_args.args[0][-1]["content"], question)
                self.assertIn("На общие вопросы отвечай", tg.ai.complete.await_args.args[0][0]["content"])
        tg.ops.acquisition.lookup.assert_awaited_once()
        msg.edit_media.assert_not_awaited()

    async def test_general_question_uses_its_own_history_without_media_filters_or_tools(self):
        tg, actor, msg = await self.set_up_search()
        dialogue = await self.db.start_dialogue(actor.key, "guide", media=MediaReference("series", 367506, "Кольца власти"))
        await self.db.remember(actor.key, "Без HDR в 2К", "Ищу первый сезон", topic=dialogue.topic)
        tg.ai.complete = AsyncMock(return_value={"content": "Серию представили в августе 2018 года."})
        await tg.process_text(msg, actor, "Когда вышла 20 серия видеокарт нвидиа")
        messages, schemas = tg.ai.complete.await_args.args
        self.assertEqual(schemas, [])
        self.assertNotIn("Кольца власти", str(messages))
        self.assertNotIn("Без HDR", str(messages))
        await tg.process_text(msg, actor, "А когда появилась RTX 2060?")
        messages, schemas = tg.ai.complete.await_args.args
        self.assertIn("Когда вышла 20 серия видеокарт нвидиа", str(messages))
        self.assertEqual(schemas, [])
        self.assertNotIn("Кольца власти", str(messages))

    async def test_misspelled_actor_requests_return_poster_and_actions(self):
        cases = (
            ("найди фильм бетман с патисонном", "The Batman", 2022, "Бэтмен", "Robert Pattinson", "Готэме"),
            ("найди сериал Шерлок Хомс с Камбербэтчем", "Sherlock", 2010, "Sherlock", "Benedict Cumberbatch",
             "преступления"),
            ("найди сериал ведьмак с генри кевилом", "The Witcher", 2019, "The Witcher", "Henry Cavill",
             "Геральт из Ривии"),
        )
        for request, title, year, expected, person, description in cases:
            with self.subTest(request=request):
                tg, actor, msg = await self.set_up_search({"actors": [person], "matches": [{"title": title, "year": year}]})
                await tg.process_text(msg, actor, request)
                tg.ai.complete.assert_awaited_once()
                prompt = tg.ai.complete.await_args.args[0][-1]["content"]
                self.assertIn(request.split(" ", 2)[-1], prompt)
                msg.edit_media.assert_awaited_once()
                card = msg.edit_media.await_args.args[0].caption
                self.assertIn(f"{expected} ·", card)
                self.assertIn(str(year), card)
                self.assertIn(f"В ролях · {person}", card)
                self.assertIn(description, card)
                actions = msg.edit_media.await_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual({button.text for row in actions for button in row},
                                 {"Подробнее", "Найти трейлер", "Добавить", "Найти релизы"})

    async def test_timeout_keeps_verified_title_but_marks_cast_unconfirmed(self):
        tg, actor, msg = await self.set_up_search({
            "actors": ["Henry Cavill"], "matches": [{"title": "The Witcher", "year": 2019}]
        }, cast_timeout=True)
        await tg.process_text(msg, actor, "найди сериал ведьмак с генри кевилом")
        msg.edit_media.assert_awaited_once()
        card = msg.edit_media.await_args.args[0].caption
        self.assertIn("The Witcher · сериал · 2019", card)
        self.assertIn("актёрский состав пока не подтверждён", card)
        self.assertNotIn("В ролях", card)

    async def test_movie_search_by_actor_works_with_and_without_media_type(self):
        tg, actor, msg = await self.set_up_search({"actors": ["Christian Bale"], "matches": [
            {"kind": "movie", "title": "The Batman", "year": 2022},
            {"kind": "movie", "title": "The Dark Knight", "year": 2008},
        ]})
        for request, kind in (("найди бетмана с кристианом бейлом", None),
                              ("найди фильм бетман с кристианом бейлом", "фильм")):
            with self.subTest(request=request):
                msg.reset_mock()
                await tg.process_text(msg, actor, request)
                self.assertEqual(json.loads(tg.ai.complete.await_args.args[0][-1]["content"])["тип"], kind)
                msg.edit_media.assert_awaited_once()
                caption = msg.edit_media.await_args.args[0].caption
                self.assertIn("Тёмный рыцарь · фильм · 2008", caption)
                self.assertIn("В ролях · Christian Bale", caption)
                self.assertNotIn("2022", caption)
                msg.answer_photo.assert_not_awaited()

    async def test_series_search_by_actor_works_without_media_type(self):
        tg, actor, msg = await self.set_up_search({"actors": ["Benedict Cumberbatch"], "matches": [
            {"kind": "series", "title": "Sherlock", "year": 2010},
        ]})
        await tg.process_text(msg, actor, "найди шерлока с камбербэтчем")
        self.assertIn("Sherlock · сериал · 2010", msg.edit_media.await_args.args[0].caption)

    def test_title_and_download_requests_still_use_guided_search(self):
        for request in ("найди Бэтмена", "найди Бэтмена с русской озвучкой",
                        "найди и скачай Бэтмена с Кристианом Бейлом"):
            self.assertIsNone(description_search(request), request)

    async def test_plot_search_only_shows_titles_confirmed_by_catalog(self):
        tg, actor, msg = await self.set_up_search({"matches": [
            {"title": "The Batman", "year": 1989}, {"title": "Unlisted Movie", "year": 2010},
            {"title": "Inception", "alternate": "Начало", "year": 2010}]})
        await tg.process_text(msg, actor, "Найди фильм по описанию, где люди входят в чужие сны")
        msg.edit_media.assert_awaited_once()
        card = msg.edit_media.await_args.args[0].caption
        self.assertIn("Начало · фильм · 2010", card)
        self.assertIn("Люди входят в чужие сны и похищают идеи.", card)
        self.assertNotIn("Бэтмен", card)
        self.assertNotIn("Unlisted Movie", card)
        msg.answer_photo.assert_not_awaited()


class PremiereTests(Harness):
    async def set_up_catalogs(self, *, discover_status=200, extended=False, older=False):
        self.requests = []
        self.writes = []
        movies = [
            movie("Новый фильм", "2026-11-28T00:00:00Z") |
            {"remotePoster": "https://image.tmdb.org/t/p/original/movie.jpg", "youTubeTrailerId": "abcdefghijk"},
            movie("Удалённый по давности", "2026-01-02", tmdb=2),
            movie("Архивный фильм", "2005-01-01", tmdb=3, year=2005),
            movie("Скоро выйдет", "2026-12-10", tmdb=4),
            movie("Низкая оценка", "2026-12-01", score=6.9, tmdb=5),
            movie("Слишком мало оценок", "2026-12-01", score=9.9, votes=2, tmdb=6),
            movie("Повторный прокат", "2026-11-01", tmdb=7, year=2005),
        ]
        shows = [
            {"title": "Новый сериал", "tvdbId": 10, "year": 2026, "firstAired": "2026-11-13",
             "ratings": {"value": 8.3, "votes": 200},
             "overview": "<p>Короткое описание сериала.</p> " + "Продолжение сюжета. " * 25},
            {"title": "Старый сериал", "tvdbId": 11, "year": 2022, "firstAired": "2022-05-01",
             "ratings": {"value": 9.3, "votes": 200}},
        ]
        library = [
            {"Name": "Локальный сериал", "Type": "Series", "ProductionYear": 2026,
             "PremiereDate": "2026-09-07T21:00:00.0000000Z", "CommunityRating": 8.0,
             "Id": "local-series", "ImageTags": {"Primary": "poster"}, "Overview": "История из Jellyfin."},
            {"Name": "Дубликат из Jellyfin", "Type": "Movie", "ProductionYear": 2026,
             "PremiereDate": "2026-11-28T00:00:00Z", "CommunityRating": 7.8,
             "ProviderIds": {"Tmdb": "1"}, "Overview": "Описание фильма из медиатеки.",
             "Id": "local-movie", "ProductionLocations": ["Канада"]},
        ]
        if extended:
            movies += [movie(f"Дополнительный фильм {index}", f"2026-11-{20 + index}", tmdb=100 + index)
                       | {"overview": "English synopsis.", "genres": ["Drama"], "runtime": 108}
                       for index in range(1, 5)]
        if older:
            movies += [
                movie("Летняя премьера", "2026-09-07", tmdb=110),
                movie("Повтор из прошлого периода", "2026-08-08", tmdb=1),
                movie("Весенняя премьера", "2026-06-09", tmdb=111),
            ]

        def handler(req):
            if req.method == "POST":
                self.assertEqual(req.url.path, "/api/v3/movie")
                data = json.loads(req.content)
                self.writes.append(data)
                return httpx.Response(200, json=data | {"id": 80})
            self.assertEqual(req.method, "GET")
            self.requests.append(req.url)
            path = req.url.path
            if path == "/Users":
                return httpx.Response(200, json=[])
            if path == "/api/v3/importlist/movie":
                self.assertEqual(dict(req.url.params), {"includeTrending": "true", "includePopular": "true"})
                return httpx.Response(discover_status, json=movies)
            if path == "/api/v3/movie":
                return httpx.Response(200, json=[movies[0] | {"hasFile": True}])
            if path == "/api/v3/movie/lookup":
                self.assertEqual(req.url.params["term"], "tmdb:104")
                return httpx.Response(200, json=[movies[-1]])
            if path == "/api/v3/qualityprofile":
                return httpx.Response(200, json=[{"id": 5, "name": "Custom"}])
            if path == "/api/v3/rootfolder":
                return httpx.Response(200, json=[{"id": 4, "path": "/movies", "accessible": True}])
            if path == "/api/v3/series":
                return httpx.Response(200, json=shows)
            if path == "/Items":
                self.assertIn("ProductionLocations", req.url.params["fields"])
                return httpx.Response(200, json={"Items": library})
            if req.url.host == "query.wikidata.org":
                return httpx.Response(200, json={"results": {"bindings": [
                    {"index": {"value": "1"}, "name": {"value": "США"}},
                ]}})
            if path in {"/t/p/w500/movie.jpg", "/Items/local-series/Images/Primary"}:
                return httpx.Response(200, content=b"catalog poster", headers={"Content-Type": "image/jpeg"})
            self.fail(f"Unexpected catalog request {path}")

        conf = replace(self.config, timezone="Europe/Moscow", telegram="12345:mock-token",
                       radarr=Endpoint("http://radarr"), sonarr=Endpoint("http://sonarr"),
                       jellyfin=Endpoint("http://jellyfin"))
        ops = await self.ops(handler, conf)
        ai = Assistant(ops, await self.client(handler))
        ai.complete = AsyncMock(side_effect=AssertionError("Premieres went to AI"))
        ops.acquisition.lookup = AsyncMock(side_effect=AssertionError("Premieres went to title search"))
        tg = Telegram(ops, ai)
        self.msg = Mock(edit_media=AsyncMock(), answer_photo=AsyncMock(), answer=AsyncMock(), display=AsyncMock(),
                        edit_reply_markup=AsyncMock(), reply_markup=None, message_id=55, photo=None)
        tg.display = self.msg.display
        self.addAsyncCleanup(tg.bot.session.close)
        self.enterContext(patch("mediabot.discovery.datetime", December2026))
        return tg, ops.actor(1)

    def card_texts(self):
        texts = []
        for method, args, kwargs in self.msg.mock_calls:
            if method == "edit_media":
                texts.append(args[0].caption)
            elif method == "answer_photo":
                texts.append(kwargs["caption"])
            elif method == "answer":
                texts.append(args[0])
            elif method == "display":
                texts.append(args[1])
        return texts

    async def test_reported_messages_use_premiere_dates_and_ratings(self):
        tg, actor = await self.set_up_catalogs()
        question = "Найди последние новинки с высоким рейтингом фильмы или сериалы неважно"
        for suffix, interval in (("", "последние 90 дней"), (" 2026 год", "2026 год")):
            with self.subTest(suffix=suffix):
                self.msg.reset_mock()
                await tg.process_text(self.msg, actor, question + suffix)
                reply = "\n".join(self.card_texts())
                self.assertIn(f"Новинки · {interval} · от 7.5/10", reply)
                self.assertIn("Новый фильм · фильм · 28.11.2026 · 8.2/10 (IMDb)", reply)
                self.assertIn("Новый сериал · сериал · 13.11.2026 · 8.3/10 (TVDB)", reply)
                self.assertIn("Локальный сериал · сериал · 08.09.2026 · 8.0/10 (Jellyfin)", reply)
                self.assertEqual(reply.count("Новый фильм"), 1)
                for excluded in ("Дубликат", "Архивный фильм", "Старый сериал", "Скоро выйдет",
                                 "Низкая оценка", "Слишком мало оценок", "Повторный прокат"):
                    self.assertNotIn(excluded, reply)
                self.assertEqual("Удалённый по давности" in reply, bool(suffix))
        self.assertNotIn(actor.key, tg.guides)

    async def test_premiere_cards_keep_descriptions_with_their_posters(self):
        tg, actor = await self.set_up_catalogs()
        await tg.process_text(self.msg, actor, "Новинки фильмов и сериалов")
        first, second, third = self.card_texts()

        self.msg.edit_media.assert_awaited_once()
        self.assertIn("Новый фильм", first)
        self.assertIn("Описание фильма из медиатеки.", first)
        self.assertIn("Страна · Канада", first)
        self.assertIn("✓ В медиатеке Jellyfin", first)
        first_buttons = self.msg.edit_media.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(first_buttons[0][1].url, "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertNotIn("Добавить", [entry.text for row in first_buttons for entry in row])
        self.assertIn("Новый сериал", second)
        self.assertIn("Короткое описание сериала.", second)
        self.assertTrue(second.endswith("…"))
        self.assertNotIn("<p>", second)
        self.msg.answer.assert_awaited_once()
        self.msg.answer_photo.assert_awaited_once()
        self.assertIn("Локальный сериал", third)
        self.assertIn("История из Jellyfin.", third)
        self.assertIn("Проверено · Radarr Discover", third)
        self.assertIsNotNone(self.msg.answer_photo.await_args.kwargs["reply_markup"])

    async def test_premiere_actions_and_next_page(self):
        tg, actor = await self.set_up_catalogs(extended=True)
        tg.ai.complete = AsyncMock(return_value={"content": '{"0":"Перевод описания фильма."}'})
        await tg.process_text(self.msg, actor, "Новинки фильмов и сериалов")
        first_page = self.card_texts()
        self.assertEqual(len(first_page), 4)
        self.assertIn("Перевод описания фильма.", first_page[1])
        more_buttons = self.msg.answer.await_args.kwargs["reply_markup"].inline_keyboard
        more = next(entry.callback_data for row in more_buttons for entry in row if entry.text == "Искать ещё")
        self.msg.reply_markup = self.msg.answer.await_args.kwargs["reply_markup"]
        details_buttons = self.msg.answer.await_args_list[0].kwargs["reply_markup"].inline_keyboard
        more_details = next(entry.callback_data for entry in details_buttons[0] if entry.text == "Подробнее")
        self.assertIn("search_query=", details_buttons[0][1].url)
        await tg.handle_callback(self.msg, actor, more_details)
        self.assertIn("Длительность · 108 мин", self.msg.answer.await_args.args[0])

        tg.initial = AsyncMock(return_value=self.msg)
        tg.guided = AsyncMock()
        releases = next(entry.callback_data for row in details_buttons for entry in row if entry.text == "Найти релизы")
        await tg.handle_callback(self.msg, actor, releases)
        self.assertEqual(tg.guided.await_args.args[3][1]["tmdbId"], 104)
        self.assertEqual(self.writes, [])

        add = next(entry.callback_data for row in details_buttons for entry in row if entry.text == "Добавить")
        await tg.handle_callback(self.msg, actor, add)
        profile = tg.display.await_args.args[2].inline_keyboard[0][0].callback_data
        await tg.handle_callback(self.msg, actor, profile)
        root = tg.display.await_args.args[2].inline_keyboard[0][0].callback_data
        await tg.handle_callback(self.msg, actor, root)
        self.assertEqual(self.writes, [])
        self.assertIn("мониторинг выключен", tg.display.await_args.args[1])
        confirm = tg.display.await_args.args[2].inline_keyboard[0][0].callback_data
        await tg.handle_callback(self.msg, actor, confirm)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0]["tmdbId"], 104)
        self.assertFalse(self.writes[0]["monitored"])
        self.assertEqual(self.writes[0]["addOptions"], {"searchForMovie": False})

        self.msg.reset_mock()
        await tg.handle_callback(self.msg, actor, more)
        second_page = "\n".join(self.card_texts())
        self.assertNotIn("Новый фильм", second_page)
        self.assertIn("Дополнительный фильм 1", second_page)
        self.msg.edit_reply_markup.assert_awaited_once()
        self.msg.reset_mock()
        await tg.handle_callback(self.msg, actor, more)
        self.assertEqual(self.card_texts(), [])

    async def test_menu_premieres_continue_then_expand_without_duplicates(self):
        tg, actor = await self.set_up_catalogs(extended=True, older=True)
        tg.ai.complete = AsyncMock(return_value={"content": '{"0":"Перевод описания фильма."}'})
        await tg.route(self.msg, actor, "start")
        menu = tg.display.await_args.args[2].inline_keyboard
        entry = next(button for row in menu for button in row if "Новинки" in button.text)
        self.msg.reset_mock()
        await tg.handle_callback(self.msg, actor, entry.callback_data)
        first = "\n".join(self.card_texts())
        self.assertIn("последние 90 дней", first)
        self.assertNotIn("Летняя премьера", first)

        self.msg.reset_mock()
        await tg.process_text(self.msg, actor, "Покажи еще")
        second = "\n".join(self.card_texts())
        self.assertIn("Дополнительный фильм 1", second)
        self.assertNotIn("Новый фильм", second)
        self.assertNotIn("Летняя премьера", second)
        self.assertEqual(len([url for url in self.requests if url.path == "/Items"]), 1)

        markup = self.msg.answer_photo.await_args.kwargs["reply_markup"]
        more = next(button.callback_data for row in markup.inline_keyboard for button in row
                    if button.text == "Искать ещё")
        self.msg.reply_markup = markup
        tg.initial = AsyncMock(return_value=self.msg)
        self.msg.reset_mock()
        await tg.handle_callback(self.msg, actor, more)
        summer = "\n".join(self.card_texts())
        self.assertIn("10.06.2026 – 07.09.2026", summer)
        self.assertIn("Летняя премьера", summer)
        self.assertNotIn("Повтор из прошлого периода", summer)
        self.assertNotIn("Весенняя премьера", summer)

        self.msg.reset_mock()
        await tg.handle_callback(self.msg, actor, more)
        self.assertEqual(self.card_texts(), [])
        await tg.process_text(self.msg, actor, "Покажи ещё")
        spring = "\n".join(self.card_texts())
        self.assertIn("12.03.2026 – 09.06.2026", spring)
        self.assertIn("Весенняя премьера", spring)
        self.assertNotIn("Летняя премьера", spring)
        for path in ("/api/v3/importlist/movie", "/api/v3/movie", "/api/v3/series"):
            self.assertEqual(sum(url.path == path for url in self.requests), 1)
        self.assertEqual(sum(url.path == "/Items" for url in self.requests), 3)

    async def test_explicit_year_premieres_stop_at_the_selected_year(self):
        tg, actor = await self.set_up_catalogs()
        await tg.process_text(self.msg, actor, "Новинки 2026 года")
        self.assertIn("Удалённый по давности", "\n".join(self.card_texts()))
        self.msg.reset_mock()
        await tg.process_text(self.msg, actor, "Покажи ещё")
        self.assertIn("Все подходящие новинки уже показаны.", self.card_texts()[0])
        self.assertEqual(len([url for url in self.requests if url.path == "/Items"]), 1)

    async def test_assistant_premiere_result_stays_text(self):
        tg, actor = await self.set_up_catalogs()
        reply = await tg.ai.ask(actor, "Новинки 2026 года")
        self.assertIn("• Новый фильм · фильм", reply.text)
        self.assertNotIn("image.tmdb.org", [url.host for url in self.requests])

    async def test_unavailable_catalog_and_empty_interval_keep_discovery_flow(self):
        tg, actor = await self.set_up_catalogs(discover_status=404)
        await tg.route(self.msg, actor, "recommend", "Последние фильмы с высоким рейтингом")
        reply = "\n".join(self.card_texts())
        self.assertIn("Недоступно · Radarr Discover", reply)
        self.assertIn("Новый фильм", reply)
        self.assertTrue(all(url.host != "sonarr" for url in self.requests))

        self.requests.clear()
        self.msg.reset_mock()
        await tg.route(self.msg, actor, "library-search", "Новинки 2025 года")
        reply = tg.display.await_args.args[1]
        self.assertIn("подходящих премьер нет", reply)
        self.assertEqual([url.host for url in self.requests], ["jellyfin"])
