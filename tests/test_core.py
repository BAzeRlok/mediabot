import asyncio
import base64
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import wave
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from unittest.mock import AsyncMock, Mock, patch

import httpx
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from pydantic import ValidationError

from mediabot import metrics, models as m
from mediabot.assistant import Assistant, Redactor, Reply
from mediabot.clients.http import API, ServiceError
from mediabot.clients.prowlarr import filter_releases
from mediabot.cloud_voice import CloudVoice, speech_request
from mediabot.config import Endpoint, Settings, WyomingConfigError
from mediabot.db import Database
from mediabot.files import DiskIdentity, catalog_disk_summary
from mediabot.health import healthy
from mediabot.notifications import Notifications, quiet
from mediabot.operations import Actor, Operations
from mediabot.security import RateLimit, check_source_addresses, magnet_link, torrent_file
from mediabot.telegram import Telegram
from mediabot.telegram_ui import disk_overview, disk_size, history_preview, render
from mediabot.tracking import update_tracking
from mediabot.views import arr_view
from mediabot.voice import ffmpeg, read_event, transcribe, voice_status, write_event


class Harness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = await self.enterAsyncContext(Database(self.root / "bot.sqlite3"))
        self.config = Settings(data=self.root, allowed=frozenset({1, 2}), admins=frozenset({1}),
                               ai=Endpoint("https://deepseek.invalid", "provider-key"))

    async def client(self, handler):
        return await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                              follow_redirects=False))

    async def ops(self, handler=None, settings=None):
        client = await self.client(handler or (lambda req: httpx.Response(200, json={})))
        return Operations(client, client, settings or self.config, self.db)


class ConfirmationTests(Harness):
    async def test_roles(self):
        ops = await self.ops()
        self.assertIsNone(ops.actor(42))
        for actor in (ops.actor(2), Actor("untrusted:1", 1, True)):
            with self.assertRaises(ServiceError):
                await ops.call(actor, "scan_library", {}, can_propose=True)
        with self.assertRaises(ServiceError):
            await ops.call(ops.actor(1), "scan_library", {})

    async def test_concurrent_confirmation_and_owner(self):
        ops = await self.ops()
        actor = ops.actor(1)
        ops.execute = AsyncMock(return_value="accepted")
        proposal = await ops.call(actor, "scan_library", {}, can_propose=True)
        token = proposal["подтверждение"]
        with self.assertRaises(ServiceError):
            await ops.approve(Actor("tg:500", 500, True, True), token)
        with self.assertRaises(ServiceError):
            await ops.approve(actor, token, second=True)
        results = await asyncio.gather(*(ops.approve(actor, token) for _ in range(7)), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        ops.execute.assert_awaited_once()
        saved = (await self.db.rows("SELECT phase,args,result FROM proposals"))[0]
        self.assertEqual(tuple(saved), (3, None, "accepted"))

    async def test_physical_deletion_requires_second_step(self):
        ops = await self.ops()
        actor = ops.actor(1)
        ops.execute = AsyncMock(return_value="ok")
        proposal = await ops.propose(actor, "torrent_action", {"delete_files": True}, "Удалить", True)
        token = proposal["подтверждение"]
        self.assertEqual((await ops.approve(actor, token))["повторить"], token)
        ops.execute.assert_not_awaited()
        with self.assertRaises(ServiceError):
            await ops.approve(actor, token)
        await ops.approve(actor, token, second=True)
        ops.execute.assert_awaited_once()

    async def test_reset_and_expiry(self):
        ops = await self.ops()
        actor = ops.actor(1)
        proposal = await ops.propose(actor, "torrent_action", {"delete_files": True}, "Удалить", True)
        await ops.approve(actor, proposal["подтверждение"])
        await self.db.reset(actor.key)
        with self.assertRaises(ServiceError):
            await ops.approve(actor, proposal["подтверждение"], second=True)
        token = await self.db.propose(actor.key, "scan_library", {}, "Сканирование", -1)
        with self.assertRaises(ServiceError):
            await ops.approve(actor, token)

    async def test_result_reference_actor_and_intent(self):
        ops = await self.ops()
        one, two = ops.actor(1), ops.actor(2)
        token = ops.store(one, "release", "v")
        self.assertEqual(ops.resolve(one, "release", token), "v")
        for actor, usage in ((two, "release"), (one, "ui")):
            with self.assertRaises(ServiceError):
                ops.resolve(actor, usage, token)


class ClientTests(Harness):
    async def test_request_latency_connects_route_and_http_without_recording_arguments(self):
        client = await self.client(lambda request: httpx.Response(200, json={"ok": True}))
        api = API(client, "Radarr", Endpoint("https://radarr.example", "secret-api-key"))
        with self.assertLogs("mediabot.metrics", level="INFO") as logs:
            with metrics.trace_request("message"):
                metrics.begin_routing()
                metrics.route("movie_catalog")
                await api.request("GET", "/lookup", params={"term": "private film title"})
        output = "\n".join(logs.output)
        ids = {line.partition("id=")[2].split()[0] for line in logs.output}
        self.assertEqual(len(ids), 1)
        self.assertIn("stage=routing route=movie_catalog", output)
        self.assertIn("stage=http_get service=Radarr outcome=200 elapsed_ms=", output)
        self.assertIn("source=message route=movie_catalog outcome=ok", output)
        for value in ("private film title", "https://radarr.example", "secret-api-key"):
            self.assertNotIn(value, output)

    async def test_http_failure_logs_service_without_url_or_credentials(self):
        private_url = "https://private.example"
        api = API(await self.client(lambda req: httpx.Response(403, text="private-server-response")),
                  "Sonarr", Endpoint(private_url, "test-secret-key"))
        with self.assertLogs("mediabot.clients.http", level="DEBUG") as records:
            with self.assertRaises(ServiceError):
                await api.request("GET", "/private-route")
        log_text = "\n".join(records.output)
        self.assertIn("service=Sonarr method=GET status=403", log_text)
        for value in (private_url, "private-route", "test-secret-key", "private-server-response"):
            self.assertNotIn(value, log_text)

    async def test_qb_login_rotation_204_and_csrf(self):
        logins = 0

        def handler(req):
            nonlocal logins
            self.assertEqual(req.headers["origin"], "http://qb:8080")
            if req.url.path.endswith("/auth/login"):
                logins += 1
                self.assertIn(b"p%26ss", req.content)
                return httpx.Response(204, headers={"set-cookie": f"QBT_SID_8080=s{logins}; Path=/"})
            if req.headers.get("cookie") == "QBT_SID_8080=s1":
                return httpx.Response(403)
            self.assertEqual(req.headers.get("cookie"), "QBT_SID_8080=s2")
            if req.url.path.endswith("/app/version"):
                return httpx.Response(200, text="v5.3.1")
            if req.url.path.endswith("/torrents/stop"):
                self.assertEqual(req.method, "POST")
                return httpx.Response(204)
            return httpx.Response(404)

        ops = await self.ops(handler, replace(self.config, qb_url="http://qb:8080", qb_username="u", qb_password="p&ss"))
        self.assertEqual(await ops.qb.status(), "v5.3.1")
        self.assertEqual(ops.qb.last_login, {"http": 204, "cookie_names": ["QBT_SID_8080"]})
        await ops.qb.act("pause", "a" * 40)
        self.assertEqual(logins, 2)

    async def test_qb_legacy_and_login_failure(self):
        cookie = "SID=session; Path=/"

        async def handler(req):
            if req.url.path.endswith("/login"):
                return httpx.Response(200, text="Ok." if cookie else "Fails.",
                                      headers={"set-cookie": cookie} if cookie else {})
            self.assertEqual(req.headers.get("cookie"), "SID=session")
            return httpx.Response(200, text="v4.6.1")

        settings = replace(self.config, qb_url="http://qb:8080", qb_username="u", qb_password="password")
        ops = await self.ops(handler, settings)
        self.assertEqual(await ops.qb.status(), "v4.6.1")
        cookie = ""
        ops = await self.ops(handler, settings)
        with self.assertRaises(ServiceError):
            await ops.qb.status()

    async def test_arr_and_jelly_base_paths(self):
        requests = []

        def handler(req):
            requests.append(req)
            if req.url.host == "jelly":
                if req.url.path == "/Users":
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json={"Items": [{"Id": "a" * 32, "Name": "Матрица"}]})
            if req.url.path.endswith("/lookup"):
                return httpx.Response(200, json=[{"title": "Интерстеллар", "tmdbId": 157336, "year": 2014}])
            return httpx.Response(200, json={"version": "1.0"})

        settings = replace(self.config, radarr=Endpoint("http://radarr/radarr", "rk"),
                           sonarr=Endpoint("http://sonarr/sonarr", "sk"),
                           prowlarr=Endpoint("http://prowlarr/prowlarr", "pk"),
                           jellyfin=Endpoint("http://jelly", "jk"), jellyfin_users={1: "a" * 32})
        ops = await self.ops(handler, settings)
        self.assertEqual((await ops.search(ops.actor(1), m.Search(kind="movie", query="Интерстеллар")))[0]["tmdbId"],
                         157336)
        await ops.arr["series"].get("system/status")
        await ops.prowlarr.get("system/status")
        await ops.library(ops.actor(1), m.Library(mode="history"))
        self.assertEqual(requests[0].url.path, "/radarr/api/v3/movie/lookup")
        self.assertEqual(requests[1].url.path, "/sonarr/api/v3/system/status")
        self.assertEqual(requests[2].url.path, "/prowlarr/api/v1/system/status")
        self.assertEqual(requests[3].url.params["userId"], "a" * 32)
        self.assertEqual(requests[3].headers["Authorization"], 'MediaBrowser Token="jk"')
        with self.assertRaises(ServiceError):
            await ops.library(ops.actor(2), m.Library(mode="history"))
        self.assertEqual([req.url.path for req in requests[4:]], ["/Users"])

    async def test_jellyfin_telegram_profile_selection_and_default(self):
        first, second = "a" * 32, "b" * 32
        accounts = [{"Id": "0" * 32, "Name": "Отключённый", "Policy": {"IsDisabled": True}},
                    {"Id": first, "Name": "Первый"}, {"Id": second, "Name": "Второй"}]
        used = []

        def handler(req):
            self.assertEqual(req.method, "GET")
            if req.url.path == "/Users":
                self.assertEqual(req.url.params["isDisabled"], "false")
                return httpx.Response(200, json=accounts)
            self.assertEqual(req.url.path, "/Items")
            used.append(req.url.params["userId"])
            return httpx.Response(200, json={"Items": []})

        settings = replace(self.config, telegram="12345:mock-token", jellyfin=Endpoint("http://jelly"))
        ops = await self.ops(handler, settings)
        actor = ops.actor(1)
        bot = Telegram(ops, Assistant(ops, await self.client(handler)))
        bot.display = AsyncMock()
        self.addAsyncCleanup(bot.bot.session.close)
        msg = Mock()
        await ops.library(actor, m.Library(mode="history"))
        await bot.handle_callback(msg, actor, "s:jellyfin")
        markup = bot.display.await_args.args[2].inline_keyboard
        self.assertEqual([row[0].text for row in markup[:3]], ["✓ По умолчанию · Первый", "Первый", "Второй"])
        with self.assertRaises(ServiceError):
            await bot.handle_callback(msg, ops.actor(2), markup[2][0].callback_data)
        await bot.handle_callback(msg, actor, markup[2][0].callback_data)
        restarted = await self.ops(handler, settings)
        await restarted.library(actor, m.Library(mode="history"))
        await restarted.library(ops.actor(2), m.Library(mode="history"))
        default = bot.display.await_args.args[2].inline_keyboard[0][0]
        await bot.handle_callback(msg, actor, default.callback_data)
        await restarted.library(actor, m.Library(mode="history"))
        self.assertEqual(used, [first, second, first, first])

    async def test_jellyfin_history_includes_latest_episode_and_local_time(self):
        rows = [
            {"Id": "a" * 32, "Name": "Фильм", "Type": "Movie", "UserData": {
                "LastPlayedDate": "2026-12-03T00:15:00+05:00", "Played": True,
            }},
            {"Id": "b" * 32, "Name": "Эпизод", "Type": "Episode", "SeriesName": "Сериал",
             "ParentIndexNumber": 2, "IndexNumber": 4, "UserData": {
                "LastPlayedDate": "2026-12-02T20:20:00.1234567Z", "Played": False,
             }},
            {"Id": "c" * 32, "Name": "Без просмотра", "Type": "Movie"},
        ]

        def handler(req):
            self.assertEqual(req.url.path, "/Items")
            self.assertEqual(req.url.params["userId"], "d" * 32)
            self.assertEqual(req.url.params["includeItemTypes"], "Movie,Episode")
            self.assertEqual(req.url.params["sortBy"], "DatePlayed")
            self.assertEqual(req.url.params["sortOrder"], "Descending")
            self.assertEqual(req.url.params["enableUserData"], "true")
            self.assertNotIn("filters", req.url.params)
            return httpx.Response(200, json={"Items": rows})

        ops = await self.ops(handler, replace(self.config, jellyfin=Endpoint("http://jelly"),
                                              jellyfin_users={1: "d" * 32}, timezone="Europe/Moscow"))
        history = await ops.library(ops.actor(1), m.Library(mode="history"))
        self.assertEqual([r["Type"] for r in history], ["Episode", "Movie"])
        self.assertEqual(history[0]["просмотр"]["LastPlayedDate"], "2026-12-02T23:20:00+03:00")
        self.assertEqual(history_preview(history[0], 1),
                         "1. Сериал · S02E04 · Эпизод\n   02.12.2026 23:20 · не досмотрено")

    async def test_arr_poster_public_hosts_and_credential_boundaries(self):
        requests = []

        def handler(req):
            requests.append(req)
            self.assertEqual(req.url.host, "image.tmdb.org")
            self.assertNotIn("X-Api-Key", req.headers)
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=b"poster")

        ops = await self.ops(handler, replace(self.config, radarr=Endpoint("http://radarr", "private")))
        service = ops.arr["movie"]
        with self.assertRaises(ServiceError):
            await service.poster({"remotePoster": "https://image.tmdb.org@127.0.0.1/poster"})
        for _ in range(2):
            self.assertEqual(await service.poster({"remotePoster": "https://image.tmdb.org/t/p/w500/test.jpg"}),
                             b"poster")
        self.assertEqual(len(requests), 1)

    async def test_retry_and_http_error_sanitization(self):
        requests = []

        def handler(req):
            requests.append(req)
            if req.method == "POST":
                raise httpx.ReadTimeout("private URL")
            return httpx.Response(503, text="private key") if len(requests) == 1 else httpx.Response(200, json={})

        api = API(await self.client(handler), "Sonarr", Endpoint("http://sonarr"))
        self.assertEqual(await api.request("GET", "/safe"), {})
        with self.assertRaisesRegex(ServiceError, "вовремя"):
            await api.request("POST", "/modify")
        self.assertEqual(len(requests), 3)



class AssistantTests(Harness):
    async def test_ai_status_uses_bearer_and_a_read_only_provider_check(self):
        examples = (
            ("deepseek", "https://api.deepseek.com", "/models", {"data": []}),
            ("openrouter", "https://openrouter.ai/api/v1", "/api/v1/key", {"data": {"label": "test"}}),
        )
        for provider, url, path, body in examples:
            with self.subTest(provider=provider):
                requests = []

                def handler(req):
                    requests.append(req)
                    return httpx.Response(200, json=body)

                settings = replace(self.config, ai_provider=provider, ai=Endpoint(url, "status-key"), model="model-id")
                ops = await self.ops(handler, settings)
                self.assertEqual((await ops.status())["AI"], f"{provider} · model-id · API доступен")
                self.assertEqual([(req.method, req.url.path) for req in requests], [("GET", path)])
                self.assertEqual(requests[0].headers["Authorization"], "Bearer status-key")

        unreadable = await self.ops(lambda req: httpx.Response(401))
        value = (await unreadable.status())["AI"]
        self.assertIn("HTTP 401", value)
        self.assertNotIn(unreadable.c.ai.key, value)
        unconfigured = await self.ops(lambda req: self.fail("unconfigured AI contacted"), Settings())
        self.assertEqual((await unconfigured.status())["AI"], "не настроен")

    def test_chat_provider_defaults_and_overrides(self):
        examples = (
            ({}, ("deepseek", "https://api.deepseek.com", "deepseek-flash")),
            ({"AI_PROVIDER": "", "MODEL": "", "OPENAI_BASE_URL": ""},
             ("deepseek", "https://api.deepseek.com", "deepseek-flash")),
            ({"AI_PROVIDER": " Mistral ", "MODEL": "", "OPENAI_BASE_URL": ""},
             ("mistral", "https://api.mistral.ai/v1", "mistral-small-latest")),
            ({"AI_PROVIDER": "openai", "MODEL": "my-deployment", "OPENAI_BASE_URL": "https://gateway.test/v1/"},
             ("openai", "https://gateway.test/v1", "my-deployment")),
            ({"AI_PROVIDER": "compatible"}, ("compatible", "", "")),
        )
        for values, expected in examples:
            with self.subTest(values=values), patch.dict(os.environ, values, clear=True):
                settings = Settings.load()
                self.assertEqual((settings.ai_provider, settings.ai.url, settings.model), expected)

    async def test_chat_provider_calls_with_cloud_and_local_credentials(self):
        def handler(req):
            payload = json.loads(req.content)
            self.assertEqual(req.url, url + "/chat/completions")
            self.assertEqual(req.headers.get("Authorization"), authorization)
            self.assertEqual(payload["model"], model)
            self.assertEqual(payload["tools"][0]["function"]["name"], "check_connection")
            return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
                {"function": {"name": "check_connection"}},
            ]}}]})

        examples = (
            ("mistral", "", "provider-key", "https://api.mistral.ai/v1", "mistral-small-latest",
             "Bearer provider-key"),
            ("lmstudio", "qwen-local", "", "http://127.0.0.1:1234/v1", "qwen-local", None),
        )
        http = await self.client(handler)
        for provider, configured_model, key, url, model, authorization in examples:
            with self.subTest(provider=provider), patch.dict(os.environ, {
                "AI_PROVIDER": provider, "MODEL": configured_model, "OPENAI_API_KEY": key,
            }, clear=True):
                settings = Settings.load()
                assistant = Assistant(SimpleNamespace(c=settings), http)
                self.assertTrue(await assistant.probe())

    async def test_downloaded_seasons_answer_uses_local_files_without_ai(self):
        seasons = [{"seasonNumber": number, "monitored": False, "statistics": {
            "totalEpisodeCount": 24, "episodeFileCount": 24 if number <= 6 else 0,
        }} for number in range(12)]
        show = {"id": 17, "title": "The X-Files", "year": 1993, "tvdbId": 77398,
                "alternateTitles": [{"title": "Секретные материалы"}], "seasons": seasons}
        requests = []

        def handler(req):
            requests.append(req.url.path)
            if req.url.path.endswith("/episode"):
                return httpx.Response(200, json=[{"seasonNumber": number, "hasFile": number <= 6}
                                                 for number in range(1, 12) for _ in range(24)])
            self.assertEqual(req.url.path, "/sonarr/api/v3/series")
            return httpx.Response(200, json=[show, {"title": "The X-Files: The Aftershow"}])

        ops = await self.ops(handler, replace(self.config, sonarr=Endpoint("http://sonarr/sonarr"), ai=Endpoint()))
        ai = Assistant(ops, await self.client(handler))
        progress = AsyncMock()
        reply = await ai.ask(ops.actor(1), "Сколько скачано сезонов сериала x-files?", progress)
        self.assertIn("The X-Files (1993)", reply.text)
        self.assertIn("6 из 11 сезонов", reply.text)
        self.assertIn("сезоны 1, 2, 3, 4, 5, 6", reply.text)
        self.assertEqual(requests, ["/sonarr/api/v3/series", "/sonarr/api/v3/episode"])
        progress.assert_awaited_once()
        self.assertIn("6 из 11", (await self.db.history("tg:1"))[0]["answer"])
        self.assertEqual(arr_view(show)["seasons"][1]["episodeFileCount"], 24)

    async def test_season_counts_fall_back_to_all_episodes(self):
        show = {"id": 17, "title": "The X-Files", "year": 1993, "tvdbId": 77398,
                "alternateTitles": [{"title": "Секретные материалы"}],
                "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]}

        def handler(req):
            if req.url.path.endswith("/episode"):
                self.assertEqual(req.url.params["seriesId"], "17")
                episodes = [{"seasonNumber": 1, "hasFile": True}] * 55
                episodes += [{"seasonNumber": 2, "episodeFileId": 6}, {"seasonNumber": 2, "hasFile": False}]
                return httpx.Response(200, json=episodes)
            return httpx.Response(200, json=[show])

        ops = await self.ops(handler, replace(self.config, sonarr=Endpoint("http://sonarr")))
        result = await ops.call(ops.actor(1), "series_downloads", {"query": "Секретные материалы"})
        self.assertEqual(result["complete"], [1])
        self.assertEqual(result["without_files"], [])
        self.assertEqual(result["seasons"], [
            {"number": 1, "episodes_with_file": 55, "total_episodes": 55},
            {"number": 2, "episodes_with_file": 1, "total_episodes": 2},
        ])

    async def test_downloaded_season_question_can_disambiguate_by_year(self):
        shows = [{"id": i, "title": "Lost", "year": year, "seasons": [{"seasonNumber": 1,
                  "statistics": {"episodeFileCount": i, "totalEpisodeCount": 2}}]}
                 for i, year in enumerate((1993, 2004), 1)]
        transport = lambda req: httpx.Response(200, json=shows)
        ops = await self.ops(transport, replace(self.config, sonarr=Endpoint("http://sonarr")))
        ai = Assistant(ops, await self.client(transport))
        ambiguous = await ai.ask(ops.actor(1), "Какие сезоны Lost скачаны?")
        self.assertIn("Укажите нужное название и год", ambiguous.text)
        self.assertIn("Lost (1993)", ambiguous.text)
        reply = await ai.ask(ops.actor(1), "Сколько сезонов сериала Lost (2004) уже скачано?")
        self.assertIn("Lost (2004)", reply.text)
        self.assertIn("1 из 1", reply.text)

    async def test_series_typo_is_corrected_and_counts_are_checked_in_both_services(self):
        show = {"id": 20, "title": "Breaking Bad", "year": 2008, "tvdbId": 81189, "seasons": [
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 2, "totalEpisodeCount": 2}},
        ]}
        item = {"Id": "c" * 32, "Name": "Во все тяжкие", "ProductionYear": 2008, "ProviderIds": {"Tvdb": "81189"}}

        def handler(req):
            self.assertEqual(req.method, "GET")
            if req.url.path == "/Users":
                return httpx.Response(200, json=[])
            if req.url.path == "/api/v3/series":
                return httpx.Response(200, json=[show])
            if req.url.path == "/api/v3/series/lookup":
                return httpx.Response(200, json=[])
            if req.url.path == "/api/v3/episode":
                self.assertEqual(req.url.params["seriesId"], "20")
                return httpx.Response(200, json=[{"seasonNumber": 1, "hasFile": True},
                                                 {"seasonNumber": 1, "hasFile": False}])
            if req.url.path == "/Items":
                found = req.url.params["searchTerm"] in {"Во все тяжкие", "Breaking Bad"}
                return httpx.Response(200, json={"Items": [item] if found else []})
            self.assertEqual(req.url.path, f"/Shows/{item['Id']}/Episodes")
            self.assertEqual(req.url.params["isMissing"], "false")
            return httpx.Response(200, json={"Items": [
                {"ParentIndexNumber": 1, "IndexNumber": 1, "IndexNumberEnd": 2},
                {"ParentIndexNumber": 1, "IndexNumber": 2},
                {"ParentIndexNumber": 1, "IndexNumber": 3, "LocationType": "Virtual"},
                {"ParentIndexNumber": 0, "IndexNumber": 1},
            ]})

        settings = replace(self.config, sonarr=Endpoint("http://sonarr"), jellyfin=Endpoint("http://jellyfin"))
        ops = await self.ops(handler, settings)
        ai = Assistant(ops, await self.client(handler))
        ai.complete = AsyncMock(return_value={"content": '{"titles":["Breaking Bad","Во все тяжкие"]}'})
        reply = await ai.ask(ops.actor(1), "Сколько серий Во все тяжкые скачано?")
        self.assertIn("Breaking Bad (2008)", reply.text)
        self.assertIn("Sonarr · скачано 1 из 2 серий.", reply.text)
        self.assertIn("Jellyfin · доступно серий 2", reply.text)
        ai.complete.assert_awaited_once()
        context = await ai.ask(ops.actor(1), "Сколько серий уже скачано?")
        self.assertIn("Breaking Bad (2008)", context.text)
        ai.complete.assert_awaited_once()

    async def test_voice_season_question_rechecks_the_title_from_deepseek(self):
        show = {"id": 108, "title": "Tulsa King", "year": 2022, "tvdbId": 413215}
        item = {"Id": "c" * 32, "Name": "Tulsa King", "ProductionYear": 2022, "ProviderIds": {"Tvdb": "413215"}}
        transcript = "Сколько скачено в сериале Король Талосы в сезонах?"

        def handler(req):
            self.assertEqual(req.method, "GET")
            if req.url.path == "/Users":
                return httpx.Response(200, json=[])
            if req.url.path == "/api/v3/series":
                return httpx.Response(200, json=[show])
            if req.url.path == "/api/v3/series/lookup":
                self.assertEqual(req.url.params["term"], "Король Талосы")
                return httpx.Response(200, json=[])
            if req.url.path == "/api/v3/episode":
                self.assertEqual(req.url.params["seriesId"], "108")
                return httpx.Response(200, json=[{"seasonNumber": 1, "hasFile": True},
                                                 {"seasonNumber": 2, "hasFile": False}])
            if req.url.path == "/Items":
                found = req.url.params["searchTerm"] == "Tulsa King"
                return httpx.Response(200, json={"Items": [item] if found else []})
            self.assertEqual(req.url.path, f"/Shows/{item['Id']}/Episodes")
            return httpx.Response(200, json={"Items": [{"ParentIndexNumber": 1, "IndexNumber": 1}]})

        settings = replace(self.config, telegram="12345:mock-token", sonarr=Endpoint("http://sonarr"),
                           jellyfin=Endpoint("http://jellyfin"), stt_host="whisper")
        ops = await self.ops(handler, settings)
        ai = Assistant(ops, await self.client(handler))
        ai.complete = AsyncMock(return_value={"content": '{"titles":["Tulsa King","Король Талсы"]}'})
        bot = Telegram(ops, ai)
        self.addAsyncCleanup(bot.bot.session.close)
        bot.bot.download = AsyncMock(return_value=io.BytesIO(b"voice message"))
        bot.display = AsyncMock()
        await bot.change_setting(Mock(), ops.actor(1), "voice:en")
        with patch("mediabot.telegram.transcribe", AsyncMock(return_value=transcript)) as speech:
            await bot.process_voice(Mock(), ops.actor(1), "audio-file-id")
        self.assertEqual(speech.await_args.args[0].language, "en")
        ai.complete.assert_awaited_once()
        payload = json.loads(ai.complete.await_args.args[0][-1]["content"])
        self.assertEqual(payload["название"], "Король Талосы")
        self.assertIn("Король Талсы", payload["близкие названия"])
        answer = bot.display.await_args.args[1]
        self.assertIn("Tulsa King (2022)", answer)
        self.assertIn("Скачано полностью 1 из 2 сезонов.", answer)
        self.assertIn("Jellyfin · доступно серий 1", answer)

        await bot.process_text(Mock(), ops.actor(1), "сколько сезонов сериала король талсы скачано")
        self.assertEqual(bot.display.await_args.args[1], answer)
        ai.complete.assert_awaited_once()

    async def test_freeform_download_tool_rechecks_a_corrected_title(self):
        ops = await self.ops()
        found = {"status": "found", "movie": {"title": "Inception", "year": 2010}, "has_file": True}
        ops.movie_downloads = AsyncMock(side_effect=[{"status": "not_found"}, found])
        ai = Assistant(ops, await self.client(lambda req: self.fail("unexpected request")))
        ai.complete = AsyncMock(side_effect=[
            {"tool_calls": [{"id": "download", "function": {"name": "movie_downloads",
                                                           "arguments": '{"query":"Начяало"}'}}]},
            {"content": '{"titles":["Inception"]}'},
            {"content": "Фильм скачан."},
        ])
        await ai.ask(ops.actor(1), "Что известно о загрузке «Начяало»?")
        self.assertEqual(ops.movie_downloads.await_args.kwargs["alternatives"], ("Inception",))
        messages = ai.complete.await_args.args[0]
        self.assertEqual(json.loads(messages[-1]["content"]), found)

    async def test_movie_typo_keeps_radarr_and_jellyfin_status_separate(self):
        movie = {"id": 40, "title": "Inception", "year": 2010, "tmdbId": 27205, "hasFile": False}
        item = {"Id": "d" * 32, "Name": "Начало", "ProductionYear": 2010, "ProviderIds": {"Tmdb": "27205"}}

        def handler(req):
            self.assertEqual(req.method, "GET")
            if req.url.path == "/Users":
                return httpx.Response(200, json=[])
            if req.url.path == "/api/v3/movie":
                return httpx.Response(200, json=[movie])
            if req.url.path == "/api/v3/movie/lookup":
                return httpx.Response(200, json=[])
            self.assertEqual(req.url.path, "/Items")
            self.assertEqual(req.url.params["includeItemTypes"], "Movie")
            return httpx.Response(200, json={"Items": [item] if req.url.params["searchTerm"] == "Начало" else []})

        settings = replace(self.config, radarr=Endpoint("http://radarr"), jellyfin=Endpoint("http://jellyfin"))
        ops = await self.ops(handler, settings)
        ai = Assistant(ops, await self.client(handler))
        ai.complete = AsyncMock(return_value={"content": '{"titles":["Inception","Начало"]}'})
        reply = await ai.ask(ops.actor(1), "Скачан ли фильм Начяало (2010)?")
        self.assertIn("Inception (2010)", reply.text)
        self.assertIn("Radarr · фильм добавлен, файл пока не импортирован.", reply.text)
        self.assertIn("Jellyfin · фильм доступен в медиатеке.", reply.text)
        ai.complete.assert_awaited_once()

    async def test_assistant_prompt_saved_and_reset_from_telegram(self):
        ops = await self.ops(settings=replace(self.config, telegram="12345:mock-token"))
        http = await self.client(lambda req: self.fail("unexpected request"))
        ai = Assistant(ops, http)
        ai.complete = AsyncMock(return_value={"content": "Готово."})
        bot = Telegram(ops, ai)
        bot.display = AsyncMock()
        self.addAsyncCleanup(bot.bot.session.close)
        actor = ops.actor(1)
        msg = Mock()
        await bot.handle_callback(msg, actor, "s:edit:ai_prompt")
        await bot.process_text(msg, actor, "Указывай год выпуска в ответах.")
        async with Database(self.db.path) as reopened:
            restarted_ops = Operations(http, http, ops.c, reopened)
            restarted_ai = Assistant(restarted_ops)
            restarted_ai.complete = ai.complete
            await restarted_ai.ask(actor, "Как ведётся поиск?")
        system = ai.complete.await_args.args[0][0]["content"]
        self.assertIn("Указывай год выпуска в ответах.", system)
        self.assertIn("подтверждения в Telegram", system)
        await ai.ask(ops.actor(2), "Как ведётся поиск?")
        self.assertNotIn("Указывай год выпуска", ai.complete.await_args.args[0][0]["content"])
        await bot.handle_callback(msg, actor, "s:edit:ai_prompt")
        await bot.process_text(msg, actor, "Сброс")
        await ai.ask(actor, "Как ведётся поиск?")
        self.assertNotIn("Указывай год выпуска", ai.complete.await_args.args[0][0]["content"])

    async def test_calling_grounding_safety_and_memory(self):
        sent = []

        async def handler(req):
            payload = json.loads(req.content)
            sent.append(payload)
            self.assertEqual(payload["model"], "deepseek-flash")
            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertNotIn("provider-key", req.content.decode())
            if len(sent) == 1:
                return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
                    {"id": "tool1", "type": "function", "function": {"name": "search_media",
                         "arguments": json.dumps({"kind": "movie", "query": "Интерстеллар"})}},
                    {"id": "tool2", "type": "function", "function": {"name": "scan_library", "arguments": "{}"}}
                ]}}]})
            messages = payload["messages"]
            self.assertIn("Интерстеллар", messages[-2]["content"])
            self.assertIn("недоступен", messages[-1]["content"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "Интерстеллар (2014)"}}]})

        ops = await self.ops()
        ops.search = AsyncMock(return_value=[{"title": "Интерстеллар", "year": 2014, "overview": "provider-key"}])
        assistant = Assistant(ops, await self.client(handler))
        out = await assistant.ask(ops.actor(1), "Найди фильм Интерстеллар provider-key")
        self.assertEqual(out.text, "Интерстеллар (2014)")
        self.assertEqual(out.proposals, [])
        self.assertNotIn("scan_library", {row["function"]["name"] for row in sent[0]["tools"]})
        self.assertEqual(await self.db.history("tg:2"), [])
        self.assertIn("Интерстеллар", (await self.db.history("tg:1"))[-1]["answer"])

    async def test_call_budget_and_validated_arguments(self):
        calls = [{"id": f"call{i}", "type": "function",
                  "function": {"name": "downloads", "arguments": '{"target":"all","url":"https://external"}'}}
                 for i in range(6)]
        ops = await self.ops()
        ops.downloads = AsyncMock()
        assistant = Assistant(ops, await self.client(lambda req: httpx.Response(
            200, json={"choices": [{"message": {"tool_calls": calls}}]})))
        answer = await assistant.ask(ops.actor(1), "Что качается?")
        self.assertIn("уточнение", answer.text)
        ops.downloads.assert_not_called()
        with self.assertRaises(ValidationError):
            await ops.call(ops.actor(1), "downloads", {"target": "all"})

class PersistenceTests(Harness):
    async def test_notification_polls_follow_subscriptions_and_keep_tracking(self):
        ops = await self.ops()
        notifications = Notifications(ops, None, Redactor(()))
        ops.guided_jobs.poll = AsyncMock()
        for name in ("poll_torrents", "poll_status", "poll_disk", "poll_indexers", "poll_air", "poll_imports", "poll_jelly"):
            setattr(notifications, name, AsyncMock())
        await self.db.record_events("torrents", {"old": ["завершена", "Релиз"]}, [])
        now = datetime.now(timezone.utc)
        with patch("mediabot.notifications.update_tracking", new_callable=AsyncMock) as tracking:
            await notifications.poll_cycle(0, now)
            self.assertIsNone(await self.db.snapshot("torrents"))
            notifications.poll_torrents.assert_not_awaited()
            notifications.poll_disk.assert_not_awaited()
            notifications.poll_status.assert_not_awaited()
            await self.db.update_preferences("tg:1", {"notifications": ["downloads", "disk"]})
            await notifications.poll_cycle(1, now)
            await notifications.poll_cycle(2, now)
            self.assertEqual(notifications.poll_torrents.await_count, 2)
            notifications.poll_disk.assert_awaited_once()
            notifications.poll_jelly.assert_not_awaited()
            await self.db.update_preferences("tg:1", {"notifications": []})
            await notifications.poll_cycle(4, now)
            self.assertEqual(notifications.poll_torrents.await_count, 2)
            self.assertEqual(tracking.await_count, 4)
            self.assertEqual(ops.guided_jobs.poll.await_count, 4)

    async def test_guided_batch_resumes_only_unsent_steps_and_recovers_queue_results(self):
        ops = await self.ops()
        actor = ops.actor(1)
        plans = [m.AcquisitionPlan(kind="series", external_id=77398, root_id=1, root_path="/tv", profile_id=1,
                                   season=n, item_id=132, release_guid=f"guid-{n}", indexer="Tracker", size=1000,
                                   release_title=f"The X-Files S{n:02d} 1080p H.264 MKV RUS")
                 for n in (1, 2, 3, 4)]
        proposal = await ops.propose(actor, "guided_batch", {"plans": [plan.model_dump() for plan in plans]}, "The X-Files")
        token = proposal["подтверждение"]
        await self.db.confirm(actor.key, token, 0, message_id=55)
        steps = await self.db.acquisition_steps(token)
        self.assertEqual([step["state"] for step in steps], ["pending"] * 4)
        await self.db.update_acquisition_step(steps[0], "submitted", "Отправлено.", started=int(time.time()) - 60)
        await self.db.update_acquisition_step(steps[1], "sending", started=int(time.time()) - 30)

        async with Database(self.db.path) as restarted:
            ops = await self.ops()
            ops.db = restarted
            sonarr = ops.arr["series"]
            queue_rows = [{"title": plans[0].release_title, "seriesId": 132, "seasonNumber": 1,
                           "downloadId": "a" * 40, "trackedDownloadState": "importBlocked",
                           "statusMessages": [{"messages": ["Series title mismatch"]}]},
                          {"title": plans[3].release_title, "seriesId": 132, "seasonNumber": 4,
                           "downloadId": "d" * 40, "size": 20, "sizeleft": 10}]
            sonarr.queue = AsyncMock(return_value={"records": queue_rows})
            sonarr.history = AsyncMock(return_value={"records": []})
            sonarr.item = AsyncMock(return_value={"seasons": [{"seasonNumber": 2, "statistics":
                                                              {"totalEpisodeCount": 1}}]})
            ops.acquisition.validate_batch = AsyncMock()
            ops.acquisition.execute = AsyncMock(return_value="Принято.")
            bot = AsyncMock()
            await ops.guided_jobs.poll(bot, Redactor(()))
            ops.acquisition.execute.assert_awaited_once_with(plans[2])
            self.assertEqual([row["state"] for row in await restarted.acquisition_steps(token)],
                             ["submitted", "uncertain", "submitted", "submitted"])
            self.assertEqual((await restarted.rows("SELECT phase FROM proposals WHERE id=?", (token,)))[0][0], 3)
            self.assertIn("Проблема импорта · Series title mismatch", bot.edit_message_text.await_args.kwargs["text"])
            self.assertIn("Отправка прервалась", bot.edit_message_text.await_args.kwargs["text"])
            self.assertIn("Сезон 4 · Уже в очереди загрузки.", bot.edit_message_text.await_args.kwargs["text"])
            self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 55)

            sonarr.history.return_value = {"records": [{"sourceTitle": plans[1].release_title, "seriesId": 132,
                "seasonNumber": 2, "downloadId": "b" * 40, "episodeId": 42, "eventType": 3,
                "date": datetime.now(timezone.utc).isoformat()}]}
            await ops.guided_jobs.poll(bot, Redactor(()))
            ops.acquisition.execute.assert_awaited_once_with(plans[2])
            self.assertIn("Сезон 2 · Импортировано серий · 1.", bot.edit_message_text.await_args.kwargs["text"])
            recovered = (await restarted.acquisition_steps(token))[1]
            self.assertEqual((recovered["state"], recovered["download_id"]), ("imported", "b" * 40))

    async def test_guided_status_recognizes_late_torrent_and_reports_import(self):
        ops = await self.ops(settings=replace(self.config, qb_url="http://qb"))
        actor = ops.actor(1)
        plan = m.AcquisitionPlan(kind="series", external_id=77398, root_id=1, root_path="/tv", profile_id=1, season=11,
                                 item_id=132, release_guid="guid", indexer="Tracker", size=1000,
                                 release_title="Секретные материалы / The X-Files [S11] 720p", queue_title="The X-Files S11 720p",
                                 prowlarr_query="The X-Files S11", prowlarr_indexer_id=8)
        proposal = await ops.propose(actor, "guided_download", plan.model_dump(), "The X-Files")
        token = proposal["подтверждение"]
        ops.acquisition.execute = AsyncMock(return_value="Отправлено.")
        ops.acquisition.normalize_queued_season = AsyncMock()
        self.assertTrue((await ops.approve(actor, token, message_id=50))["отслеживание"])
        sonarr = ops.arr["series"]
        sonarr.queue = AsyncMock(return_value={"records": []})
        sonarr.history = AsyncMock(return_value={"records": []})
        ops.qb.list = AsyncMock(return_value=[{"name": plan.release_title, "hash": "c" * 40, "progress": .5,
                                               "added_on": int(time.time()), "category": "sonarr"}])
        bot = AsyncMock()
        await ops.guided_jobs.poll(bot, Redactor(()))
        ops.acquisition.normalize_queued_season.assert_awaited_once_with(plan, "c" * 40)
        self.assertIn("Загрузка · 50%", bot.edit_message_text.await_args.kwargs["text"])
        sonarr.queue.return_value = {"records": [{"downloadId": "C" * 40, "title": plan.queue_title, "seriesId": 132,
                                               "trackedDownloadState": "imported"}]}
        await ops.guided_jobs.poll(bot, Redactor(()))
        self.assertIn("Импортировано.", bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(await self.db.active_acquisitions(), [])

    async def test_notification_dedup_quiet_restart(self):
        ops = await self.ops()
        bot = AsyncMock()
        await self.db.update_preferences("tg:1", {"notifications": ["downloads"], "quiet_from": 23, "quiet_to": 8})
        notifier = Notifications(ops, bot, Redactor(()))
        make = lambda name, new, old: f"{name}: {new}"
        await notifier.changes("test", {"name": "идёт"}, "downloads", make)
        await notifier.changes("test", {"name": "готов"}, "downloads", make)
        await notifier.deliver(2)
        bot.send_message.assert_not_called()
        async with Database(self.db.path) as restarted:
            ops.db = restarted
            changed = Notifications(ops, bot, Redactor(()))
            await changed.changes("test", {"name": "готов"}, "downloads", make)
            await changed.deliver(11)
            await changed.deliver(11)
        bot.send_message.assert_awaited_once_with(1, "name: готов")
        self.assertEqual((await self.db.rows("PRAGMA journal_mode"))[0][0], "wal")

    async def test_notification_retries_across_restart_after_network_failure(self):
        ops = await self.ops()
        await self.db.update_preferences("tg:1", {"notifications": ["downloads"], "quiet_from": 0, "quiet_to": 0})
        await self.db.enqueue("tg:1", "downloads", "Раздача готова.")
        bot = AsyncMock()
        bot.send_message.side_effect = TelegramNetworkError(
            method=SendMessage(chat_id=1, text="Раздача готова."), message="temporary network error")
        with patch("mediabot.notifications.time.time", return_value=100):
            await Notifications(ops, bot, Redactor(())).deliver(12)
        row = (await self.db.rows("SELECT sent,retry_at FROM outbox"))[0]
        self.assertEqual(tuple(row), (0, 160))
        async with Database(self.db.path) as restarted:
            ops.db = restarted
            notifier = Notifications(ops, bot, Redactor(()))
            bot.send_message.reset_mock(side_effect=True)
            with patch("mediabot.notifications.time.time", return_value=159):
                await notifier.deliver(12)
            bot.send_message.assert_not_awaited()
            with patch("mediabot.notifications.time.time", return_value=160):
                await notifier.deliver(12)
                await notifier.deliver(12)
            bot.send_message.assert_awaited_once_with(1, "Раздача готова.")

    async def test_outbox_migration_keeps_pending_and_sent_rows(self):
        path = self.root / "legacy.sqlite3"
        with sqlite3.connect(path) as old:
            old.executescript("""
                CREATE TABLE outbox (id INTEGER PRIMARY KEY, actor TEXT NOT NULL, category TEXT NOT NULL,
                    message TEXT NOT NULL, at INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
                INSERT INTO outbox(actor,category,message,at,sent) VALUES
                    ('tg:1','downloads','ожидает отправки',10,0),
                    ('tg:1','downloads','уже отправлено',11,1);
            """)
        old.close()
        async with Database(path) as migrated:
            rows = await migrated.pending_events(20)
            self.assertEqual([(row["message"], row["retry_at"]) for row in rows], [("ожидает отправки", 0)])

    async def test_tracking_edits_same_message_after_import(self):
        ops = await self.ops()
        bot = AsyncMock()
        await self.db.track("tg:1", 50, {"kind": "movie", "target": 10, "name": "Матрица",
                                         "external": 603, "library_title": "The Matrix", "initial": 0})
        movie = ops.arr["movie"]
        movie.item = AsyncMock(return_value={})
        movie.queue = AsyncMock(return_value={"records": [
            {"movieId": 10, "size": 20, "sizeleft": 10, "trackedDownloadState": "downloading"}
        ]})
        ops.arr["series"].queue = AsyncMock(return_value={"records": []})
        ops.jelly.provider_item = AsyncMock(return_value={"Id": "a" * 32})
        await update_tracking(ops, bot, Redactor(()))
        await update_tracking(ops, bot, Redactor(()))
        bot.edit_message_text.assert_awaited_once_with(chat_id=1, message_id=50, text="Матрица\n\nЗагрузка · 50%")
        movie.item.return_value = {"movieFile": {"id": 120}}
        await update_tracking(ops, bot, Redactor(()))
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 50)
        self.assertIn("Доступно в Jellyfin", bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(await self.db.rows("SELECT * FROM tracking"), [])

    async def test_disk_summary_from_catalogs_without_mounts(self):
        requests = []
        gb = 1000**3
        main = {"totalSpace": 4000 * gb, "freeSpace": 1500 * gb}
        second = {"totalSpace": 500 * gb, "freeSpace": 250 * gb}
        unrelated = {"totalSpace": 1000 * gb, "freeSpace": 1000 * gb}
        payloads = {
            "radarr": {
                "diskspace": [{"path": "/", **unrelated}, {"path": "/media", **main},
                              {"path": "/media/second", **second}],
                "rootfolder": [{"path": "/media/movies"}, {"path": "/media/second/Mult"},
                               {"path": "/offline", "accessible": False}],
                "movie": [{"path": "/media/movies/A", "sizeOnDisk": 190 * gb},
                          {"path": "/media/second/Mult/B", "movieFile": {"size": 16 * gb}}],
            },
            "sonarr": {
                "diskspace": [{"path": "/tv", **main}],
                "rootfolder": [{"path": "/tv"}],
                "series": [{"rootFolderPath": "/tv", "statistics": {"sizeOnDisk": 1700 * gb}}],
            },
        }

        def handler(req):
            self.assertEqual(req.method, "GET")
            endpoint = req.url.path.rsplit("/", 1)[-1]
            requests.append(endpoint)
            return httpx.Response(200, json=payloads[req.url.host][endpoint])

        ops = await self.ops(handler, replace(self.config, radarr=Endpoint("http://radarr"),
                                              sonarr=Endpoint("http://sonarr")))
        first = await ops.server(ops.actor(1), m.Server(view="disk_summary"))
        self.assertEqual(len(first["disks"]), 3)
        for change in (1, 2):
            payloads["radarr"]["diskspace"][1]["freeSpace"] = main["freeSpace"] - 4096 * change
            payloads["sonarr"]["diskspace"][0]["freeSpace"] = main["freeSpace"] - 4096 * change
            await ops.catalog_disks(with_sizes=False)
        summary = await ops.server(ops.actor(1), m.Server(view="disk_summary"))
        text = disk_overview(summary)
        self.assertIn("Диск 1 · /media, /tv\nСвободно - 1.5 ТБ из 4 ТБ\nФильмы 190 ГБ\nСериалы 1.7 ТБ", text)
        self.assertIn("Диск 2 · radarr:/media/second\nСвободно - 250 ГБ из 500 ГБ\nМультфильмы 16 ГБ", text)
        self.assertEqual(len(summary["disks"]), 2)

        requests.clear()
        rows = await ops.server(None, m.Server(view="disk"))
        self.assertEqual([disk["раздел"] for disk in rows], ["Фильмы / Сериалы", "Мультфильмы"])
        self.assertEqual(sorted(requests), ["diskspace", "diskspace", "rootfolder", "rootfolder"])

    async def test_disk_matching_requires_changes_and_survives_restart(self):
        mounts = ("radarr:/movies", "radarr:/Mult", "sonarr:/tv")

        def report(free, *, different=False, other=None):
            readings = dict.fromkeys(mounts, free)
            if different:
                readings[mounts[-1]] += 4096
            if other is not None:
                readings["radarr:/other"] = other
            return {"disks": [{"id": mount, "label": mount, "mounts": [mount],
                               "free_bytes": available, "total_bytes": 100_000, "used_bytes": 100_000 - available,
                               "categories": [{"name": "Фильмы", "bytes": 1000}]}
                              for mount, available in readings.items()]}

        ids = DiskIdentity(self.db, ("http://radarr", "http://sonarr"))
        # An idle disk and any other disk with the same exact counters remain distinct.
        for index in range(1, 5):
            view = await ids.merge(report(50_000, other=50_000), observed_at=index)
            self.assertEqual(len(view["disks"]), 4)
        await ids.merge(report(45_904), observed_at=5)
        view = await ids.merge(report(41_808), observed_at=6)
        self.assertEqual(len(view["disks"]), 1)
        self.assertEqual(view["disks"][0]["mounts"], sorted(mounts))
        self.assertEqual(view["disks"][0]["categories"], [{"name": "Фильмы", "bytes": 3000}])
        for index in range(7, 17):
            view = await ids.merge(report(41_808, other=20_000 + index), observed_at=index)
            self.assertEqual(len(view["disks"]), 2)

        async with Database(self.db.path) as restarted:
            ids = DiskIdentity(restarted, ("http://radarr", "http://sonarr"))
            view = await ids.merge(report(41_808), observed_at=1)
            self.assertEqual(len(view["disks"]), 1)
            # A request that started earlier cannot invalidate a newer observation.
            await ids.merge(report(50_000, different=True), observed_at=0)
            view = await ids.merge(report(37_712), observed_at=2)
            self.assertEqual(len(view["disks"]), 1)
            view = await ids.merge(report(33_616, different=True), observed_at=3)
            self.assertEqual(len(view["disks"]), 1)
            self.assertEqual(view["disks"][0]["free_bytes"], 33_616)
            self.assertEqual(view["disks"][0]["used_bytes"], 100_000 - 33_616)

    async def test_disk_matching_ignores_short_drifts_and_confirms_a_sustained_split(self):
        mib = 1024**2
        ids = DiskIdentity(self.db, ("http://radarr", "http://sonarr"))
        mounts = ("radarr:/Mult", "radarr:/movies", "sonarr:/tv")

        async def sample(second, difference=0, size_change=0):
            free = {mounts[0]: 900 * mib - second * 4096,
                    mounts[1]: 900 * mib - second * 4096 + difference * mib // 2,
                    mounts[2]: 900 * mib - second * 4096 + difference * mib}
            total = {mount: (2000 + (size_change if mount == mounts[2] else 0)) * mib for mount in mounts}
            report = {"disks": [{"id": mount, "label": mount, "mounts": [mount],
                                 "total_bytes": total[mount], "free_bytes": free[mount],
                                 "used_bytes": total[mount] - free[mount], "categories": []}
                                for mount in mounts]}
            with patch("mediabot.files.time.time", return_value=1000 + second):
                result = await ids.merge(report, observed_at=second)
            return result["disks"]

        # A small offset between samples does not erase the exact matches already collected.
        self.assertEqual(len(await sample(1)), 3)
        self.assertEqual(len(await sample(2, 20)), 3)
        self.assertEqual(len(await sample(3)), 3)
        self.assertEqual(len(await sample(4)), 1)
        self.assertEqual(len(await sample(35, 100)), 1)
        self.assertEqual(len(await sample(36, 100)), 1)
        self.assertEqual(len(await sample(38, 0)), 1)
        self.assertEqual(len(await sample(40, 100)), 1)
        self.assertEqual(len(await sample(70, 100)), 1)
        groups = [disk["mounts"] for disk in await sample(100, 100)]
        # The middle path is within tolerance of both readings, but cannot bridge a confirmed conflict.
        self.assertEqual(len(groups), 2)
        self.assertFalse(any(mounts[0] in group and mounts[2] in group for group in groups))
        self.assertFalse(any(mounts[0] in disk["mounts"] and mounts[2] in disk["mounts"]
                             for disk in await sample(101, size_change=32)))

    async def test_distinct_equal_disks_keep_separate_low_space_alerts(self):
        gib = 1024**3
        roots = [{"path": "/first/TV"}, {"path": "/second/TV"}]
        disks = [{"path": path, "totalSpace": 100 * gib, "freeSpace": 40 * gib}
                 for path in ("/first", "/second")]
        first = catalog_disk_summary([("series", roots, disks, [])])
        self.assertEqual([disk["id"] for disk in first["disks"]], ["sonarr:/first", "sonarr:/second"])
        disks[0]["freeSpace"] = 20 * gib
        second = catalog_disk_summary([("series", roots, disks, [])])
        ops = await self.ops()
        ops.catalog_disks = AsyncMock(side_effect=[first, second])
        await self.db.update_preferences("tg:1", {"notifications": ["disk"]})
        bot = AsyncMock()
        notifier = Notifications(ops, bot, Redactor(()))
        await notifier.poll_disk()
        await notifier.poll_disk()
        await notifier.deliver(12)
        bot.send_message.assert_awaited_once_with(1, "Мало места · sonarr:/first, ниже 25 ГиБ")

    async def test_grouping_a_low_disk_does_not_repeat_the_alert(self):
        gib = 1024**3
        ops = await self.ops()
        disk = {"id": "radarr:/movies", "label": "/movies", "mounts": ["radarr:/movies"], "free_bytes": 40 * gib}
        low = disk | {"free_bytes": 20 * gib}
        merged = low | {"label": "/movies, /tv", "mounts": ["radarr:/movies", "sonarr:/tv"]}
        ops.catalog_disks = AsyncMock(side_effect=[{"disks": [d]} for d in (disk, low, merged)])
        await self.db.update_preferences("tg:1", {"notifications": ["disk"]})
        bot = AsyncMock()
        notifier = Notifications(ops, bot, Redactor(()))
        for _ in range(3):
            await notifier.poll_disk()
            await notifier.deliver(12)
        bot.send_message.assert_awaited_once_with(1, "Мало места · /movies, ниже 25 ГиБ")

    async def test_qb_download_size_without_local_mount(self):
        ops = await self.ops(settings=replace(self.config, qb_url="http://qb"))
        gb = 1000**3
        ops.qb.list = AsyncMock(return_value=[
            {"state": "uploading", "completed": 12 * gb, "size": 12 * gb, "downloaded": 20 * gb},
            {"state": "stoppedDL", "completed": 3 * gb, "size": 10 * gb},
            {"state": "missingFiles", "completed": 7 * gb},
            {"state": "metaDL", "size": -1},
            {"state": "downloading", "size": 10 * gb, "amount_left": 9 * gb},
        ])
        report = await ops.server(ops.actor(1), m.Server(view="disk_summary"))
        self.assertEqual(disk_overview(report), "Загружено по qBittorrent · 16 ГБ")
        ops.qb.list.assert_awaited_once()

        ops.qb.list.side_effect = ServiceError("qBittorrent", "недоступен")
        report = await ops.server(ops.actor(1), m.Server(view="disk_summary"))
        self.assertEqual(disk_overview(report), "Загружено по qBittorrent · данные недоступны")

    async def test_file_and_import_reports_use_service_apis(self):
        ops = await self.ops(settings=replace(self.config, sonarr=Endpoint("http://sonarr")))
        sonarr = ops.arr["series"]
        sonarr.collection = AsyncMock(return_value=[
            {"title": "Сериал", "statistics": {"sizeOnDisk": 1000}},
            {"title": "Без файлов", "statistics": {"sizeOnDisk": 0}},
        ])
        sonarr.queue = AsyncMock(return_value={"records": [
            {"title": "Импорт", "trackedDownloadState": "importPending"},
            {"title": "Загрузка", "trackedDownloadState": "downloading"},
        ]})
        self.assertEqual(await ops.server(None, m.Server(view="files")),
                         {"Sonarr": [{"название": "Сериал", "байты": 1000}]})
        self.assertEqual(await ops.server(None, m.Server(view="unimported")),
                         {"Sonarr": [{"title": "Импорт", "trackedDownloadState": "importPending"}]})
        sonarr.queue.assert_awaited_once_with(page_size=50, include_unknown=True)


class VoiceTests(Harness):
    def test_wyoming_ports_and_host_format(self):
        with patch.dict(os.environ, {"WYOMING_STT_HOST": "whisper", "WYOMING_TTS_HOST": "silero"}, clear=True):
            settings = Settings.load()
        self.assertEqual((settings.stt_host, settings.stt_port), ("whisper", 10300))
        self.assertEqual((settings.tts_host, settings.tts_port), ("silero", 10200))
        with patch.dict(os.environ, {"WYOMING_STT_HOST": "127.0.0.1:10301", "WYOMING_TTS_HOST": "[::1]:10202"},
                        clear=True):
            settings = Settings.load()
        self.assertEqual((settings.stt_host, settings.stt_port), ("127.0.0.1", 10301))
        self.assertEqual((settings.tts_host, settings.tts_port), ("::1", 10202))
        with patch.dict(os.environ, {"WYOMING_TTS_HOST": "[::1]:99999"}, clear=True):
            with self.assertRaisesRegex(WyomingConfigError, "WYOMING_TTS_HOST.*65535"):
                Settings.load()

    async def test_voice_diagnostics_log_startup_failure_and_recovery(self):
        ops = await self.ops(settings=replace(self.config, stt_host="127.0.0.1", tts_host="host.docker.internal",
                                             tts_port=10202))
        log_watcher = Notifications(ops, None, Redactor(()))
        responses = AsyncMock(side_effect=[
            ServiceError("Whisper", "127.0.0.1:10300 — проверьте host.docker.internal"),
            ("info", {"tts": [{"name": "silero"}]}),
            ("info", {"asr": [{"name": "whisper"}]}),
            ("info", {"tts": [{"name": "silero"}]}),
        ])
        with patch("mediabot.voice.service_info", responses):
            with self.assertLogs("mediabot.notifications", level="INFO") as records:
                await log_watcher.poll_status()
                await log_watcher.poll_status()
        log_text = "\n".join(records.output)
        self.assertIn("service=Whisper state=unavailable reason=127.0.0.1:10300", log_text)
        self.assertIn("service=Whisper state=available", log_text)
        self.assertEqual(log_text.count("service=Wyoming TTS state=available"), 1)

    async def test_startup_logs_ai_and_one_combined_deepseek_voice_check(self):
        requests = []

        def handler(req):
            requests.append((req.method, req.url.path, req.headers["Authorization"]))
            return httpx.Response(200, json={"data": []})

        settings = replace(self.config, ai=Endpoint("https://api.deepseek.com", "chat-secret"),
                           stt_api_provider="deepseek", tts_api_provider="deepseek", deepseek_audio_key="audio-secret")
        ops = await self.ops(handler, settings)
        notifications = Notifications(ops, None, Redactor(settings.secrets()))
        with self.assertLogs("mediabot.notifications", level="INFO") as logs:
            await notifications.poll_status()
        output = "\n".join(logs.output)
        self.assertIn("service=AI state=available detail=deepseek · deepseek-flash · API доступен", output)
        self.assertIn("service=DeepSeek STT/TTS state=available", output)
        self.assertNotIn("chat-secret", output)
        self.assertNotIn("audio-secret", output)
        self.assertCountEqual(requests, [("GET", "/models", "Bearer chat-secret"),
                                        ("GET", "/models", "Bearer audio-secret")])

    async def test_google_voice_status_uses_metadata_endpoints(self):
        requests = []

        def handler(req):
            requests.append((req.method, req.url.path))
            return httpx.Response(200, json={"voices": []} if req.url.path.endswith("/voices") else {})

        settings = replace(self.config, ai=Endpoint(), stt_api_provider="google", tts_api_provider="google")
        ops = await self.ops(handler, settings)
        ops.cloud_voice.google_headers = AsyncMock(return_value=({}, "media-project"))
        status = await ops.status()
        self.assertEqual(status["Облачный STT"], "Google Cloud · API доступен")
        self.assertEqual(status["Облачный TTS"], "Google Cloud · API доступен")
        self.assertCountEqual(requests, [("GET", "/v2/projects/media-project/locations/global/recognizers"),
                                        ("GET", "/v1/voices")])

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    async def test_voice_wire_and_russian_text(self):
        async def wyoming(reader, writer):
            data = []
            while True:
                event, fields, payload = await read_event(reader)
                data.append((event, fields, payload))
                if event == "audio-stop":
                    break
            self.assertEqual(data[0][1]["language"], "ru")
            self.assertTrue(any(event == "audio-chunk" and payload for event, _, payload in data))
            await write_event(writer, "transcript", {"text": "Сколько осталось места?"})
            writer.close()

        server = await asyncio.start_server(wyoming, "127.0.0.1", 0)
        async with server:
            output = await ffmpeg(b"\0" * 3200, ("-f", "s16le", "-ar", "16000", "-ac", "1"),
                                  ("-c:a", "libopus", "-f", "ogg"))
            settings = replace(self.config, stt_host="127.0.0.1", stt_port=server.sockets[0].getsockname()[1])
            self.assertEqual(await transcribe(settings, output), "Сколько осталось места?")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    async def test_voice_menu_uses_installed_wyoming_models(self):
        spoken = []

        async def wyoming(reader, writer):
            try:
                event, data, _ = await read_event(reader)
                if event == "describe":
                    voices = [
                        {"name": "aidar", "description": "Aidar (ru)", "installed": True},
                        {"name": "baya", "description": "Baya (ru)", "installed": True},
                        {"name": "external", "installed": False},
                    ]
                    voices.extend({"name": f"voice-{i}", "installed": False,
                                   "speakers": [{"name": f"speaker-{j}"} for j in range(50)]}
                                  for i in range(80))
                    data = json.dumps({"tts": [{"voices": voices}]}).encode()
                    header = json.dumps({"type": "info", "data_length": len(data)}).encode()
                    writer.write(header + b"\n" + data)
                    await writer.drain()
                else:
                    spoken.append((event, data))
                    fmt = {"rate": 16000, "width": 2, "channels": 1}
                    await write_event(writer, "audio-start", fmt)
                    await write_event(writer, "audio-chunk", fmt, b"\0" * 3200)
                    await write_event(writer, "audio-stop")
            finally:
                writer.close()

        server = await asyncio.start_server(wyoming, "127.0.0.1", 0)
        async with server:
            config = replace(self.config, telegram="12345:mock-token", tts_host="127.0.0.1",
                             tts_port=server.sockets[0].getsockname()[1], tts_voice="aidar")
            self.assertEqual(await voice_status("Wyoming TTS", config.tts_host, config.tts_port, "tts"), "доступен")
            ops = await self.ops(settings=config)
            assistant = SimpleNamespace(ask=AsyncMock(return_value=Reply("Тест голосового ответа.")))
            tg = Telegram(ops, assistant)
            self.addAsyncCleanup(tg.bot.session.close)
            tg.display = AsyncMock()
            message = SimpleNamespace(answer_voice=AsyncMock())
            actor = ops.actor(1)

            await tg.handle_callback(message, actor, "s:voice:toggle")
            await tg.handle_callback(message, actor, "s:voice:list")
            buttons = {row[0].text: row[0].callback_data for row in tg.display.await_args.args[2].inline_keyboard}
            self.assertIn("Aidar (ru)", buttons)
            self.assertFalse(any("external" in label for label in buttons))
            await tg.handle_callback(message, actor, buttons["Baya (ru)"])
            self.assertEqual((await self.db.preferences(actor.key))["tts_voice"], "baya")
            self.assertEqual(await self.db.preferences(ops.actor(2).key), {})
            await tg.ask_text(message, actor, "Привет", voice=True)
            self.assertEqual(spoken[-1], ("synthesize", {"text": "Тест голосового ответа.", "voice": {"name": "baya"}}))

            await tg.handle_callback(message, actor, buttons["✓ По умолчанию · aidar"])
            await tg.ask_text(message, actor, "Привет", voice=True)
            self.assertEqual(spoken[-1][1]["voice"], {"name": "aidar"})
            self.assertEqual(message.answer_voice.await_count, 2)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    async def test_deepseek_speech_formats_and_russian_fallback(self):
        source = io.BytesIO()
        with wave.open(source, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x00\x00" * 4800)
        requests = []

        def handler(req):
            requests.append(req.url.path)
            self.assertEqual(req.headers["Authorization"], "Bearer audio-key")
            if req.url.path.endswith("/asr"):
                self.assertIn(b'name="file"; filename="message.ogg"', req.content)
                self.assertIn(b"OggS", req.content)
                return httpx.Response(200, json={"text": " Голос. "})
            self.assertEqual(json.loads(req.content), {"text": "Voice.", "voice_id": "tide", "format": "wav"})
            return httpx.Response(200, content=source.getvalue())

        settings = replace(self.config, stt_api_provider="deepseek", tts_api_provider="deepseek",
                           deepseek_audio_key="audio-key")
        cloud = CloudVoice(await self.client(handler), settings)
        self.assertEqual(await cloud.transcribe(b"OggS", "ru"), "Голос.")
        self.assertTrue((await cloud.synthesize("Voice.", "tide")).startswith(b"OggS"))
        audio = await speech_request({"api": "DeepSeek", "local": "Wyoming"}, None,
                                     AsyncMock(return_value=b"OggS from Wyoming"),
                                     lambda: cloud.synthesize("Русский текст.", None))
        self.assertEqual(audio, b"OggS from Wyoming")
        self.assertEqual(requests, ["/v1/tools/asr", "/v1/tools/tts"])

    async def test_google_speech_splits_long_audio_and_uses_google_voices(self):
        sizes = []

        def handler(req):
            self.assertEqual(req.headers["Authorization"], "Bearer google-token")
            if req.url.path.endswith(":recognize"):
                request = json.loads(req.content)
                self.assertEqual(request["config"]["languageCodes"], ["en-US"])
                self.assertEqual(request["config"]["explicitDecodingConfig"]["encoding"], "LINEAR16")
                sizes.append(len(base64.b64decode(request["content"])))
                return httpx.Response(200, json={"results": [{"alternatives": [{"transcript": str(len(sizes))}]}]})
            if req.url.path.endswith("voices"):
                self.assertEqual(req.url.params["languageCode"], "ru-RU")
                return httpx.Response(200, json={"voices": [{"name": "ru-RU-voice"}]})
            request = json.loads(req.content)
            self.assertEqual(request["voice"], {"name": "ru-RU-voice", "languageCode": "ru-RU"})
            self.assertEqual(request["audioConfig"]["audioEncoding"], "OGG_OPUS")
            return httpx.Response(200, json={"audioContent": base64.b64encode(b"OggS test").decode()})

        cloud = CloudVoice(await self.client(handler),
                           replace(self.config, stt_api_provider="google", tts_api_provider="google"))
        cloud.google_headers = AsyncMock(return_value=({"Authorization": "Bearer google-token"}, "media-project"))
        with patch("mediabot.cloud_voice.speech_pcm", AsyncMock(return_value=b"\0" * (32000 * 61))):
            self.assertEqual(await cloud.transcribe(b"OggS input", "en"), "1 2")
        self.assertEqual(sizes, [32000 * 55, 32000 * 6])
        self.assertEqual(await cloud.voices("ru"), {"ru-RU-voice": "ru-RU-voice"})
        self.assertEqual(await cloud.synthesize("Проверка.", "ru-RU-voice"), b"OggS test")

    async def test_telegram_voice_priorities_and_local_fallback(self):
        config = replace(self.config, telegram="12345:mock-token", stt_host="whisper", tts_host="silero",
                         stt_api_provider="deepseek", tts_api_provider="google")
        ops = await self.ops(settings=config)
        bot = Telegram(ops, SimpleNamespace(ask=AsyncMock(return_value=Reply("Тест."))))
        self.addAsyncCleanup(bot.bot.session.close)
        actor = ops.actor(1)
        msg = SimpleNamespace(answer_voice=AsyncMock())
        bot.display = AsyncMock()
        bot.process_text = AsyncMock()
        bot.bot.download = AsyncMock(return_value=io.BytesIO(b"OggS"))
        bot.cloud_voice.transcribe = AsyncMock(return_value="Внешний STT")
        bot.cloud_voice.synthesize = AsyncMock(return_value=b"OggS api")
        local_stt = AsyncMock(return_value="Локальный STT")
        local_tts = AsyncMock(return_value=b"OggS local")
        with patch("mediabot.telegram.transcribe", local_stt), patch("mediabot.telegram.synthesize", local_tts):
            await bot.process_voice(msg, actor, "file")
            bot.cloud_voice.transcribe.assert_awaited_once()
            local_stt.assert_not_awaited()
            await bot.handle_callback(msg, actor, "s:voice:stt-local")
            await bot.process_voice(msg, actor, "file")
            self.assertEqual(bot.process_text.await_args.args[2], "Локальный STT")
            await bot.handle_callback(msg, actor, "s:voice:toggle")
            await bot.ask_text(msg, actor, "Тест", voice=True)
            bot.cloud_voice.synthesize.assert_awaited_once()
            local_tts.assert_not_awaited()
            await bot.handle_callback(msg, actor, "s:voice:tts-local")
            await bot.ask_text(msg, actor, "Тест", voice=True)
            local_tts.assert_awaited_once()
            await bot.handle_callback(msg, actor, "s:voice:tts-api")
            bot.cloud_voice.synthesize.side_effect = ServiceError("Google Cloud", "тайм-аут")
            await bot.ask_text(msg, actor, "Тест", voice=True)
            self.assertEqual(local_tts.await_count, 2)
            self.assertEqual(msg.answer_voice.await_args.args[0].data, b"OggS local")

    async def test_cloud_tts_without_stt_can_read_text_answers(self):
        config = replace(self.config, telegram="12345:mock-token", tts_api_provider="google")
        ops = await self.ops(settings=config)
        bot = Telegram(ops, SimpleNamespace(ask=AsyncMock(return_value=Reply("Тест."))))
        self.addAsyncCleanup(bot.bot.session.close)
        actor = ops.actor(1)
        msg = SimpleNamespace(answer_voice=AsyncMock())
        bot.display = AsyncMock()
        bot.cloud_voice.synthesize = AsyncMock(return_value=b"OggS api")
        await bot.handle_callback(msg, actor, "s:voice:toggle")
        await bot.ask_text(msg, actor, "Тест")
        bot.cloud_voice.synthesize.assert_awaited_once_with("Тест.", None)
        self.assertEqual(msg.answer_voice.await_args.args[0].data, b"OggS api")


class DirectUploadTests(Harness):
    async def setup_qb(self):
        writes = []

        def handler(req):
            if req.url.path.endswith("/auth/login"):
                return httpx.Response(200, text="Ok.", headers={"Set-Cookie": "SID=test; Path=/"})
            self.assertEqual(req.headers.get("cookie"), "SID=test")
            if req.url.path.endswith("/categories"):
                return httpx.Response(200, json={"sonarr": {"name": "sonarr"}, "radarr": {"name": "radarr"},
                                                 "manual": {"name": "manual"}})
            self.assertTrue(req.url.path.endswith("/add"))
            writes.append(req)
            return httpx.Response(200, text="Ok.")

        config = replace(self.config, telegram="12345:mock-token", qb_url="http://qb", qb_username="user",
                         qb_password="pass")
        ops = await self.ops(handler, config)
        bot = Telegram(ops, Assistant(ops, await self.client(handler)))
        bot.display = AsyncMock()
        self.addAsyncCleanup(bot.bot.session.close)
        return ops, bot, writes

    async def test_magnet_and_file_use_the_chosen_category(self):
        ops, bot, writes = await self.setup_qb()
        actor = ops.actor(1)
        msg = SimpleNamespace(message_id=55)
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        await bot.process_text(msg, actor, magnet)
        self.assertEqual(writes, [])
        buttons = {row[0].text: row[0].callback_data for row in bot.display.await_args.args[2].inline_keyboard}
        await bot.handle_callback(msg, actor, buttons["sonarr"])
        self.assertIn("Категория · sonarr", bot.display.await_args.args[1])
        self.assertEqual(writes, [])
        confirm = bot.display.await_args.args[2].inline_keyboard[0][0].callback_data
        await bot.handle_callback(msg, actor, confirm)
        self.assertEqual(parse_qs(writes[0].content.decode()), {"category": ["sonarr"], "urls": [magnet]})
        torrent = b"d4:infod4:name5:a.mkvee"
        bot.bot.download = AsyncMock(return_value=io.BytesIO(torrent))
        await bot.process_document(msg, actor, "file")
        buttons = {row[0].text: row[0].callback_data for row in bot.display.await_args.args[2].inline_keyboard}
        await bot.handle_callback(msg, actor, buttons["radarr"])
        confirm = bot.display.await_args.args[2].inline_keyboard[0][0].callback_data
        await bot.handle_callback(msg, actor, confirm)
        self.assertIn(b'name="category"\r\n\r\nradarr', writes[1].content)
        self.assertIn(torrent, writes[1].content)

    async def test_upload_toggle_is_admin_only_and_applies_to_pending_confirmation(self):
        ops, bot, writes = await self.setup_qb()
        actor = ops.actor(1)
        msg = SimpleNamespace(message_id=55)
        link = "magnet:?xt=urn:btih:" + "a" * 40
        await bot.process_text(msg, actor, link)
        await bot.handle_callback(msg, actor, bot.display.await_args.args[2].inline_keyboard[0][0].callback_data)
        confirm = bot.display.await_args.args[2].inline_keyboard[0][0].callback_data
        with self.assertRaises(ServiceError):
            await bot.handle_callback(msg, ops.actor(2), "s:torrents:disable")
        await bot.handle_callback(msg, actor, "s:torrents:disable")
        with self.assertRaises(ServiceError):
            await bot.handle_callback(msg, actor, confirm)
        self.assertEqual(writes, [])
        await bot.handle_callback(msg, actor, "s:torrents:enable")
        self.assertTrue(await ops.upload_allowed(actor))

    async def test_private_dns_result_is_rejected(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=[(2, 1, 6, "", ("127.0.0.1", 0))])):
            with self.assertRaisesRegex(ServiceError, "непубличный"):
                await check_source_addresses(("tracker.example",))


class Utilities(unittest.TestCase):
    def test_healthcheck_requires_a_fresh_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            heartbeat = Path(directory) / "heartbeat"
            self.assertFalse(healthy(heartbeat))
            heartbeat.touch()
            self.assertTrue(healthy(heartbeat))
            os.utime(heartbeat, (1, 1))
            self.assertFalse(healthy(heartbeat))

    def test_disk_capacity_chooses_compact_gigabytes_and_terabytes(self):
        gb = 1000**3
        self.assertEqual(disk_size(256 * gb), "256 ГБ")
        self.assertEqual(disk_size(1200 * gb), "1.2 ТБ")
        report = {"disks": [
            {"total_bytes": 1456 * gb, "free_bytes": 256 * gb, "used_bytes": 1200 * gb, "categories": [
                {"name": "Фильмы", "bytes": 512 * gb},
                {"name": "Сериалы", "bytes": 256 * gb},
            ]},
        ]}
        result = disk_overview(report)
        self.assertTrue(result.startswith("Свободно - 256 ГБ из 1.5 ТБ\nФильмы 512 ГБ\nСериалы 256 ГБ"))
        self.assertIn("По данным Sonarr и Radarr", result)
        report["disks"].append({"total_bytes": 512 * gb, "free_bytes": 300 * gb, "categories": [
            {"name": "Мультфильмы", "bytes": 20 * gb},
        ]})
        self.assertTrue(disk_overview(report).startswith("Диск 1\nСвободно - 256 ГБ из 1.5 ТБ"))
        self.assertIn("\n\nДиск 2\nСвободно - 300 ГБ из 512 ГБ\nМультфильмы 20 ГБ", disk_overview(report))

    def test_release_evidence_and_preferences(self):
        rows = [{"title": "Name.1080p.WEB-DL.RUS.HEVC", "size": 2 * 1024**3, "seeders": 21},
                {"title": "Name.1080p.H264", "size": 2 * 1024**3, "seeders": 2}]
        result = filter_releases(rows, m.Releases(kind="indexers", resolution="1080p", language="русский"),
                                 {"min_seeds": 3})
        self.assertEqual(len(result), 1)
        self.assertNotIn("озвучка_по_названию", result[0][1])
        self.assertIn("1080p", render(result[0][1]))

    def test_magnet_and_path_traversal(self):
        link = "magnet:?xt=urn:btih:" + "a" * 40 + "&tr=udp%3A%2F%2Ftracker.example%3A1234"
        self.assertEqual(magnet_link(link), ("tracker.example",))
        self.assertEqual(magnet_link(link.split("&")[0]), ())
        self.assertEqual(magnet_link(link + "&ws=https://mirror.example/item"), ("mirror.example", "tracker.example"))
        for value in (link + "&ws=https://invalid", link.replace("tracker.example", "127.0.0.1")):
            with self.assertRaises(ServiceError):
                magnet_link(value)
        uri = b"https://tracker.example/a"
        data = b"d8:announce" + str(len(uri)).encode() + b":" + uri + b"4:infod4:name5:a.mkvee"
        self.assertEqual(torrent_file(data), ("a.mkv", ("tracker.example",)))
        with self.assertRaises(ServiceError):
            torrent_file(data.replace(b"5:a.mkv", b"6:../bad"))

    def test_rate_limit_and_quiet_hours(self):
        limit = RateLimit()
        self.assertTrue(limit.allow(1, 1, 20))
        self.assertFalse(limit.allow(1, 1, 20))
        self.assertTrue(limit.allow(2, 1, 20))
        self.assertTrue(quiet({}, 7))
        self.assertFalse(quiet({}, 8))


if __name__ == "__main__":
    unittest.main()
