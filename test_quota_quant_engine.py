import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.model import DynamicMarketModel
from src.quant_engine import (
    calculate_edge,
    calculate_expected_value,
    calculate_implied_probability,
    calculate_kelly_stake_pct,
    calculate_poisson_exact_scores,
    evaluate_market,
    poisson_probability,
)
from src.selector import SignalSelector


class QuotaQuantEngineTests(unittest.TestCase):
    def test_implied_probability_edge_and_expected_value(self):
        self.assertEqual(calculate_implied_probability(2.0), 50.0)
        self.assertEqual(calculate_implied_probability(2.5), 40.0)
        self.assertEqual(calculate_edge(50, 2.2), 4.55)
        self.assertEqual(calculate_expected_value(50, 2.2), 10.0)
        self.assertEqual(calculate_expected_value(40, 2.0), -20.0)
        with self.assertRaises(ValueError):
            calculate_implied_probability(1.0)

    def test_kelly_and_poisson_score_projections(self):
        self.assertEqual(calculate_kelly_stake_pct(55, 2.0, "quarter"), 2.5)
        self.assertEqual(calculate_kelly_stake_pct(40, 2.0, "quarter"), 0.0)
        self.assertEqual(poisson_probability(0.0, 0), 1.0)
        scores = calculate_poisson_exact_scores(1.85, 1.15, 3)
        self.assertEqual(len(scores), 3)
        self.assertGreaterEqual(
            scores[0]["probability_pct"], scores[1]["probability_pct"]
        )
        self.assertRegex(scores[0]["score"], r"^\d-\d$")

    def test_market_model_uses_expected_value_and_rejects_weak_history(self):
        model = DynamicMarketModel()
        key = "g17:t9"
        model.market_odds[key] = [2.0]
        model.market_frequencies[key]["observed"] = 10
        enough_history = SimpleNamespace(matches_with_ft_score=5)
        league = SimpleNamespace(matches_with_score=5)

        with patch.object(
            model, "_estimate_market_probability", return_value=0.60
        ):
            result = model.evaluate_market(
                key, enough_history, enough_history, league
            )

        self.assertEqual(result["implied_probability_pct"], 50.0)
        self.assertEqual(result["edge_pct"], 10.0)
        self.assertEqual(result["ev_pct"], 20.0)
        self.assertEqual(result["value"], 1.2)
        self.assertEqual(result["kelly_stake_pct"], 5.0)
        selected = SignalSelector(
            min_confidence=0.6,
            min_value=1.02,
            min_odds=1.0,
            max_odds=3.0,
        ).select([result])
        self.assertEqual(selected[0]["ev_pct"], 20.0)
        below_threshold = {**result, "value": 1.015, "ev_pct": 1.5}
        self.assertEqual(
            SignalSelector(
                min_confidence=0.6,
                min_value=1.02,
                min_odds=1.0,
                max_odds=3.0,
            ).select([below_threshold]),
            [],
        )

        too_little_history = SimpleNamespace(matches_with_ft_score=1)
        with patch.object(
            model, "_estimate_market_probability", return_value=0.60
        ):
            weak_result = model.evaluate_market(
                key, too_little_history, too_little_history, league
            )
        self.assertIsNone(weak_result["estimated_probability"])
        self.assertIsNone(weak_result["ev_pct"])
        self.assertEqual(
            evaluate_market(2.0, 60.0, False)["status"],
            "non_evaluable_faute_de_data",
        )


if __name__ == "__main__":
    unittest.main()
