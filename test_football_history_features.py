import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from football_history_features import build_pre_match_features


class FootballHistoryFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "history.db"
        self.cutoff = 1_800_000_000
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """
                CREATE TABLE matches_history (
                    game_id TEXT PRIMARY KEY,
                    sport_id INTEGER,
                    team1 TEXT,
                    team2 TEXT,
                    status TEXT,
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    start_ts INTEGER,
                    updated_at TEXT
                )
                """
            )
            self._insert_history(
                connection, "home-1", "Man United", "Chelsea", 2, 1, self.cutoff - 600000
            )
            self._insert_history(
                connection, "home-2", "Everton", "Manchester United", 0, 3,
                self.cutoff - 500000
            )
            self._insert_history(
                connection, "home-3", "Man Utd", "Tottenham", 1, 1,
                self.cutoff - 400000
            )
            self._insert_history(
                connection, "away-1", "Lille", "Paris SG", 0, 2,
                self.cutoff - 300000
            )
            self._insert_history(
                connection, "away-2", "PSG", "Nice", 1, 0,
                self.cutoff - 200000
            )
            self._insert_history(
                connection, "away-3", "Monaco", "Paris Saint-Germain", 2, 2,
                self.cutoff - 100000
            )
            self._insert_history(
                connection, "same-kickoff", "Manchester United", "PSG", 4, 0,
                self.cutoff
            )
            self._insert_history(
                connection, "future", "Manchester United", "PSG", 4, 0,
                self.cutoff + 100
            )
            self._insert_history(
                connection, "observed-late", "Manchester United", "PSG", 4, 0,
                self.cutoff - 1
            )
            connection.execute(
                "UPDATE matches_history SET updated_at = ? WHERE game_id = ?",
                (self._date(self.cutoff + 1), "observed-late"),
            )
            self._insert_history(
                connection, "live", "Manchester United", "PSG", 4, 0,
                self.cutoff - 2, status="LIVE"
            )
            self._insert_history(
                connection, "other-sport", "Manchester United", "PSG", 4, 0,
                self.cutoff - 3, sport_id=4
            )
            self._insert_history(
                connection, "target-match", "Manchester United", "PSG", 4, 0,
                self.cutoff - 4
            )
        connection.close()

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _date(timestamp):
        return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    def _insert_history(
        self,
        connection,
        game_id,
        team1,
        team2,
        score1,
        score2,
        start_ts,
        *,
        status="FINISHED",
        sport_id=1,
    ):
        connection.execute(
            """
            INSERT INTO matches_history
                (game_id, sport_id, team1, team2, status, final_score1,
                 final_score2, start_ts, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                game_id,
                sport_id,
                team1,
                team2,
                status,
                score1,
                score2,
                start_ts,
                self._date(min(start_ts + 3600, self.cutoff - 10)),
            ),
        )

    def test_builds_alias_aware_features_with_a_strict_temporal_cutoff(self):
        features = build_pre_match_features(
            game_id="target-match",
            start_ts=self.cutoff,
            home_team="Manchester United",
            away_team="Paris Saint-Germain",
            over_odds=1.8,
            under_odds=2.0,
            db_path=self.db_path,
        )

        self.assertEqual(features["home"]["matches"], 3)
        self.assertEqual(features["home"]["average_goals_scored"], 2.0)
        self.assertAlmostEqual(features["home"]["average_goals_conceded"], 2 / 3)
        self.assertAlmostEqual(features["home"]["over_25_rate"], 2 / 3)
        self.assertEqual(features["away"]["matches"], 3)
        self.assertEqual(features["away"]["average_goals_scored"], 5 / 3)
        self.assertTrue(features["history"]["ready"])
        self.assertAlmostEqual(features["market"]["q_over_25"], 0.5263157895)
        self.assertAlmostEqual(features["model_features"]["h_gf"], 2.0)
        self.assertAlmostEqual(features["model_features"]["h_ga"], 2 / 3)
        self.assertAlmostEqual(features["model_features"]["a_gf"], 5 / 3)
        self.assertAlmostEqual(features["model_features"]["a_ga"], 2 / 3)
        self.assertAlmostEqual(
            features["model_features"]["total_gf_potentiel"], 11 / 3
        )
        self.assertAlmostEqual(
            features["model_features"]["total_ga_potentiel"], 4 / 3
        )
        self.assertAlmostEqual(
            features["model_features"]["m_over_implicite"], 1 / 1.8
        )
        self.assertEqual(
            list(features["model_features"]),
            [
                "elo_diff",
                "h_gf",
                "h_ga",
                "a_gf",
                "a_ga",
                "total_gf_potentiel",
                "total_ga_potentiel",
                "m_over_implicite",
            ],
        )
        self.assertEqual(features["start_ts"], self.cutoff)

    def test_millisecond_kickoff_is_normalized_to_unix_seconds(self):
        features = build_pre_match_features(
            game_id="target-match",
            start_ts=self.cutoff * 1000,
            home_team="Manchester United",
            away_team="Paris SG",
            over_odds=1.8,
            under_odds=2.0,
            db_path=self.db_path,
        )

        self.assertEqual(features["start_ts"], self.cutoff)
        self.assertTrue(features["history"]["ready"])

    def test_model_potentials_use_the_last_eight_matches_before_cutoff(self):
        connection = sqlite3.connect(self.db_path)
        try:
            for index in range(4, 9):
                self._insert_history(
                    connection,
                    f"home-{index}",
                    "Man United",
                    f"Opponent {index}",
                    0,
                    0,
                    self.cutoff - index * 100000,
                )
            self._insert_history(
                connection,
                "home-9",
                "Manchester United",
                "Old Opponent",
                99,
                0,
                self.cutoff - 900000,
            )
            connection.commit()
        finally:
            connection.close()
        features = build_pre_match_features(
            game_id="target-match",
            start_ts=self.cutoff,
            home_team="Manchester United",
            away_team="Paris Saint-Germain",
            over_odds=2.0,
            under_odds=1.8,
            db_path=self.db_path,
        )

        self.assertEqual(features["home"]["matches"], 5)
        self.assertAlmostEqual(features["model_features"]["h_gf"], 6 / 8)
        self.assertAlmostEqual(features["model_features"]["h_ga"], 2 / 8)
        self.assertAlmostEqual(features["model_features"]["a_gf"], 5 / 3)
        self.assertAlmostEqual(
            features["model_features"]["total_gf_potentiel"], 6 / 8 + 5 / 3
        )

    def test_elo_replays_only_completed_matches_known_before_cutoff(self):
        connection = sqlite3.connect(self.db_path)
        try:
            self._insert_history(
                connection,
                "elo-prior",
                "Team A",
                "Team B",
                1,
                0,
                self.cutoff - 1000,
            )
            self._insert_history(
                connection,
                "elo-same-kickoff",
                "Team A",
                "Team B",
                9,
                0,
                self.cutoff,
            )
            self._insert_history(
                connection,
                "elo-future",
                "Team A",
                "Team B",
                0,
                9,
                self.cutoff + 100,
            )
            self._insert_history(
                connection,
                "elo-observed-late",
                "Team A",
                "Team B",
                0,
                9,
                self.cutoff - 500,
            )
            connection.execute(
                "UPDATE matches_history SET updated_at = ? WHERE game_id = ?",
                (self._date(self.cutoff + 1), "elo-observed-late"),
            )
            connection.commit()
        finally:
            connection.close()

        home_features = build_pre_match_features(
            game_id="elo-target",
            start_ts=self.cutoff,
            home_team="Team A",
            away_team="Team B",
            over_odds=2.0,
            under_odds=2.0,
            db_path=self.db_path,
        )
        away_features = build_pre_match_features(
            game_id="elo-target-reversed",
            start_ts=self.cutoff,
            home_team="Team B",
            away_team="Team A",
            over_odds=2.0,
            under_odds=2.0,
            db_path=self.db_path,
        )

        expected_before_home_win = 1 / (1 + 10 ** (-60 / 400))
        rating_change = 20 * (1 - expected_before_home_win)
        self.assertAlmostEqual(
            home_features["model_features"]["elo_diff"],
            60 + 2 * rating_change,
        )
        self.assertAlmostEqual(
            away_features["model_features"]["elo_diff"],
            60 - 2 * rating_change,
        )
    def test_unknown_teams_do_not_receive_fake_zero_statistics(self):
        features = build_pre_match_features(
            game_id="target-match",
            start_ts=self.cutoff,
            home_team="Unknown FC",
            away_team="Another Unknown",
            over_odds=1.8,
            under_odds=2.0,
            db_path=self.db_path,
        )

        self.assertFalse(features["history"]["ready"])
        self.assertEqual(features["home"]["matches"], 0)
        self.assertIsNone(features["home"]["average_goals_scored"])
        self.assertIsNone(features["away"]["over_25_rate"])
        self.assertEqual(features["model_features"]["h_gf"], 1.4)
        self.assertEqual(features["model_features"]["a_gf"], 1.4)

    def test_rejects_invalid_odds_and_cutoff(self):
        with self.assertRaises(ValueError):
            build_pre_match_features(
                game_id="target-match",
                start_ts=self.cutoff,
                home_team="Manchester United",
                away_team="PSG",
                over_odds=1.0,
                under_odds=2.0,
                db_path=self.db_path,
            )
        with self.assertRaises(ValueError):
            build_pre_match_features(
                game_id="target-match",
                start_ts=0,
                home_team="Manchester United",
                away_team="PSG",
                over_odds=1.8,
                under_odds=2.0,
                db_path=self.db_path,
            )


if __name__ == "__main__":
    unittest.main()
