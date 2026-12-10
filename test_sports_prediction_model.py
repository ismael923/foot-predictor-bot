import json
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from sports_prediction_api import create_sports_prediction_app
from sports_prediction_model import SportsPredictionModel


class SportsPredictionModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(__file__).resolve().parent
        self.model_path = root / "artifacts" / "sports_prediction_model.joblib"
        self.history_path = root / "football_history.db"
        self.client = TestClient(
            TestServer(
                create_sports_prediction_app(
                    model_path=self.model_path,
                    history_db_path=self.history_path,
                )
            )
        )
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_health_reports_the_production_artifact(self):
        response = await self.client.get("/health")

        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["provider"], "sports-prediction-model")
        self.assertTrue(payload["trained_at"])

    async def test_predict_returns_calibrated_three_way_probabilities(self):
        response = await self.client.post(
            "/predict",
            json={
                "game_id": "sports-model-api-smoke",
                "start_ts": 1797000000,
                "home_team": "Toulouse",
                "away_team": "Stade Rennais",
            },
        )

        self.assertEqual(response.status, 200)
        payload = await response.json()
        probabilities = payload["match_result"]
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(set(probabilities), {"home", "draw", "away"})
        self.assertAlmostEqual(
            sum(probabilities.values()),
            1.0,
            places=6,
        )
        self.assertGreaterEqual(payload["history"]["home_matches"], 1)
        self.assertGreaterEqual(payload["history"]["away_matches"], 1)

    def test_artifact_metadata_matches_the_model_features(self):
        model = SportsPredictionModel(
            model_path=self.model_path,
            history_db_path=self.history_path,
        )
        model.load()
        metadata = json.loads(
            self.model_path.with_suffix(".json").read_text(encoding="utf-8")
        )

        self.assertEqual(metadata["target"], "football_1x2")
        self.assertEqual(metadata["samples"], 405)
        self.assertEqual(len(metadata["feature_names"]), 16)
        self.assertIn("logloss", metadata["metrics"])


if __name__ == "__main__":
    unittest.main()
