import asyncio
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import httpx
from PIL import Image

from mediabot import models as m
from mediabot.acquisition import (UNKNOWN_QUALITY, Request, SearchResult, evidence, jellyfin_format, public_topic, refine, release_metadata,
                                  request_from_text, season_pack)
from mediabot.assistant import Assistant
from mediabot.clients.http import ServiceError
from mediabot.config import Endpoint
from mediabot.telegram import Telegram
from test_core import Harness


def poster_bytes(color="steelblue"):
    output = io.BytesIO()
    Image.new("RGB", (40, 60), color).save(output, format="JPEG")
    return output.getvalue()


class GuidedDownloadTests(Harness):
    async def set_up_download(self, *, reject=False, existing=False, poster=False):
        self.writes = []
        self.movie = {"title": "Царевна-лягушка", "year": 1954, "tmdbId": 90512,
                      "genres": ["Animation"], "images": []}
        self.release = {"title": "Царевна-лягушка (1954) 1080p H.264 MKV RUS",
                        "guid": "preview-guid", "indexer": "Tracker", "size": 1_000_000_000,
                        "seeders": 14, "protocol": "torrent"}
        self.other_releases = []
        self.download_clients = []
        self.root_data = {"path": "/Mult", "id": 7, "accessible": True, "freeSpace": 10**12}
        self.profile_data = {"name": "Custom", "id": 7}

        def handler(req):
            route = req.url.path.rsplit("/", 1)[-1]
            if req.url.host == "image.tmdb.org":
                if poster:
                    return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=poster_bytes())
                return httpx.Response(404)
            if req.method == "POST":
                data = json.loads(req.content)
                self.writes.append((route, data))
                if route == "movie":
                    return httpx.Response(201, json={**self.movie, "id": 40,
                                                     "path": "/Mult/Царевна-лягушка (1954)", "qualityProfileId": 7})
                return httpx.Response(201, json={})
            rows = {
                "lookup": [] if "царевну" in req.url.params.get("term", "").casefold() else [self.movie],
                "movie": [{**self.movie, "id": 40, "path": "/Mult/Царевна-лягушка (1954)", "qualityProfileId": 7}]
                if existing else [],
                "rootfolder": [self.root_data],
                "qualityprofile": [self.profile_data],
                "indexer": [{"name": "Tracker (Prowlarr)", "enableInteractiveSearch": True, "protocol": "torrent"}],
                "search": [self.release, *self.other_releases],
                "downloadclient": self.download_clients if req.url.host == "prowlarr" else [
                    {"enable": True, "implementation": "QBittorrent", "protocol": "torrent", "id": 1,
                     "fields": [{"name": "movieCategory", "value": "radarr"}]},
                ],
                "release": [row | {"guid": row.get("arr_guid", "arr-guid"), "indexerId": 8,
                                   "approved": row.get("approved", not reject), "indexer": "Tracker (Prowlarr)"}
                            | row.get("arr_overrides", {})
                            for row in (self.release, *self.other_releases)],
            }
            return httpx.Response(200, json=rows[route])

        conf = replace(self.config, radarr=Endpoint("http://radarr"), prowlarr=Endpoint("http://prowlarr"),
                       telegram="12345:mock-token")
        ops = await self.ops(handler, conf)
        self.tg = Telegram(ops, Assistant(ops, await self.client(handler)))
        self.tg.display = AsyncMock()
        self.addAsyncCleanup(self.tg.bot.session.close)
        return ops, ops.actor(1)

    async def test_one_confirmation_dispatches_the_same_release(self):
        ops, actor = await self.set_up_download()
        await self.tg.process_text(None, actor, "скачай Царевну лягушку советский мультфильм и помести их в каталог мультфильмы")
        await self.tg.process_text(None, actor, "хорошо но профиль используй custom")
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("Импорт в /Mult · профиль Custom", text)
        self.assertIn("1080p", text)
        self.assertIn("Русская озвучка — по названию релиза", text)
        self.assertEqual([[item.text for item in row] for row in markup.inline_keyboard],
                         [["Скачать", "Отмена"], ["Релизы · 1"]])
        await self.tg.handle_callback(None, actor, markup.inline_keyboard[1][0].callback_data)
        details = self.tg.display.await_args.args[1]
        self.assertIn("Tracker · сиды 14", details)
        self.assertIn("1080p · MKV / H.264 · 1 ГБ", details)
        self.assertEqual(self.writes, [])
        self.assertEqual((await ops.db.rows("SELECT phase FROM proposals ORDER BY rowid"))[0][0], 4)
        msg = SimpleNamespace(message_id=55)
        await self.tg.process_text(msg, actor, "да")
        self.assertEqual(self.writes, [])
        await self.tg.handle_callback(msg, actor, "c:" + self.tg.guides[actor.key].proposal)
        self.assertEqual([route for route, _ in self.writes], ["movie", "release"])
        add = self.writes[0][1]
        self.assertEqual(add["rootFolderPath"], "/Mult")
        self.assertFalse(add["monitored"])
        self.assertFalse(add["addOptions"]["searchForMovie"])
        self.assertEqual(self.writes[1][1], {"guid": "arr-guid", "indexerId": 8})
        self.assertIn("Релиз отправлен в очередь", self.tg.display.await_args.args[1])

    async def test_direct_release_requires_explicit_download_button(self):
        ops, actor = await self.set_up_download()
        msg = SimpleNamespace(message_id=55)
        with self.assertRaises(ServiceError):
            await self.tg.handle_callback(msg, ops.actor(2), "s:confirmation:disable")
        await self.tg.handle_callback(msg, actor, "s:confirmation:disable")
        await self.tg.process_text(msg, actor, "скачай Царевну лягушку 1954")
        markup = self.tg.display.await_args.args[2].inline_keyboard
        await self.tg.handle_callback(msg, actor, markup[1][0].callback_data)
        choice = self.tg.display.await_args.args[2].inline_keyboard[0][0]
        self.assertEqual(choice.text, "Скачать №1")
        self.assertEqual(self.writes, [])
        await self.tg.handle_callback(msg, actor, choice.callback_data)
        self.assertEqual([route for route, _ in self.writes], ["movie", "release"])
        with self.assertRaises(ServiceError):
            await self.tg.handle_callback(msg, actor, choice.callback_data)
        self.assertEqual(len(self.writes), 2)

    async def test_poster_and_description_stay_on_the_download_card(self):
        _, actor = await self.set_up_download(poster=True)
        self.movie["remotePoster"] = "https://image.tmdb.org/t/p/w500/poster.jpg"
        self.movie["overview"] = "Сказка о царевне и заколдованном царевиче."
        msg = SimpleNamespace(edit_media=AsyncMock(), answer_photo=AsyncMock())
        await self.tg.process_text(msg, actor, "Царевна лягушка советский мультфильм 1954")
        markup = msg.edit_media.await_args.kwargs["reply_markup"]
        await self.tg.handle_callback(msg, actor, markup.inline_keyboard[1][0].callback_data)
        back_to_result = msg.edit_media.await_args.kwargs["reply_markup"].inline_keyboard[-1][0]
        await self.tg.handle_callback(msg, actor, back_to_result.callback_data)
        await self.tg.process_text(msg, actor, "Нужно скачать")
        await self.tg.process_text(msg, actor, "1080p")
        self.assertGreaterEqual(msg.edit_media.await_count, 4)
        msg.answer_photo.assert_not_awaited()
        poster = msg.edit_media.await_args.args[0]
        self.assertIn("Царевна-лягушка (1954)", poster.caption)
        self.assertIn("Скачать?", poster.caption)
        self.assertIn("Сказка о царевне", poster.caption)
        self.assertEqual(poster.media.data, poster_bytes())
        self.assertEqual(self.writes, [])

    async def test_unavailable_poster_preserves_download_confirmation(self):
        _, actor = await self.set_up_download()
        self.movie["remotePoster"] = "https://image.tmdb.org/t/p/w500/missing.jpg"
        msg = SimpleNamespace(edit_media=AsyncMock())
        await self.tg.process_text(msg, actor, "Царевна лягушка 1954")
        msg.edit_media.assert_not_awaited()
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("1080p", text)
        self.assertEqual(markup.inline_keyboard[0][0].text, "Скачать")
        self.assertEqual(self.writes, [])

    async def test_ambiguous_search_shows_posters_before_selection_and_on_request(self):
        ops, actor = await self.set_up_download(poster=True)
        choices = [("movie", {"title": "Конёк-Горбунок", "year": year, "tmdbId": year,
                              "remotePoster": f"https://image.tmdb.org/t/p/w500/{year}.jpg"})
                   for year in (1947, 1975)]
        ops.acquisition.lookup = AsyncMock(return_value=(choices, []))
        ops.acquisition.propose = AsyncMock(return_value=SearchResult("Раздач пока нет."))
        self.tg.ai.ask = AsyncMock()
        self.tg.bot.delete_messages = AsyncMock(return_value=True)
        msg = SimpleNamespace(edit_media=AsyncMock(side_effect=[SimpleNamespace(message_id=11), SimpleNamespace(message_id=13)]),
                              answer_photo=AsyncMock(side_effect=[SimpleNamespace(message_id=12), SimpleNamespace(message_id=14)]))
        await self.tg.process_text(msg, actor, "Конек горбунок")
        msg.edit_media.assert_awaited_once()
        msg.answer_photo.assert_not_awaited()
        self.assertIn("1947", msg.edit_media.await_args.args[0].caption)
        self.assertIn("1975", msg.edit_media.await_args.args[0].caption)
        ops.acquisition.propose.assert_not_awaited()

        await self.tg.process_text(msg, actor, "Покажи постеры")
        self.assertEqual(msg.edit_media.await_count, 2)
        msg.answer_photo.assert_not_awaited()
        ops.acquisition.lookup.assert_awaited_once()
        self.tg.ai.ask.assert_not_awaited()
        markup = msg.edit_media.await_args.kwargs["reply_markup"]
        self.assertIn("1947", markup.inline_keyboard[0][0].text)
        self.assertIn("1975", markup.inline_keyboard[1][0].text)
        photo_message = SimpleNamespace(message_id=13, photo=[1], edit_caption=AsyncMock(), edit_media=AsyncMock())
        await self.tg.handle_callback(photo_message, actor, markup.inline_keyboard[0][0].callback_data)
        self.tg.bot.delete_messages.assert_awaited_once_with(chat_id=actor.user, message_ids=[11], request_timeout=5)
        self.assertEqual(ops.acquisition.propose.await_args.args[3]["year"], 1947)
        self.assertIn("1947", photo_message.edit_media.await_args.args[0].caption)
        self.assertNotIn("1975", photo_message.edit_media.await_args.args[0].caption)
        self.assertEqual(msg.edit_media.await_count, 2)
        self.assertEqual(self.writes, [])

    async def test_year_selection_clears_card_even_if_its_posters_are_still_sending(self):
        ops, actor = await self.set_up_download(poster=True)
        choices = [("movie", {"title": "Конёк-Горбунок", "year": year, "tmdbId": year,
                              "remotePoster": f"https://image.tmdb.org/t/p/w500/{year}.jpg"})
                   for year in (1947, 1975)]
        sending, finish_sending, year_resolved = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def lookup(request):
            if request.year == 1975:
                year_resolved.set()
                return [choices[1]], []
            return choices, []

        async def send_card(*args, **kwargs):
            sending.set()
            await finish_sending.wait()
            return SimpleNamespace(message_id=22)

        ops.acquisition.lookup = AsyncMock(side_effect=lookup)
        ops.acquisition.propose = AsyncMock(return_value=SearchResult("Раздач пока нет."))
        self.tg.bot.delete_messages = AsyncMock(return_value=True)
        cards = SimpleNamespace(edit_media=AsyncMock(side_effect=send_card))
        progress = SimpleNamespace(message_id=23)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.tg.process_text(cards, actor, "Конек горбунок"))
            await asyncio.wait_for(sending.wait(), 2)
            tasks.create_task(self.tg.process_text(progress, actor, "1975"))
            await asyncio.wait_for(year_resolved.wait(), 2)
            self.tg.bot.delete_messages.assert_not_awaited()
            finish_sending.set()

        self.tg.bot.delete_messages.assert_awaited_once_with(chat_id=actor.user, message_ids=[22], request_timeout=5)
        self.assertEqual(ops.acquisition.propose.await_args.args[3]["year"], 1975)
        self.assertIs(self.tg.display.await_args.args[0], progress)

    async def test_version_without_poster_is_still_selectable(self):
        ops, actor = await self.set_up_download(poster=True)
        choices = [("movie", {"title": "Конёк-Горбунок", "year": 1947, "tmdbId": 1,
                              "remotePoster": "https://image.tmdb.org/t/p/w500/1947.jpg"}),
                   ("movie", {"title": "Конёк-Горбунок", "year": 1975, "tmdbId": 2})]
        ops.acquisition.lookup = AsyncMock(return_value=(choices, []))
        msg = SimpleNamespace(edit_media=AsyncMock(), answer=AsyncMock())
        await self.tg.process_text(msg, actor, "Конек горбунок")
        self.assertIn("1947", msg.edit_media.await_args.args[0].caption)
        self.assertIn("1975", msg.edit_media.await_args.args[0].caption)
        self.assertIn("1975", msg.edit_media.await_args.kwargs["reply_markup"].inline_keyboard[1][0].text)
        msg.answer.assert_not_awaited()

    async def test_poster_reply_without_search_does_not_use_model(self):
        _, actor = await self.set_up_download()
        self.tg.ai.ask = AsyncMock()
        await self.tg.process_text(None, actor, "Покажи постеры")
        self.assertEqual(self.tg.display.await_args.args[1], "Сначала напишите название фильма или сериала.")
        self.tg.ai.ask.assert_not_awaited()

    async def test_rejected_release_never_substituted(self):
        ops, actor = await self.set_up_download(reject=True)
        request = replace(request_from_text("скачай фильм Царевна-лягушка 1954"), profile="Custom")
        proposal = await ops.acquisition.propose(actor, request, "movie", self.movie)
        with self.assertRaisesRegex(ServiceError, "отклонён профилем"):
            await ops.approve(actor, proposal.proposal)
        self.assertEqual([route for route, _ in self.writes], ["movie"])

    async def test_profile_refusal_uses_the_confirmed_prowlarr_release_and_import_category(self):
        ops, actor = await self.set_up_download()
        self.release["indexerId"] = 8
        ops.import_client = AsyncMock(return_value=("radarr", 4))
        ops.prowlarr.grab = AsyncMock()
        ops.arr["movie"].acquisition_releases = AsyncMock(return_value=[self.release | {"guid": "arr-guid",
            "approved": False, "rejections": [UNKNOWN_QUALITY]}])
        request = request_from_text("скачай фильм Царевна-лягушка 1954")
        result = await ops.acquisition.propose(actor, request, "movie", self.movie)
        self.assertTrue(result.preferred.plan.arr_first)
        self.assertIn("Prowlarr", result.text)
        self.assertEqual(self.writes, [])
        ops.prowlarr.grab.assert_not_awaited()
        await ops.approve(actor, result.proposal)
        ops.import_client.assert_awaited_with("movie", "radarr")
        ops.prowlarr.grab.assert_awaited_once_with(8, "preview-guid", client_id=4)
        self.assertEqual([route for route, _ in self.writes], ["movie"])

    async def test_format_gate_blocks_archives_on_prowlarr_at_confirmation(self):
        ops, actor = await self.set_up_download()
        self.release.update(title="Царевна-лягушка (1954) 1080p RUS", container="mkv", indexerId=8)
        ops.import_client = AsyncMock(return_value=("radarr", 4))
        ops.prowlarr.grab = AsyncMock()
        ops.arr["movie"].acquisition_releases = AsyncMock(return_value=[])
        request = request_from_text("скачай фильм Царевна-лягушка 1954")
        result = await ops.acquisition.propose(actor, request, "movie", self.movie)
        self.assertTrue(result.preferred.plan.arr_first)
        self.release["container"] = "zip"
        with self.assertRaisesRegex(ServiceError, "изменилась или недоступна"):
            await ops.approve(actor, result.proposal)
        ops.prowlarr.grab.assert_not_awaited()
        self.assertEqual([route for route, _ in self.writes], ["movie"])

    def test_jellyfin_format_rejects_an_explicit_unrecognised_codec(self):
        self.assertTrue(jellyfin_format({"title": "Фильм 1080p MKV", "videoCodec": "H.264"}))
        self.assertFalse(jellyfin_format({"title": "Фильм 1080p MKV", "videoCodec": "Unsupported"}))
        self.assertFalse(jellyfin_format({"title": "Фильм 1080p WEB-DL"}))

    async def test_ordered_hdr_and_sdr_settings_rank_releases_across_sources(self):
        ops, actor = await self.set_up_download(existing=True)
        msg = SimpleNamespace(message_id=55)
        await self.tg.handle_callback(msg, actor, "s:edit:quality_priority")
        await self.tg.process_text(msg, actor, "2к SDR, 2к HDR, 1080p")
        self.assertEqual((await self.db.preferences(actor.key))["quality_priority"], ["1440p SDR", "1440p HDR", "1080p"])
        hdr = self.release | {"title": "Царевна-лягушка (1954) 2K HDR HEVC MKV RUS", "guid": "hdr", "indexerId": 8}
        sdr = hdr | {"title": hdr["title"].replace("HDR", "SDR"), "guid": "sdr"}
        unknown = hdr | {"title": hdr["title"].replace(" HDR", ""), "guid": "unknown"}
        ops.arr["movie"].acquisition_releases = AsyncMock(return_value=[hdr])
        ops.prowlarr.search = AsyncMock(return_value=[unknown, sdr])
        ops.import_client = AsyncMock(return_value=("radarr", 4))
        result = await ops.acquisition.preview(actor, Request(self.movie["title"], "movie"), "movie", self.movie)
        self.assertEqual(result.preferred.plan.release_guid, "sdr")
        self.assertEqual(result.releases[0].dynamic_range, "SDR")
        self.assertIn("1440p SDR", result.text)

    async def test_telegram_correction_uses_the_previous_title(self):
        ops, actor = await self.set_up_download()
        series = {"title": "Bass X Machina", "year": 2026, "tvdbId": 67, "seasons": [{"seasonNumber": 1}]}
        movie = {"title": "Bass x Machina", "tmdbId": 234}
        ops.acquisition.lookup = AsyncMock(side_effect=[([("movie", movie), ("series", series)], []),
                                                       ([("series", series)], [])])
        ops.acquisition.propose = AsyncMock(return_value=SearchResult("Раздач пока нет."))
        await self.tg.process_text(None, actor, "Bass X Machina")
        await self.tg.process_text(None, actor, "Это сериал")
        corrected = ops.acquisition.lookup.await_args.args[0]
        self.assertEqual((corrected.title, corrected.kind), ("Bass X Machina", "series"))
        self.assertEqual(ops.acquisition.propose.await_args.args[1].season, 1)
        self.assertEqual(self.tg.display.await_args.args[1], "«Bass X Machina (2026)»\nРаздач пока нет.")

    async def test_short_year_and_download_follow_up_keep_the_title(self):
        ops, actor = await self.set_up_download()
        choices = [("movie", self.movie | {"year": 1971}), ("movie", self.movie)]
        ops.acquisition.lookup = AsyncMock(side_effect=[(choices, []), ([choices[1]], [])])
        await self.tg.route(None, actor, "search")
        await self.tg.process_text(None, actor, "Царевна лягушка советский мультфильм")
        self.assertIn("напишите год", self.tg.display.await_args.args[1])
        await self.tg.route(None, actor, "search")
        await self.tg.process_text(None, actor, "54 года")
        self.assertEqual(ops.acquisition.lookup.await_args.args[0].year, 1954)
        draft = self.tg.guides[actor.key]
        await self.tg.process_text(None, actor, "Царевна лягушка советский мультфильм")
        await self.tg.process_text(None, actor, "Нужно скачать")
        self.assertIs(self.tg.guides[actor.key], draft)
        self.assertEqual(self.tg.display.await_args.args[1], draft.offer)
        self.assertEqual(ops.acquisition.lookup.await_count, 2)
        self.assertEqual(self.writes, [])

    async def test_missing_seasons_keep_the_series_and_use_sonarr_file_counts(self):
        ops, actor = await self.set_up_download()
        series = {"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993,
                  "seasons": [{"seasonNumber": number,
                               "statistics": {"totalEpisodeCount": 20, "episodeFileCount": files}}
                              for number, files in ((0, 0), (1, 0), (2, 20), (7, 5), (11, 0))]}
        sonarr = ops.arr["series"]
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.lookup = AsyncMock(return_value=[series, {"title": "Me and the Others", "tvdbId": 9}])
        ops.acquisition.lookup = AsyncMock(side_effect=AssertionError("missing seasons must use the Sonarr collection"))
        ops.acquisition.propose = AsyncMock(return_value=SearchResult("Раздача ждёт подтверждения.", proposal="token"))
        self.tg.ai.complete = AsyncMock(side_effect=AssertionError("season commands must not call the model"))

        await self.tg.process_text(None, actor, "Найди и скачай отсутствующие сезоны сериала секретные материалы")
        self.assertIn("Сезоны без файлов — 1, 11.", self.tg.display.await_args.args[1])
        self.assertTrue(request_from_text("Найди отсутствующие сезоны автоматически").auto_seasons)
        await self.tg.process_text(None, actor, "Какие уже скачаны?")
        self.assertIn("Полностью скачаны сезоны 2.", self.tg.display.await_args.args[1])
        self.tg.ai.complete.assert_not_awaited()
        sonarr.lookup.assert_not_awaited()
        await self.tg.process_text(None, actor, "Нет, x-files")
        await self.tg.process_text(None, actor, "Найди и скачай остальные сезоны")
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("The X-Files (1993)", text)
        self.assertIn("Сезоны без файлов — 1, 11.", text)
        self.assertIn("Частично скачаны — 7 (5 из 20).", text)
        self.assertEqual([button.text for button in markup.inline_keyboard[0]], ["1", "7", "11"])
        ops.acquisition.propose.assert_not_awaited()
        await self.tg.process_text(None, actor, "2")
        ops.acquisition.propose.assert_not_awaited()
        await self.tg.handle_callback(None, actor, markup.inline_keyboard[0][1].callback_data)
        self.assertEqual(ops.acquisition.propose.await_args.args[1].season, 7)
        self.assertEqual(self.tg.display.await_args.args[2].inline_keyboard[0][0].text, "Скачать")
        self.assertEqual(self.writes, [])

    async def test_missing_seasons_without_title_use_the_last_sonarr_status_answer(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        sonarr.collection = AsyncMock(return_value=[{"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993,
            "seasons": [{"seasonNumber": 1, "statistics": {"totalEpisodeCount": 24, "episodeFileCount": 0}}]}])
        await self.tg.process_text(None, actor, "Найди и скачай остальные сезоны")
        self.assertIn("Напишите название", self.tg.display.await_args.args[1])
        await self.tg.process_text(None, actor, "Сколько скачано сезонов x-files")
        await self.tg.process_text(None, actor, "Найди и скачай оставшиеся сезоны")
        self.assertIn("The X-Files (1993)\nСезоны без файлов — 1.", self.tg.display.await_args.args[1])

    async def test_localized_season_questions_take_precedence_over_search_menu(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        sonarr.collection = AsyncMock(return_value=[{"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993,
            "seasons": [{"seasonNumber": n, "statistics": {"totalEpisodeCount": 20, "episodeFileCount": files}}
                        for n, files in ((1, 0), (2, 20), (10, 0), (11, 0))]}])
        sonarr.lookup = AsyncMock(side_effect=AssertionError("known aliases must match the installed series"))
        for target, question in (
            ("search", "Сколько сезонов секретных материалов скачано"),
            ("series", "Сколько сезонов сериала секретные материалы скачано?"),
            ("movie", "Сколько сезонов x-files скачано?"),
        ):
            with self.subTest(target=target):
                await self.tg.route(None, actor, target)
                await self.tg.process_text(None, actor, question)
                text = self.tg.display.await_args.args[1]
                self.assertIn("The X-Files (1993)", text)
                self.assertIn("Скачано полностью 1 из 4 сезонов.", text)
        sonarr.lookup.assert_not_awaited()

    async def test_all_seasons_and_selection_of_two_seasons_are_not_title_searches(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        series = {"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993,
                  "seasons": [{"seasonNumber": n, "statistics": {"totalEpisodeCount": 20, "episodeFileCount": files}}
                              for n, files in ((1, 0), (2, 20), (7, 0), (10, 0), (11, 0))]}
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.lookup = AsyncMock(return_value=[series, {"tvdbId": 22, "title": "Bible Secrets Revealed", "year": 2013}])

        async def preview(actor, request, row, seasons):
            return [(n, None, "Условная проверка") for n in seasons]

        ops.acquisition.preview_seasons = AsyncMock(side_effect=preview)
        await self.tg.process_text(None, actor, "Найди и скачай все сезоны секретных материалов")
        self.assertEqual(ops.acquisition.preview_seasons.await_args.args[3], (1, 7, 10, 11))
        sonarr.lookup.assert_not_awaited()

        await self.tg.process_text(None, actor, "Секретные материалы")
        sonarr.lookup.assert_not_awaited()
        self.assertIn("The X-Files", self.tg.display.await_args.args[1])
        self.assertNotIn("Bible Secrets", self.tg.display.await_args.args[1])
        await self.tg.process_text(None, actor, "10 и 11 сезон")
        self.assertEqual(ops.acquisition.preview_seasons.await_args.args[3], (10, 11))
        self.assertIn("Подходящих раздач для сезонов 10, 11", self.tg.display.await_args.args[1])
        self.assertEqual(self.writes, [])

    async def test_monitor_all_uses_series_context_after_restart_and_only_updates_on_confirmation(self):
        ops, actor = await self.set_up_download()
        series = {"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993, "monitored": False,
                  "seasons": [{"seasonNumber": n, "monitored": False,
                               "statistics": {"totalEpisodeCount": 24, "episodeFileCount": 0}} for n in (0, 1, 7)]}
        sonarr = ops.arr["series"]
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.lookup = AsyncMock(return_value=[series])
        sonarr.item = AsyncMock(return_value=series)
        sonarr.write = AsyncMock(return_value=series)
        ops.acquisition.lookup = AsyncMock(side_effect=AssertionError("monitor command must not search for a title"))
        ops.acquisition.propose = AsyncMock(side_effect=AssertionError("monitor command must not search for releases"))
        await self.tg.process_text(None, actor, "Найди и скачай остальные сезоны секретных материалов")
        bot = Telegram(ops, self.tg.ai)
        bot.display = AsyncMock()
        self.addAsyncCleanup(bot.bot.session.close)
        await bot.process_text(None, actor, "Включи мониторинг всех сезонов")
        text, markup = bot.display.await_args.args[1:]
        self.assertIn("Включить мониторинг в Sonarr · The X-Files (1993)", text)
        self.assertIn("Сезоны — 1, 7", text)
        self.assertEqual(markup.inline_keyboard[0][0].text, "Подтвердить")
        sonarr.write.assert_not_awaited()
        await bot.handle_callback(SimpleNamespace(message_id=55), actor, markup.inline_keyboard[0][0].callback_data)
        sonarr.write.assert_awaited_once()
        self.assertEqual(sonarr.write.await_args.args, ("PUT", "series/71"))
        self.assertEqual([s["monitored"] for s in sonarr.write.await_args.kwargs["json"]["seasons"]], [False, True, True])
        self.assertTrue(sonarr.write.await_args.kwargs["json"]["monitored"])
        await bot.process_text(None, actor, "Включи мониторинг всех сезонов сериала секретные материалы")
        self.assertIn("The X-Files", bot.display.await_args.args[1])
        self.assertEqual(sonarr.write.await_count, 1)

    async def test_visionquest_alias_finds_complete_episode_range(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        series = {"id": 71, "tvdbId": 426606, "title": "VisionQuest", "year": 2026, "path": "/tv/VisionQuest",
                  "qualityProfileId": 7, "seasons": [{"seasonNumber": 1, "statistics":
                  {"totalEpisodeCount": 8, "episodeFileCount": 0}}]}
        sonarr.lookup = AsyncMock(return_value=[series])
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[{"name": "Tracker", "enableInteractiveSearch": True, "protocol": "torrent"}])
        full = {"title": "Квест Вижна / Квест Вижена / VisionQuest / S1E1-8 of 8 WEB-DL 1080p H.264 RHS",
                "guid": "full", "indexer": "Tracker", "indexerId": 8, "size": 1_000_000_000,
                "protocol": "torrent", "seeders": 10, "fullSeason": False}
        partial = full | {"title": full["title"].replace("E1-8", "E1-6"), "guid": "partial"}
        sonarr.acquisition_releases = AsyncMock(return_value=[full, partial])
        sonarr.write = AsyncMock()
        await self.tg.process_text(None, actor, "вижин квест сериал")
        sonarr.lookup.assert_awaited_once_with("tvdb:426606")
        sonarr.acquisition_releases.assert_awaited_once_with(71, 1)
        draft = self.tg.guides[actor.key]
        self.assertIn("VisionQuest", draft.offer)
        self.assertEqual([item.offer.plan.release_guid for item in draft.releases if item.offer], ["full"])
        self.assertIn("VisionQuest S01", draft.releases[0].offer.plan.queue_title)
        sonarr.write.assert_not_awaited()
        await ops.approve(actor, draft.proposal)
        sonarr.write.assert_awaited_once_with("POST", "release", json={"indexerId": 8, "guid": "full"})

        sonarr.acquisition_releases.return_value = [partial]
        ops.prowlarr.search = AsyncMock(return_value=[full])
        ops.import_client = AsyncMock(return_value=("sonarr", 4))
        preview = await ops.acquisition.preview(actor, replace(draft.request, season=1), "series", series)
        self.assertEqual(preview.preferred.plan.prowlarr_query, "VisionQuest S01")
        self.assertEqual(preview.preferred.plan.release_guid, "full")

    async def test_auto_batches_verified_seasons_via_prowlarr_after_sonarr_timeout(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        series = {"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993, "path": "/tv/The X-Files",
                  "qualityProfileId": 7, "seasons": [{"seasonNumber": n, "statistics":
                  {"totalEpisodeCount": 20, "episodeFileCount": files}} for n, files in ((1, 0), (2, 20), (7, 0), (11, 0))]}
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[{"name": "Tracker", "enableInteractiveSearch": True, "protocol": "torrent"}])
        sonarr.acquisition_releases = AsyncMock(side_effect=ServiceError("Sonarr", "истекло время ожидания"))
        sonarr.write = AsyncMock()
        ops.import_client = AsyncMock(return_value=("sonarr", 12))
        ops.prowlarr.grab = AsyncMock()

        second_started = asyncio.Event()

        async def search(query, *, retry=True):
            number = int(query[-2:])
            if not retry:
                if number == 1:
                    await asyncio.wait_for(second_started.wait(), 2)
                elif number == 7:
                    second_started.set()
            if number == 11:
                return []
            return [{"title": f"The X-Files S{number:02} 1080p H.264 MKV", "indexer": "Tracker", "indexerId": 8,
                     "protocol": "torrent", "guid": f"release-{number}", "size": 1_000_000_000, "seeders": 10,
                     "description": "Аудио #1: AAC 2 ch (Russian)"}]

        ops.prowlarr.search = AsyncMock(side_effect=search)
        await self.tg.process_text(None, actor, "Найди и скачай все остальные сезоны x-files")
        markup = self.tg.display.await_args.args[2]
        self.assertEqual([button.text for button in markup.inline_keyboard[0]], ["1", "7", "11"])
        auto = markup.inline_keyboard[-1][0]
        self.assertEqual(auto.text, "Автоподбор всех сезонов")
        await self.tg.handle_callback(None, actor, auto.callback_data)
        sonarr.acquisition_releases.assert_awaited_once()
        self.assertEqual(sonarr.collection.await_count, 2)  # library selection, then one batch snapshot
        sonarr.roots.assert_awaited_once()
        sonarr.profiles.assert_awaited_once()
        sonarr.get.assert_awaited_once_with("indexer")
        ops.import_client.assert_awaited_once_with("series")
        self.assertTrue(all(not attempt.kwargs["retry"] for attempt in ops.prowlarr.search.await_args_list))
        ops.prowlarr.grab.assert_not_awaited()
        text = self.tg.display.await_args.args[1]
        self.assertIn("Подобрано сезонов · 2", text)
        self.assertIn("раздачи не найдены для сезонов 11", text)
        self.assertIn("категорию qBittorrent «sonarr»", text)
        token = self.tg.guides[actor.key].proposal
        await ops.approve(actor, token)
        self.assertEqual(ops.prowlarr.grab.await_args_list,
                         [call(8, "release-1", client_id=12), call(8, "release-7", client_id=12)])
        self.assertEqual(ops.import_client.await_args_list,
                         [call("series"), call("series", "sonarr"), call("series", "sonarr")])
        sonarr.write.assert_not_awaited()

    async def test_rings_season_pack_can_be_changed_after_restart_and_needs_a_button(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        series = {"id": 28, "tvdbId": 367506, "title": "The Lord of the Rings: The Rings of Power", "year": 2022,
                  "path": "/tv/Rings of Power", "qualityProfileId": 7, "seasons": [
                      {"seasonNumber": n, "statistics": {"totalEpisodeCount": 8, "episodeFileCount": files}}
                      for n, files in ((1, 0), (2, 0), (3, 8))]}
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.lookup = AsyncMock(side_effect=AssertionError("localized title should resolve in the library"))
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[{"name": "Tracker", "enableInteractiveSearch": True, "protocol": "torrent"}])
        sonarr.write = AsyncMock()
        ops.import_client = AsyncMock(return_value=("sonarr", 12))
        ops.prowlarr.grab = AsyncMock()

        def release(season, suffix, guid):
            return {"title": f"{series['title']} S{season}E1-8 of 8 {suffix} MKV", "guid": guid, "indexer": "Tracker",
                    "indexerId": 8, "size": 10**9, "seeders": 5, "protocol": "torrent"}

        full_one = release(1, "WEB-DL 1080p RHS", "one")
        alt_one = release(1, "WEB-DL 720p RHS", "one-alt")
        full_two = release(2, "WEB-DL 1440p RHS", "two")
        hdr_two = release(2, "WEB-DL 1440p Dolby Vision RHS", "hdr")
        partial = release(2, "WEB-DL 1440p RHS", "partial")
        partial["title"] = partial["title"].replace("E1-8", "E1-7")

        async def sonarr_releases(item, season):
            row = full_one if season == 1 else full_two
            return [row | {"rejected": True, "approved": False, "rejections": ["Full season pack"]}]

        async def prowlarr_search(query, *, retry=True):
            return [full_one, alt_one] if query.endswith("S01") else [hdr_two, full_two, partial, full_one]

        sonarr.acquisition_releases = AsyncMock(side_effect=sonarr_releases)
        ops.prowlarr.search = AsyncMock(side_effect=prowlarr_search)
        msg = SimpleNamespace(message_id=55)
        self.tg.ai.ask = AsyncMock(side_effect=AssertionError("guided download must not call AI"))
        await self.tg.process_text(msg, actor, "Нужно найти и скачать остальные сезоны сериала Кольца власти")
        self.assertIn("Сезоны без файлов — 1, 2.", self.tg.display.await_args.args[1])
        await self.tg.process_text(msg, actor, "Ищи без hdr и желательно в 2к")
        draft = self.tg.guides[actor.key]
        self.assertEqual(draft.request.preferred_quality, "1440p")
        self.assertEqual([r.offer.plan.release_guid for r in draft.batch_choices.values()], ["one", "two"])
        self.assertEqual({r.offer.plan.release_guid for r in draft.batch_results[2].releases if r.offer}, {"two"})
        old_markup = self.tg.display.await_args.args[2]
        season_button = old_markup.inline_keyboard[1][0].callback_data
        self.tg.guides.clear()
        ops.refs.clear()
        await self.tg.handle_callback(msg, actor, season_button)
        season_button = self.tg.display.await_args.args[2].inline_keyboard[1][0].callback_data
        await self.tg.handle_callback(msg, actor, season_button)
        alternative = self.tg.display.await_args.args[2].inline_keyboard[0][1].callback_data
        await self.tg.handle_callback(msg, actor, alternative)
        draft = self.tg.guides[actor.key]
        self.assertEqual([r.offer.plan.release_guid for r in draft.batch_choices.values()], ["one-alt", "two"])
        expired = draft.proposal
        draft.offer_expires = 0
        await self.tg.handle_callback(msg, actor, "c:" + expired)
        token = draft.proposal
        self.assertNotEqual(token, expired)
        await self.tg.process_text(msg, actor, "да")
        ops.prowlarr.grab.assert_not_awaited()
        await self.tg.handle_callback(msg, actor, "c:" + token)
        self.assertEqual(ops.prowlarr.grab.await_args_list, [call(8, "one-alt", client_id=12), call(8, "two", client_id=12)])
        sonarr.write.assert_not_awaited()
        self.assertIsNone(await self.db.search_context(actor.key))

    async def test_recent_movie_requests_use_catalogue_facts_and_windows_changes_topic(self):
        ops, actor = await self.set_up_download()
        radarr = ops.arr["movie"]
        group = {"tmdbId": 1458846}
        base = {"title": "Однажды в… Голливуде", "tmdbId": 466272, "year": 2019, "collection": group}
        alternative = {"title": "Однажды в Голливуде", "tmdbId": 8944, "year": 2008}
        sequel = {"title": "Новые похождения Клиффа Бута", "tmdbId": 1457866, "year": 2026, "id": 191,
                  "collection": group, "hasFile": False, "inCinemas": "2026-11-25T00:00:00Z",
                  "digitalRelease": "2026-12-23T00:00:00Z"}
        radarr.collection = AsyncMock(return_value=[sequel])
        radarr.lookup = AsyncMock(side_effect=lambda term: [base, alternative] if "голливуде" in term.casefold() else [sequel])
        radarr.item = AsyncMock(return_value=sequel)
        self.tg.ai.ask = AsyncMock(side_effect=AssertionError("verified catalogue facts need no model"))
        for request in ("Найди продолжение фильма однажды в Голливуде", "Подожди, вышел же фильм про Клиффа Бута",
                        "Поищи фильм похождения Клиффа Бута", "Ошибаешься"):
            await self.tg.process_text(None, actor, request)
            response = self.tg.display.await_args.args[1]
            self.assertIn(sequel["title"], response)
            self.assertIn("23.12.2026", response)
            self.assertIn("файла нет", response)
        radarr.item.assert_has_awaits([call(191), call(191)])
        self.assertEqual((await ops.db.dialogue(actor.key)).media.external_id, 1457866)
        ops.acquisition.propose = AsyncMock(return_value=SearchResult("Раздачи для выбранного фильма"))
        await self.tg.process_text(None, actor, "Скачай его")
        old = await self.tg.current_search_context(actor)
        self.assertEqual(old.selected[1]["tmdbId"], 1457866)
        await self.tg.process_text(None, actor, "Найди мне торрент с windows 11 и пришли ссылку, на последний дистрибутив")
        toolbar = self.tg.display.await_args.args[2].inline_keyboard
        self.assertIn("microsoft.com/software-download/windows11", toolbar[0][0].url)
        self.tg.guides.clear()
        await self.tg.process_text(None, actor, "Скачай его")
        self.assertIn("Какой фильм или сериал скачать?", self.tg.display.await_args.args[1])
        self.assertEqual((await ops.db.search_context(actor.key))["topic"], old.topic)
        ops.acquisition.propose.assert_awaited_once()
        self.assertEqual(self.writes, [])

    async def test_movie_release_request_resolves_a_character_and_confirms_the_same_torrent(self):
        ops, actor = await self.set_up_download(existing=True)
        title = "Новые похождения Клиффа Бута"
        original = "The Further Mis-Adventures of Cliff Booth"
        self.movie.update(title=title, originalTitle=original, year=2026, tmdbId=1457866)
        self.release.update(title=f"{title} (2026) 2K H.264 MKV | D | Movie Dubbing")
        ops.prowlarr.search = AsyncMock(return_value=[])
        await ops.db.update_preferences(actor.key, {"preferred_voiceovers": ["Red Head Sound", "Movie Dubbing"]})
        radarr = ops.arr["movie"]
        radarr.lookup = AsyncMock(side_effect=lambda term: [self.movie] if term in {"Клиффа Бута", title, original} else [])
        self.tg.ai.complete = AsyncMock(return_value={"content": json.dumps({"titles": [original, title]})})
        msg = SimpleNamespace(message_id=55)

        await self.tg.route(msg, actor, "search", "Найди торрент фильма про Клиффа Бута в 2К без HDR")

        self.tg.ai.complete.assert_awaited_once()
        prompt = json.loads(self.tg.ai.complete.await_args.args[0][-1]["content"])
        self.assertEqual(prompt["название"], "про Клиффа Бута")
        self.assertEqual(prompt["близкие названия"], [f"{title} (2026)"])
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn(title, text)
        self.assertIn("1440p", text)
        self.assertIn("Поиск через Radarr", text)
        ops.prowlarr.search.assert_not_awaited()
        self.assertIn("Русская озвучка — по названию релиза · Movie Dubbing", text)
        self.assertIn("Совпадение с приоритетом озвучек — №2 Movie Dubbing", text)
        download = markup.inline_keyboard[0][0]
        self.assertEqual(download.text, "Скачать")
        self.assertTrue(self.tg.guides[actor.key].request.no_hdr)
        self.assertEqual((await ops.db.dialogue(actor.key)).media.external_id, 1457866)
        await self.tg.process_text(msg, actor, "да")
        self.assertEqual(self.writes, [])
        await self.tg.handle_callback(msg, actor, download.callback_data)
        self.assertEqual(self.writes, [("release", {"guid": "arr-guid", "indexerId": 8})])

    async def test_movie_quality_followup_uses_prowlarr_only_after_filtering_radarr(self):
        ops, actor = await self.set_up_download(existing=True)
        reference = ops.media_reference("movie", self.movie)
        await ops.db.start_dialogue(actor.key, "catalog", media=reference)
        radarr = ops.arr["movie"]
        radarr.acquisition_releases = AsyncMock(return_value=[
            self.release | {"indexerId": 8, "approved": True},
        ])
        release = self.release | {"title": "Царевна-лягушка (1954) 2 К H.264 MKV RHS", "indexerId": 8}
        ops.prowlarr.search = AsyncMock(return_value=[release])
        ops.import_client = AsyncMock(return_value=("radarr", 4))
        ops.prowlarr.grab = AsyncMock()

        await self.tg.process_text(None, actor, "Скачай его в 2К без HDR")

        draft = self.tg.guides[actor.key]
        self.assertEqual(draft.request.quality, "1440p")
        self.assertEqual(draft.selected[1]["tmdbId"], self.movie["tmdbId"])
        radarr.acquisition_releases.assert_awaited_once_with(40, None)
        ops.prowlarr.search.assert_awaited_once_with("Царевна-лягушка 1954", retry=True)
        self.assertEqual(draft.releases[0].quality, "1440p")
        self.assertEqual(draft.releases[1].status, "Требуется 1440p")
        self.assertIn("Через Prowlarr", draft.offer)
        ops.prowlarr.grab.assert_not_awaited()
        self.assertEqual(self.writes, [])
        await ops.approve(actor, draft.proposal)
        ops.prowlarr.grab.assert_awaited_once_with(8, release["guid"], client_id=4)

    async def test_movie_redownload_keeps_the_dialogue_and_waits_for_the_button(self):
        ops, actor = await self.set_up_download(existing=True)
        title, original = "Новые похождения Клиффа Бута", "The Further Mis-Adventures of Cliff Booth"
        self.movie.update(id=40, title=title, originalTitle=original, year=2026, tmdbId=1457866,
                          hasFile=True, monitored=False,
                          movieFile={"quality": {"quality": {"name": "WEBDL-2160p"}}})
        cutoff = "Existing file meets cutoff: WEB 2160p (WEBDL-2160p, WEBRip-2160p) []"
        self.release.update(title=f"{title} / {original} (2026) WEB-DL 1080p H.264 MKV Movie Dubbing",
                            approved=False, rejections=[cutoff], arr_guid="replacement")
        self.other_releases = [
            self.release | {"title": self.release["title"].replace("1080p", "2160p"),
                            "arr_guid": "4k"},
            self.release | {"title": self.release["title"].replace("1080p", "720p"),
                            "arr_guid": "blocked", "rejections": [cutoff, "Torrent is blocked"]},
        ]
        radarr = ops.arr["movie"]
        radarr.lookup = AsyncMock(side_effect=lambda term: (
            [self.movie] if term in {"похождения Клиффа Бута", title, original} else []))
        self.tg.ai.complete = AsyncMock(side_effect=[
            {"content": json.dumps({"titles": [original, title]})},
            {"content": json.dumps({"text": "В выдаче есть 1080p и 2160p."})},
            {"content": json.dumps({"text": "Подберу 1080p без HDR.", "quality": "1080p", "no_hdr": True})},
            {"content": json.dumps({"text": "В релизе указана Movie Dubbing."})},
        ])
        ops.prowlarr.search = AsyncMock(return_value=[])
        msg = SimpleNamespace(message_id=55)

        await self.tg.process_text(msg, actor, "Хочу перекачать в другом качестве")
        self.assertIn("Какой фильм или сериал перекачать?", self.tg.display.await_args.args[1])
        topic = (await ops.db.dialogue(actor.key)).topic

        await self.tg.process_text(msg, actor, "Найди фильм про похождения Клиффа Бута, я хочу перекачать в другом качестве")
        draft = self.tg.guides[actor.key]
        self.assertEqual(draft.topic, topic)
        self.assertEqual(draft.selected[1]["tmdbId"], 1457866)
        self.assertTrue(draft.request.redownload)
        self.assertIsNone(draft.proposal)
        self.assertIn("Текущее качество · WEBDL-2160p", draft.offer)
        self.assertEqual([row.quality for row in draft.releases if row.offer], ["1080p", "2160p"])
        self.assertTrue(all("перекач" not in invocation.args[0] for invocation in radarr.lookup.await_args_list))

        await self.tg.process_text(msg, actor, "Почему стоит выбрать 1080p?")
        self.assertIn("В выдаче есть 1080p и 2160p", self.tg.display.await_args.args[1])
        self.assertIs(self.tg.guides[actor.key], draft)
        self.tg.guides.clear()
        await self.tg.process_text(msg, actor, "Тогда хочу фулл хд без HDR")
        prompt = self.tg.ai.complete.await_args.args[0]
        self.assertTrue(any("Почему стоит выбрать 1080p?" == msg["content"] for msg in prompt))
        self.assertTrue(any(title in msg["content"] for msg in prompt))
        draft = self.tg.guides[actor.key]
        self.assertEqual(draft.topic, topic)
        self.assertEqual(draft.request.quality, "1080p")
        self.assertTrue(draft.request.no_hdr)
        self.assertTrue(draft.request.redownload)
        markup = self.tg.display.await_args.args[2]
        download = markup.inline_keyboard[0][0]
        self.assertEqual(download.text, "Скачать")
        await self.tg.process_text(msg, actor, "А какая озвучка в этой раздаче?")
        self.assertIn("В релизе указана Movie Dubbing.", self.tg.display.await_args.args[1])
        self.assertEqual(self.tg.display.await_args.args[2].inline_keyboard[0][0].callback_data, download.callback_data)
        await self.tg.process_text(msg, actor, "да")
        self.assertEqual(self.writes, [])
        ops.prowlarr.search.assert_not_awaited()

        self.release["rejections"] = [cutoff, "Torrent is blocked"]
        with self.assertRaisesRegex(ServiceError, "отклонён профилем"):
            await ops.acquisition.execute(draft.releases[0].offer.plan)
        self.assertEqual(self.writes, [])
        self.release["rejections"] = [cutoff]
        await self.tg.handle_callback(msg, actor, download.callback_data)
        self.assertEqual(self.writes, [("release", {"indexerId": 8, "guid": "replacement", "movieId": 40})])

    async def test_movie_card_offers_monitoring_and_redownload_without_mutating_the_catalogue(self):
        ops, actor = await self.set_up_download(existing=True)
        self.movie.update(id=40, hasFile=True, monitored=False, qualityProfileId=7, path="/Mult/Царевна-лягушка")
        radarr = ops.arr["movie"]
        radarr.item = AsyncMock(side_effect=lambda _: self.movie.copy())

        async def write(method, route, **kwargs):
            self.movie.update(kwargs["json"])
            return self.movie.copy()

        radarr.write = AsyncMock(side_effect=write)
        msg = SimpleNamespace(message_id=57)
        await self.tg.process_text(msg, actor, "Найди фильм Царевна-лягушка")
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("Мониторинг выключен", text)
        buttons = {entry.text: entry.callback_data for row in markup.inline_keyboard for entry in row}
        self.assertIn("Скачать заново", buttons)

        found = ops.store(actor, "page", ("Фильмы", "find-movie", [self.movie.copy()], None))
        await self.tg.details(msg, actor, found, 0)
        markup = self.tg.display.await_args.args[2]
        detail_labels = {entry.text for row in markup.inline_keyboard for entry in row}
        self.assertTrue({"Скачать заново", "Включить мониторинг"} <= detail_labels)

        await self.tg.handle_callback(msg, actor, buttons["Включить мониторинг"])
        text, confirmation = self.tg.display.await_args.args[1:]
        self.assertIn("Включить мониторинг · Radarr", text)
        radarr.write.assert_not_awaited()
        await self.tg.handle_callback(msg, actor, confirmation.inline_keyboard[0][0].callback_data)
        radarr.write.assert_awaited_once()
        self.assertEqual(radarr.write.await_args.args, ("PUT", "movie/40"))
        self.assertTrue(radarr.write.await_args.kwargs["json"]["monitored"])
        self.assertEqual(radarr.write.await_args.kwargs["json"]["qualityProfileId"], 7)

        await self.tg.handle_callback(msg, actor, buttons["Скачать заново"])
        draft = self.tg.guides[actor.key]
        self.assertTrue(draft.request.redownload)
        self.assertIsNone(draft.proposal)
        markup = self.tg.display.await_args.args[2]
        choices = {entry.text: entry.callback_data for row in markup.inline_keyboard for entry in row}
        self.assertIn("Выключить мониторинг", choices)
        await self.tg.handle_callback(msg, actor, choices["1080p"])
        self.assertIsNotNone(self.tg.guides[actor.key].proposal)
        radarr.write.assert_awaited_once()

    async def test_movie_description_does_not_substitute_the_unrelated_suggestion(self):
        ops, actor = await self.set_up_download()
        sequel = {"title": "Новые похождения Клиффа Бута", "year": 2026, "tmdbId": 1457866}
        base = {"title": "Однажды в… Голливуде", "year": 2019, "tmdbId": 466272}
        ops.arr["movie"].lookup = AsyncMock(side_effect=lambda term: {
            "Клиффа Бута": [sequel], base["title"]: [base],
        }.get(term, []))
        self.tg.ai.complete = AsyncMock(return_value={"content": json.dumps({"titles": [base["title"]]})})

        await self.tg.process_text(None, actor, "Найди фильм про Клиффа Бута")

        text, markup = self.tg.display.await_args.args[1:]
        self.assertEqual(text, "Подтвердите фильм")
        self.assertEqual(markup.inline_keyboard[0][0].text, f"{sequel['title']} (2026)")
        self.assertIsNone((await ops.db.dialogue(actor.key)).media)
        self.assertEqual(self.writes, [])

    async def test_quality_followup_waits_for_sonarr_and_confirmation_checks_new_metadata(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        series = {"id": 28, "tvdbId": 367506, "title": "The Lord of the Rings: The Rings of Power", "year": 2022,
                  "path": "/tv/Rings", "qualityProfileId": 7, "seasons": [
                      {"seasonNumber": 1, "statistics": {"totalEpisodeCount": 8, "episodeFileCount": 0}}]}
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[{"name": "Tracker", "enableInteractiveSearch": True, "protocol": "torrent"}])
        cancelled = asyncio.Event()
        backup_checked = asyncio.Event()
        standard = {"title": f"{series['title']} S01 1440p WEB-DL H.264 RHS", "guid": "sdr", "indexer": "Tracker",
                    "indexerId": 8, "size": 10**9, "seeders": 5, "protocol": "torrent"}
        primary = standard | {"guid": "sonarr-2k", "title": standard["title"].replace("1440p", "2K")}

        async def slow_sonarr(*_):
            if cancelled.is_set():
                await backup_checked.wait()
                await asyncio.sleep(0.02)
                return [primary]
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        sonarr.acquisition_releases = AsyncMock(side_effect=slow_sonarr)
        sonarr.write = AsyncMock()
        ops.import_client = AsyncMock(return_value=("sonarr", 12))
        ops.prowlarr.grab = AsyncMock()
        hdr = standard | {"guid": "hdr", "title": standard["title"].replace("1440p", "2160p HDR")}
        ops.prowlarr.search = AsyncMock(return_value=[standard, hdr])
        evaluate = ops.acquisition.evaluate_releases

        async def evaluate_sources(*args):
            result = await evaluate(*args)
            if args[9] and cancelled.is_set():
                backup_checked.set()
            return result

        ops.acquisition.evaluate_releases = evaluate_sources
        msg = SimpleNamespace(message_id=55)
        with patch("mediabot.acquisition.SONARR_HEAD_START_SECONDS", 0.02):
            async with asyncio.timeout(3):
                await self.tg.process_text(msg, actor, "Найти недостающие сезоны The Lord of the Rings: The Rings of Power (2022)")
                await self.tg.process_text(msg, actor, "авто")
                self.assertTrue(cancelled.is_set())
                await self.tg.process_text(msg, actor, "Ищи без HDR и желательно в 2К")
        ops.prowlarr.search.assert_awaited_once()
        self.assertEqual(sonarr.acquisition_releases.await_args_list, [call(28, 1), call(28, 1)])
        draft = self.tg.guides[actor.key]
        self.assertTrue(draft.request.no_hdr)
        self.assertEqual(draft.request.preferred_quality, "1440p")
        self.assertEqual(draft.batch_choices[1].offer.plan.release_guid, "sonarr-2k")
        self.assertIsNone(draft.batch_choices[1].offer.plan.prowlarr_query)
        sonarr.acquisition_releases.side_effect = None
        sonarr.acquisition_releases.return_value = [primary | {"description": "Video: HDR10"}]
        await self.tg.safe(msg, actor, self.tg.handle_callback(msg, actor, "c:" + draft.proposal))
        self.assertEqual(sonarr.acquisition_releases.await_count, 3)
        self.assertIn("параметры подтверждённой раздачи изменились", self.tg.display.await_args.args[1])
        sonarr.write.assert_not_awaited()
        ops.prowlarr.grab.assert_not_awaited()

    def test_release_evidence_understands_numbered_audio_and_distinguishes_subtitle_tracks(self):
        row = {"title": "The X-Files S01 1080p H.264 MKV", "protocol": "torrent"}
        self.assertEqual(evidence(row | {"description": "Аудио #1: AAC, 2 ch, (Russian) - Дубляж ТВ-3"}),
                         ("по метаданным", "MKV / H.264", "1080p"))
        self.assertEqual(evidence(row | {"description": "Aудио#1: Russian: 48 kHz, AC3"}),
                         ("по метаданным", "MKV / H.264", "1080p"))
        self.assertIsNone(evidence(row | {"description": "General\nFormat : MKV\nAudio #1\nLanguage : English\n"
                                                        "Text #1\nLanguage : Russian"}))
        proof = release_metadata(row | {"title": row["title"] + " | RHS, TV Shows",
                                        "description": "Aудио#1: Russian: AC3 | Дубляж ТВ-3, НТВ |"})
        self.assertEqual(proof.voiceovers, ("ТВ-3", "НТВ"))
        self.assertEqual(proof.named_voiceovers, ("Red Head Sound", "TVShows"))
        self.assertIsNone(evidence(row | {"title": row["title"] + " | субтитры RHS",
                                        "description": "Аудио: English\nСубтитры: Russian, RHS"}))

    async def test_catalog_release_list_shows_voiceover_from_metadata(self):
        ops, actor = await self.set_up_download(existing=True)
        self.release.update(title="Царевна-лягушка (1954) 1080p H.264 MKV",
                            description="Аудио #1: Русский, Movie Dubbing")
        plan = ("find_releases", {"kind": "movie", "target": 40}, "Релизы Radarr", "release", "")

        await self.tg.query(None, actor, plan)

        text = self.tg.display.await_args.args[1]
        self.assertIn("Русская озвучка — по метаданным · Movie Dubbing", text)
        self.assertEqual(self.writes, [])

    async def test_preview_reads_the_track_name_when_arr_reports_only_russian(self):
        ops, actor = await self.set_up_download(existing=True)
        self.release.update(indexer="RuTor", infoUrl="https://rutor.info/torrent/1234/",
                            languages=[{"name": "Russian"}],
                            description="Audio #1\nLanguage : Russian")
        self.release["arr_overrides"] = {"indexer": "RuTor (Prowlarr)"}
        radarr = ops.arr["movie"]
        get = radarr.get

        async def read(route, **params):
            if route == "indexer":
                return [{"name": "RuTor (Prowlarr)", "enableInteractiveSearch": True, "protocol": "torrent"}]
            return await get(route, **params)

        radarr.get = read
        await ops.db.update_preferences(actor.key, {"preferred_voiceovers": ["Red Head Sound", "Movie Dubbing"]})
        topic = "Перевод: Профессиональный (дублированный), Movie Dubbing"
        with patch("mediabot.acquisition.topic_description", new=AsyncMock(return_value=topic)) as description:
            await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        description.assert_awaited_once()
        draft = self.tg.guides[actor.key]
        self.assertIn("Русская озвучка — по метаданным · Movie Dubbing · дубляж", draft.releases[0].audio)
        self.assertIn("Совпадение с приоритетом озвучек — №2 Movie Dubbing", draft.offer)
        self.assertEqual(self.writes, [])

    def test_release_metadata_keeps_source_of_audio_and_accepts_explicit_1440_height(self):
        row = {"title": "Film (2026) H.264 MKV", "languages": [{"name": "Russian"}],
               "quality": {"quality": {"name": "WEBDL-1080p"}}}
        proof = release_metadata(row, topic="Video\nHeight : 1 440 pixels\nText #1\nTitle : Movie Dubbing")
        self.assertEqual(proof.quality, "1440p")
        self.assertIn("Студия неизвестна", proof.audio_summary)
        self.assertNotIn("Movie Dubbing", proof.audio_summary)

    def test_russian_requests_keep_season_scope_and_search_mode(self):
        examples = (
            ("Найти недостающие сезоны The Lord of the Rings: The Rings of Power (2022)",
             ("The Lord of the Rings: The Rings of Power", True, False, None, ())),
            ("Найди и скачай отсутствующие сезоны сериала секретные материалы",
             ("секретные материалы", True, False, None, ())),
            ("Найди автоматически оставшиеся сезоны x-files", ("x-files", True, True, None, ())),
            ("Найди и скачай все сезоны секретных материалов", ("секретных материалов", True, True, None, ())),
            ("Секретные материалы 11 сезон", ("Секретные материалы", False, False, 11, ())),
            ("10 и 11 сезон", ("", False, False, None, (10, 11))),
        )
        for text, expected in examples:
            with self.subTest(text=text):
                request = request_from_text(text)
                self.assertEqual((request.title, request.missing_seasons, request.auto_seasons,
                                  request.season, request.seasons), expected)

    async def test_ordered_voiceovers_are_saved_and_used_in_guided_search(self):
        ops, actor = await self.set_up_download(existing=True)
        await self.tg.handle_callback(None, actor, "s:edit:preferred_voiceovers")
        await self.tg.process_text(None, actor, "RHS, ТВ3, TV Shows")
        names = ["Red Head Sound", "ТВ-3", "TVShows"]
        self.assertEqual((await ops.db.preferences(actor.key))["preferred_voiceovers"], names)
        self.release.update(title="Царевна-лягушка (1954) 1080p H.264 MKV TVShows")
        self.other_releases = [
            self.release | {"title": "Царевна-лягушка (1954) 720p H.264 MKV RHS", "arr_guid": "rhs"},
            self.release | {"title": "Царевна-лягушка (1954) 1080p H.264 MKV ТВ-3", "arr_guid": "tv3"},
        ]
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIn("Русская озвучка — по названию релиза · Red Head Sound", draft.offer)
        self.assertEqual([release.audio.rsplit(" · ", 1)[-1] for release in draft.releases], names)
        self.other_releases[0]["seeders"] = 0
        updated = await ops.acquisition.preview(actor, draft.request, "movie", self.movie)
        self.assertIn("Русская озвучка — по названию релиза · ТВ-3", updated.text)
        self.assertEqual(self.writes, [])

    async def test_voiceover_list_keeps_input_open_for_corrected_name(self):
        ops, actor = await self.set_up_download()
        await ops.db.update_preferences(actor.key, {"preferred_voiceovers": ["НТВ"]})
        await self.tg.handle_callback(None, actor, "s:edit:preferred_voiceovers")
        markup = self.tg.display.await_args.args[2]
        self.assertEqual(markup.inline_keyboard[0][0].text, "Доступные озвучки")
        await self.tg.process_text(None, actor, "RHS, Кубик в кубе, ТВ3, TVShows, Jasker, Lostfilm")
        self.assertIn("Не удалось распознать «Jasker».", self.tg.display.await_args.args[1])
        self.assertEqual((await ops.db.preferences(actor.key))["preferred_voiceovers"], ["НТВ"])

        await self.tg.process_text(None, actor, "Какие доступны")
        text = self.tg.display.await_args.args[1]
        self.assertTrue(text.startswith("Доступные озвучки"))
        for title in ("Red Head Sound", "Кубик в Кубе", "ТВ-3", "TVShows", "Jaskier", "LostFilm"):
            self.assertIn(title, text)
        await self.tg.process_text(None, actor, "RHS, Кубик в кубе, ТВ3, TVShows, Jaskier, Lostfilm")
        expected = ["Red Head Sound", "Кубик в Кубе", "ТВ-3", "TVShows", "Jaskier", "LostFilm"]
        self.assertEqual((await ops.db.preferences(actor.key))["preferred_voiceovers"], expected)
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn(" → ".join(expected), text)

        catalog = next(button for row in markup.inline_keyboard for button in row if button.text == "Доступные озвучки")
        await self.tg.handle_callback(None, actor, catalog.callback_data)
        self.assertTrue(self.tg.display.await_args.args[1].startswith("Доступные озвучки"))

    async def test_prowlarr_renames_only_new_torrent_with_sonarr_verified_series_and_season(self):
        ops, _ = await self.set_up_download()
        media = {"id": 132, "tvdbId": 77398, "title": "The X-Files", "year": 1993}
        old = "Секретные материалы / The X-Files [S11] (2018) WEBRip 720p MKV-Jaskier"
        new = "The X-Files S11 WEBRip 720p MKV-Jaskier"
        ops.arr["series"].get = AsyncMock(side_effect=[{}, {"series": media, "parsedEpisodeInfo": {"seasonNumber": 11}}])
        ops.prowlarr.grab = AsyncMock()
        ops.prowlarr.search = AsyncMock(return_value=[{"guid": "guid", "indexerId": 8, "title": old, "size": 1,
                                                       "indexer": "Tracker", "protocol": "torrent", "seeders": 1}])
        queued = {"name": old, "category": "Sonarr", "hash": "old-hash"}
        ops.qb.list = AsyncMock(side_effect=[[queued], [queued, queued | {"hash": "new-hash"}]])
        ops.qb.rename = AsyncMock()
        plan = m.AcquisitionPlan(kind="series", external_id=77398, root_id=1, root_path="/tv", profile_id=1,
                                 season=11, item_id=132, release_guid="guid", indexer="Tracker", release_title=old,
                                 size=1, prowlarr_indexer_id=8, prowlarr_query="The X-Files S11")

        result = await ops.acquisition.execute_prowlarr(plan, media, "Sonarr", 4)
        self.assertIn("Имя в очереди приведено к названию Sonarr", result)
        self.assertEqual(ops.arr["series"].get.await_args_list, [call("parse", title=old), call("parse", title=new)])
        ops.prowlarr.grab.assert_awaited_once_with(8, "guid", client_id=4)
        ops.qb.rename.assert_awaited_once_with("new-hash", new)

        ops.arr["series"].get.side_effect = [{}, {"series": media, "parsedEpisodeInfo": {"seasonNumber": 10}}]
        ops.qb.rename.reset_mock()
        result = await ops.acquisition.execute_prowlarr(plan, media, "Sonarr", 4)
        self.assertIn("Проверьте сопоставление", result)
        ops.qb.rename.assert_not_awaited()

    async def test_unseeded_1080p_is_selectable_but_excluded_from_automatic_picks(self):
        ops, actor = await self.set_up_download()
        sonarr = ops.arr["series"]
        series = {"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993, "path": "/tv/The X-Files",
                  "qualityProfileId": 7, "seasons": [{"seasonNumber": 11}]}
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.lookup = AsyncMock(return_value=[series])
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[])
        common = {"indexer": "Tracker", "indexerId": 8, "size": 1_000_000_000, "protocol": "torrent",
                  "description": "Aудио#1: Russian: 48 kHz, AC3"}
        active = common | {"title": "The X-Files S11 720p H.264 MKV", "guid": "active", "seeders": 1}
        inactive = common | {"title": "The X-Files S11 1080p H.264 MKV", "guid": "inactive", "seeders": 0}
        ops.prowlarr.search = AsyncMock(return_value=[active, inactive])
        ops.import_client = AsyncMock(return_value=("sonarr", 12))
        ops.prowlarr.grab = AsyncMock()
        msg = SimpleNamespace(message_id=55)

        await self.tg.process_text(msg, actor, "Секретные материалы")
        await self.tg.process_text(msg, actor, "11 сезон")
        draft = self.tg.guides[actor.key]
        self.assertIn("720p", draft.offer)
        original = draft.proposal
        await self.tg.process_text(msg, actor, "Покажи релизы")
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("Сидов нет. Загрузка может не начаться.", text)
        await self.tg.handle_callback(msg, actor, markup.inline_keyboard[0][1].callback_data)
        self.assertIn("1080p", draft.offer)
        self.assertIn("Сидов нет.", draft.offer)
        self.assertNotEqual(draft.proposal, original)
        ops.prowlarr.grab.assert_not_awaited()
        await ops.approve(actor, draft.proposal)
        ops.prowlarr.grab.assert_awaited_once_with(8, "inactive", client_id=12)

        exact = replace(request_from_text("скачай сериал Секретные материалы"), season=11, quality="1080p")
        results = await ops.acquisition.preview_seasons(actor, exact, series, (11,))
        self.assertIsNone(results[0][1])
        manual_only = await ops.acquisition.preview(actor, exact, "series", series)
        self.assertIsNone(manual_only.preferred)
        self.assertTrue(any(release.offer for release in manual_only.releases))

        ops.prowlarr.search.return_value = [active, inactive | {"seeders": 1}]
        general = await ops.acquisition.preview(actor, replace(exact, quality=""), "series", series)
        self.assertEqual(general.preferred.plan.release_guid, "inactive")

    async def test_completed_season_can_be_downloaded_again_after_confirmation(self):
        ops, actor = await self.set_up_download()
        ops.c = replace(ops.c, qb_url="http://qb")
        sonarr = ops.arr["series"]
        series = {"id": 132, "tvdbId": 77398, "title": "The X-Files", "year": 1993, "path": "/tv/The X-Files",
                  "qualityProfileId": 7, "seasons": [{"seasonNumber": 11, "statistics":
                  {"totalEpisodeCount": 10, "episodeFileCount": 10}}]}
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.lookup = AsyncMock(return_value=[series])
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[{"name": "Tracker", "enableInteractiveSearch": True, "protocol": "torrent"}])
        sonarr.acquisition_releases = AsyncMock()
        sonarr.write = AsyncMock()
        ops.import_client = AsyncMock(return_value=("sonarr", 4))
        ops.prowlarr.grab = AsyncMock()
        current = {"title": "The X-Files S11 720p H.264 MKV RUS", "guid": "current", "indexer": "Tracker",
                   "indexerId": 8, "size": 1_000_000_000, "protocol": "torrent", "seeders": 5}
        alternative = current | {"title": "The X-Files S11 1080p H.264 MKV RUS", "guid": "alternate"}
        ops.prowlarr.search = AsyncMock(return_value=[current, alternative])
        ops.qb.list = AsyncMock(return_value=[{"name": current["title"], "hash": "existing-hash", "category": "sonarr"}])

        await self.tg.process_text(None, actor, "Секретные материалы 11 сезон")
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("уже скачан.", text)
        self.assertEqual(markup.inline_keyboard[0][0].text, "Скачать заново")
        ops.prowlarr.search.assert_not_awaited()

        await self.tg.handle_callback(None, actor, markup.inline_keyboard[0][0].callback_data)
        text, markup = self.tg.display.await_args.args[1:]
        self.assertIn("Повторная загрузка", text)
        self.assertIn("1080p", text)
        draft = self.tg.guides[actor.key]
        self.assertEqual(draft.releases[1].status, "Раздача уже есть в qBittorrent")
        self.assertIsNone(draft.releases[1].offer)
        self.assertTrue(draft.releases[0].offer.plan.redownload)
        ops.prowlarr.grab.assert_not_awaited()
        normal_plan = draft.releases[0].offer.plan.model_copy(update={"redownload": False})
        self.assertEqual(await ops.acquisition.execute(normal_plan), "Уже скачан.")
        await ops.approve(actor, markup.inline_keyboard[0][0].callback_data.removeprefix("c:"))
        ops.prowlarr.grab.assert_awaited_once_with(8, "alternate", client_id=4)
        sonarr.acquisition_releases.assert_not_awaited()
        sonarr.write.assert_not_awaited()

    async def test_movie_fallback_sends_to_explicit_radarr_client(self):
        ops, actor = await self.set_up_download(existing=True)
        ops.arr["movie"].acquisition_releases = AsyncMock(return_value=[])
        self.release.update(indexerId=8, categories=[{"id": 8000, "name": "Other"}])
        client = {"enable": True, "implementation": "QBittorrent", "protocol": "torrent", "categories": []}
        radarr_fields = [{"name": "category", "value": "radarr"}]
        self.download_clients = [
            client | {"id": 2, "fields": [{"name": "category", "value": "sonarr"}]},
            client | {"id": 3, "fields": radarr_fields,
                      "categories": [{"categories": [5000], "clientCategory": "sonarr"}]},
        ]
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        self.assertIsNone(self.tg.guides[actor.key].proposal)
        self.assertIn("задайте одинаковую категорию qBittorrent в Radarr и Prowlarr",
                      self.tg.display.await_args.args[1])

        self.download_clients.append(client | {"id": 4, "fields": radarr_fields})
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIn("категория qBittorrent «radarr»", draft.offer)
        self.assertEqual(self.writes, [])
        await ops.approve(actor, draft.proposal)
        self.assertEqual(self.writes, [("search", {"indexerId": 8, "guid": "preview-guid", "downloadClientId": 4})])

    async def test_import_category_menu_saves_exact_case_and_revalidates(self):
        ops, actor = await self.set_up_download()
        client = {"enable": True, "implementation": "QBittorrent", "protocol": "torrent", "categories": []}
        self.download_clients = [
            client | {"id": 2, "fields": [{"name": "category", "value": "sonarr"}]},
            client | {"id": 3, "fields": [{"name": "category", "value": "Sonarr"}]},
        ]
        ops.arr["series"].get = AsyncMock(return_value=[
            client | {"id": 9, "fields": [{"name": "tvCategory", "value": "Sonarr"}]},
            client | {"id": 10, "fields": [{"name": "tvCategory", "value": "sonarr"}]},
        ])
        with self.assertRaisesRegex(ServiceError, "выберите категорию"):
            await ops.import_client("series")
        await self.tg.handle_callback(None, actor, "s:import:series")
        buttons = self.tg.display.await_args.args[2].inline_keyboard
        await self.tg.handle_callback(None, actor, next(row[0].callback_data for row in buttons if row[0].text == "Sonarr"))
        self.assertEqual(await ops.import_client("series"), ("Sonarr", 3))
        self.download_clients.pop()
        with self.assertRaisesRegex(ServiceError, "«Sonarr» больше не совпадает"):
            await ops.import_client("series", "Sonarr")
        self.assertEqual(self.writes, [])

    async def test_guided_honors_original_and_excluded_release_groups(self):
        ops, actor = await self.set_up_download()
        self.release.update(title="Царевна-лягушка (1954) 1080p H.264 MKV Original-ExcludedGroup")
        russian = self.release | {"title": "Царевна-лягушка (1954) 720p H.264 MKV RUS",
                                  "releaseGroup": "Other", "guid": "russian"}
        original = russian | {"title": "Царевна-лягушка (1954) 720p H.264 MKV Original", "guid": "original"}
        self.other_releases.extend((russian, original))
        await ops.db.update_preferences(actor.key, {"audio_preference": "original", "avoid_groups": ["ExcludedGroup"]})
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIn("Оригинальная дорожка", draft.offer)
        self.assertEqual([r.offer.plan.release_guid for r in draft.releases if r.offer], ["original"])
        self.assertEqual(self.writes, [])

    async def test_series_release_size_limit_is_per_episode(self):
        ops, actor = await self.set_up_download()
        series = {"id": 71, "tvdbId": 77398, "title": "The X-Files", "year": 1993, "path": "/tv/The X-Files",
                  "qualityProfileId": 7, "seasons": [{"seasonNumber": 11, "statistics":
                  {"totalEpisodeCount": 10, "episodeFileCount": 0}}]}
        sonarr = ops.arr["series"]
        sonarr.collection = AsyncMock(return_value=[series])
        sonarr.roots = AsyncMock(return_value=[{"id": 7, "path": "/tv", "freeSpace": 10**12}])
        sonarr.profiles = AsyncMock(return_value=[{"id": 7, "name": "Custom"}])
        sonarr.get = AsyncMock(return_value=[{"name": "Tracker", "enableInteractiveSearch": True, "protocol": "torrent"}])
        good = {"title": "The X-Files S11 720p H.264 MKV RUS", "size": 9 * 1024**3, "seeders": 10,
                "guid": "good", "indexer": "Tracker", "indexerId": 8, "protocol": "torrent"}
        large = good | {"guid": "too-large", "title": good["title"].replace("720p", "1080p"), "size": 11 * 1024**3}
        sonarr.acquisition_releases = AsyncMock(return_value=[large, good])
        await ops.db.update_preferences(actor.key, {"max_episode_gib": 1})
        draft = await ops.acquisition.preview(actor, Request("The X-Files", kind="series", season=11), "series", series)
        self.assertEqual(draft.preferred.plan.release_guid, "good")
        self.assertIn("Превышено ограничение размера", draft.releases[1].status)
        self.assertEqual(self.writes, [])

    async def test_preset_buttons_and_notification_schedule(self):
        ops, actor = await self.set_up_download()
        await self.tg.handle_callback(None, actor, "s:pick:preferred_voiceovers:0")
        await self.tg.handle_callback(None, actor, "s:pick:preferred_voiceovers:1")
        await self.tg.handle_callback(None, actor, "s:pick:preferred:1")
        prefs = await ops.db.preferences(actor.key)
        self.assertEqual(prefs["preferred_voiceovers"], ["Red Head Sound", "ТВ-3"])
        self.assertEqual(prefs["preferred"], ["1080p"])
        await self.tg.handle_callback(None, actor, "s:schedule")
        buttons = [button.text for row in self.tg.display.await_args.args[2].inline_keyboard for button in row]
        self.assertTrue(any("Тихие часы" in text for text in buttons))
        self.assertTrue(any("Дневная сводка" in text for text in buttons))
        self.assertTrue(any("Загрузки" in text for text in buttons))

    async def test_media_groups_preferences_and_voice_language_has_its_own_screen(self):
        ops, actor = await self.set_up_download()
        config = replace(ops.c, stt_host="whisper", jellyfin=Endpoint("http://jellyfin"))
        self.tg.ops.c = config
        await self.tg.route(None, actor, "settings")
        main = {item.callback_data for row in self.tg.display.await_args.args[2].inline_keyboard for item in row}
        self.assertIn("s:media", main)
        self.assertTrue({"s:video", "s:audio", "s:favorites", "s:torrents", "s:jellyfin"}.isdisjoint(main))
        await self.tg.handle_callback(None, actor, "s:media")
        media = {item.callback_data for row in self.tg.display.await_args.args[2].inline_keyboard for item in row}
        self.assertTrue({"s:video", "s:audio", "s:favorites", "s:torrents", "s:jellyfin", "s:confirmation"} <= media)
        await self.tg.handle_callback(None, actor, "s:audio")
        self.assertEqual(self.tg.display.await_args.args[2].inline_keyboard[-1][0].callback_data, "s:media")
        await self.tg.handle_callback(None, actor, "s:voice")
        options = {item.callback_data for row in self.tg.display.await_args.args[2].inline_keyboard for item in row}
        self.assertIn("s:voice-language", options)
        self.assertTrue({"s:voice:ru", "s:voice:en"}.isdisjoint(options))
        await self.tg.handle_callback(None, actor, "s:voice-language:en")
        self.assertEqual((await ops.db.preferences(actor.key))["stt_language"], "en")
        self.assertIn("Язык распознавания", self.tg.display.await_args.args[1])

    async def test_service_dashboard_renders_ai_status(self):
        ops, actor = await self.set_up_download()
        ops.status = AsyncMock(return_value={"Sonarr": "4.0", "AI": "AI: deepseek · deepseek-flash · HTTP 401"})
        await self.tg.route(None, actor, "status")
        self.assertIn("\nAI · deepseek · deepseek-flash · HTTP 401", self.tg.display.await_args.args[1])

    async def test_seed_only_rejection_in_arr_is_overridden_only_after_manual_selection(self):
        ops, actor = await self.set_up_download(existing=True)
        self.release.update(seeders=0, approved=False, rejected=True,
                            rejections=["Not enough seeders: 0. Minimum seeders: 1"])
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIsNone(draft.proposal)
        await self.tg.process_text(None, actor, "Покажи релизы")
        selection = self.tg.display.await_args.args[2].inline_keyboard[0][0]
        await self.tg.handle_callback(None, actor, selection.callback_data)
        self.assertEqual(self.writes, [])
        await ops.approve(actor, draft.proposal)
        self.assertEqual(self.writes, [("release", {"indexerId": 8, "guid": "arr-guid", "movieId": 40})])

    async def test_manual_grab_when_only_quality_is_unknown(self):
        ops, actor = await self.set_up_download(existing=True)
        self.release.update(title="Царевна-лягушка (1954) HDRip", approved=False, rejected=True,
                            rejections=[UNKNOWN_QUALITY], languages=[{"name": "Russian"}],
                            description="Видео: 608x448 XviD")
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIn("448p", draft.offer)
        self.assertIn("Ручная загрузка", draft.offer)
        await self.tg.process_text(None, actor, "Нужно скачать")
        self.assertEqual(self.writes, [])
        await ops.approve(actor, draft.proposal)
        self.assertEqual(self.writes, [("release", {"indexerId": 8, "guid": "arr-guid", "movieId": 40})])

    async def test_manual_grab_stops_if_an_extra_rejection_appears(self):
        ops, actor = await self.set_up_download(existing=True)
        self.release.update(title="Царевна-лягушка (1954) HDRip", approved=False, rejected=True,
                            rejections=[UNKNOWN_QUALITY], languages=[{"name": "Russian"}],
                            description="Видео: 608x448 XviD")
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.release["rejections"].append("Release already in queue")
        with self.assertRaisesRegex(ServiceError, "отклонён профилем"):
            await ops.approve(actor, draft.proposal)
        self.assertEqual(self.writes, [])

    async def test_dvdrip_and_avi_are_selectable_but_dvd_images_are_not(self):
        ops, actor = await self.set_up_download(existing=True)
        quality = {"quality": {"name": "DVD"}}
        self.release.update(title="Царевна-лягушка (1954) DVDRip-AVC", approved=False, rejected=True,
                            rejections=["DVD is not wanted in profile"], quality=quality, languages=["Russian"])
        self.other_releases = [
            self.release | {"title": "Царевна-лягушка (1954) DVDRip AVI XviD", "guid": "avi", "arr_guid": "avi",
                            "seeders": 5},
            self.release | {"title": "Царевна-лягушка (1954) DVD5", "guid": "dvd", "arr_guid": "dvd"},
        ]
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIn("SD · H.264", draft.offer)
        self.assertIn("Ручная загрузка", draft.offer)
        self.assertIsNone(draft.releases[2].offer)
        original = draft.proposal
        await self.tg.process_text(None, actor, "Покажи релизы")
        selector = self.tg.display.await_args.args[2].inline_keyboard[0]
        self.assertEqual([button.text for button in selector], ["Выбрать 1", "Выбрать 2"])
        await self.tg.handle_callback(None, actor, selector[1].callback_data)
        self.assertIn("AVI / MPEG-4", draft.offer)
        self.assertNotEqual(draft.proposal, original)
        self.assertEqual(self.writes, [])
        await ops.approve(actor, draft.proposal)
        self.assertEqual(self.writes, [("release", {"indexerId": 8, "guid": "avi", "movieId": 40})])

    async def test_new_movie_can_grab_verified_dvdrip_after_profile_rejects_it(self):
        ops, actor = await self.set_up_download()
        self.release.update(title="Царевна-лягушка (1954) DVDRip-AVC", languages=["Russian"],
                            arr_guid=self.release["guid"], arr_overrides={"approved": False, "rejected": True,
                            "quality": {"quality": {"name": "DVD"}}, "rejections": ["DVD is not wanted in profile"]})
        await self.tg.process_text(None, actor, "Царевна лягушка 1954")
        draft = self.tg.guides[actor.key]
        self.assertIn("Ручная загрузка возможна", draft.offer)
        self.assertEqual(self.writes, [])
        await ops.approve(actor, draft.proposal)
        self.assertEqual([route for route, _ in self.writes], ["movie", "release"])
        self.assertEqual(self.writes[-1][1], {"indexerId": 8, "guid": "preview-guid", "movieId": 40})

    async def test_settings_menu_saves_plain_input(self):
        ops, actor = await self.set_up_download()
        await self.tg.route(None, actor, "settings")
        text = self.tg.display.await_args.args[1]
        self.assertEqual(text, "Настройки MediaBot")
        await self.tg.handle_callback(None, actor, "s:edit:max_movie_gib")
        await self.tg.process_text(None, actor, "12,5")
        await self.tg.handle_callback(None, actor, "s:voice:toggle")
        prefs = await ops.db.preferences(actor.key)
        self.assertEqual(prefs["max_movie_gib"], 12.5)
        self.assertTrue(prefs["voice_reply"])

    def test_release_evidence_requires_audio_and_video(self):
        base = {"protocol": "torrent"}
        for title in ("Film 1080p MKV RUS SUB", "Русские сказки 1080p MKV", "Film 1080p RUS ISO",
                      "Film RUS", "Film 1080p MKV SUB: RUS"):
            self.assertIsNone(evidence(base | {"title": title}), title)
        proof = evidence(base | {"title": "Конёк-Горбунок 1947 DVDRip AVC",
                                 "description": "Видео: H.264<br>Аудио: Русский<br>Субтитры: English"})
        self.assertEqual(proof, ("по метаданным", "H.264", "SD"))
        self.assertTrue(season_pack("Название S02 1080p RUS H264", 2))
        self.assertFalse(season_pack("Название S02E03 1080p RUS H264", 2))
        self.assertFalse(season_pack("Название S02-S04 1080p RUS H264", 2))
        req = request_from_text("Скачай Конёк-горбунок и помести их в папку мультфильмы")
        self.assertEqual(refine(req, "1947").year, 1947)
        self.assertEqual(public_topic({"indexer": "RuTor (Prowlarr)", "infoUrl": "https://rutor.info/torrent/123/title"}),
                         "https://rutor.info/torrent/123/title")
        self.assertIsNone(public_topic({"indexer": "RuTor", "infoUrl": "https://rutor.info@127.0.0.1/torrent/123"}))
