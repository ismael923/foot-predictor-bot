import unittest
from types import SimpleNamespace
from unittest.mock import patch

from football_ou_model import FootballOUModel, MODEL_FEATURES


class FakeDataFrame:
    def __init__(self, rows, columns) -> None:
        self.rows = rows
        self.columns = columns


class FakeModel:
    feature_names_in_ = MODEL_FEATURES
    classes_ = [1, 0]

    def __init__(self) -> None:
        self.frame = None

    def predict_proba(self, frame):
        self.frame = frame
        return [[0.73, 0.27]]


class FootballOUModelTests(unittest.TestCase):
    def test_prediction_aligns_features_and_maps_model_classes(self):
        model = FakeModel()
        features = {
            "history": {"ready": True, "home_matches": 8, "away_matches": 8},
            "market": {"q_over_25": 0.55},
            "home": {"matches": 8},
            "away": {"matches": 8},
            "model_features": {
                name: float(index) for index, name in enumerate(MODEL_FEATURES)
            },
        }
        with (
            patch("joblib.load", return_value=model),
            patch("football_ou_model.build_pre_match_features", return_value=features),
            patch.dict("sys.modules", {"pandas": SimpleNamespace(DataFrame=FakeDataFrame)}),
        ):
            predictor = FootballOUModel(model_path="model_ou.joblib")
            predictor.load()
            result = predictor.predict(
                game_id=100,
                start_ts=1_800_000_000,
                home_team="Arsenal",
                away_team="Chelsea",
                over_odds=1.9,
                under_odds=1.9,
            )

        self.assertEqual(list(model.frame.columns), list(MODEL_FEATURES))
        self.assertEqual(model.frame.rows[0]["elo_diff"], 0.0)
        self.assertEqual(result["over_25_probability"], 0.73)
        self.assertEqual(result["under_25_probability"], 0.27)

    def test_model_does_not_predict_when_history_is_not_ready(self):
        model = FakeModel()
        features = {
            "history": {"ready": False, "home_matches": 1, "away_matches": 2},
            "market": {"q_over_25": 0.55},
            "home": {"matches": 1},
            "away": {"matches": 2},
            "model_features": {},
        }
        with (
            patch("joblib.load", return_value=model),
            patch("football_ou_model.build_pre_match_features", return_value=features),
            patch.dict("sys.modules", {"pandas": SimpleNamespace(DataFrame=FakeDataFrame)}),
        ):
            predictor = FootballOUModel(model_path="model_ou.joblib")
            predictor.load()
            result = predictor.predict(
                game_id=100,
                start_ts=1_800_000_000,
                home_team="Arsenal",
                away_team="Chelsea",
                over_odds=1.9,
                under_odds=1.9,
            )

        self.assertEqual(result["status"], "insufficient_history")
        self.assertIsNone(model.frame)

    def test_model_rejects_misaligned_feature_order(self):
        model = FakeModel()
        model.feature_names_in_ = tuple(reversed(MODEL_FEATURES))
        with (
            patch("joblib.load", return_value=model),
            patch.dict("sys.modules", {"pandas": SimpleNamespace(DataFrame=FakeDataFrame)}),
        ):
            predictor = FootballOUModel(model_path="model_ou.joblib")
            with self.assertRaisesRegex(ValueError, "huit variables"):
                predictor.load()


if __name__ == "__main__":
    unittest.main()
