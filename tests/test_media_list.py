import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock

from mediabot.assistant import Assistant
from mediabot.clients.http import ServiceError
from mediabot.config import Endpoint
from mediabot.media_list import MediaListInput, MediaLists, media_request, parse_media_list
from mediabot.telegram import Telegram

from test_core import Harness


class ListInputTests(TestCase):
    def test_list_formats_do_not_consume_single_downloads_or_season_numbers(self):
        self.assertEqual(parse_media_list("Лес и море\nСад на крыше"), MediaListInput(("Лес и море", "Сад на крыше")))
        self.assertEqual(parse_media_list("Скачай эти мультики:\n1. Лес и море\n• Сад на крыше (2022)"),
                         MediaListInput(("Лес и море", "Сад на крыше (2022)"), animated=True))
        self.assertEqual(parse_media_list("Мультфильмы: «Лес, море», «Сад на крыше» (2022)"),
                         MediaListInput(("«Лес, море»", "«Сад на крыше» (2022)"), animated=True))
        self.assertIsNone(parse_media_list("Скачай Лес и море\nв 1080p"))
        self.assertIsNone(parse_media_list("1\n2\n3"))
        self.assertIsNone(parse_media_list("Лес и море"))

    def test_year_on_next_line_belongs_to_the_title(self):
        reply = "Снеговик-почтовик\n1955 г."
        self.assertIsNone(parse_media_list(reply))
        self.assertEqual((media_request(reply).title, media_request(reply).year), ("Снеговик-почтовик", 1955))
        self.assertEqual(parse_media_list(f"Скачай мультфильмы:\n{reply}\nСад на крыше\n(2022)"),
                         MediaListInput(("Снеговик-почтовик (1955)", "Сад на крыше (2022)"), animated=True))

    def test_pasted_header_quotes_and_semicolons_keep_the_release_year(self):
        parsed = parse_media_list("Скачай список мультфильмов, вот список:\n«Снеговик-почтовик» (1955);\n"
                                  "«Двенадцать месяцев» (1956);\n«Возвращение блудного попугая» (1984–1988)")
        self.assertEqual(parsed, MediaListInput(("«Снеговик-почтовик» (1955)", "«Двенадцать месяцев» (1956)",
                                                 "«Возвращение блудного попугая» (1984–1988)"), animated=True))
        request = media_request("«Двенадцать месяцев» (1956);")
        self.assertEqual((request.title, request.year), ("Двенадцать месяцев", 1956))


class MediaListTests(Harness):
    async def create_bot(self, movies, series=()):
        config = replace(self.config, telegram="12345:mock-token", radarr=Endpoint("http://radarr"),
                         sonarr=Endpoint("http://sonarr"), prowlarr=Endpoint("http://prowlarr"))
        ops = await self.ops(settings=config)
        tg = Telegram(ops, Assistant(ops))
        tg.display = AsyncMock()
        tg.initial = AsyncMock(return_value=SimpleNamespace(message_id=55))
        self.addAsyncCleanup(tg.bot.session.close)
        self.tg, self.actor, self.ops = tg, ops.actor(1), ops
        self.msg = SimpleNamespace(message_id=55)

        self.movie_root = {"id": 7, "path": "/Mult", "freeSpace": 100 * 10**9}
        self.series_root = {"id": 17, "path": "/Mult", "freeSpace": 100 * 10**9}
        self.writes = []
        self.configure_arr(ops.arr["movie"], movies, self.movie_root, {"id": 8, "path": "/Movies"})
        self.configure_arr(ops.arr["series"], series, self.series_root, {"id": 18, "path": "/TV"})

        releases = {}
        for movie in movies:
            term = f"{movie['title']} {movie['year']}"
            releases[term] = self.make_release(term, f"movie-{movie['tmdbId']}")
        for item in series:
            for season in item["seasons"]:
                number = season["seasonNumber"]
                term = f"{item['title']} S{number:02d}"
                releases[term] = self.make_release(term, f"series-{item['tvdbId']}-{number}")
        ops.prowlarr.search = AsyncMock(side_effect=lambda term, **_: [releases[term]] if term in releases else [])
        ops.import_client = AsyncMock(side_effect=lambda kind, expected_category=None: (
            ("radarr", 4) if kind == "movie" else ("sonarr", 5)))
        ops.prowlarr.grab = AsyncMock()
        tg.ai.complete = AsyncMock(return_value={"content": '{"matches":[]}'})

    def configure_arr(self, arr, entries, root, extra_root):
        collection = [item for item in entries if item.get("id")]

        async def add(external_id, profile_id, root_id, **params):
            item = next(item for item in entries if item[arr.external] == external_id)
            folder = next(row["path"] for row in (root, extra_root) if root_id == row["id"])
            added = item | {"id": external_id + 100, "path": f"{folder}/{item['title']}", "qualityProfileId": profile_id}
            collection.append(added)
            self.writes.append((arr.kind, external_id, root_id))
            return added

        async def lookup(term, **_):
            return [item for item in entries if term in {item["title"], f"tmdb:{item.get('tmdbId')}",
                                                          f"tvdb:{item.get('tvdbId')}"}]

        async def releases(item_id, season):
            item = next(row for row in collection if row["id"] == item_id)
            term = f"{item['title']} S{season:02d}" if season else f"{item['title']} {item['year']}"
            guid = f"series-{item['tvdbId']}-{season}" if season else f"movie-{item['tmdbId']}"
            return [self.make_release(term, guid) | {"approved": True}]

        arr.lookup = AsyncMock(side_effect=lookup)
        arr.add = AsyncMock(side_effect=add)
        arr.roots = AsyncMock(return_value=[root, extra_root])
        arr.collection = AsyncMock(side_effect=lambda: list(collection))
        arr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Any"}])
        arr.acquisition_releases = AsyncMock(side_effect=releases)
        arr.write = AsyncMock()
        arr.get = AsyncMock(side_effect=lambda route, **_: [{"name": "Tracker", "enableInteractiveSearch": True,
                                                            "protocol": "torrent"}] if route == "indexer" else {})

    @staticmethod
    def make_release(term, guid):
        return {"title": f"{term} 1080p H.264 MKV RUS", "indexer": "Tracker", "indexerId": 8, "guid": guid,
                "size": 10**9, "seeders": 10, "protocol": "torrent"}

    def buttons(self):
        markup = self.tg.display.await_args.args[2]
        return {item.text: item.callback_data for row in markup.inline_keyboard for item in row}

    async def press(self, label):
        button = self.buttons()[label]
        await self.tg.handle_callback(self.msg, self.actor, button)
        return button

    async def test_list_uses_ai_then_resolves_ambiguity_and_submits_once_from_one_folder(self):
        movies = [{"title": "Лес и море", "year": 2014, "tmdbId": 11},
                  {"title": "Сад на крыше", "year": 2022, "tmdbId": 22},
                  {"title": "Лес и море", "year": 2024, "tmdbId": 33},
                  {"title": "Поющие облака", "year": 2001, "tmdbId": 44, "id": 144,
                   "hasFile": True, "path": "/Movies/Поющие облака"}]
        await self.create_bot(movies)
        self.msg.answer_photo = AsyncMock()
        self.msg.answer_media_group = AsyncMock()
        self.ops.arr["movie"].poster = AsyncMock(return_value=b"poster")
        self.tg.initial.return_value = self.msg

        async def correct(messages, **_):
            title = json.loads(messages[-1]["content"])["название"]
            matches = [{"title": "Roof Garden", "alternate": "Сад на крыше (2022)", "kind": "movie"}]
            return {"content": json.dumps({"matches": matches if title == "Сад на крышэ" else []})}

        self.tg.ai.complete.side_effect = correct
        await self.tg.command(SimpleNamespace(text="/batch\nЛес и море\nСад на крышэ\nНе помню название\n"
                                                   "Сад на крыше (2022)\nПоющие облака"), self.actor)
        self.assertIn("Уточните позицию 1 из 5", self.tg.display.await_args.args[1])
        photos = self.msg.answer_media_group.await_args.args[0]
        self.assertEqual([photo.caption for photo in photos], ["1. Лес и море (2014)", "2. Лес и море (2024)"])
        self.assertEqual(self.tg.ai.complete.await_count, 2)
        self.assertEqual(self.writes, [])
        self.ops.prowlarr.search.assert_not_awaited()

        self.tg.media_lists = MediaLists(self.tg)
        await self.tg.process_text(self.msg, self.actor, "Лес и море\n2024 г.")
        self.assertIn("Уточните позицию 2 из 5", self.tg.display.await_args.args[1])
        self.assertIn("Нейросеть предложила варианты", self.tg.display.await_args.args[1])
        self.assertEqual(self.msg.answer_photo.await_args.kwargs["caption"], "1. Сад на крыше (2022)")
        await self.press("1. Сад на крыше (2022) · фильм")
        self.assertIn("Уточните позицию 3 из 5", self.tg.display.await_args.args[1])
        await self.press("Пропустить")
        self.assertIn("для всего списка", self.tg.display.await_args.args[1])
        self.assertEqual(set(self.buttons()), {"/Movies", "/Mult", "Отмена"})
        await self.press("/Mult")
        review = self.tg.display.await_args.args[1]
        for line in ("Лес и море (2024)", "Сад на крыше (2022)", "Не помню название · пропущено",
                     "повтор позиции 2", "Поющие облака (2001) · уже скачан", "Папка импорта · /Mult"):
            self.assertIn(line, review)
        self.assertEqual(self.writes, [])
        await self.tg.process_text(self.msg, self.actor, "да")
        self.ops.prowlarr.grab.assert_not_awaited()

        self.tg.media_lists = MediaLists(self.tg)
        # A failed submission for one title must leave the other title eligible in the same confirmation.
        radarr = self.ops.arr["movie"]
        radarr.write.side_effect = [ServiceError("Radarr", "раздача недоступна", 404), None]
        confirmation = await self.press("Скачать найденное")
        self.assertEqual(self.writes, [("Radarr", 33, 7), ("Radarr", 22, 7)])
        self.assertEqual([call.kwargs["json"]["guid"] for call in radarr.write.await_args_list], ["movie-33", "movie-22"])
        steps = await self.db.acquisition_steps(confirmation.removeprefix("c:"))
        self.assertEqual([step["state"] for step in steps], ["failed", "submitted"])
        self.assertIn("Отправка релиза не подтверждена сервисом", self.tg.display.await_args.args[1])
        self.assertIsNone(await self.db.media_list(self.actor.key))
        with self.assertRaisesRegex(ServiceError, "уже использовано"):
            await self.tg.handle_callback(self.msg, self.actor, confirmation)
        self.assertEqual(len(self.writes), 2)

    async def test_close_catalog_option_stays_selectable_when_ai_and_poster_are_unavailable(self):
        movie = {"title": "Снеговик-почтовик", "year": 1955, "tmdbId": 11}
        await self.create_bot([movie, {"title": "Сад на крыше", "year": 2022, "tmdbId": 22}])
        radarr = self.ops.arr["movie"]
        lookup = radarr.lookup.side_effect

        async def fuzzy(term, **kwargs):
            if term == "Снеговик-почтовек":
                return [movie]
            return await lookup(term, **kwargs)

        radarr.lookup.side_effect = fuzzy
        radarr.poster = AsyncMock(side_effect=ServiceError("Radarr", "постер отсутствует"))
        self.tg.ai.complete.side_effect = ServiceError("AI", "модель недоступна", status=503)
        self.msg.answer_photo = AsyncMock()
        await self.tg.process_text(self.msg, self.actor, "Снеговик-почтовек\n1955 г\nСад на крыше")
        self.assertIn("Поиск через нейросеть сейчас недоступен", self.tg.display.await_args.args[1])
        self.assertIn("1. Снеговик-почтовик (1955) · фильм", self.buttons())
        self.msg.answer_photo.assert_not_awaited()
        await self.press("1. Снеговик-почтовик (1955) · фильм")
        self.assertIn("/Mult", self.buttons())
        self.assertEqual(self.writes, [])

    async def test_pasted_cartoon_list_matches_years_and_expands_catalogued_parts(self):
        parts = [{"title": f"Возвращение блудного попугая (выпуск {number})", "year": year, "tmdbId": external,
                  "genres": ["Animation"]} for number, year, external in ((1, 1984, 17), (2, 1987, 18), (3, 1988, 19))]
        movies = [{"title": "Двенадцать месяцев", "year": 1956, "tmdbId": 11, "genres": ["Animation"]},
                  {"title": "Двенадцать месяцев", "year": 1973, "tmdbId": 12, "genres": ["Family"]},
                  {"title": "Вовка в тридевятом царстве", "year": 1965, "tmdbId": 13, "genres": ["Animation"]},
                  {"title": "Вовка в тридевятом царстве", "year": 2028, "tmdbId": 14, "genres": ["Family"]}, *parts]
        await self.create_bot(movies)
        radarr = self.ops.arr["movie"]
        lookup = radarr.lookup.side_effect

        async def lookup_parts(term, **kwargs):
            if term == "Возвращение блудного попугая":
                return parts
            return await lookup(term, **kwargs)

        radarr.lookup.side_effect = lookup_parts
        await self.tg.process_text(self.msg, self.actor, "Скачай список мультфильмов, вот список:\n"
                                   "«Двенадцать месяцев» (1956);\nВовка в тридевятом царстве;\n"
                                   "«Возвращение блудного попугая» (1984–1988)")
        draft = await self.tg.media_lists.load(self.actor)
        self.assertEqual([item.selected.external_id for item in draft.entries], [11, 13, 17, 18, 19])
        self.assertIn("/Mult", self.buttons())
        self.tg.ai.complete.assert_not_awaited()
        self.assertEqual(self.writes, [])

    async def test_stale_skip_shows_the_current_title_without_skipping_it(self):
        await self.create_bot([{"title": "Лес и море", "year": 2014, "tmdbId": 11},
                               {"title": "Лес и море", "year": 2024, "tmdbId": 33},
                               {"title": "Сад на крыше", "year": 2022, "tmdbId": 22}])
        await self.tg.process_text(self.msg, self.actor, "Лес и море\nСад на крыше")
        old_button = self.buttons()["Пропустить"]
        saved = await self.tg.media_lists.load(self.actor)
        await self.tg.media_lists.save(self.actor, saved)
        await self.tg.handle_callback(self.msg, self.actor, old_button)
        self.assertIn("Уточните позицию 1 из 2", self.tg.display.await_args.args[1])
        self.assertFalse((await self.tg.media_lists.load(self.actor)).entries[0].skipped)

    async def test_mixed_list_uses_a_shared_folder_and_adds_a_new_series_only_once(self):
        await self.create_bot([{"title": "Сад на крыше", "year": 2022, "tmdbId": 22}],
                              [{"title": "Маяк у реки", "year": 2023, "tvdbId": 42,
                                "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]}])
        await self.tg.process_text(self.msg, self.actor, "Сад на крыше\nмультсериал Маяк у реки")
        self.assertEqual(set(self.buttons()), {"/Mult", "Отмена"})
        await self.tg.command(SimpleNamespace(text="/Mult"), self.actor)
        self.assertIn("сез. 1, 2", self.tg.display.await_args.args[1])
        self.assertIn("3 раздач", self.tg.display.await_args.args[1])
        confirmation = await self.press("Скачать найденное")
        self.assertEqual(self.writes, [("Radarr", 22, 7), ("Sonarr", 42, 17)])
        writes = [call for arr in self.ops.arr.values() for call in arr.write.await_args_list]
        self.assertEqual([call.kwargs["json"]["guid"] for call in writes],
                         ["movie-22", "series-42-1", "series-42-2"])
        steps = await self.db.acquisition_steps(confirmation.removeprefix("c:"))
        self.assertEqual([step["state"] for step in steps], ["submitted"] * 3)

    async def test_list_checks_total_space_again_at_confirmation(self):
        await self.create_bot([{"title": "Лес и море", "year": 2014, "tmdbId": 11},
                               {"title": "Сад на крыше", "year": 2022, "tmdbId": 22}])
        await self.tg.process_text(self.msg, self.actor, "Лес и море\nСад на крыше")
        await self.press("/Mult")
        self.movie_root["freeSpace"] = 1_500_000_000
        with self.assertRaisesRegex(ServiceError, "недостаточно места для всего списка"):
            await self.press("Скачать найденное")
        self.assertEqual(self.writes, [])
        self.ops.arr["movie"].write.assert_not_awaited()

    async def test_cancel_stops_a_list_lookup_in_progress(self):
        await self.create_bot([])
        searching = asyncio.Event()

        async def lookup(_):
            searching.set()
            await asyncio.Event().wait()

        self.ops.acquisition.lookup = AsyncMock(side_effect=lookup)
        pending = asyncio.create_task(self.tg.process_text(self.msg, self.actor, "Лес и море\nСад на крыше"))
        await asyncio.wait_for(searching.wait(), timeout=2)
        await asyncio.wait_for(self.tg.route(self.msg, self.actor, "cancel"), timeout=2)
        await pending
        self.assertIsNone(await self.db.media_list(self.actor.key))
        self.assertEqual(self.writes, [])

    async def test_confirmed_list_recovers_queued_release_and_sends_only_unsent_release(self):
        await self.create_bot([{"title": "Лес и море", "year": 2014, "tmdbId": 11},
                               {"title": "Сад на крыше", "year": 2022, "tmdbId": 22}])
        await self.tg.process_text(self.msg, self.actor, "Лес и море\nСад на крыше")
        await self.press("/Mult")
        token = self.buttons()["Скачать найденное"].removeprefix("c:")
        await self.db.confirm(self.actor.key, token, 0, message_id=55)
        steps = await self.db.acquisition_steps(token)
        await self.db.update_acquisition_step(steps[0], "sending", started=int(time.time()))
        radarr = self.ops.arr["movie"]
        radarr.queue = AsyncMock(return_value={"records": [{"title": "Лес и море 2014 1080p H.264 MKV RUS",
                                                             "downloadId": "a" * 40}]})
        radarr.history = AsyncMock(return_value={"records": []})
        bot = AsyncMock()
        await self.ops.guided_jobs.poll(bot, self.tg.ai.redact)
        self.assertEqual(self.writes, [("Radarr", 22, 7)])
        self.assertEqual([step["state"] for step in await self.db.acquisition_steps(token)], ["submitted", "submitted"])
        self.assertIn("Лес и море (2014)", bot.edit_message_text.await_args.kwargs["text"])
