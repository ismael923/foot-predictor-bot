import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from groq_reviewer import GroqMatchReviewer
from market_selection import build_market_selection_prompt, shortlist_market_candidates


class GroqRateLimitError(Exception):
    status_code = 429


class GroqMatchReviewerTests(unittest.TestCase):
    def test_football_market_prompt_explains_regulation_time_rules(self):
        prompt = build_market_selection_prompt(
            {"sport": "Football"},
            [
                {
                    "market_key": "winner:1",
                    "label": "Domicile",
                    "ticket_eligible": True,
                }
            ],
        )

        self.assertIn("90 minutes et arrêts de jeu", prompt)
        self.assertIn("prolongations et tirs au but", prompt)
        self.assertIn("BTTS Oui", prompt)
        self.assertNotIn("RÈGLEMENT FOOTBALL", build_market_selection_prompt(
            {"sport": "Basketball"},
            [
                {
                    "market_key": "winner:1",
                    "label": "Domicile",
                    "ticket_eligible": True,
                }
            ],
        ))

    def test_football_ou_model_signal_reaches_all_groq_market_candidates(self):
        prediction = {
            "status": "ok",
            "over_25_probability": 0.72,
            "under_25_probability": 0.28,
            "history": {
                "ready": True,
                "home_matches": 8,
                "away_matches": 7,
            },
            "market": {"q_over_25": 0.56},
            "model_features": {
                "elo_diff": 60.0,
                "h_gf": 1.8,
                "h_ga": 0.9,
                "a_gf": 1.5,
                "a_ga": 1.2,
                "total_gf_potentiel": 3.3,
                "total_ga_potentiel": 2.1,
                "m_over_implicite": 0.55,
                "ignored": "not a model feature",
            },
        }
        prompt = build_market_selection_prompt(
            {
                "sport": "Football",
                "football_ou_prediction": prediction,
            },
            [
                {
                    "market_key": "winner:1",
                    "label": "Domicile",
                    "ticket_eligible": True,
                    "football_ou_model_context": {
                        "status": "ok",
                        "over_25_probability": 0.72,
                        "under_25_probability": 0.28,
                    },
                }
            ],
        )
        prompt_data = json.loads(prompt.split("Données JSON:\n", 1)[1])

        self.assertEqual(
            prompt_data["football_ou_prediction"]["over_25_probability"],
            0.72,
        )
        self.assertEqual(
            prompt_data["football_ou_prediction"]["model_features"]["elo_diff"],
            60.0,
        )
        self.assertNotIn(
            "ignored",
            prompt_data["football_ou_prediction"]["model_features"],
        )
        self.assertEqual(
            prompt_data["available_markets"][0]["football_ou_model_context"][
                "over_25_probability"
            ],
            0.72,
        )
        self.assertIn("jamais comme probabilité du 1X2", prompt)

    @patch("groq_reviewer.Groq")
    def test_web_search_does_not_fallback_after_rate_limit(self, groq):
        client = groq.return_value
        client.chat.completions.create.side_effect = GroqRateLimitError(
            "Rate limit reached"
        )
        reviewer = GroqMatchReviewer(api_key="test-key")

        with self.assertRaises(GroqRateLimitError):
            reviewer._search_web({})

        self.assertEqual(client.chat.completions.create.call_count, 1)

    @patch("groq_reviewer.Groq")
    def test_analysis_does_not_fallback_after_rate_limit(self, groq):
        client = groq.return_value
        client.chat.completions.create.side_effect = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Recherche vérifiée")
                    )
                ]
            ),
            GroqRateLimitError("Rate limit reached"),
        ]
        reviewer = GroqMatchReviewer(api_key="test-key")

        with self.assertRaises(GroqRateLimitError):
            reviewer.analyze_match(
                {},
                [{"market_key": "winner:1", "label": "Victoire équipe 1"}],
            )

        self.assertEqual(client.chat.completions.create.call_count, 2)

    @patch("groq_reviewer.Groq")
    def test_selects_only_a_supplied_candidate_without_sending_confidence(self, groq):
        client = groq.return_value
        client.chat.completions.create.side_effect = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                "Résultats récents vérifiés. "
                                "Source : https://example.test/match"
                            )
                        )
                    )
                ]
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "market_key": "total:9:5.5",
                                    "reason": "Historique cohérent",
                                }
                            )
                        )
                    )
                ]
            ),
        ]
        reviewer = GroqMatchReviewer(
            api_key="test-key",
            model="openai/gpt-oss-20b",
        )

        choice = reviewer.analyze_match(
            {
                "sport": "Basketball",
                "competition": "Championnat test",
                "start_time": "2026-01-03T18:00:00Z",
                "team1": "Home",
                "team2": "Away",
                "odds": 1.3,
                "terminat_ai_learning": {
                    "trained_matches": 1500,
                    "overall": {"average_goals": 7.2},
                },
                "external_context": {
                    "weather": {"conditions": "Pluie"},
                    "teams": {
                        "team1": {
                            "standing": {"rank": 1, "points": "28"},
                            "injuries": [{"player": "Joueur clé", "status": "Blessé"}],
                        }
                    },
                },
            },
            [
                {
                    "market_key": "total:9:5.5",
                    "label": "Plus de 5.5 buts",
                    "confidence_pct": 72.0,
                    "odds": 1.4,
                }
            ],
        )

        self.assertEqual(choice.market_key, "total:9:5.5")
        self.assertIn("Source :", choice.web_research)
        self.assertEqual(client.chat.completions.create.call_count, 2)
        web_request, selection_request = (
            call.kwargs
            for call in client.chat.completions.create.call_args_list
        )
        self.assertEqual(web_request["tools"], [{"type": "browser_search"}])
        self.assertEqual(web_request["tool_choice"], "required")
        request = selection_request
        self.assertEqual(request["model"], "openai/gpt-oss-20b")
        self.assertEqual(
            request["response_format"],
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "market_selection",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "market_key": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["market_key", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
        )
        self.assertEqual(request["reasoning_effort"], "low")
        self.assertEqual(request["max_completion_tokens"], 1024)
        prompt = request["messages"][1]["content"]
        prompt_data = json.loads(prompt.split("Données JSON:\n", 1)[1])
        self.assertEqual(
            prompt_data["terminat_ai_learning"]["trained_matches"], 1500
        )
        self.assertEqual(
            prompt_data["terminat_ai_learning"]["overall"]["average_goals"],
            7.2,
        )
        self.assertEqual(
            prompt_data["external_context"]["weather"]["conditions"],
            "Pluie",
        )
        self.assertEqual(prompt_data["match"]["sport"], "Basketball")
        self.assertEqual(
            prompt_data["match"]["competition"], "Championnat test"
        )
        self.assertIn("https://example.test/match", prompt_data["web_research"])
        self.assertNotIn('"confidence_pct"', json.dumps(prompt_data).lower())
        self.assertIn('"odds"', json.dumps(prompt_data).lower())
        self.assertIn(
            "gain net potentiel",
            request["messages"][0]["content"].lower(),
        )
        self.assertIn("pronostiqueur principal", request["messages"][0]["content"])

    @patch("groq_reviewer.Groq")
    def test_strict_schema_abstention_is_converted_to_none(self, groq):
        client = groq.return_value
        client.chat.completions.create.side_effect = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Aucune source fiable trouvée")
                    )
                ]
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "market_key": "__ABSTAIN__",
                                    "reason": "Données insuffisantes",
                                }
                            )
                        )
                    )
                ]
            ),
        ]
        reviewer = GroqMatchReviewer(api_key="test-key")

        selection = reviewer.analyze_match(
            {},
            [{"market_key": "winner:1", "label": "Victoire équipe 1"}],
        )

        self.assertIsNone(selection.market_key)
        self.assertEqual(selection.reason, "Données insuffisantes")

    @patch("groq_reviewer.Groq")
    def test_analyzes_every_supplied_market_without_a_fixed_shortlist(self, groq):
        client = groq.return_value
        client.chat.completions.create.side_effect = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Recherche Web vérifiée")
                    )
                ]
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "market_key": "market:39",
                                    "reason": "Données suffisantes",
                                }
                            )
                        )
                    )
                ]
            ),
        ]
        reviewer = GroqMatchReviewer(api_key="test-key")
        candidates = [
            {
                "market_key": f"market:{index}",
                "label": f"Marché {index}",
                "market_type": f"Famille {index % 4}",
                "odds": 1.2 + index / 100,
                "qualified": True,
                "ticket_eligible": True,
            }
            for index in range(40)
        ]

        result = reviewer.analyze_match({}, candidates)

        self.assertEqual(result.market_key, "market:39")
        prompt = client.chat.completions.create.call_args_list[1].kwargs[
            "messages"
        ][1]["content"]
        prompt_data = json.loads(prompt.split("Données JSON:\n", 1)[1])
        available_markets = prompt_data["available_markets"]
        self.assertEqual(len(available_markets), 40)
        self.assertEqual(
            [market["market_key"] for market in available_markets],
            [f"market:{index}" for index in range(40)],
        )

    def test_shortlist_preserves_eligible_diverse_market_groups(self):
        groups = [1, 2, 8, 14, 15, 17, 2270, 2866]
        candidates = [
            {
                "market_key": f"group:{group_id}",
                "group_id": group_id,
                "market_type": f"Famille {group_id}",
                "ticket_eligible": True,
                "odds": 1.8,
            }
            for group_id in groups
        ]
        candidates.extend(
            {
                "market_key": f"total:{index}",
                "group_id": 17,
                "market_type": "Total buts",
                "ticket_eligible": True,
                "odds": 1.8,
            }
            for index in range(10)
        )

        shortlist = shortlist_market_candidates(candidates, max_candidates=8)

        self.assertEqual(len(shortlist), 8)
        self.assertEqual(
            {candidate["group_id"] for candidate in shortlist},
            set(groups),
        )

    @patch("groq_reviewer.Groq")
    def test_rejects_a_market_not_in_the_supplied_candidates(self, groq):
        client = groq.return_value
        client.chat.completions.create.side_effect = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Source Web test")
                    )
                ]
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"market_key":"invented","reason":"test"}'
                        )
                    )
                ]
            ),
        ]
        reviewer = GroqMatchReviewer(api_key="test-key")

        with self.assertRaisesRegex(ValueError, "absent des candidats autorisés"):
            reviewer.analyze_match(
                {},
                [{"market_key": "total:9:5.5", "label": "Plus de 5.5"}],
            )

    def test_requires_an_api_key(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "GROQ_API_KEY"):
                GroqMatchReviewer()
