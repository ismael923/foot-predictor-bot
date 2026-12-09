import unittest
from types import SimpleNamespace

from src.features import TeamFeatures
from src.model import DynamicMarketModel


class TeamFeaturesTests(unittest.TestCase):
    def test_zero_to_zero_is_a_valid_final_score(self):
        features = TeamFeatures("Team A")
        features.add_match({"score1": 0, "score2": 0}, is_home=True)

        self.assertEqual(features.matches_with_ft_score, 1)
        self.assertEqual(features.avg_goals_for(), 0)
        self.assertEqual(features.avg_goals_against(), 0)

    def test_half_time_score_does_not_count_as_a_final_score(self):
        features = TeamFeatures("Team A")
        features.add_match(
            {"half_time_score1": 1, "half_time_score2": 0},
            is_home=True,
        )

        self.assertEqual(features.matches_with_ft_score, 0)
        self.assertEqual(features.matches_with_ht_score, 1)

    def test_historical_match_sides_are_preserved(self):
        features = TeamFeatures("Team A")
        features.add_match(
            {
                "historical_matches": [
                    {
                        "status": "FINISHED",
                        "team1": "Team A",
                        "team2": "Team B",
                        "score1": 2,
                        "score2": 0,
                    },
                    {
                        "status": "FINISHED",
                        "team1": "Team C",
                        "team2": "Team A",
                        "score1": 1,
                        "score2": 0,
                    },
                ]
            },
            is_home=True,
        )

        self.assertEqual(features.matches_with_ft_score, 2)
        self.assertEqual(features.avg_goals_for(), 1)
        self.assertEqual(features.avg_goals_against(), 0.5)


class DynamicMarketModelTests(unittest.TestCase):
    def test_raw_goal_totals_keep_their_lines_and_estimate_both_sides(self):
        model = DynamicMarketModel()
        model.set_league_reference(avg_goals_ft=2.5, avg_goals_ht=1.2)
        model.discover_from_match(
            {
                "eventGroups": [
                    {
                        "groupId": 17,
                        "events": [
                            {"type": 9, "parameter": 1.5, "cf": 1.4},
                            {"type": 10, "parameter": 1.5, "cf": 2.8},
                            {"type": 9, "parameter": 2.5, "cf": 2.0},
                            {"type": 10, "parameter": 2.5, "cf": 1.8},
                        ],
                    }
                ]
            }
        )
        home = TeamFeatures("Home")
        away = TeamFeatures("Away")
        for _ in range(5):
            home.add_match({"score1": 2, "score2": 1}, is_home=True)
            away.add_match({"score1": 2, "score2": 1}, is_home=False)
        league = SimpleNamespace(matches_with_score=5)

        self.assertEqual(model.market_odds["g17:t9:1.5"], [1.4])
        self.assertEqual(model.market_odds["g17:t10:1.5"], [2.8])
        over = model.evaluate_market("g17:t9:2.5", home, away, league)
        under = model.evaluate_market("g17:t10:2.5", home, away, league)

        self.assertIsNotNone(over["estimated_probability"])
        self.assertIsNotNone(under["estimated_probability"])
        self.assertAlmostEqual(
            over["estimated_probability"] + under["estimated_probability"],
            1.0,
        )


if __name__ == "__main__":
    unittest.main()
