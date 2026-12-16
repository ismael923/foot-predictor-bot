import asyncio
import threading
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from web_server import (
    DASHBOARD_SESSIONS_APP_KEY,
    SESSION_COOKIE_NAME,
    api_analyses,
    create_app,
    oryx_dashboard,
)


class DashboardAsyncTests(IsolatedAsyncioTestCase):
    async def test_login_is_available_when_credentials_are_missing(self) -> None:
        with patch(
            "web_server._dashboard_credentials",
            return_value=(None, None),
        ):
            app = create_app()

        async with TestClient(TestServer(app)) as client:
            login_response = await client.get("/login")
            login_body = await login_response.text()
            api_response = await client.get("/api/matches")

        self.assertEqual(login_response.status, 503)
        self.assertIn("non configurée", login_body)
        self.assertIn("ORYX SPORT", login_body)
        self.assertEqual(api_response.status, 503)

    async def test_login_cookie_uses_http_for_localhost(self) -> None:
        with patch(
            "web_server._dashboard_credentials",
            return_value=("test-user", "test-password"),
        ):
            app = create_app()

        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/login",
                data={"username": "test-user", "password": "test-password"},
                allow_redirects=False,
            )
            set_cookie = response.headers.get("Set-Cookie", "")
            api_response = await client.get("/api/matches")

        self.assertEqual(response.status, 303)
        self.assertIn(SESSION_COOKIE_NAME, set_cookie)
        self.assertNotIn("Secure=", set_cookie)
        self.assertEqual(api_response.status, 200)

    async def test_oryx_dashboard_returns_its_html_file(self) -> None:
        response = await oryx_dashboard(SimpleNamespace())

        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "text/html")
        self.assertEqual(response._path.name, "oryx_dashboard.html")

        body = (await asyncio.to_thread(response._path.read_text, encoding="utf-8"))
        self.assertNotIn('href="#settings"', body)
        self.assertNotIn("Masquer tous les blocs", body)
        self.assertNotIn("setting-refresh-interval", body)
        self.assertIn("visibilitychange", body)
        sections = (
            '<section class="grid" id="metrics-section"',
            '<section class="section" id="matches"',
            '<section class="section split"',
            '<section class="section" id="systems-section"',
        )
        positions = [body.index(section) for section in sections]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('id="metric-winrate"', body)
        self.assertIn('id="metric-roi"', body)
        self.assertIn('"/api/stats"', body)
        self.assertIn("async function refreshMatches()", body)
        self.assertIn("window.setInterval(refreshMatches, 15000)", body)
        self.assertIn('"current_time_sec", "timeSec"', body)
        self.assertIn("EN DIRECT", body)
        self.assertIn("Coup d'envoi", body)
        self.assertIn("Contexte examiné avant l'abstention", body)
        self.assertIn('"updated_at"', body)
        self.assertIn("item.context_lines", body)
        self.assertIn("item.ai_diagnostics", body)
        self.assertIn("web_research", body)

    async def test_authenticated_root_serves_oryx_dashboard(self) -> None:
        with patch(
            "web_server._dashboard_credentials",
            return_value=("test-user", "test-password"),
        ):
            app = create_app()
        app[DASHBOARD_SESSIONS_APP_KEY]["test-session"] = time.time() + 60

        async with TestClient(TestServer(app)) as client:
            response = await client.get(
                "/",
                cookies={SESSION_COOKIE_NAME: "test-session"},
            )
            body = await response.text()

        self.assertEqual(response.status, 200)
        self.assertIn("<title>ORYX · Pronostics Multi-Sports</title>", body)
        self.assertIn("function teamLogo", body)
        self.assertIn('class="team-logo"', body)
        self.assertIn('class="prediction-card', body)
        self.assertIn('class="analysis-card"', body)
        self.assertIn("prediction-pick", body)
        self.assertIn("font-size: 21px", body)
        self.assertIn("Tickets du jour", body)
        self.assertIn("function linkedMatchRecord", body)
        self.assertIn("Abstention IA", body)
        self.assertIn("Cotes disponibles", body)
        self.assertIn("function formatMatchStart", body)
        self.assertIn("market.odds", body)

    async def test_analysis_database_query_does_not_block_event_loop(self) -> None:
        query_started = threading.Event()
        release_query = threading.Event()

        def slow_query(limit: int) -> list[dict[str, object]]:
            query_started.set()
            release_query.wait(timeout=5)
            return []

        with patch("web_server.get_ai_analyses_history", side_effect=slow_query):
            task = asyncio.create_task(
                api_analyses(SimpleNamespace(query={"limit": "10"}))
            )
            try:
                self.assertTrue(await asyncio.to_thread(query_started.wait, 5))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                release_query.set()

            response = await task

        self.assertEqual(response.status, 200)
