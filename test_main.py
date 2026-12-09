import unittest
from unittest.mock import Mock, patch

import requests

import main


class InterrogerIATests(unittest.TestCase):
    def test_sends_expected_payload_and_returns_api_response(self):
        response = Mock(
            ok=True,
            status_code=200,
            text="",
        )
        response.json.return_value = {
            "status": "ok",
            "match": "Home - Away",
            "decision": {"pari_recommande": "Over 2.5"},
        }

        with patch("main.requests.post", return_value=response) as post:
            result = main.interroger_ia_pour_match(
                1234,
                "pre-match",
                "Football",
                "Home",
                "Away",
                1.85,
                4.2,
                1_800_000_000,
            )

        self.assertEqual(result, response.json.return_value)
        post.assert_called_once_with(
            main.IA_API_URL,
            json={
                "game_id": "1234",
                "phase": "PRE-MATCH",
                "sport_nom": "Football",
                "home_team": "Home",
                "away_team": "Away",
                "cote_1": 1.85,
                "cote_2": 4.2,
                "start_ts": 1_800_000_000,
            },
            timeout=10,
        )

    def test_returns_none_when_local_api_is_unavailable(self):
        with patch(
            "main.requests.post",
            side_effect=requests.exceptions.ConnectionError("offline"),
        ):
            self.assertIsNone(
                main.interroger_ia_pour_match(
                    1234,
                    "PRE-MATCH",
                    "Football",
                    "Home",
                    "Away",
                    1.85,
                    4.2,
                    1_800_000_000,
                )
            )

    def test_rejects_invalid_odds_before_sending_request(self):
        with patch("main.requests.post") as post:
            result = main.interroger_ia_pour_match(
                1234,
                "PRE-MATCH",
                "Football",
                "Home",
                "Away",
                "invalid",
                4.2,
                1_800_000_000,
            )

        self.assertIsNone(result)
        post.assert_not_called()

    def test_requires_match_identity_before_sending_request(self):
        with patch("main.requests.post") as post:
            result = main.interroger_ia_pour_match(
                "",
                "PRE-MATCH",
                "Football",
                "Home",
                "Away",
                1.85,
                4.2,
                1_800_000_000,
            )

        self.assertIsNone(result)
        post.assert_not_called()

    def test_rejects_invalid_kickoff_before_sending_request(self):
        with patch("main.requests.post") as post:
            result = main.interroger_ia_pour_match(
                1234,
                "PRE-MATCH",
                "Football",
                "Home",
                "Away",
                1.85,
                4.2,
                0,
            )

        self.assertIsNone(result)
        post.assert_not_called()

    def test_extracts_over_under_25_odds_from_nested_event_groups(self):
        match = {
            "eventGroups": [
                {
                    "groupId": "17",
                    "events": [
                        [
                            {"type": 9, "parameter": "2.5", "cf": "1.95"},
                            {"type": 10, "parameter": "2.5", "cf": 1.85},
                        ]
                    ],
                }
            ]
        }

        self.assertEqual(
            main._extract_over_under_25_odds(match),
            (1.95, 1.85),
        )

    def test_extracts_over_under_25_odds_from_normalized_markets(self):
        match = {
            "market_quotes": [
                {
                    "key": "total:9:2.5",
                    "group_id": 17,
                    "event_type": 9,
                    "threshold": 2.5,
                    "odds": 1.95,
                },
                {
                    "key": "total:10:2.5",
                    "group_id": 17,
                    "event_type": 10,
                    "threshold": 2.5,
                    "odds": 1.85,
                },
            ]
        }

        self.assertEqual(
            main._extract_over_under_25_odds(match),
            (1.95, 1.85),
        )

    def test_analysis_sends_match_identity_and_extracted_odds_to_api(self):
        match = {
            "game_id": "match-123",
            "status": "pre-match",
            "startTs": 1_800_000_000,
            "sport": {"name": "Football"},
            "team1": "Home",
            "team2": "Away",
            "eventGroups": [
                {
                    "groupId": 17,
                    "events": [
                        {"type": 9, "parameter": "2.5", "cf": 1.95},
                        {"type": 10, "parameter": "2.5", "cf": 1.85},
                    ],
                }
            ],
        }
        fetcher = Mock()
        fetcher.fetch_external_context.return_value = None

        with (
            patch("main.LeagueFeatures") as league_features,
            patch("main.TeamFeatures") as team_features,
            patch("main.DynamicMarketModel") as market_model,
            patch("main.SignalSelector") as selector,
            patch("main.format_diagnostic", return_value="rapport"),
            patch("main.interroger_ia_pour_match") as call_api,
        ):
            league_features.return_value.summary.return_value = {}
            home_features = Mock()
            away_features = Mock()
            team_features.side_effect = [home_features, away_features]
            market_model.return_value.all_evaluations.return_value = []
            selector.return_value.select.return_value = []

            result = main.analyze_single_match(match, fetcher)

        self.assertEqual(result, "rapport")
        market_model.return_value.all_evaluations.assert_called_once_with(
            home_features, away_features, league_features.return_value
        )
        call_api.assert_called_once_with(
            game_id="match-123",
            phase="PRE-MATCH",
            sport="Football",
            equipe_domicile="Home",
            equipe_exterieur="Away",
            cote_over_25=1.95,
            cote_under_25=1.85,
            start_ts=1_800_000_000,
        )

    def test_telegram_signal_displays_quota_quant_metrics(self):
        fetcher = Mock()
        fetcher.fetch_external_context.return_value = None
        signal = {
            "market_key": "g17:t9",
            "value": 1.1,
            "ev_pct": 10.0,
            "edge_pct": 5.0,
            "kelly_stake_pct": 2.5,
            "confidence": 0.8,
            "reason": "EV estimée +10.00%.",
        }

        with (
            patch("main.LeagueFeatures") as league_features,
            patch("main.TeamFeatures"),
            patch("main.DynamicMarketModel") as market_model,
            patch("main.SignalSelector") as selector,
            patch("main.format_diagnostic", return_value="rapport"),
            patch("telegram_bot.send_message") as send_message,
        ):
            league_features.return_value.summary.return_value = {}
            market_model.return_value.all_evaluations.return_value = []
            selector.return_value.select.return_value = [signal]

            main.analyze_single_match(
                {"game_id": "match-quant", "team1": "Home", "team2": "Away"},
                fetcher,
                send_telegram=True,
            )

        message = send_message.call_args.args[0]
        self.assertIn("EV: +10.00% · Edge: +5.00 pts", message)
        self.assertIn("Mise Kelly: 2.50%", message)


if __name__ == "__main__":
    unittest.main()
