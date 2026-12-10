import unittest
from datetime import datetime, timezone
import os
from unittest.mock import Mock, patch

from context_enricher import (
    MultiSportContextEnricher,
    _parse_recent_result,
    format_telegram_context_lines,
)


class MultiSportContextEnricherTests(unittest.TestCase):
    def test_api_football_finished_context_maps_regulation_cards_and_var(self):
        fixture_response = Mock(status_code=200)
        fixture_response.json.return_value = {
            "response": [
                {
                    "fixture": {"id": 1234},
                    "teams": {
                        "home": {"id": 10, "name": "Paris FC"},
                        "away": {"id": 20, "name": "Marseille"},
                    },
                }
            ]
        }
        injuries_response = Mock(status_code=200)
        injuries_response.json.return_value = {"response": []}
        events_response = Mock(status_code=200)
        events_response.json.return_value = {
            "response": [
                {
                    "type": "Card",
                    "detail": "Yellow Card",
                    "time": {"elapsed": 22},
                    "team": {"id": 20},
                },
                {
                    "type": "Card",
                    "detail": "Yellow Card",
                    "time": {"elapsed": 45},
                    "team": {"id": 10},
                },
                {
                    "type": "Card",
                    "detail": "Yellow Card",
                    "time": {"elapsed": 91},
                    "team": {"id": 20},
                },
                {"type": "Var", "time": {"elapsed": 88}},
                {"type": "Var", "time": {"elapsed": 94}},
            ]
        }
        statistics_response = Mock(status_code=200)
        statistics_response.json.return_value = {
            "response": [
                {
                    "team": {"id": 10, "name": "Paris FC"},
                    "statistics": [
                        {"type": "Corner Kicks", "value": 6},
                        {"type": "Fouls", "value": 11},
                    ],
                },
                {
                    "team": {"id": 20, "name": "Marseille"},
                    "statistics": [
                        {"type": "Corner Kicks", "value": 9},
                        {"type": "Fouls", "value": 13},
                    ],
                },
            ]
        }

        with patch.dict(os.environ, {"API_FOOTBALL_KEY": "test-key"}):
            enricher = MultiSportContextEnricher()
        enricher._session.get = Mock(
            side_effect=[
                fixture_response,
                injuries_response,
                events_response,
                statistics_response,
            ]
        )

        context = enricher.build_football_api_context(
            {
                "team1": "Marseille",
                "team2": "Paris FC",
                "startTs": datetime(
                    2026, 12, 3, 12, tzinfo=timezone.utc
                ).timestamp(),
                "status": "FINISHED",
            }
        )

        self.assertIsNotNone(context)
        self.assertEqual(context["yellow_cards"], {"team1": 1, "team2": 1})
        self.assertTrue(context["yellow_cards_verified"])
        self.assertTrue(context["var_verified"])
        self.assertTrue(context["var_intervention"])
        self.assertEqual(
            context["fixture_statistics"],
            {
                "corners": {"team1": 9, "team2": 6},
                "fouls": {"team1": 13, "team2": 11},
            },
        )
        self.assertEqual(
            context["fixture_statistics_verified"],
            {"corners": True, "fouls": True},
        )

    def test_api_football_without_a_key_is_disabled(self):
        with patch.dict(os.environ, {}, clear=True):
            enricher = MultiSportContextEnricher()
        enricher._session.get = Mock()

        self.assertIsNone(
            enricher.build_football_api_context(
                {"team1": "Home", "team2": "Away"}
            )
        )
        enricher._session.get.assert_not_called()

    def test_links_xbet_basketball_match_to_reversed_espn_event(self):
        enricher = MultiSportContextEnricher()
        event = {
            "id": "espn-game",
            "competitions": [
                {
                    "id": "competition",
                    "competitors": [
                        {
                            "homeAway": "home",
                            "team": {"displayName": "Boston Celtics"},
                        },
                        {
                            "homeAway": "away",
                            "team": {"displayName": "New York Knicks"},
                        },
                    ],
                }
            ],
        }
        enricher._fetch_scoreboard = Mock(return_value=[event])
        enricher.build_espn_context = Mock(
            return_value={
                "league_name": "NBA",
                "teams": {
                    "team1": {"name": "Boston Celtics", "record": "10-2"},
                    "team2": {"name": "New York Knicks", "record": "8-4"},
                },
            }
        )

        context = enricher.build_context_for_match(
            {
                "_sport_id": 4,
                "team1": "New York Knicks",
                "team2": "Boston Celtics",
                "liga": {"name": "NBA"},
                "startTs": datetime(
                    2026, 12, 3, 12, tzinfo=timezone.utc
                ).timestamp(),
            }
        )

        enricher._fetch_scoreboard.assert_called_once_with(4, "nba", "20261203")
        self.assertEqual(context["teams"]["team1"]["name"], "New York Knicks")
        self.assertEqual(context["teams"]["team1"]["record"], "8-4")
        self.assertEqual(context["teams"]["team2"]["name"], "Boston Celtics")
        self.assertEqual(context["teams"]["team2"]["record"], "10-2")

    def test_recent_schedule_parser_returns_completed_team_result(self):
        result = _parse_recent_result(
            {
                "date": "2026-12-01T20:00:00Z",
                "name": "Boston Celtics at New York Knicks",
                "status": {"type": {"state": "post"}},
                "competitions": [
                    {
                        "competitors": [
                            {
                                "team": {"id": "1", "displayName": "Boston Celtics"},
                                "score": "108",
                                "winner": False,
                            },
                            {
                                "team": {"id": "2", "displayName": "New York Knicks"},
                                "score": "112",
                                "winner": True,
                            },
                        ]
                    }
                ],
            },
            "2",
            4,
        )

        self.assertEqual(result["opponent"], "Boston Celtics")
        self.assertEqual(result["score"], "112-108")
        self.assertEqual(result["outcome"], "W")

    def test_football_schedule_extracts_verified_top_scorers(self):
        from football_context import FootballContextProvider

        provider = FootballContextProvider()
        provider._get_json = Mock(
            return_value={
                "events": [
                    {
                        "date": "2026-12-01T20:00:00Z",
                        "competitions": [
                            {
                                "competitors": [
                                    {
                                        "id": "1",
                                        "homeAway": "home",
                                        "score": "2",
                                        "leaders": [
                                            {
                                                "name": "Goals",
                                                "leaders": [
                                                    {
                                                        "athlete": {
                                                            "displayName": "Buteur Vérifié"
                                                        },
                                                        "value": 2,
                                                    }
                                                ],
                                            }
                                        ],
                                        "team": {"id": "1", "displayName": "Home"},
                                    },
                                    {
                                        "id": "2",
                                        "homeAway": "away",
                                        "score": "1",
                                        "team": {
                                            "id": "2",
                                            "displayName": "Away",
                                        },
                                    },
                                ]
                            }
                        ],
                    }
                ]
            }
        )

        recent = provider._fetch_team_schedule("eng.1", "1")

        self.assertEqual(
            recent[0]["top_scorers"][0]["name"],
            "Buteur Vérifié",
        )
        self.assertEqual(recent[0]["top_scorers"][0]["goals"], 2)

    def test_telegram_context_shows_competition_form_and_api_stats(self):
        lines = format_telegram_context_lines(
            {
                "_sport_id": 4,
                "team1": "Boston Celtics",
                "team2": "New York Knicks",
                "liga": {"name": "NBA"},
                "external_context": {
                    "league_name": "NBA",
                    "teams": {
                        "team1": {
                            "name": "Boston Celtics",
                            "record": "10-2",
                            "recent_matches": [
                                {
                                    "outcome": "W",
                                    "opponent": "Miami Heat",
                                    "score": "112-105",
                                }
                            ],
                            "stats": {"points": "112", "rebounds": "45"},
                            "injuries": [],
                            "top_scorers": [
                                {
                                    "name": "Buteur Vérifié",
                                    "goals": 8,
                                    "source": "ESPN",
                                }
                            ],
                        },
                        "team2": {
                            "name": "New York Knicks",
                            "record": "8-4",
                            "recent_matches": [],
                            "stats": {},
                            "injuries": [],
                        },
                    },
                },
            }
        )

        rendered = "\n".join(lines)
        self.assertIn("Compétition : NBA", rendered)
        self.assertIn("forme W", rendered)
        self.assertIn("112-105", rendered)
        self.assertIn("points 112", rendered)
        self.assertIn("Statistiques EventsStat", rendered)
        self.assertIn("Butteurs ESPN", rendered)
        self.assertIn("Buteur Vérifié", rendered)

    def test_ollama_context_preserves_weather_injuries_and_top_scorers(self):
        from market_selection import build_market_selection_prompt

        prompt = build_market_selection_prompt(
            {
                "sport": "Football",
                "sport_id": 1,
                "external_context": {
                    "source": "ESPN + Open-Meteo + EventsStat",
                    "weather": {
                        "temperature_c": 12,
                        "precipitation_probability_pct": 60,
                        "wind_kmh": 11,
                        "conditions": "Pluie",
                        "source": "Open-Meteo",
                    },
                    "teams": {
                        "team1": {
                            "injuries": [
                                {
                                    "player": "Joueur A",
                                    "status": "Out",
                                    "detail": "Blessure",
                                }
                            ],
                            "top_scorers": [
                                {
                                    "name": "Buteur A",
                                    "goals": 8,
                                    "source": "ESPN",
                                }
                            ],
                        },
                        "team2": {"injuries": []},
                    },
                },
                "match_statistics": {
                    "source": "EventsStat",
                    "recent_form": {
                        "sample_matches": {"team1": 5, "team2": 5},
                        "team1": {"goals": 1.8},
                        "team2": {"goals": 1.2},
                    },
                },
            },
            [
                {
                    "market_key": "winner:1",
                    "label": "Domicile gagne",
                    "odds": 1.8,
                    "ticket_eligible": True,
                }
            ],
        )

        self.assertIn("Open-Meteo", prompt)
        self.assertIn("EventsStat", prompt)
        self.assertIn("Buteur A", prompt)
        self.assertIn("Joueur A", prompt)


if __name__ == "__main__":
    unittest.main()
