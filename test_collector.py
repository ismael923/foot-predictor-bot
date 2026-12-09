import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import unused_port

from collector import (
    APICollector,
    DEFAULT_CHAMPIONSHIP_ID,
    DEFAULT_POLL_INTERVAL_SEC,
    FeedAccessError,
    FeedRequestError,
    MatchHistoryRepository,
    GAME_EVENTS_PATH,
    LEFT_MENU_PATH,
    LEGACY_LEFT_MENU_PATH,
    InvalidFeedResponseError,
    LocalFileCollector,
    TOP_GAMES_BY_STAT_PATH,
    _RetryableHTTPStatus,
    _feed_team_logo_id,
    _iter_game_events,
)


class FakeProcessor:
    def __init__(self):
        self.events = []

    def process_game_event(self, event) -> bool:
        self.events.append(event)
        return False


class MatchHistoryRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "penalty_history.db"
        self.repository = MatchHistoryRepository(self.database)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_model_ou_25_ticket_is_settled_from_the_final_score(self):
        match = {
            "game_id": "model-ou-25",
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
        }
        decision = {
            "market_key": "total:9:2.5",
            "label": "Total : Plus de 2.5 buts",
            "group_id": 17,
            "event_type": 9,
            "threshold": 2.5,
            "odds": 1.9,
            "confidence_pct": 65.0,
        }

        self.assertTrue(self.repository.reserve_sent_prediction(match, decision))
        self.repository.mark_prediction_sent("model-ou-25", "PRE-MATCH")
        self.assertEqual(
            self.repository.settle_sent_predictions(
                {
                    "game_id": "model-ou-25",
                    "status": "FINISHED",
                    "score1": 2,
                    "score2": 1,
                }
            ),
            1,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            status = connection.execute(
                "SELECT prediction_status FROM sent_predictions WHERE game_id = ?",
                ("model-ou-25",),
            ).fetchone()[0]

        self.assertEqual(status, "WON")

    def test_card_and_var_tickets_settle_from_verified_api_football_events(self):
        game_id = "cards-var-settlement"
        match = {
            "game_id": game_id,
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
        }
        decisions = (
            ("yellow-cards:match:over:2.5", "Cartons jaunes : Plus de 2.5", 9, 2.5),
            ("yellow-cards:team1:under:1.5", "Cartons jaunes Home : Moins de 1.5", 12, 1.5),
            ("var:yes", "VAR : Oui", 180, None),
            ("var:no", "VAR : Non", 181, None),
        )
        for market_key, label, event_type, threshold in decisions:
            decision = {
                "market_key": market_key,
                "label": label,
                "group_id": 901,
                "event_type": event_type,
                "threshold": threshold,
                "odds": 1.9,
                "confidence_pct": 65.0,
            }
            self.assertTrue(self.repository.reserve_sent_prediction(match, decision))
            self.repository.mark_prediction_sent(
                game_id, "PRE-MATCH", market_key
            )

        self.assertEqual(
            self.repository.settle_sent_predictions(
                {
                    "game_id": game_id,
                    "status": "FINISHED",
                    "score1": 1,
                    "score2": 0,
                    "external_context": {
                        "api_football": {
                            "yellow_cards_verified": True,
                            "yellow_cards": {"team1": 1, "team2": 2},
                            "var_verified": True,
                            "var_intervention": True,
                        }
                    },
                }
            ),
            4,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            statuses = connection.execute(
                """
                SELECT market_key, prediction_status
                FROM sent_predictions
                WHERE game_id = ?
                ORDER BY market_key
                """,
                (game_id,),
            ).fetchall()

        self.assertEqual(
            statuses,
            [
                ("var:no", "LOST"),
                ("var:yes", "WON"),
                ("yellow-cards:match:over:2.5", "WON"),
                ("yellow-cards:team1:under:1.5", "WON"),
            ],
        )

    def test_card_and_var_tickets_remain_pending_without_verified_results(self):
        game_id = "cards-var-unverified"
        match = {
            "game_id": game_id,
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
        }
        decision = {
            "market_key": "yellow-cards:match:over:2.5",
            "label": "Cartons jaunes : Plus de 2.5",
            "group_id": 901,
            "event_type": 9,
            "threshold": 2.5,
            "odds": 1.9,
            "confidence_pct": 65.0,
        }
        self.assertTrue(self.repository.reserve_sent_prediction(match, decision))
        self.repository.mark_prediction_sent(
            game_id, "PRE-MATCH", decision["market_key"]
        )

        self.assertEqual(
            self.repository.settle_sent_predictions(
                {
                    "game_id": game_id,
                    "status": "FINISHED",
                    "score1": 1,
                    "score2": 0,
                }
            ),
            0,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            status = connection.execute(
                "SELECT prediction_status FROM sent_predictions WHERE game_id = ?",
                (game_id,),
            ).fetchone()[0]
        self.assertEqual(status, "PENDING")

    def test_corner_and_foul_totals_settle_from_verified_fixture_statistics(self):
        statistics = {
            "corners": {"team1": 5, "team2": 6},
            "fouls": {"team1": 10, "team2": 15},
        }
        verified = {"corners": True, "fouls": True}
        cases = (
            ("corners:match:over:9.5", "WON"),
            ("corners:team1:over:5", "VOID"),
            ("corners:team2:under:5.5", "LOST"),
            ("fouls:match:over:24.5", "WON"),
            ("fouls:team2:under:14", "LOST"),
        )
        for market_key, expected in cases:
            result = MatchHistoryRepository._prediction_result(
                901,
                9,
                None,
                1,
                0,
                market_key=market_key,
                fixture_statistics=statistics,
                fixture_statistics_verified=verified,
            )
            self.assertEqual(result, expected, market_key)

        self.assertIsNone(
            MatchHistoryRepository._prediction_result(
                901,
                9,
                None,
                1,
                0,
                market_key="corners:match:over:9.5",
                fixture_statistics=statistics,
                fixture_statistics_verified={"corners": False, "fouls": True},
            )
        )

    def test_group_19_btts_uses_market_identity_not_sudden_death_codes(self):
        selections = (
            ("btts:180:Oui", 180, "Les deux équipes marquent : Oui", 1, 1),
            ("btts:181:Non", 181, "Les deux équipes marquent : Non", 1, 0),
        )
        for index, (market_key, event_type, label, score1, score2) in enumerate(
            selections
        ):
            game_id = f"group-19-btts-{index}"
            match = {
                "game_id": game_id,
                "team1": "Home",
                "team2": "Away",
                "status": "PRE-MATCH",
            }
            decision = {
                "market_key": market_key,
                "label": label,
                "group_id": 19,
                "event_type": event_type,
                "odds": 1.8,
                "confidence_pct": 65.0,
            }
            self.assertTrue(self.repository.reserve_sent_prediction(match, decision))
            self.repository.mark_prediction_sent(game_id, "PRE-MATCH", market_key)
            self.repository.settle_sent_predictions(
                {
                    "game_id": game_id,
                    "status": "FINISHED",
                    "score1": score1,
                    "score2": score2,
                }
            )

        with closing(sqlite3.connect(self.database)) as connection:
            statuses = connection.execute(
                """
                SELECT market_key, prediction_status
                FROM sent_predictions
                WHERE game_id LIKE 'group-19-btts-%'
                ORDER BY game_id
                """
            ).fetchall()
        self.assertEqual(
            statuses,
            [("btts:180:Oui", "WON"), ("btts:181:Non", "WON")],
        )
        self.assertEqual(
            MatchHistoryRepository._prediction_result(
                19,
                180,
                None,
                1,
                1,
                market_key="btts:180:Non",
            ),
            "VOID",
        )

    def test_existing_match_phase_ticket_allows_second_distinct_market(self):
        database = self.database.parent / "legacy_predictions.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(
                """
                CREATE TABLE sent_predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'LIVE',
                    market_key TEXT NOT NULL,
                    market_label TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    event_type INTEGER NOT NULL,
                    threshold REAL,
                    odds REAL NOT NULL,
                    confidence_pct REAL NOT NULL,
                    delivery_status TEXT NOT NULL DEFAULT 'SENDING',
                    prediction_status TEXT NOT NULL DEFAULT 'PENDING',
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    settled_at TEXT,
                    UNIQUE(game_id, phase)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO sent_predictions (
                    game_id, phase, market_key, market_label, group_id,
                    event_type, odds, confidence_pct, delivery_status
                ) VALUES (
                    'two-markets', 'PRE-MATCH', 'winner:1', 'Victoire domicile',
                    1, 1, 1.8, 60, 'SENT'
                )
                """
            )
            connection.commit()

        repository = MatchHistoryRepository(database)
        match = {
            "game_id": "two-markets",
            "status": "PRE-MATCH",
        }
        self.assertTrue(
            repository.reserve_sent_prediction(
                match,
                {
                    "market_key": "total:9:2.5",
                    "label": "Plus de 2.5 buts",
                    "group_id": 17,
                    "event_type": 9,
                    "threshold": 2.5,
                    "odds": 1.9,
                    "confidence_pct": 65,
                },
            )
        )
        self.assertEqual(
            len(repository.get_reserved_predictions("two-markets", "PRE-MATCH")),
            2,
        )
        repository.close()

    def _record(self, match):
        self.repository.record_match(
            match,
            fav_team="Home",
            fav_odds=1.7,
            center_total_line=8.5,
            over_odds=1.6,
            under_odds=2.1,
        )

    def test_upserts_match_and_saves_finished_score_and_markets(self):
        with patch("collector.datetime") as mocked_datetime:
            mocked_datetime.now.return_value.hour = 7
            self._record(
                {
                    "game_id": 42,
                    "match_number": "55",
                    "team1": "Home",
                    "team2": "Away",
                    "status": "LIVE",
                    "score1": 4,
                    "score2": 4,
                }
            )
            mocked_datetime.now.return_value.hour = 13
            self._record(
                {
                    "game_id": 42,
                    "match_number": "55",
                    "team1": "Home",
                    "team2": "Away",
                    "status": "FINISHED",
                    "score1": 6,
                    "score2": 5,
                }
            )

        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """
                SELECT game_id, hour_of_day, status, final_score1, final_score2,
                       current_score1, current_score2,
                       total_goals, went_to_sudden_death, fav_team, fav_odds,
                       center_total_line, over_odds, under_odds
                FROM matches_history
                """
            ).fetchall()

        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0],
            ("42", 7, "FINISHED", 6, 5, 6, 5, 11, 1, "Home", 1.7, 8.5, 1.6, 2.1),
        )

    def test_live_scores_are_saved_separately_from_final_scores(self):
        self._record(
            {
                "game_id": 421,
                "team1": "Home",
                "team2": "Away",
                "status": "LIVE",
                "score1": 4,
                "score2": 3,
            }
        )

        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                """
                SELECT current_score1, current_score2, final_score1,
                       final_score2
                FROM matches_history
                WHERE game_id = '421'
                """
            ).fetchone()

        self.assertEqual(row, (4, 3, None, None))

    def test_record_match_preserves_espn_logos_and_kickoff_on_update(self):
        kickoff = "2026-12-02T18:45:00Z"
        self._record(
            {
                "game_id": "espn_4_123",
                "team1": "Home",
                "team2": "Away",
                "team1_logo_url": "https://example.test/home.png",
                "team2_logo_url": "https://example.test/away.png",
                "startTs": kickoff,
                "status": "PRE-MATCH",
                "score1": 0,
                "score2": 0,
            }
        )
        self._record(
            {
                "game_id": "espn_4_123",
                "team1": "Home",
                "team2": "Away",
                "status": "LIVE",
                "score1": 1,
                "score2": 0,
            }
        )

        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                """
                SELECT team1_logo_url, team2_logo_url, start_ts
                FROM matches_history
                WHERE game_id = 'espn_4_123'
                """
            ).fetchone()

        expected_start_ts = int(datetime.fromisoformat(kickoff.replace("Z", "+00:00")).timestamp())
        self.assertEqual(
            row,
            (
                "https://example.test/home.png",
                "https://example.test/away.png",
                expected_start_ts,
            ),
        )

    def test_find_duplicate_source_match_matches_other_source_and_reversed_teams(self):
        start_ts = 1796194800
        self._record(
            {
                "game_id": "xbet-1",
                "sport_id": 4,
                "sport_name": "Basketball",
                "_source": "1xbet",
                "team1": "Home",
                "team2": "Away",
                "startTs": start_ts,
                "status": "PRE-MATCH",
            }
        )

        duplicate = self.repository.find_duplicate_source_match(
            {
                "game_id": "espn_4_123",
                "sport_id": 4,
                "_source": "espn",
                "team1": "Away",
                "team2": "Home",
                "startTs": start_ts,
                "status": "PRE-MATCH",
            }
        )

        self.assertEqual(duplicate, ("xbet-1", "1xbet"))

    def test_get_unsettled_matches_returns_only_non_finished_matches(self):
        self._record(
            {
                "game_id": 422,
                "team1": "Live Home",
                "team2": "Live Away",
                "status": "LIVE",
                "score1": 1,
                "score2": 0,
            }
        )
        self._record(
            {
                "game_id": 423,
                "team1": "Finished Home",
                "team2": "Finished Away",
                "status": "FINISHED",
                "score1": 2,
                "score2": 1,
            }
        )

        matches = self.repository.get_unsettled_matches()

        self.assertEqual([match["game_id"] for match in matches], ["422"])
        self.assertEqual(matches[0]["team1"], "Live Home")

    def test_lists_finished_matches_with_pending_card_or_var_predictions(self):
        game_id = "finished-card-pending"
        prematch = {
            "game_id": game_id,
            "team1": "Finished Home",
            "team2": "Finished Away",
            "status": "PRE-MATCH",
        }
        decision = {
            "market_key": "yellow-cards:match:over:3.5",
            "label": "Cartons jaunes : Plus de 3.5",
            "group_id": 901,
            "event_type": 9,
            "threshold": 3.5,
            "odds": 1.9,
            "confidence_pct": 65.0,
        }
        self.assertTrue(self.repository.reserve_sent_prediction(prematch, decision))
        self.repository.mark_prediction_sent(
            game_id, "PRE-MATCH", decision["market_key"]
        )
        corner_decision = {
            **decision,
            "market_key": "corners:match:over:9.5",
            "label": "Corners : Plus de 9.5",
            "group_id": 901,
            "event_type": 9,
            "threshold": 9.5,
        }
        self.assertTrue(
            self.repository.reserve_sent_prediction(prematch, corner_decision)
        )
        self.repository.mark_prediction_sent(
            game_id, "PRE-MATCH", corner_decision["market_key"]
        )
        self._record(
            {
                **prematch,
                "status": "FINISHED",
                "score1": 2,
                "score2": 1,
            }
        )

        pending = self.repository.get_pending_card_var_matches()

        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["game_id"], game_id)
        self.assertEqual((pending[0]["score1"], pending[0]["score2"]), (2, 1))

    def test_reconciles_reversed_livescore_teams_and_preserves_known_final_score(self):
        self._record(
            {
                "game_id": 424,
                "team1": "Home",
                "team2": "Away",
                "status": "LIVE",
                "score1": 0,
                "score2": 0,
            }
        )
        event = {
            "event_id": "livescore-424",
            "competition": "Test League",
            "team1": "Away",
            "team2": "Home",
            "status": "FINISHED",
            "score1": 2,
            "score2": 1,
            "half_time_score1": 1,
            "half_time_score2": 0,
        }

        result = self.repository.record_livescore_event(event)
        conflicting_update = self.repository.record_livescore_event(
            {**event, "score1": 3}
        )

        self.assertEqual(result["game_id"], "424")
        self.assertEqual(result["status"], "RECONCILED")
        self.assertEqual((result["score1"], result["score2"]), (1, 2))
        self.assertEqual(conflicting_update["status"], "CONFLICT")
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                """
                SELECT status, current_score1, current_score2, half_time_score1,
                       half_time_score2, final_score1, final_score2, total_goals
                FROM matches_history
                WHERE game_id = '424'
                """
            ).fetchone()

        self.assertEqual(row, ("FINISHED", 1, 2, 0, 1, 1, 2, 3))

    def test_reconciles_cached_finished_livescore_events_and_settles_pending_ticket(self):
        start_ts = 1795960800
        match = {
            "game_id": "stale-sassuolo",
            "team1": "Sassuolo Calcio",
            "team2": "SSC Naples",
            "start_ts": start_ts,
            "status": "PRE-MATCH",
        }
        self._record(match)
        self.assertTrue(
            self.repository.reserve_sent_prediction(
                match,
                {
                    "market_key": "total:10:3.5",
                    "label": "Moins de 3.5 buts",
                    "group_id": 17,
                    "event_type": 10,
                    "threshold": 3.5,
                    "odds": 1.8,
                    "confidence_pct": 70.0,
                },
            )
        )
        self.repository.mark_prediction_sent("stale-sassuolo", "PRE-MATCH")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                """
                INSERT INTO livescore_events (
                    event_id, game_id, competition, team1, team2, start_ts,
                    status, score1, score2, half_time_score1,
                    half_time_score2, reconciliation_status
                ) VALUES (
                    'cached-sassuolo', NULL, 'Serie A', 'Sassuolo',
                    'Napoli', ?, 'FINISHED', 0, 0, 0, 0, 'UNMATCHED'
                )
                """,
                (start_ts,),
            )

        result = self.repository.reconcile_pending_predictions()

        self.assertEqual(result["tickets"], 1)
        with closing(sqlite3.connect(self.database)) as connection:
            ticket = connection.execute(
                """
                SELECT prediction_status, final_score1, final_score2
                FROM sent_predictions
                WHERE game_id = 'stale-sassuolo'
                """
            ).fetchone()
            match_status = connection.execute(
                """
                SELECT status, final_score1, final_score2
                FROM matches_history
                WHERE game_id = 'stale-sassuolo'
                """
            ).fetchone()

        self.assertEqual(ticket, ("WON", 0, 0))
        self.assertEqual(match_status, ("FINISHED", 0, 0))

    def test_livescore_does_not_link_same_teams_to_a_different_kickoff(self):
        self._record(
            {
                "game_id": "future-sassuolo",
                "team1": "Sassuolo Calcio",
                "team2": "SSC Naples",
                "start_ts": 1795960800 + 2 * 24 * 60 * 60,
                "status": "PRE-MATCH",
            }
        )

        result = self.repository.record_livescore_event(
            {
                "event_id": "old-sassuolo",
                "team1": "Sassuolo",
                "team2": "Napoli",
                "start_ts": 1795960800,
                "status": "FINISHED",
                "score1": 0,
                "score2": 0,
            }
        )

        self.assertEqual(result["status"], "UNMATCHED")
        self.assertIsNone(result["game_id"])

    def test_initialization_migrates_legacy_livescore_game_id_column(self):
        database = Path(self.temp_dir.name) / "legacy_livescore.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(
                """
                CREATE TABLE livescore_events (
                    event_id TEXT PRIMARY KEY,
                    linked_game_id TEXT,
                    competition TEXT,
                    team1 TEXT NOT NULL,
                    team2 TEXT NOT NULL,
                    start_ts INTEGER,
                    status TEXT NOT NULL,
                    score1 INTEGER,
                    score2 INTEGER,
                    half_time_score1 INTEGER,
                    half_time_score2 INTEGER,
                    reconciliation_status TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                """
                INSERT INTO livescore_events (
                    event_id, linked_game_id, competition, team1, team2,
                    status, reconciliation_status
                )
                VALUES ('legacy-event', '424', 'Test League', 'Home', 'Away',
                        'LIVE', 'LINKED')
                """
            )
            connection.commit()

        repository = MatchHistoryRepository(database)
        try:
            repository.record_match(
                {
                    "game_id": 424,
                    "team1": "Home",
                    "team2": "Away",
                    "status": "LIVE",
                    "score1": 0,
                    "score2": 0,
                },
                fav_team="Home",
                fav_odds=1.7,
                center_total_line=8.5,
                over_odds=1.6,
                under_odds=2.1,
            )
            result = repository.record_livescore_event(
                {
                    "event_id": "legacy-event",
                    "competition": "Test League",
                    "team1": "Home",
                    "team2": "Away",
                    "status": "LIVE",
                    "score1": 1,
                    "score2": 0,
                }
            )
        finally:
            repository.close()

        self.assertEqual(result["status"], "LINKED")
        self.assertEqual(result["game_id"], "424")
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute(
                """
                SELECT game_id, linked_game_id
                FROM livescore_events
                WHERE event_id = 'legacy-event'
                """
            ).fetchone()
        self.assertEqual(row, ("424", "424"))

    def test_livescore_event_is_not_applied_when_match_mapping_is_ambiguous(self):
        for game_id in (425, 426):
            self._record(
                {
                    "game_id": game_id,
                    "team1": "Same Home",
                    "team2": "Same Away",
                    "status": "LIVE",
                    "score1": 0,
                    "score2": 0,
                }
            )

        result = self.repository.record_livescore_event(
            {
                "event_id": "ambiguous-match",
                "team1": "Same Home",
                "team2": "Same Away",
                "status": "FINISHED",
                "score1": 2,
                "score2": 0,
            }
        )

        self.assertEqual(result["status"], "AMBIGUOUS")
        self.assertIsNone(result["game_id"])
        self.assertEqual(
            [match["game_id"] for match in self.repository.get_unsettled_matches()],
            ["426", "425"],
        )

    def test_initialization_migrates_current_scores_into_existing_history(self):
        database = self.database.parent / "legacy.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(
                """
                CREATE TABLE matches_history (
                    game_id TEXT UNIQUE NOT NULL,
                    match_number TEXT,
                    team1 TEXT,
                    team2 TEXT,
                    hour_of_day INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    total_goals INTEGER,
                    went_to_sudden_death INTEGER,
                    fav_team TEXT,
                    fav_odds REAL,
                    center_total_line REAL,
                    over_odds REAL,
                    under_odds REAL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.commit()

        repository = MatchHistoryRepository(database)
        repository.close()
        with closing(sqlite3.connect(database)) as connection:
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(matches_history)")
            }

        self.assertIn("current_score1", columns)
        self.assertIn("current_score2", columns)
        self.assertIn("team1_logo_url", columns)
        self.assertIn("team2_logo_url", columns)
        self.assertIn("start_ts", columns)

    def test_team_logo_ids_are_locked_per_team_and_match(self):
        self._record(
            {
                "game_id": 43,
                "team1": "Home",
                "team2": "Away",
                "team1_logo_id": "251219",
                "team2_logo_id": "735b6400518583439ab031fa4498019b",
                "status": "LIVE",
            }
        )
        self._record(
            {
                "game_id": 43,
                "team1": "Home",
                "team2": "Away",
                "team1_logo_id": "999999",
                "team2_logo_id": "888888",
                "status": "LIVE",
            }
        )
        self._record(
            {
                "game_id": 44,
                "team1": "Home",
                "team2": "Away",
                "team1_logo_id": "999999",
                "team2_logo_id": "888888",
                "status": "LIVE",
            }
        )

        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """
                SELECT game_id, team1_logo_id, team2_logo_id
                FROM matches_history
                WHERE game_id IN ('43', '44')
                ORDER BY game_id
                """
            ).fetchall()
            locked_logos = connection.execute(
                "SELECT team_name, logo_id FROM team_logo_registry ORDER BY team_name"
            ).fetchall()

        self.assertEqual(
            rows,
            [
                ("43", "251219", "735b6400518583439ab031fa4498019b"),
                ("44", "251219", "735b6400518583439ab031fa4498019b"),
            ],
        )
        self.assertEqual(
            locked_logos,
            [
                ("Away", "735b6400518583439ab031fa4498019b"),
                ("Home", "251219"),
            ],
        )

    def test_existing_match_history_seeds_logo_locks(self):
        self._record(
            {
                "game_id": 45,
                "team1": "Home",
                "team2": "Away",
                "team1_logo_id": "251219",
                "team2_logo_id": "735b6400518583439ab031fa4498019b",
                "status": "LIVE",
            }
        )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DELETE FROM team_logo_registry")

        with MatchHistoryRepository(self.database) as repository:
            repository.record_match(
                {
                    "game_id": 46,
                    "team1": "Home",
                    "team2": "Away",
                    "team1_logo_id": "999999",
                    "team2_logo_id": "888888",
                    "status": "LIVE",
                },
                fav_team="Home",
                fav_odds=1.7,
                center_total_line=8.5,
                over_odds=1.6,
                under_odds=2.1,
            )

        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                """
                SELECT team1_logo_id, team2_logo_id
                FROM matches_history
                WHERE game_id = '46'
                """
            ).fetchone()

        self.assertEqual(row, ("251219", "735b6400518583439ab031fa4498019b"))

    def test_migrates_existing_match_history_to_store_team_logo_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy_database = Path(directory) / "legacy.db"
            with closing(sqlite3.connect(legacy_database)) as connection:
                connection.execute(
                    """
                    CREATE TABLE matches_history (
                        game_id TEXT UNIQUE NOT NULL,
                        match_number TEXT,
                        team1 TEXT,
                        team2 TEXT,
                        hour_of_day INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        total_goals INTEGER,
                        went_to_sudden_death INTEGER,
                        fav_team TEXT,
                        fav_odds REAL,
                        center_total_line REAL,
                        over_odds REAL,
                        under_odds REAL,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )

            MatchHistoryRepository(legacy_database)

            with closing(sqlite3.connect(legacy_database)) as connection:
                columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(matches_history)")
                }

        self.assertIn("team1_logo_id", columns)
        self.assertIn("team2_logo_id", columns)

    def test_extracts_logo_id_from_team_image_path_only(self):
        team = {"opps": [{"image": "/sfiles/logo_teams/180439.png"}]}
        self.assertEqual(_feed_team_logo_id({"opponent1": team}, 1), "180439")
        hashed_team = {
            "opps": [
                {
                    "id": 180069,
                    "image": (
                        "/sfiles/logo_teams/"
                        "735b6400518583439ab031fa4498019b.png"
                    ),
                }
            ]
        }
        self.assertEqual(
            _feed_team_logo_id({"opponent2": hashed_team}, 2),
            "735b6400518583439ab031fa4498019b",
        )
        self.assertIsNone(
            _feed_team_logo_id(
                {"opponent1": {"opps": [{"image": "https://example.test/180439.png"}]}},
                1,
            )
        )

    def test_saves_regulation_market_quotes_and_preserves_prematch_odds(self):
        opening_quotes = [
            {
                "key": "winner:1",
                "group_id": 1,
                "event_type": 1,
                "label": "Home",
                "odds": 1.8,
            },
            {
                "key": "double-chance:4",
                "group_id": 8,
                "event_type": 4,
                "label": "1X",
                "odds": 1.2,
            },
            {
                "key": "total:9:7.5",
                "group_id": 17,
                "event_type": 9,
                "threshold": 7.5,
                "label": "Plus de 7.5 buts",
                "is_center": True,
                "odds": 1.9,
            },
            {
                "key": "group-19:1",
                "group_id": 19,
                "event_type": 1,
                "label": "Oui",
                "group_label": "Les deux équipes marquent",
                "outcome_label": "Oui",
                "odds": 1.7,
            },
            {
                "key": "extra-penalties:Oui",
                "group_id": 77,
                "event_type": 1,
                "label": "Oui",
                "group_label": "Pénalités supplémentaires",
                "outcome_label": "Oui",
                "is_extra_penalties": True,
                "odds": 2.0,
            },
        ]
        match = {
            "game_id": 55,
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
            "score1": 0,
            "score2": 0,
        }
        self.repository.record_match(
            match,
            fav_team="Home",
            fav_odds=1.8,
            center_total_line=7.5,
            over_odds=1.9,
            under_odds=1.9,
            regulation_markets=opening_quotes,
            cycle_regime="CYCLE COURT",
        )
        self.repository.record_match(
            {**match, "status": "LIVE", "score1": 2, "score2": 1},
            fav_team="Home",
            fav_odds=1.6,
            center_total_line=7.5,
            over_odds=1.7,
            under_odds=2.1,
            regulation_markets=[
                {**opening_quotes[2], "odds": 1.7}
            ],
            cycle_regime="CYCLE PROLONGATIONS",
        )
        self.repository.record_match(
            {**match, "status": "FINISHED", "score1": 4, "score2": 3},
            fav_team="Home",
            fav_odds=1.6,
            center_total_line=7.5,
            over_odds=1.7,
            under_odds=2.1,
        )

        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """
                SELECT market_key, odds, prematch_odds, status, cycle_regime,
                       is_center
                FROM regulation_markets_history
                WHERE game_id = '55'
                ORDER BY market_key
                """
            ).fetchall()

        self.assertEqual(len(rows), len(opening_quotes))
        market_rows = {row[0]: row[1:] for row in rows}
        self.assertEqual(
            market_rows["total:9:7.5"],
            (1.7, 1.9, "FINISHED", "CYCLE COURT", 1),
        )
        self.assertEqual(
            market_rows["double-chance:4"],
            (1.2, 1.2, "FINISHED", "CYCLE COURT", 0),
        )
        self.assertEqual(market_rows["total:9:7.5"][-1], 1)

    def test_records_and_settles_exact_score_odds_for_each_phase(self):
        prematch = {
            "game_id": 56,
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
        }
        predictions = (
            SimpleNamespace(score=(4, 3), odds=9.2, probability_pct=10.9),
            SimpleNamespace(score=(5, 4), odds=12.0, probability_pct=8.3),
        )
        self.assertEqual(
            self.repository.record_exact_score_predictions(
                prematch, predictions
            ),
            2,
        )
        self.repository.record_exact_score_predictions(
            prematch,
            (
                SimpleNamespace(
                    score=(4, 3), odds=8.5, probability_pct=11.8
                ),
                predictions[1],
            ),
        )
        self.repository.record_exact_score_predictions(
            {**prematch, "status": "LIVE"},
            (
                SimpleNamespace(
                    score=(4, 3), odds=7.0, probability_pct=14.3
                ),
            ),
        )
        self._record(
            {
                **prematch,
                "status": "FINISHED",
                "score1": 4,
                "score2": 3,
            }
        )

        self.assertEqual(
            self.repository.settle_exact_score_predictions(
                {
                    "game_id": 56,
                    "status": "FINISHED",
                    "score1": 4,
                    "score2": 3,
                }
            ),
            3,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """
                SELECT phase, predicted_score1, predicted_score2, odds,
                       prediction_status, final_score1, final_score2,
                       ai_displayed
                FROM exact_score_predictions
                WHERE game_id = '56'
                ORDER BY phase, predicted_score1, predicted_score2
                """
            ).fetchall()

        self.assertEqual(
            rows,
            [
                ("LIVE", 4, 3, 7.0, "WON", 4, 3, 1),
                ("PRE-MATCH", 4, 3, 9.2, "WON", 4, 3, 1),
                ("PRE-MATCH", 5, 4, 12.0, "LOST", 4, 3, 1),
            ],
        )

    def test_cycle_statistics_classify_recent_outcomes_and_current_hour(self):
        with patch("collector.datetime") as mocked_datetime:
            mocked_datetime.now.return_value.hour = 10
            for game_id, score in enumerate(
                ((3, 2), (4, 3), (3, 3), (5, 5)), 1
            ):
                self._record(
                    {
                        "game_id": game_id,
                        "team1": "Home",
                        "team2": "Away",
                        "status": "FINISHED",
                        "score1": score[0],
                        "score2": score[1],
                    }
                )

        stats = self.repository.get_cycle_statistics(hour_of_day=10)

        self.assertEqual(stats["regime"], "CYCLE PROLONGATIONS (Over / Mort Subite)")
        self.assertEqual(stats["recent_count"], 4)
        self.assertEqual(stats["recent_sudden_death_pct"], 25)
        self.assertEqual(stats["hour_match_count"], 4)
        self.assertEqual(stats["hour_sudden_death_pct"], 25)
        self.assertEqual(stats["recent_average_goals"], 7.0)

    def test_recent_statistics_use_only_finished_matches(self):
        self._record(
            {
                "game_id": 1,
                "team1": "Home",
                "team2": "Away",
                "status": "LIVE",
                "score1": 2,
                "score2": 1,
            }
        )

        self.assertEqual(self.repository.get_match_count(), 1)
        self.assertEqual(self.repository.get_recent_matches(), [])
        self.assertEqual(
            self.repository.get_cycle_statistics()["recent_count"], 0
        )

    def test_live_signal_snapshots_are_settled_and_count_only_sent_tickets(self):
        live_match = {
            "game_id": 88,
            "match_number": "12",
            "team1": "Home",
            "team2": "Away",
            "status": "LIVE",
            "score1": 3,
            "score2": 3,
        }
        snapshot_ids = {}
        for key, event_type in (("over", 9), ("under", 10)):
            snapshot_ids[key] = self.repository.record_live_signal_snapshot(
                live_match,
                trigger_time_sec=75,
                score1_at_trigger=3,
                score2_at_trigger=3,
                drop_pct=22.5,
                market_key=key,
                market_label=f"Total (7.5) {key}",
                odds_at_trigger=1.65,
                estimated_prob=0.7,
                group_id=17,
                event_type=event_type,
                threshold=7.5,
            )
        self.repository.update_live_signal_snapshot(
            snapshot_ids["under"], approved=True
        )

        self._record(
            {
                **live_match,
                "status": "FINISHED",
                "score1": 4,
                "score2": 3,
            }
        )

        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """
                SELECT market_key, approved, final_score1, final_score2, outcome
                FROM live_signal_snapshots
                WHERE game_id = '88'
                ORDER BY market_key
                """
            ).fetchall()
        stats = self.repository.get_live_signal_statistics()

        self.assertEqual(
            rows,
            [
                ("over", 0, 4, 3, "LOST"),
                ("under", 1, 4, 3, "WON"),
            ],
        )
        self.assertEqual(stats["detected"], 2)
        self.assertEqual(stats["sent"], 1)
        self.assertEqual(stats["win_rate_pct"], 100.0)

    def test_settles_existing_half_time_predictions_and_ai_reviews(self):
        prematch = {
            "game_id": "half-time-1",
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
        }
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                INSERT INTO half_time_score_predictions (
                    game_id, phase, predicted_score1, predicted_score2,
                    odds, probability_pct, hour_of_day, source
                )
                VALUES ('half-time-1', 'PRE-MATCH', 1, 0, 1.8, 60.0, 12, '1XBET')
                """
            )
            connection.commit()
        self.repository.record_ai_analysis(
            prematch,
            {
                "approved": True,
                "reason": "test",
                "decision": {"market_key": "winner:1"},
            },
        )
        self._record(
            {
                **prematch,
                "status": "FINISHED",
                "score1": 3,
                "score2": 1,
                "half_time_score": {"S1": 1, "S2": 0},
            }
        )
        self.assertEqual(
            self.repository.settle_half_time_exact_score_predictions(
                {
                    "game_id": "half-time-1",
                    "status": "FINISHED",
                    "half_time_score1": 1,
                    "half_time_score2": 0,
                }
            ),
            1,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            prediction_row = connection.execute(
                """
                SELECT prediction_status, final_score1, final_score2, source
                FROM half_time_score_predictions
                WHERE game_id = 'half-time-1'
                """
            ).fetchone()
            review_row = connection.execute(
                """
                SELECT approved, market_key
                FROM ai_analysis_history
                WHERE game_id = 'half-time-1'
                """
            ).fetchone()

        self.assertEqual(prediction_row, ("WON", 1, 0, "1XBET"))
        self.assertEqual(review_row, (1, "winner:1"))
        self.assertEqual(
            self.repository.reconcile_pending_predictions(),
            {
                "tickets": 0,
                "exact_scores": 0,
                "half_time_scores": 0,
                "ambiguous_deliveries": 0,
            },
        )

    def test_records_and_settles_groq_market_selections(self):
        prematch = {
            "game_id": "groq-feedback-1",
            "team1": "Home",
            "team2": "Away",
            "status": "PRE-MATCH",
        }
        self.repository.record_ai_analysis(
            prematch,
            {
                "ai_diagnostics": [
                    {
                        "provider": "Groq",
                        "status": "sélection",
                        "market_key": "winner:1",
                        "group_id": 1,
                        "event_type": 1,
                        "odds": 1.75,
                        "web_research": "Source officielle : https://example.test",
                    }
                ]
            },
        )

        with closing(sqlite3.connect(self.database)) as connection:
            pending = connection.execute(
                """
                SELECT market_key, group_id, event_type, odds, outcome
                FROM groq_prediction_feedback
                WHERE game_id = 'groq-feedback-1'
                """
            ).fetchone()
        self.assertEqual(
            pending,
            ("winner:1", 1, 1, 1.75, "PENDING"),
        )

        self.repository.settle_sent_predictions(
            {
                "game_id": "groq-feedback-1",
                "status": "FINISHED",
                "score1": 2,
                "score2": 0,
            }
        )
        with closing(sqlite3.connect(self.database)) as connection:
            settled = connection.execute(
                """
                SELECT outcome, final_score1, final_score2, settled_at
                FROM groq_prediction_feedback
                WHERE game_id = 'groq-feedback-1'
                """
            ).fetchone()

        self.assertEqual(settled[:3], ("WON", 2, 0))
        self.assertIsNotNone(settled[3])


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_collector_offloads_match_processing_from_event_loop(self):
        event = {"id": 101}
        processor = Mock()
        with tempfile.TemporaryDirectory() as temp_dir:
            event_path = Path(temp_dir) / "events.json"
            event_path.write_text("{}", encoding="utf-8")
            run_in_thread = asyncio.to_thread
            with (
                patch("collector._iter_game_events", return_value=[event]),
                patch("collector._is_fc24_penalty_event", return_value=True),
                patch(
                    "collector.asyncio.to_thread",
                    new=AsyncMock(wraps=run_in_thread),
                ) as to_thread,
            ):
                await LocalFileCollector(processor, event_path).run()

        processor.process_game_event.assert_called_once_with(event)
        to_thread.assert_awaited_once_with(processor.process_game_event, event)

    def test_api_defaults_to_five_second_polling(self):
        self.assertEqual(DEFAULT_POLL_INTERVAL_SEC, 5.0)
        self.assertEqual(DEFAULT_CHAMPIONSHIP_ID, 2627439)

    def test_uses_region_feed_parameters(self):
        collector = APICollector("https://api.example", FakeProcessor())

        self.assertEqual(collector._left_menu_params["gr"], "448")
        self.assertEqual(collector._left_menu_params["ref"], "161")
        self.assertEqual(
            collector._left_menu_params["selectedMs"],
            "1.85.2627439,2.85.2627439,10.85.2627439",
        )
        self.assertEqual(
            collector._game_events_params,
            {
                "cfView": "3",
                "countEvents": "250",
                "fcountry": "165",
                "gameId": "",
                "gr": "448",
                "grMode": "4",
                "lng": "fr",
                "marketType": "1",
                "ref": "161",
            },
        )
        self.assertEqual(
            collector._top_games_params,
            {
                "cfView": "3",
                "excludeSportIds": "66",
                "fcountry": "165",
                "gr": "448",
                "lng": "fr",
                "ref": "161",
            },
        )
        self.assertEqual(collector._headers["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(collector._headers["x-app-n"], "__BETTING_APP__")
        self.assertEqual(collector._headers["x-svc-source"], "__BETTING_APP__")

    def test_handles_missing_opponent_objects(self):
        collector = APICollector("https://api.example", FakeProcessor())
        response = Mock(
            status_code=200,
            text="{}",
        )
        response.json.return_value = [
            {
                "id": DEFAULT_CHAMPIONSHIP_ID,
                "games": [
                    {
                        "id": 101,
                        "opponent1": None,
                        "opponent2": {"fullName": "Arsenal"},
                        "video": {"enabled": True},
                        "scores": {"timer": None},
                    }
                ],
            }
        ]
        with patch.object(collector.session, "get", return_value=response):
            matches = collector._fetch_matches_list()

        self.assertEqual(matches[0]["team1"], "Équipe 1")
        self.assertEqual(matches[0]["team2"], "Arsenal")

    def test_extracts_single_and_wrapped_game_events(self):
        first = {"id": 1, "scores": {}}
        second = {"id": 2, "scores": {}}
        payload = {"data": {"gameEvents": [first, second]}}
        self.assertEqual(list(_iter_game_events(payload)), [first, second])

    def test_configures_standard_authentication_headers(self):
        with patch.dict(
            os.environ,
            {"API_BEARER_TOKEN": "bearer-value", "API_KEY": "key-value"},
        ):
            collector = APICollector("https://api.example/feed", FakeProcessor())

        self.assertEqual(
            collector._headers,
            {
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "x-app-n": "__BETTING_APP__",
                "x-svc-source": "__BETTING_APP__",
                "Authorization": "Bearer bearer-value",
                "X-API-Key": "key-value",
            },
        )

    async def test_honors_retry_after_for_rate_limited_response(self):
        for status in (429, 503):
            async def rate_limited(_request, response_status=status):
                return web.Response(
                    status=response_status, headers={"Retry-After": "4"}
                )

            app = web.Application()
            app.router.add_get("/feed", rate_limited)
            runner = web.AppRunner(app)
            await runner.setup()
            port = unused_port()
            site = web.TCPSite(runner, "127.0.0.1", port)
            await site.start()
            collector = APICollector(
                f"http://127.0.0.1:{port}/feed", FakeProcessor()
            )
            try:
                async with ClientSession() as session:
                    with self.assertRaises(_RetryableHTTPStatus) as raised:
                        await collector._fetch_json(session)
            finally:
                await runner.cleanup()

            self.assertEqual(raised.exception.status, status)
            self.assertEqual(raised.exception.retry_after, 4)

    async def test_ignores_no_content_and_not_modified_responses(self):
            async def no_content(_request):
                return web.Response(status=204)

            async def not_modified(_request):
                return web.Response(status=304)

            app = web.Application()
            app.router.add_get("/empty", no_content)
            app.router.add_get("/cached", not_modified)
            runner = web.AppRunner(app)
            await runner.setup()
            port = unused_port()
            site = web.TCPSite(runner, "127.0.0.1", port)
            await site.start()
            try:
                async with ClientSession() as session:
                    for path in ("empty", "cached"):
                        collector = APICollector(
                            f"http://127.0.0.1:{port}/{path}", FakeProcessor()
                        )
                        self.assertIsNone(await collector._fetch_json(session))
            finally:
                await runner.cleanup()

    async def test_fails_fast_when_feed_denies_access(self):
            async def forbidden(_request):
                return web.Response(status=403)

            app = web.Application()
            app.router.add_get("/feed", forbidden)
            runner = web.AppRunner(app)
            await runner.setup()
            port = unused_port()
            site = web.TCPSite(runner, "127.0.0.1", port)
            await site.start()
            collector = APICollector(
                f"http://127.0.0.1:{port}/feed", FakeProcessor()
            )
            try:
                async with ClientSession() as session:
                    with self.assertRaises(FeedAccessError) as raised:
                        await collector._fetch_json(session)
            finally:
                await runner.cleanup()

            self.assertIn("HTTP 403", str(raised.exception))

    async def test_fails_fast_when_feed_rejects_request_parameters(self):
            async def bad_request(_request):
                return web.Response(status=400)

            app = web.Application()
            app.router.add_get("/feed", bad_request)
            runner = web.AppRunner(app)
            await runner.setup()
            port = unused_port()
            site = web.TCPSite(runner, "127.0.0.1", port)
            await site.start()
            collector = APICollector(
                f"http://127.0.0.1:{port}/feed", FakeProcessor()
            )
            try:
                async with ClientSession() as session:
                    with self.assertRaises(FeedRequestError) as raised:
                        await collector._fetch_json(session)
            finally:
                await runner.cleanup()

            self.assertIn("HTTP 400", str(raised.exception))

    async def test_discovers_imminent_league_matches_and_attaches_metadata(self):
            processor = FakeProcessor()
            requested_game_ids = []
            requested_query_strings = []
            discovered_games = [
                {
                    "id": 101,
                    "dopInfo": "87",
                    "video": {"enabled": False},
                    "opponent1": {
                        "fullName": "Real Madrid",
                        "opps": [{"image": "/sfiles/logo_teams/251219.png"}],
                    },
                    "opponent2": {
                        "fullName": "Arsenal",
                        "opps": [{"image": "/sfiles/logo_teams/180449.png"}],
                    },
                    "scores": {"timer": {"timeRun": False, "timeSec": 120}},
                },
                {
                    "id": 102,
                    "dopInfo": "88",
                    "video": {"enabled": True},
                    "opponent1": {"name": "Milan"},
                    "opponent2": {"shortName": "Ajax"},
                    "scores": {"timer": {"timeRun": False, "timeSec": 600}},
                },
                {
                    "id": 103,
                    "dopInfo": "89",
                    "video": {"enabled": False},
                    "statusLineStr": "Fin du match",
                    "opponent1": {"fullName": "Team 3"},
                    "opponent2": {"fullName": "Team 4"},
                    "scores": {"timer": {"timeRun": False, "timeSec": 600}},
                },
            ]

            async def left_menu(_request):
                return web.json_response(
                    [
                        {
                            "sports": [
                                {
                                    "ligas": [
                                        {
                                            "id": DEFAULT_CHAMPIONSHIP_ID,
                                            "name": "FC24. Penalty",
                                            "games": discovered_games,
                                        },
                                        {
                                            "id": 999,
                                            "games": [
                                                {
                                                    "id": 104,
                                                    "scores": {
                                                        "timer": {
                                                            "timeRun": False,
                                                            "timeSec": 90,
                                                        }
                                                    },
                                                }
                                            ],
                                        },
                                    ]
                                }
                            ]
                        }
                    ]
                )

            async def game_events(request):
                game_id = request.query["gameId"]
                requested_game_ids.append(game_id)
                requested_query_strings.append(request.rel_url.query_string)
                return web.json_response(
                    {
                        "id": int(game_id),
                        "scores": {
                            "scoreOpp1": 0,
                            "scoreOpp2": 0,
                            "fullScore": "0-0",
                        },
                    }
                )

            app = web.Application()
            app.router.add_get(LEFT_MENU_PATH, left_menu)
            app.router.add_get(GAME_EVENTS_PATH, game_events)
            runner = web.AppRunner(app)
            await runner.setup()
            port = unused_port()
            site = web.TCPSite(runner, "127.0.0.1", port)
            await site.start()
            collector = APICollector(
                f"http://127.0.0.1:{port}/",
                processor,
                championship_id=DEFAULT_CHAMPIONSHIP_ID,
            )
            try:
                async with ClientSession() as session:
                    await collector._poll_league(session)
            finally:
                await runner.cleanup()

            self.assertEqual(requested_game_ids, ["101", "102", "103"])
            self.assertEqual(
                requested_query_strings,
                [
                    "cfView=3&countEvents=250&fcountry=165&gameId=101&gr=448&grMode=4&lng=fr&marketType=1&ref=161",
                    "cfView=3&countEvents=250&fcountry=165&gameId=102&gr=448&grMode=4&lng=fr&marketType=1&ref=161",
                    "cfView=3&countEvents=250&fcountry=165&gameId=103&gr=448&grMode=4&lng=fr&marketType=1&ref=161",
                ],
            )
            self.assertEqual(len(processor.events), 3)
            first_event, second_event, finished_event = processor.events
            self.assertEqual(first_event["match_number"], "87")
            self.assertEqual(first_event["team1"], "Real Madrid")
            self.assertEqual(first_event["team2"], "Arsenal")
            self.assertEqual(first_event["team1_logo_id"], "251219")
            self.assertEqual(first_event["team2_logo_id"], "180449")
            self.assertFalse(first_event["video_enabled"])
            self.assertEqual(second_event["team1"], "Milan")
            self.assertEqual(second_event["team2"], "Ajax")
            self.assertTrue(finished_event["is_finished"])
            self.assertEqual(finished_event["status"], "FINISHED")
            self.assertTrue(second_event["video_enabled"])

    def test_api_collector_rejects_non_fc24_championship(self):
        with self.assertRaisesRegex(ValueError, "2627439"):
            APICollector(
                "https://example.test/feed",
                FakeProcessor(),
                championship_id=123,
            )

    async def test_adds_metadata_without_mutating_read_only_payload(self):
        processor = FakeProcessor()
        collector = APICollector("https://api.example", processor)
        payload = MappingProxyType({"id": 101, "scores": {}})
        match = {
            "id": 101,
            "match_number": "87",
            "team1": "Real Madrid",
            "team2": "Arsenal",
            "video_enabled": False,
        }

        with patch.object(
            collector,
            "_fetch_json",
            new=AsyncMock(return_value=payload),
        ):
            await collector._fetch_and_process_match(match, None)

        self.assertEqual(
            processor.events[0],
            {
                "id": 101,
                "scores": {},
                "match_number": "87",
                "team1": "Real Madrid",
                "team2": "Arsenal",
                "video_enabled": False,
            },
        )
        self.assertEqual(dict(payload), {"id": 101, "scores": {}})

    async def test_replaces_placeholder_team_names_with_feed_metadata(self):
        processor = FakeProcessor()
        collector = APICollector("https://api.example", processor)
        payload = {
            "id": 101,
            "team1": "Équipe locale",
            "team2": "Équipe visiteuse",
            "scores": {},
        }
        match = {
            "id": 101,
            "team1": "Arsenal",
            "team2": "Barcelona",
        }

        with patch.object(
            collector,
            "_fetch_json",
            new=AsyncMock(return_value=payload),
        ):
            await collector._fetch_and_process_match(match, None)

        self.assertEqual(processor.events[0]["team1"], "Arsenal")
        self.assertEqual(processor.events[0]["team2"], "Barcelona")

    def test_legacy_poll_replaces_placeholder_team_names_with_feed_metadata(self):
        processor = FakeProcessor()
        collector = APICollector("https://api.example", processor)
        payload = {
            "id": 101,
            "team1": "Équipe locale",
            "team2": "Équipe visiteuse",
            "scores": {},
        }
        match = {"id": 101, "team1": "Arsenal", "team2": "Barcelona"}

        with patch.object(collector, "_request_with_fallback", return_value=payload):
            self.assertTrue(collector._fetch_and_process_match_legacy(match))

        self.assertEqual(processor.events[0]["team1"], "Arsenal")
        self.assertEqual(processor.events[0]["team2"], "Barcelona")

    async def test_continues_polling_after_match_event_request_is_rejected(self):
        collector = APICollector("https://api.example", FakeProcessor())
        payload = {
            "id": DEFAULT_CHAMPIONSHIP_ID,
            "games": [
                {"id": 101, "scores": {"timer": {"timeRun": True}}},
                {"id": 102, "scores": {"timer": {"timeRun": True}}},
            ],
        }
        with (
            patch.object(collector, "_fetch_json", new=AsyncMock(return_value=payload)),
            patch.object(
                collector,
                "_fetch_and_process_match",
                new=AsyncMock(
                    side_effect=[
                        FeedRequestError("HTTP 400"),
                        False,
                    ]
                ),
            ) as fetch_match,
        ):
            matches = await collector._poll_league(None)

        self.assertEqual([match["id"] for match in matches], [101, 102])
        self.assertEqual(fetch_match.await_count, 2)

    async def test_returns_empty_league_list_when_feed_is_invalid_json(self):
        collector = APICollector("https://api.example", FakeProcessor())
        with patch.object(
            collector,
            "_fetch_json",
            new=AsyncMock(side_effect=InvalidFeedResponseError("HTTP 200 invalid JSON")),
        ):
            matches = await collector._poll_league(None)

        self.assertEqual(matches, [])

    async def test_parses_public_virtual_menu_and_preserves_team_logos(self):
        collector = APICollector("https://api.example", FakeProcessor())
        payload = [
            {
                "sportId": 85,
                "ligas": [
                    {
                        "liga": {
                            "id": DEFAULT_CHAMPIONSHIP_ID,
                            "name": "FC24. Penalty",
                        },
                        "games": [
                            {
                                "id": 101,
                                "num": "52",
                                "opponent1": {
                                    "fullName": "Arsenal",
                                    "opps": [
                                        {
                                            "image": (
                                                "/sfiles/logo_teams/251219.png"
                                            )
                                        }
                                    ],
                                },
                                "opponent2": {
                                    "fullName": "Bayern Munich",
                                    "opps": [
                                        {
                                            "id": 180069,
                                            "image": (
                                                "/sfiles/logo_teams/"
                                                "735b6400518583439ab031fa4498019b.png"
                                            )
                                        }
                                    ],
                                },
                                "scores": {
                                    "timer": {"timeRun": True, "timeSec": 42}
                                },
                            }
                        ],
                    }
                ],
            }
        ]
        with (
            patch.object(
                collector,
                "_fetch_json",
                new=AsyncMock(return_value=payload),
            ) as fetch_json,
            patch.object(
                collector,
                "_fetch_and_process_match",
                new=AsyncMock(return_value=True),
            ),
        ):
            matches = await collector._poll_league(None)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["id"], 101)
        self.assertEqual(matches[0]["match_number"], "52")
        self.assertEqual(matches[0]["team1"], "Arsenal")
        self.assertEqual(matches[0]["team2"], "Bayern Munich")
        self.assertEqual(matches[0]["team1_logo_id"], "251219")
        self.assertEqual(
            matches[0]["team2_logo_id"],
            "735b6400518583439ab031fa4498019b",
        )
        self.assertEqual(
            fetch_json.await_args.args[1],
            f"https://api.example{LEFT_MENU_PATH}",
        )
        self.assertEqual(
            fetch_json.await_args.kwargs["params"],
            {
                "champIds": str(DEFAULT_CHAMPIONSHIP_ID),
                "fcountry": "165",
                "gr": "448",
                "lng": "fr",
                "ref": "161",
                "sportIds": "85",
            },
        )

    async def test_falls_back_to_legacy_left_menu_when_virtual_feed_fails(self):
        collector = APICollector("https://api.example", FakeProcessor())
        legacy_payload = {
            "id": DEFAULT_CHAMPIONSHIP_ID,
            "games": [
                {
                    "id": 101,
                    "opponent1": {"fullName": "Arsenal"},
                    "opponent2": {"fullName": "Bayern Munich"},
                    "scores": {"timer": {"timeRun": True}},
                }
            ],
        }
        with (
            patch.object(
                collector,
                "_fetch_json",
                new=AsyncMock(
                    side_effect=[
                        FeedAccessError("virtual menu unavailable"),
                        legacy_payload,
                    ]
                ),
            ) as fetch_json,
            patch.object(
                collector,
                "_fetch_and_process_match",
                new=AsyncMock(return_value=True),
            ),
        ):
            matches = await collector._poll_league(None)

        self.assertEqual([match["id"] for match in matches], [101])
        self.assertEqual(
            fetch_json.await_args_list[0].args[1],
            f"https://api.example{LEFT_MENU_PATH}",
        )
        self.assertEqual(
            fetch_json.await_args_list[1].args[1],
            f"https://api.example{LEGACY_LEFT_MENU_PATH}",
        )

    async def test_uses_top_games_fallback_for_rejected_fc24_match(self):
        processor = FakeProcessor()
        collector = APICollector("https://api.example", processor)
        left_menu = {
            "id": DEFAULT_CHAMPIONSHIP_ID,
            "games": [
                {
                    "id": 101,
                    "opponent1": {"fullName": "Barcelona"},
                    "opponent2": {"fullName": "Bayern"},
                    "scores": {"timer": {"timeRun": True}},
                }
            ],
        }
        fallback_game = {
            "id": 101,
            "liga": {"id": DEFAULT_CHAMPIONSHIP_ID},
            "opponent1": {"fullName": "Barcelona"},
            "opponent2": {"fullName": "Bayern"},
            "event": {"groupId": 2, "type": 7, "cf": 1.89},
            "scores": {
                "scoreOpp1": 1,
                "scoreOpp2": 0,
                "currentPeriod": 1,
                "timer": {"timeRun": True, "timeSec": 42},
            },
        }
        with (
            patch.object(
                collector,
                "_fetch_json",
                new=AsyncMock(
                    side_effect=[
                        left_menu,
                        [{"events": [fallback_game], "id": 1001}],
                    ]
                ),
            ) as fetch_json,
            patch.object(
                collector,
                "_fetch_and_process_match",
                new=AsyncMock(side_effect=FeedRequestError("HTTP 400")),
            ),
        ):
            matches = await collector._poll_league(None)

        self.assertEqual([match["id"] for match in matches], [101])
        self.assertEqual(processor.events, [fallback_game])
        self.assertEqual(fetch_json.await_args_list[1].args[1], f"https://api.example{TOP_GAMES_BY_STAT_PATH}")

    async def test_rejects_successful_html_response_as_invalid_feed(self):
        async def html_response(_request):
            return web.Response(text="<html>homepage</html>", content_type="text/html")

        app = web.Application()
        app.router.add_get("/feed", html_response)
        runner = web.AppRunner(app)
        await runner.setup()
        port = unused_port()
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        collector = APICollector(
            f"http://127.0.0.1:{port}/feed", FakeProcessor()
        )
        try:
            async with ClientSession() as session:
                with self.assertRaises(InvalidFeedResponseError) as raised:
                    await collector._fetch_json(session)
        finally:
            await runner.cleanup()

        self.assertIn("HTTP 200", str(raised.exception))
        self.assertIn("pas du JSON", str(raised.exception))

    async def test_local_file_collector_processes_all_events_once(self):
        events = [
            {"id": 1, "scores": {}, "liga": {"id": DEFAULT_CHAMPIONSHIP_ID}},
            {"id": 2, "scores": {}, "liga": {"id": DEFAULT_CHAMPIONSHIP_ID}},
        ]
        processor = FakeProcessor()
        with tempfile.TemporaryDirectory() as temp_dir:
            file_path = Path(temp_dir) / "sample_events.json"
            file_path.write_text(json.dumps(events), encoding="utf-8")
            await LocalFileCollector(processor, file_path).run()

        self.assertEqual(processor.events, events)

    async def test_local_file_collector_ignores_events_outside_fc24_penalty(self):
        events = [
            {"id": 1, "scores": {}, "liga": {"id": 1}},
            {"id": 2, "scores": {}},
            {"id": 3, "scores": {}, "liga": {"id": DEFAULT_CHAMPIONSHIP_ID}},
        ]
        processor = FakeProcessor()
        with tempfile.TemporaryDirectory() as temp_dir:
            file_path = Path(temp_dir) / "sample_events.json"
            file_path.write_text(json.dumps(events), encoding="utf-8")
            await LocalFileCollector(processor, file_path).run()

        self.assertEqual([event["id"] for event in processor.events], [3])

    async def test_default_sample_file_is_ready_for_local_mode(self):
        processor = FakeProcessor()
        await LocalFileCollector(processor).run()

        self.assertEqual(len(processor.events), 1)
        self.assertEqual(processor.events[0]["id"], 1000001)


if __name__ == "__main__":
    unittest.main()
