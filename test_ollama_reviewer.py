import io
import json
import unittest
from unittest.mock import patch

from ollama_reviewer import OllamaMatchReviewer


def json_response(value):
    return io.BytesIO(json.dumps(value).encode("utf-8"))


class OllamaMatchReviewerTests(unittest.TestCase):
    @patch("ollama_reviewer.urlopen")
    def test_compares_all_candidates_and_preserves_1xbet_market_data(self, urlopen):
        urlopen.side_effect = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_keys": ["market:0"],
                                "reason": "Candidat du premier lot.",
                            }
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_keys": ["market:12"],
                                "reason": "Candidat du second lot.",
                            }
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_keys": ["market:24"],
                                "reason": "Candidat du troisième lot.",
                            }
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_keys": ["corners:total:over:8.5"],
                                "reason": "Candidat du quatrième lot.",
                            }
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_key": "corners:total:over:8.5",
                                "reason": "La fréquence récente soutient cette ligne.",
                            }
                        )
                    }
                }
            ),
        ]
        reviewer = OllamaMatchReviewer()
        candidates = [
            {
                "market_key": f"market:{index}",
                "label": f"Marché {index}",
                "odds": 1.7,
                "ticket_eligible": True,
            }
            for index in range(40)
        ]
        candidates[-1]["market_key"] = "corners:total:over:8.5"

        result = reviewer.analyze_match(
            {
                "sport": "Football",
                "odds_source": "1xBet API",
                "match_statistics": {"corners": {"team1_average": 5.2}},
                "sports_prediction_model": {
                    "status": "ok",
                    "match_result": {
                        "home": 0.52,
                        "draw": 0.24,
                        "away": 0.24,
                    },
                    "history": {
                        "home_matches": 8,
                        "away_matches": 9,
                        "h2h_matches": 2,
                    },
                    "metrics": {"accuracy": 0.358},
                },
            },
            candidates,
        )

        self.assertEqual(result.market_key, "corners:total:over:8.5")
        batch_request = urlopen.call_args_list[1].args[0]
        batch_payload = json.loads(batch_request.data.decode("utf-8"))
        self.assertEqual(
            batch_payload["format"]["properties"]["market_keys"]["maxItems"],
            3,
        )
        final_request = urlopen.call_args_list[5].args[0]
        payload = json.loads(final_request.data.decode("utf-8"))
        batch_prompt = batch_payload["messages"][1]["content"]
        batch_prompt_data = json.loads(
            batch_prompt.split("Données JSON:\n", 1)[1]
        )
        prompt = payload["messages"][1]["content"]
        prompt_data = json.loads(prompt.split("Données JSON:\n", 1)[1])
        self.assertEqual(len(batch_prompt_data["available_markets"]), 12)
        self.assertEqual(len(prompt_data["available_markets"]), 4)
        self.assertEqual(prompt_data["match"]["odds_source"], "1xBet API")
        self.assertEqual(
            prompt_data["sports_prediction_model_knowledge"]["source"],
            "SRock44/sports-prediction-model",
        )
        self.assertEqual(
            prompt_data["sports_prediction_model"]["match_result"]["home"],
            0.52,
        )
        self.assertIn("historique", payload["messages"][0]["content"])
        self.assertFalse(payload["think"])
        self.assertEqual(payload["options"]["num_ctx"], 4096)

    @patch("ollama_reviewer.urlopen")
    def test_ollama_can_select_a_market_rejected_by_local_filters(self, urlopen):
        urlopen.side_effect = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_keys": ["approved"],
                                "reason": "Candidat admissible",
                            }
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_key": "blocked",
                                "reason": "Ollama estime que les preuves suffisent.",
                            }
                        )
                    }
                }
            ),
        ]
        reviewer = OllamaMatchReviewer()

        result = reviewer.analyze_match(
            {},
            [
                {
                    "market_key": "blocked",
                    "label": "Rejeté localement",
                    "ticket_eligible": False,
                    "rejection_reasons": ["confidence"],
                },
                {
                    "market_key": "approved",
                    "label": "Admissible",
                    "ticket_eligible": True,
                },
            ],
        )

        self.assertEqual(result.market_key, "blocked")

    @patch("ollama_reviewer.urlopen")
    def test_analyzes_every_candidate_in_batches_before_final_selection(self, urlopen):
        responses = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
        ]
        candidates = [
            {
                "market_key": f"market:{index}",
                "label": f"Marché {index}",
                "odds": 1.8,
                "ticket_eligible": True,
            }
            for index in range(128)
        ]
        for index in (11, 23, 35, 47, 59, 71, 83, 95, 107, 119, 127):
            responses.append(
                json_response(
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "market_keys": [f"market:{index}"],
                                    "reason": "Meilleur candidat du lot",
                                }
                            )
                        }
                    }
                )
            )
        responses.append(
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_key": "market:127",
                                "reason": "Meilleur candidat global",
                            }
                        )
                    }
                }
            )
        )
        urlopen.side_effect = responses
        reviewer = OllamaMatchReviewer()

        result = reviewer.analyze_match({}, candidates)

        self.assertEqual(result.market_key, "market:127")
        self.assertEqual(urlopen.call_count, 13)
        batch_sizes = []
        for call in urlopen.call_args_list[1:12]:
            payload = json.loads(call.args[0].data.decode("utf-8"))
            prompt = payload["messages"][1]["content"]
            prompt_data = json.loads(prompt.split("Données JSON:\n", 1)[1])
            batch_sizes.append(len(prompt_data["available_markets"]))
        self.assertEqual(batch_sizes, [12] * 10 + [8])

    @patch("ollama_reviewer.urlopen")
    def test_requires_the_exact_local_model_without_downloading(self, urlopen):
        urlopen.return_value = json_response({"models": []})

        with self.assertRaisesRegex(RuntimeError, "ollama pull qwen3:0.6b"):
            OllamaMatchReviewer()

        self.assertEqual(urlopen.call_count, 1)

    def test_refuses_remote_ollama_endpoints(self):
        with self.assertRaisesRegex(ValueError, "URL HTTP locale"):
            OllamaMatchReviewer(base_url="https://example.test")

    @patch("ollama_reviewer.urlopen")
    def test_rejects_invalid_json_from_model(self, urlopen):
        urlopen.side_effect = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
            json_response({"message": {"content": "not json"}}),
        ]
        reviewer = OllamaMatchReviewer()

        with self.assertRaisesRegex(RuntimeError, "JSON invalide"):
            reviewer.analyze_match(
                {},
                [
                    {
                        "market_key": "approved",
                        "label": "Admissible",
                        "ticket_eligible": True,
                    }
                ],
            )

    @patch("ollama_reviewer.urlopen")
    def test_accepts_json_wrapped_in_markdown_fence(self, urlopen):
        urlopen.side_effect = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
            json_response(
                {
                    "message": {
                        "content": (
                            "```json\n"
                            '{"market_keys": ["approved"], "reason": "Candidat retenu"}'
                            "\n```"
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": (
                            "```json\n"
                            '{"market_key": "approved", "reason": "Sélection finale"}'
                            "\n```"
                        )
                    }
                }
            ),
        ]
        reviewer = OllamaMatchReviewer()

        result = reviewer.analyze_match(
            {},
            [
                {
                    "market_key": "approved",
                    "label": "Admissible",
                    "ticket_eligible": True,
                }
            ],
        )

        self.assertEqual(result.market_key, "approved")

    @patch("ollama_reviewer.urlopen")
    def test_recovers_valid_market_keys_from_truncated_json(self, urlopen):
        urlopen.side_effect = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
            json_response(
                {
                    "message": {
                        "content": (
                            '{\n  "market_keys": ["approved"],\n'
                            '  "reason": "Analyse tronquée'
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": (
                            '{\n  "market_key": "approved",\n'
                            '  "reason": "Sélection tronquée'
                        )
                    }
                }
            ),
        ]
        reviewer = OllamaMatchReviewer()

        result = reviewer.analyze_match(
            {},
            [
                {
                    "market_key": "approved",
                    "label": "Admissible",
                    "ticket_eligible": True,
                }
            ],
        )

        self.assertEqual(result.market_key, "approved")

    @patch("ollama_reviewer.urlopen")
    def test_final_abstention_falls_back_to_the_best_ranked_candidate(self, urlopen):
        urlopen.side_effect = [
            json_response({"models": [{"name": "qwen3:0.6b"}]}),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_keys": ["winner:1"],
                                "reason": "Meilleur candidat.",
                            }
                        )
                    }
                }
            ),
            json_response(
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "market_key": "__ABSTAIN__",
                                "reason": "Données insuffisantes.",
                            }
                        )
                    }
                }
            ),
        ]
        reviewer = OllamaMatchReviewer()

        result = reviewer.analyze_match(
            {},
            [
                {
                    "market_key": "winner:1",
                    "label": "Domicile gagne",
                    "ticket_eligible": True,
                }
            ],
        )

        self.assertEqual(result.market_key, "winner:1")
        self.assertIn("meilleur candidat classé", result.reason)


if __name__ == "__main__":
    unittest.main()
