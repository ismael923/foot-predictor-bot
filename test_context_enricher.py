import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from context_enricher import (
    MultiSportContextEnricher,
    _parse_recent_result,
    format_telegram_context_lines,
)


class MultiSportContextEnricherTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
