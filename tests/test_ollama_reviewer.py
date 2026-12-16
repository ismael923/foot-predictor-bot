from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from market_selection import validate_market_selection
from ollama_reviewer import OllamaMatchReviewer, audit_1xbet_odds


class OllamaStartupTests(TestCase):
    def test_api_discovery_uses_a_bounded_timeout_and_warmup_loads_model(self) -> None:
        with patch.object(
            OllamaMatchReviewer,
            "_request",
            autospec=True,
            side_effect=[
                {"models": [{"name": "qwen3:0.6b"}]},
                {"models": []},
                {"message": {"content": "OK"}},
                {
                    "models": [
                        {"name": "qwen3:0.6b"},
                        {"name": "qwen3:1.7b"},
                    ]
                },
            ],
        ) as request:
            reviewer = OllamaMatchReviewer(
                timeout_seconds=180.0,
                startup_timeout_seconds=600.0,
            )
            reviewer.warmup()
            loaded_models = reviewer.get_loaded_models()

        self.assertEqual(request.call_args_list[0].kwargs["timeout_seconds"], 30.0)
        self.assertEqual(request.call_args_list[1].args[1], "/api/ps")
        warmup_payload = request.call_args_list[2].args[2]
        self.assertEqual(request.call_args_list[2].args[1], "/api/chat")
        self.assertEqual(request.call_args_list[2].kwargs["timeout_seconds"], 600.0)
        self.assertEqual(warmup_payload["keep_alive"], -1)
        self.assertEqual(warmup_payload["options"]["num_predict"], 4)
        self.assertEqual(
            loaded_models,
            {"qwen3:0.6b", "qwen3:1.7b"},
        )

    def test_api_discovery_honors_startup_timeout_longer_than_180_seconds(self) -> None:
        with (
            patch.object(
                OllamaMatchReviewer,
                "_probe_local_server",
                return_value=True,
            ),
            patch.object(
                OllamaMatchReviewer,
                "_request",
                autospec=True,
                side_effect=[
                    TimeoutError("Ollama API is still loading"),
                    {"models": [{"name": "qwen3:0.6b"}]},
                ],
            ) as request,
            patch(
                "ollama_reviewer.time.monotonic",
                side_effect=[0.0, 0.0, 0.0, 181.0],
            ),
            patch("ollama_reviewer.time.sleep"),
        ):
            OllamaMatchReviewer(startup_timeout_seconds=300.0)

        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].kwargs["timeout_seconds"], 30.0)

    def test_api_discovery_retries_transient_server_errors(self) -> None:
        unavailable = HTTPError(
            "http://127.0.0.1:11434/api/tags",
            500,
            "Ollama is starting",
            hdrs=None,
            fp=None,
        )
        with (
            patch.object(
                OllamaMatchReviewer,
                "_request",
                autospec=True,
                side_effect=[
                    unavailable,
                    {"models": [{"name": "qwen3:0.6b"}]},
                ],
            ) as request,
            patch("ollama_reviewer.time.monotonic", return_value=0.0),
            patch("ollama_reviewer.time.sleep") as sleep,
        ):
            OllamaMatchReviewer(model="qwen3:0.6b")

        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_market_response_schema_only_allows_available_keys(self) -> None:
        candidates = [
            {"market_key": "winner:home", "odds": 2.0},
            {"market_key": "winner:away", "odds": 3.0},
        ]
        with patch.object(
            OllamaMatchReviewer,
            "_request",
            autospec=True,
            return_value={"models": [{"name": "qwen3:0.6b"}]},
        ):
            reviewer = OllamaMatchReviewer()
            payload = reviewer._chat_payload(
                {},
                candidates,
                batch_mode=False,
                num_predict=80,
            )

        allowed_keys = payload["format"]["properties"]["market_key"]["enum"]
        self.assertEqual(set(allowed_keys), {"winner:home", "winner:away", "__ABSTAIN__"})

    def test_unknown_market_key_becomes_abstention(self) -> None:
        selection = validate_market_selection(
            {"market_key": "winner:unknown", "reason": "sélection IA"},
            frozenset({"winner:home"}),
        )

        self.assertIsNone(selection.market_key)
        self.assertIn("absente", selection.reason)

    def test_double_chance_outcomes_are_not_treated_as_exclusive(self) -> None:
        audit = audit_1xbet_odds(
            [
                {"market_key": "double-chance:home_draw", "odds": 1.5},
                {"market_key": "double-chance:draw_away", "odds": 1.5},
            ]
        )

        self.assertFalse(audit["severe"])
        self.assertEqual(audit["anomalies"], [])

    def test_warmup_skips_inference_when_model_is_already_loaded(self) -> None:
        with patch.object(
            OllamaMatchReviewer,
            "_request",
            autospec=True,
            side_effect=[
                {"models": [{"name": "qwen3:0.6b"}]},
                {"models": [{"name": "qwen3:0.6b"}]},
            ],
        ) as request:
            reviewer = OllamaMatchReviewer(model="qwen3:0.6b")
            reviewer.warmup()

        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].args[1], "/api/ps")
