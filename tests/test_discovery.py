from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock, patch

import httpx

from mediabot.assistant import Assistant
from mediabot.config import Endpoint
from mediabot.telegram import Telegram
from test_core import Harness


class December2026(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 6, 20, 58, tzinfo=tz)


def movie(title, released, *, score=8.2, votes=100, tmdb=1, year=2026):
    return {"title": title, "year": year, "tmdbId": tmdb, "inCinemas": released,
            "ratings": {"imdb": {"value": score, "votes": votes}}}


class PremiereTests(Harness):
    async def set_up_catalogs(self, *, discover_status=200):
        self.requests = []
        movies = [
            movie("Новый фильм", "2026-11-28T00:00:00Z"),
            movie("Удалённый по давности", "2026-01-02", tmdb=2),
            movie("Архивный фильм", "2005-01-01", tmdb=3, year=2005),
            movie("Скоро выйдет", "2026-12-10", tmdb=4),
            movie("Низкая оценка", "2026-12-01", score=6.9, tmdb=5),
            movie("Слишком мало оценок", "2026-12-01", score=9.9, votes=2, tmdb=6),
            movie("Повторный прокат", "2026-11-01", tmdb=7, year=2005),
        ]
        shows = [
            {"title": "Новый сериал", "tvdbId": 10, "year": 2026, "firstAired": "2026-11-13",
             "ratings": {"value": 8.3, "votes": 200}},
            {"title": "Старый сериал", "tvdbId": 11, "year": 2022, "firstAired": "2022-05-01",
             "ratings": {"value": 9.3, "votes": 200}},
        ]
        library = [
            {"Name": "Локальный сериал", "Type": "Series", "ProductionYear": 2026,
             "PremiereDate": "2026-09-07T21:00:00.0000000Z", "CommunityRating": 8.0},
            {"Name": "Дубликат из Jellyfin", "Type": "Movie", "ProductionYear": 2026,
             "PremiereDate": "2026-11-28T00:00:00Z", "CommunityRating": 7.8, "ProviderIds": {"Tmdb": "1"}},
        ]

        def handler(req):
            self.assertEqual(req.method, "GET")
            self.requests.append(req.url)
            path = req.url.path
            if path == "/api/v3/importlist/movie":
                self.assertEqual(dict(req.url.params), {"includeTrending": "true", "includePopular": "true"})
                return httpx.Response(discover_status, json=movies)
            if path == "/api/v3/calendar":
                return httpx.Response(200, json=[movies[0]])
            if path == "/api/v3/series":
                return httpx.Response(200, json=shows)
            if path == "/Items":
                return httpx.Response(200, json={"Items": library})
            self.fail(f"Unexpected catalog request {path}")

        conf = replace(self.config, timezone="Europe/Moscow", telegram="12345:mock-token",
                       radarr=Endpoint("http://radarr"), sonarr=Endpoint("http://sonarr"),
                       jellyfin=Endpoint("http://jellyfin"))
        ops = await self.ops(handler, conf)
        ai = Assistant(ops, await self.client(handler))
        ai.complete = AsyncMock(side_effect=AssertionError("Premieres went to AI"))
        ops.acquisition.lookup = AsyncMock(side_effect=AssertionError("Premieres went to title search"))
        tg = Telegram(ops, ai)
        tg.display = AsyncMock()
        self.addAsyncCleanup(tg.bot.session.close)
        self.enterContext(patch("mediabot.discovery.datetime", December2026))
        return tg, ops.actor(1)

    async def test_reported_messages_use_premiere_dates_and_ratings(self):
        tg, actor = await self.set_up_catalogs()
        question = "Найди последние новинки с высоким рейтингом фильмы или сериалы неважно"
        for suffix, interval in (("", "последние 90 дней"), (" 2026 год", "2026 год")):
            with self.subTest(suffix=suffix):
                await tg.process_text(None, actor, question + suffix)
                reply = tg.display.await_args.args[1]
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

    async def test_unavailable_catalog_and_empty_interval_keep_discovery_flow(self):
        tg, actor = await self.set_up_catalogs(discover_status=404)
        await tg.route(None, actor, "recommend", "Последние фильмы с высоким рейтингом")
        reply = tg.display.await_args.args[1]
        self.assertIn("Недоступно · Radarr Discover", reply)
        self.assertIn("Новый фильм", reply)
        self.assertTrue(all(url.host != "sonarr" for url in self.requests))

        self.requests.clear()
        await tg.route(None, actor, "library-search", "Новинки 2025 года")
        reply = tg.display.await_args.args[1]
        self.assertIn("подходящих премьер нет", reply)
        self.assertEqual([url.host for url in self.requests], ["jellyfin"])
