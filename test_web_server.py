import sqlite3
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import web_server
from web_server import SESSION_COOKIE_NAME, _dashboard_credentials, create_app


class DashboardAuthenticationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.credentials = patch.dict(
            os.environ,
            {"DASHBOARD_USERNAME": "test-user", "DASHBOARD_PASSWORD": "test-password"},
        )
        self.credentials.start()
        self.addCleanup(self.credentials.stop)
        self.client = TestClient(TestServer(create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_dashboard_redirects_to_professional_login_page(self):
        response = await self.client.get("/", allow_redirects=False)

        self.assertEqual(response.status, 303)
        self.assertEqual(response.headers["Location"], "/login")
        login_page = await self.client.get("/login")
        self.assertEqual(login_page.status, 200)
        self.assertIn("Espace privé", await login_page.text())

    def test_dashboard_and_login_support_mobile_and_password_visibility_toggle(self):
        self.assertNotIn("user-scalable=no", web_server.INDEX_HTML)
        self.assertIn("max-width: 1680px", web_server.INDEX_HTML)
        self.assertIn("@media (max-width: 480px)", web_server.INDEX_HTML)
        self.assertIn("overflow-y: auto", web_server.LOGIN_HTML)
        self.assertIn('id="togglePassword"', web_server.LOGIN_HTML)
        self.assertIn('aria-controls="password"', web_server.LOGIN_HTML)
        self.assertIn('passwordInput.type = isVisible ? "password" : "text";', web_server.LOGIN_HTML)

    def test_logo_renderer_accepts_numeric_and_hashed_assets(self):
        self.assertIn(
            "return /^[0-9]{1,12}$/.test(value) || /^[a-f0-9]{32}$/i.test(value);",
            web_server.INDEX_HTML,
        )

    def test_registered_team_logos_use_the_higher_resolution_asset(self):
        self.assertIn(
            "https://v3.traincdn.com/resized/size40/sfiles/logo_teams/${id}.png",
            web_server.INDEX_HTML,
        )
        self.assertNotIn("/resized/size24/sfiles/logo_teams/", web_server.INDEX_HTML)

    def test_live_match_cards_show_predictions_without_market_odds(self):
        self.assertIn("Rencontres suivies", web_server.INDEX_HTML)
        self.assertIn("item.approved === true", web_server.INDEX_HTML)
        self.assertIn("Sélection du bot", web_server.INDEX_HTML)
        self.assertIn("Aucun ticket envoyé", web_server.INDEX_HTML)
        self.assertIn("✅ TERMINÉ", web_server.INDEX_HTML)
        self.assertIn("match.final_score1", web_server.INDEX_HTML)
        self.assertIn("getAbstentionForMatch", web_server.INDEX_HTML)
        self.assertIn("ia_indisponible", web_server.INDEX_HTML)
        self.assertIn("live-match-context", web_server.INDEX_HTML)
        self.assertIn("contextLines.map(line =>", web_server.INDEX_HTML)
        self.assertIn('id="matchSearch"', web_server.INDEX_HTML)
        self.assertIn('id="matchSort"', web_server.INDEX_HTML)
        self.assertIn('id="aiAvailability"', web_server.INDEX_HTML)
        self.assertNotIn("markets.map(", web_server.INDEX_HTML)
        self.assertNotIn("live-market-odds", web_server.INDEX_HTML)

    def test_local_font_faces_are_used_on_both_pages(self):
        noto_flags_face = (
            "@font-face {\n"
            "            font-family: 'Noto Flags';\n"
            "            src: url('/assets/fonts/NotoFlags.woff2') format('woff2');\n"
            "            font-display: swap;"
        )
        roboto_face = (
            "@font-face {\n"
            "            font-family: 'Roboto';\n"
            "            src: url('/assets/fonts/RobotoVariable.woff2') format('woff2');\n"
            "            font-style: normal;\n"
            "            font-weight: 100 900;\n"
            "            font-display: swap;"
        )
        for html in (web_server.INDEX_HTML, web_server.LOGIN_HTML):
            self.assertIn(noto_flags_face, html)
            self.assertIn(roboto_face, html)
            self.assertIn(
                '<link rel="preload" href="/assets/fonts/RobotoVariable.woff2"',
                html,
            )
        self.assertIn(
            "font-family: 'Roboto', 'Noto Flags', -apple-system, sans-serif;",
            web_server.INDEX_HTML,
        )
        self.assertIn(
            'font-family: Roboto, "Noto Flags", "Segoe UI", Arial, sans-serif;',
            web_server.LOGIN_HTML,
        )

    async def test_local_fonts_are_available_without_login(self):
        for font_name in ("NotoFlags.woff2", "RobotoVariable.woff2"):
            with self.subTest(font_name=font_name):
                response = await self.client.get(f"/assets/fonts/{font_name}")

                self.assertEqual(response.status, 200)
                self.assertEqual(
                    response.headers["Cache-Control"],
                    "public, max-age=31536000, immutable",
                )
                self.assertEqual((await response.read())[:4], b"wOF2")

    async def test_unknown_font_asset_is_not_public(self):
        response = await self.client.get(
            "/assets/fonts/not-allowed.woff2",
            allow_redirects=False,
        )

        self.assertEqual(response.status, 303)
        self.assertEqual(response.headers["Location"], "/login")

    async def test_api_routes_require_login(self):
        for path in ("/api/stats", "/api/history", "/api/matches"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status, 401)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_successful_login_sets_secure_session_cookie(self):
        response = await self.client.post(
            "/login",
            data={"username": "test-user", "password": "test-password"},
            allow_redirects=False,
        )

        self.assertEqual(response.status, 303)
        session_cookie = response.cookies[SESSION_COOKIE_NAME]
        self.assertTrue(session_cookie["httponly"])
        self.assertTrue(session_cookie["secure"])
        self.assertEqual(session_cookie["samesite"], "Lax")

        dashboard = await self.client.get(
            "/",
            headers={"Cookie": f"{SESSION_COOKIE_NAME}={session_cookie.value}"},
        )
        self.assertEqual(dashboard.status, 200)
        self.assertEqual(dashboard.headers["Cache-Control"], "no-store")

        cookie_header = {"Cookie": f"{SESSION_COOKIE_NAME}={session_cookie.value}"}
        with (
            patch.object(web_server, "calculate_metrics", return_value={}),
            patch.object(web_server, "get_latest_prediction", return_value=None),
            patch.object(web_server, "get_predictions_history", return_value=[]),
            patch.object(
                web_server,
                "get_live_feed",
                return_value={"connected": True, "updated_at": "2026-11-17 18:00:00", "matches": []},
            ),
        ):
            stats = await self.client.get("/api/stats", headers=cookie_header)
            history = await self.client.get("/api/history", headers=cookie_header)
            matches = await self.client.get("/api/matches", headers=cookie_header)

        self.assertEqual(stats.headers["Cache-Control"], "no-store")
        self.assertEqual(history.headers["Cache-Control"], "no-store")
        self.assertEqual(matches.headers["Cache-Control"], "no-store")
        self.assertEqual(
            await matches.json(),
            {"connected": True, "updated_at": "2026-11-17 18:00:00", "matches": []},
        )

    async def test_invalid_login_shows_error_without_starting_session(self):
        response = await self.client.post(
            "/login",
            data={"username": "test-user", "password": "wrong-password"},
            allow_redirects=False,
        )

        self.assertEqual(response.status, 401)
        self.assertIn("Identifiant ou mot de passe incorrect", await response.text())

    async def test_logout_invalidates_session(self):
        login_response = await self.client.post(
            "/login",
            data={"username": "test-user", "password": "test-password"},
            allow_redirects=False,
        )
        session_cookie = login_response.cookies[SESSION_COOKIE_NAME]
        cookie_header = f"{SESSION_COOKIE_NAME}={session_cookie.value}"

        logout_response = await self.client.post(
            "/logout",
            headers={"Cookie": cookie_header},
            allow_redirects=False,
        )
        response = await self.client.get("/", allow_redirects=False)

        self.assertEqual(logout_response.status, 303)
        self.assertEqual(response.status, 303)
        self.assertEqual(response.headers["Location"], "/login")


class MissingDashboardCredentialsTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_credentials_fail_closed(self):
        with patch.dict(
            os.environ,
            {"DASHBOARD_USERNAME": "", "DASHBOARD_PASSWORD": ""},
        ):
            client = TestClient(TestServer(create_app()))
            await client.start_server()
            try:
                response = await client.get("/")
                self.assertEqual(response.status, 503)
            finally:
                await client.close()


class DashboardApiHealthTests(unittest.TestCase):
    def test_analysis_history_exposes_saved_abstention_motif(self):
        from collector import MatchHistoryRepository

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "dashboard.db"
            repository = MatchHistoryRepository(database)
            repository.record_ai_analysis(
                {"game_id": "motif-match", "status": "PRE-MATCH"},
                {
                    "approved": False,
                    "reason": "Aucun arbitre IA n'a répondu.",
                    "motif_abstention": "ia_indisponible",
                    "dashboard_context_lines": [
                        "• Compétition : Ligue des champions de l'UEFA",
                        "• Absences : Équipe : Joueur absent",
                    ],
                },
            )

            analyses = web_server._dashboard_data.get_ai_analyses_history(
                db_path=database
            )

            self.assertEqual(analyses[0]["motif_abstention"], "ia_indisponible")
            self.assertEqual(
                analyses[0]["context_lines"],
                [
                    "• Compétition : Ligue des champions de l'UEFA",
                    "• Absences : Équipe : Joueur absent",
                ],
            )
            repository.close()

    def test_only_ollama_is_reported_as_an_ai_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "dashboard.db"
            with patch.dict(os.environ, {}, clear=True):
                health = web_server._dashboard_data.get_api_health_status(database)

        ai_providers = [
            api for api in health["apis"] if api["id"] == "ollama"
        ]
        self.assertEqual(len(ai_providers), 1)
        self.assertIn(ai_providers[0]["status"], {"connected", "missing", "standby"})

    def test_espn_status_depends_on_api_access_not_current_match_count(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "dashboard.db"
            response = unittest.mock.Mock(status_code=200)
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("dashboard_data.curl_requests.get", return_value=response),
            ):
                health = web_server._dashboard_data.get_api_health_status(database)

        espn = next(api for api in health["apis"] if api["id"] == "espn")
        self.assertEqual(espn["status"], "connected")
        self.assertIn("API accessible", espn["detail"])

    def test_credentials_can_be_loaded_from_local_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / ".env"
            env_path.write_text(
                'DASHBOARD_USERNAME="local-user"\n'
                'DASHBOARD_PASSWORD="pass=word#with-symbols"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    _dashboard_credentials(env_path),
                    ("local-user", "pass=word#with-symbols"),
                )


class DashboardMarketIntegrityTests(unittest.TestCase):
    def test_legacy_unavailable_totals_are_excluded_from_dashboard_data(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "dashboard.db"
            with closing(sqlite3.connect(database)) as connection:
                connection.executescript(
                    """
                    CREATE TABLE sent_predictions (
                        id INTEGER PRIMARY KEY,
                        game_id TEXT NOT NULL,
                        phase TEXT,
                        market_key TEXT,
                        market_label TEXT,
                        odds REAL,
                        confidence_pct REAL,
                        prediction_status TEXT,
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        sent_at TEXT,
                        delivery_status TEXT
                    );
                    CREATE TABLE matches_history (
                        game_id TEXT NOT NULL,
                        match_number TEXT,
                        team1 TEXT,
                        team2 TEXT,
                        team1_logo_id TEXT,
                        team2_logo_id TEXT,
                        status TEXT,
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        updated_at TEXT
                    );
                    CREATE TABLE team_logo_registry (
                        team_name TEXT PRIMARY KEY,
                        logo_id TEXT NOT NULL,
                        locked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
                connection.executemany(
                    """
                    INSERT INTO sent_predictions (
                        id, game_id, phase, market_key, market_label, odds,
                        confidence_pct, prediction_status, final_score1,
                        final_score2, sent_at, delivery_status
                    ) VALUES (?, ?, 'LIVE', ?, ?, 1.665, 70.0, ?, NULL, NULL, ?, 'SENT')
                    """,
                    [
                        (
                            1,
                            "official",
                            "total:9:8.5",
                            "Total : Plus de 8.5 buts",
                            "PENDING",
                            "2026-11-17 17:00:00",
                        ),
                        (
                            2,
                            "legacy",
                            "total:11273:4",
                            "Total : Plus de 4.5 buts",
                            "WON",
                            "2026-11-17 18:00:00",
                        ),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO matches_history (
                        game_id, match_number, team1, team1_logo_id, team2,
                        team2_logo_id, status, updated_at
                    ) VALUES (?, ?, 'Paris Saint-Germain', '999999',
                              'Manchester City', '888888', 'LIVE', ?)
                    """,
                    [
                        ("official", "214", "2026-11-17 17:00:00"),
                        ("legacy", "214", "2026-11-17 18:00:00"),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO team_logo_registry (team_name, logo_id)
                    VALUES (?, ?)
                    """,
                    [
                        ("Paris Saint-Germain", "180439"),
                        ("Manchester City", "202183"),
                    ],
                )
                connection.commit()

            with patch.object(web_server, "DB_PATH", database):
                metrics = web_server.calculate_metrics()
                latest = web_server.get_latest_prediction()
                history = web_server.get_predictions_history()

        self.assertEqual(metrics["total"], 1)
        self.assertEqual(metrics["pending"], 1)
        self.assertIsNone(latest)
        self.assertEqual(
            [row["market_label"] for row in history],
            ["Total : Plus de 8.5 buts"],
        )
        self.assertEqual(history[0]["team1_logo_id"], "180439")
        self.assertEqual(history[0]["team2_logo_id"], "202183")
        self.assertEqual(history[0]["effective_status"], "LIVE")

    def test_featured_prediction_requires_a_fresh_pending_match(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "dashboard.db"
            with closing(sqlite3.connect(database)) as connection:
                connection.executescript(
                    """
                    CREATE TABLE sent_predictions (
                        id INTEGER PRIMARY KEY,
                        game_id TEXT NOT NULL,
                        phase TEXT,
                        market_key TEXT,
                        market_label TEXT,
                        odds REAL,
                        confidence_pct REAL,
                        prediction_status TEXT,
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        sent_at TEXT,
                        delivery_status TEXT
                    );
                    CREATE TABLE matches_history (
                        game_id TEXT NOT NULL,
                        match_number TEXT,
                        team1 TEXT,
                        team2 TEXT,
                        team1_logo_id TEXT,
                        team2_logo_id TEXT,
                        status TEXT,
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        updated_at TEXT
                    );
                    CREATE TABLE team_logo_registry (
                        team_name TEXT PRIMARY KEY,
                        logo_id TEXT NOT NULL,
                        locked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    INSERT INTO sent_predictions VALUES (
                        1, 'current', 'LIVE', 'total:9:4.5',
                        'Plus de 4.5 buts', 1.8, 70.0, 'PENDING',
                        NULL, NULL, CURRENT_TIMESTAMP, 'SENT'
                    );
                    INSERT INTO matches_history VALUES (
                        'current', '300', 'Liverpool', 'Arsenal',
                        '111111', '222222', 'LIVE', NULL, NULL, CURRENT_TIMESTAMP
                    );
                    INSERT INTO team_logo_registry (team_name, logo_id)
                    VALUES ('Liverpool', '111111'), ('Arsenal', '222222');
                    """
                )
                connection.commit()

            with patch.object(web_server, "DB_PATH", database):
                latest = web_server.get_latest_prediction()

        self.assertIsNotNone(latest)
        self.assertEqual(latest["game_id"], "current")
        self.assertEqual(latest["market_label"], "Plus de 4.5 buts")

    def test_live_feed_returns_recent_match_scores_and_real_market_odds(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "dashboard.db"
            with closing(sqlite3.connect(database)) as connection:
                connection.executescript(
                    """
                    CREATE TABLE matches_history (
                        game_id TEXT NOT NULL,
                        match_number TEXT,
                        team1 TEXT,
                        team2 TEXT,
                        team1_logo_id TEXT,
                        team2_logo_id TEXT,
                        status TEXT,
                        current_score1 INTEGER,
                        current_score2 INTEGER,
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        updated_at TEXT
                    );
                    CREATE TABLE regulation_markets_history (
                        game_id TEXT NOT NULL,
                        market_key TEXT NOT NULL,
                        group_id INTEGER NOT NULL,
                        event_type INTEGER NOT NULL,
                        threshold REAL,
                        label TEXT NOT NULL,
                        group_label TEXT NOT NULL,
                        outcome_label TEXT NOT NULL,
                        odds REAL NOT NULL,
                        status TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE team_logo_registry (
                        team_name TEXT PRIMARY KEY,
                        logo_id TEXT NOT NULL,
                        locked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    INSERT INTO matches_history VALUES (
                        'live-1', '123', 'Home', 'Away', '999999', '888888',
                        'LIVE', 4, 3, NULL, NULL, CURRENT_TIMESTAMP
                    );
                    INSERT INTO matches_history VALUES (
                        'stale-1', '124', 'Old Home', 'Old Away', NULL, NULL,
                        'LIVE', 2, 1, NULL, NULL, datetime('now', '-10 minutes')
                    );
                    INSERT INTO matches_history VALUES (
                        'prematch-1', '127', 'Future Home', 'Future Away',
                        NULL, NULL, 'PRE-MATCH', NULL, NULL, NULL, NULL,
                        CURRENT_TIMESTAMP
                    );
                    INSERT INTO matches_history VALUES (
                        'finished-1', '125', 'Finished Home', 'Finished Away',
                        NULL, NULL, 'FINISHED', 2, 1, 2, 1, CURRENT_TIMESTAMP
                    );
                    INSERT INTO matches_history VALUES (
                        'finished-old', '126', 'Old Finished Home', 'Old Finished Away',
                        NULL, NULL, 'FINISHED', 1, 0, 1, 0,
                        datetime('now', '-2 days')
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'live-1', 'total:9:2.5', 17, 9, 2.5,
                        'Plus de 2.5 buts', 'Total de buts', 'Plus', 1.65,
                        'LIVE', CURRENT_TIMESTAMP
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'live-1', 'total:9:4.5', 17, 9, 4.5,
                        'Plus de 4.5 buts', 'Total de buts', 'Plus', 1.95,
                        'LIVE', CURRENT_TIMESTAMP
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'live-1', 'team-total:1:11:2.5', 15, 11, 2.5,
                        'Total 1 Plus 2.5', 'Total de buts', 'Plus', 1.8,
                        'LIVE', CURRENT_TIMESTAMP
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'live-1', 'total:11273:4', 17, 11273, 4,
                        'Plus de 4.5 buts', 'Total de buts', 'Plus', 1.95,
                        'LIVE', CURRENT_TIMESTAMP
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'live-1', 'handicap:1:-1.5', 2, 11, -1.5,
                        'Handicap Home (-1.5)', 'Handicap', 'Home', 2.1,
                        'LIVE', CURRENT_TIMESTAMP
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'live-1', 'extra-pens:0', 1094, 0, NULL,
                        'Pénalités supplémentaires : Oui',
                        'Pénalités supplémentaires', 'Oui', 1.8,
                        'LIVE', CURRENT_TIMESTAMP
                    );
                    INSERT INTO team_logo_registry (team_name, logo_id)
                    VALUES ('Home', '123456'), ('Away', '234567');
                    """
                )
                connection.commit()

            feed = web_server._dashboard_data.get_live_feed(db_path=database)

        self.assertTrue(feed["connected"])
        self.assertEqual(len(feed["matches"]), 2)
        self.assertEqual(
            [match["status"] for match in feed["matches"]],
            ["LIVE", "PRE-MATCH"],
        )
        self.assertNotIn(
            "finished-1",
            [match["game_id"] for match in feed["matches"]],
        )
        match = feed["matches"][0]
        self.assertEqual(match["current_score1"], 4)
        self.assertEqual(match["current_score2"], 3)
        self.assertEqual(match["team1_logo_id"], "123456")
        self.assertEqual(match["team2_logo_id"], "234567")
        self.assertEqual(
            [
                (market["key"], market["label"], market["odds"])
                for market in match["markets"]
            ],
            [
                ("handicap:1:-1.5", "Handicap Home (-1.5)", 2.1),
                (
                    "team-total:1:11:2.5",
                    "Plus de 2.5 buts — Home",
                    1.8,
                ),
                ("total:9:4.5", "Plus de 4.5 buts", 1.95),
                ("extra-pens:0", "Pénalités supplémentaires : Oui", 1.8),
            ],
        )
        team_total = next(
            market
            for market in match["markets"]
            if market["key"] == "team-total:1:11:2.5"
        )
        self.assertEqual(team_total["group"], "Total équipe")


if __name__ == "__main__":
    unittest.main()
