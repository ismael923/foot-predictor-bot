import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase

from collector import MatchHistoryRepository
from dashboard_data import get_live_feed, get_predictions_history


class DashboardLiveFeedTests(TestCase):
    def test_repository_persists_live_clock_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "history.db"
            repository = MatchHistoryRepository(db_path)
            repository.record_match(
                {
                    "game_id": "espn_1_live",
                    "team1": "Lorient",
                    "team2": "Lille",
                    "status": "LIVE",
                    "_sport_id": 1,
                    "_source": "espn",
                    "timeSec": 1900,
                    "statusLineStr": "P2 · 31:40",
                },
                fav_team=None,
                fav_odds=None,
                center_total_line=None,
                over_odds=None,
                under_odds=None,
            )
            with closing(sqlite3.connect(db_path)) as connection:
                live_clock = connection.execute(
                    "SELECT current_time_sec, current_status_line "
                    "FROM matches_history WHERE game_id = ?",
                    ("espn_1_live",),
                ).fetchone()

        self.assertEqual(live_clock, (1900.0, "P2 · 31:40"))

    def test_live_feed_returns_fresh_market_quotes_with_each_match(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "dashboard.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.executescript(
                    """
                    CREATE TABLE matches_history (
                        game_id TEXT,
                        match_number TEXT,
                        team1 TEXT,
                        team2 TEXT,
                        team1_logo_id TEXT,
                        team2_logo_id TEXT,
                        status TEXT,
                        current_score1 INTEGER,
                        current_score2 INTEGER,
                        current_time_sec REAL,
                        current_status_line TEXT,
                        updated_at TEXT,
                        start_ts INTEGER,
                        sport_id INTEGER,
                        sport_name TEXT,
                        source TEXT,
                        team1_logo_url TEXT,
                        team2_logo_url TEXT,
                        final_score1 INTEGER,
                        final_score2 INTEGER
                    );
                    CREATE TABLE regulation_markets_history (
                        game_id TEXT,
                        market_key TEXT,
                        group_label TEXT,
                        label TEXT,
                        outcome_label TEXT,
                        group_id INTEGER,
                        event_type INTEGER,
                        threshold REAL,
                        odds REAL,
                        status TEXT,
                        updated_at TEXT
                    );
                    INSERT INTO matches_history VALUES (
                        'xbet-1', '123', 'Lorient', 'Lille', NULL, NULL,
                        'LIVE', 1, 0, 1250, '2e mi-temps', datetime('now'),
                        1797170400, 1, 'Football', '1xbet', NULL, NULL, NULL, NULL
                    );
                    INSERT INTO regulation_markets_history VALUES (
                        'xbet-1', 'winner:home', 'Résultat du match',
                        'Victoire Lorient', 'Lorient', 1, 1, NULL, 1.85,
                        'LIVE', datetime('now')
                    );
                    """
                )
            finally:
                connection.close()

            feed = get_live_feed(db_path=db_path)

        self.assertEqual(len(feed["matches"]), 1)
        match = feed["matches"][0]
        self.assertEqual(match["source"], "1XBET")
        self.assertEqual(match["start_ts"], 1797170400)
        self.assertTrue(match["start_time"].endswith("Z"))
        self.assertEqual(match["current_time_sec"], 1250)
        self.assertEqual(match["current_status_line"], "2e mi-temps")
        self.assertEqual(
            match["markets"],
            [
                {
                    "key": "winner:home",
                    "group": "Résultat du match",
                    "label": "Victoire Lorient",
                    "outcome": "Lorient",
                    "threshold": None,
                    "odds": 1.85,
                }
            ],
        )

    def test_prediction_history_includes_live_and_final_scores(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "history.db"
            repository = MatchHistoryRepository(db_path)
            repository.record_match(
                {
                    "game_id": "live-match",
                    "team1": "Lorient",
                    "team2": "Lille",
                    "status": "LIVE",
                    "score1": 2,
                    "score2": 1,
                    "timeSec": 3900,
                    "statusLineStr": "65e minute",
                },
                fav_team=None,
                fav_odds=None,
                center_total_line=None,
                over_odds=None,
                under_odds=None,
            )
            repository.record_match(
                {
                    "game_id": "finished-match",
                    "team1": "Rennes",
                    "team2": "Nantes",
                    "status": "FINISHED",
                    "score1": 3,
                    "score2": 0,
                },
                fav_team=None,
                fav_odds=None,
                center_total_line=None,
                over_odds=None,
                under_odds=None,
            )
            with closing(sqlite3.connect(db_path)) as connection:
                connection.executemany(
                    """
                    INSERT INTO sent_predictions (
                        game_id, phase, market_key, market_label, group_id,
                        event_type, odds, confidence_pct, delivery_status,
                        prediction_status, final_score1, final_score2
                    ) VALUES (?, ?, ?, ?, 1, 1, 1.8, 60, 'SENT', ?, ?, ?)
                    """,
                    [
                        ("live-match", "LIVE", "winner:home", "Victoire Lorient", "PENDING", None, None),
                        ("finished-match", "PRE-MATCH", "winner:home", "Victoire Rennes", "WON", 3, 0),
                    ],
                )

            history = get_predictions_history(db_path=db_path)

        predictions = {item["game_id"]: item for item in history}
        live = predictions["live-match"]
        self.assertEqual(live["effective_status"], "LIVE")
        self.assertEqual((live["current_score1"], live["current_score2"]), (2, 1))
        self.assertEqual(live["current_status_line"], "65e minute")
        finished = predictions["finished-match"]
        self.assertEqual(finished["effective_status"], "FINISHED")
        self.assertEqual((finished["final_score1"], finished["final_score2"]), (3, 0))

    def test_settlement_returns_only_newly_resolved_ticket_details(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "history.db"
            repository = MatchHistoryRepository(db_path)
            match = {
                "game_id": "finished-match",
                "team1": "Rennes",
                "team2": "Nantes",
                "status": "FINISHED",
                "score1": 2,
                "score2": 0,
            }
            repository.record_match(
                match,
                fav_team=None,
                fav_odds=None,
                center_total_line=None,
                over_odds=None,
                under_odds=None,
            )
            with closing(sqlite3.connect(db_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO sent_predictions (
                        game_id, phase, market_key, market_label, group_id,
                        event_type, odds, confidence_pct, delivery_status,
                        prediction_status
                    ) VALUES (?, 'PRE-MATCH', 'winner:home', 'Victoire Rennes',
                              1, 1, 2.4, 70, 'SENT', 'PENDING')
                    """,
                    ("finished-match",),
                )

            settled = repository.settle_sent_predictions_with_results(match)
            repeated = repository.settle_sent_predictions_with_results(match)

        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0]["prediction_status"], "WON")
        self.assertEqual(settled[0]["odds"], 2.4)
        self.assertEqual((settled[0]["final_score1"], settled[0]["final_score2"]), (2, 0))
        self.assertEqual(settled[0]["team1"], "Rennes")
        self.assertEqual(repeated, [])
