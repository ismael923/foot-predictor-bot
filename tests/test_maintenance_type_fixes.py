from unittest import TestCase

from main import _normalize_match_records
from market_selection import _safe_quantitative_prediction
from match_prediction_engine import MatchPredictionEngine
from domain_models import MarketQuote
from my_ai_brain import TerminatAI


class MaintenanceTypeFixTests(TestCase):
    def test_unknown_1xbet_market_is_not_settleable(self) -> None:
        for group_id, event_type in (
            (119, 5869),
            (119, 5870),
            (2663, 196),
            (2665, 191),
            (2854, 3829),
            (8863, 8617),
        ):
            quote = MarketQuote(
                key=f"market:{group_id}:{event_type}:",
                label=f"Groupe {group_id}, type {event_type}",
                group_id=group_id,
                event_type=event_type,
                odds=1.50,
                threshold=0.5,
            )

            self.assertFalse(
                TerminatAI._is_settleable_regulation_market(quote)
            )

    def test_normalizes_match_json_and_skips_non_object_entries(self) -> None:
        matches = _normalize_match_records(
            [{"game_id": 1}, "invalid", {"game_id": 2}], "test input"
        )

        self.assertEqual(matches, [{"game_id": 1}, {"game_id": 2}])

    def test_quantitative_prediction_preserves_valid_sample_counts(self) -> None:
        prediction = _safe_quantitative_prediction(
            {
                "status": "ok",
                "samples": {
                    "team1": 4,
                    "team2": None,
                    "unexpected": 9,
                    "invalid_bool": True,
                },
            }
        )

        self.assertIsNotNone(prediction)
        self.assertEqual(prediction["samples"], {"team1": 4})

    def test_prediction_engine_handles_missing_sport_id(self) -> None:
        result = MatchPredictionEngine.__new__(MatchPredictionEngine).predict({}, [])

        self.assertEqual(result["status"], "unsupported_sport")
