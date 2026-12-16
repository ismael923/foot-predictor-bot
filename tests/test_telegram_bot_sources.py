from unittest import TestCase
from unittest.mock import Mock, patch
import json
import os
from urllib.parse import parse_qs

from telegram_bot import GameEventProcessor, send_message


class TelegramDeliveryTests(TestCase):
    class _Response:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def __enter__(self) -> "TelegramDeliveryTests._Response":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def test_retries_html_rejection_as_plain_text(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "42"},
            ),
            patch("telegram_bot._temporarily_force_ipv4", return_value=lambda: None),
            patch(
                "telegram_bot.urlopen",
                side_effect=[
                    self._Response(
                        {
                            "ok": False,
                            "error_code": 400,
                            "description": "Can't parse entities: unsupported start tag",
                        }
                    ),
                    self._Response({"ok": True}),
                ],
            ) as urlopen,
        ):
            sent = send_message("<b>Match &amp; analyse</b>")

        self.assertTrue(sent)
        fallback_request = urlopen.call_args_list[1].args[0]
        fallback_payload = parse_qs(fallback_request.data.decode("utf-8"))
        self.assertEqual(fallback_payload["text"], ["Match & analyse"])
        self.assertNotIn("parse_mode", fallback_payload)

    def test_splits_oversized_plain_fallback_into_telegram_safe_chunks(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "42"},
            ),
            patch("telegram_bot._temporarily_force_ipv4", return_value=lambda: None),
            patch(
                "telegram_bot.urlopen",
                side_effect=[
                    self._Response(
                        {
                            "ok": False,
                            "error_code": 400,
                            "description": "Bad Request: message is too long",
                        }
                    ),
                    self._Response({"ok": True}),
                    self._Response({"ok": True}),
                ],
            ) as urlopen,
        ):
            sent = send_message("<b>" + ("x" * 5000) + "</b>")

        self.assertTrue(sent)
        self.assertEqual(urlopen.call_count, 3)
        fallback_texts = [
            parse_qs(call.args[0].data.decode("utf-8"))["text"][0]
            for call in urlopen.call_args_list[1:]
        ]
        self.assertEqual(len(fallback_texts), 2)
        self.assertEqual("".join(fallback_texts), "x" * 5000)
        self.assertTrue(
            all(
                len(chunk.encode("utf-16-le")) // 2 <= 4000
                for chunk in fallback_texts
            )
        )


class SourceDeduplicationTests(TestCase):
    def test_ollama_skips_espn_markets_without_confirmed_odds_source(self) -> None:
        reviewer = Mock()
        processor = GameEventProcessor(ollama_reviewer=reviewer)
        candidate = {
            "market_key": "winner:home",
            "label": "Victoire Lorient",
            "odds": 2.0,
            "group_id": 1,
            "event_type": 1,
            "qualified": True,
        }
        review = {
            "approved": False,
            "decision": None,
            "evaluated_markets": [candidate],
        }

        processor._consult_external_reviewers(
            review,
            {"_source": "espn", "team1": "Lorient", "team2": "Lille"},
            "PRE-MATCH",
            "espn_1_competition-1",
            {},
            [candidate],
            [candidate],
        )

        reviewer.analyze_match.assert_not_called()
        self.assertFalse(review["approved"])
        self.assertIn("Source des cotes non confirmée", review["reason"])

    def test_ollama_rejects_draftkings_odds_when_only_1xbet_is_allowed(self) -> None:
        reviewer = Mock()
        reviewer.analyze_match.return_value = {
            "market_key": "winner:home",
            "reason": "Éléments statistiques concordants",
        }
        processor = GameEventProcessor(ollama_reviewer=reviewer)
        candidate = {
            "market_key": "winner:home",
            "label": "Victoire Lorient",
            "odds": 2.0,
            "group_id": 1,
            "event_type": 1,
            "qualified": True,
        }
        review = {
            "approved": False,
            "decision": None,
            "evaluated_markets": [candidate],
        }

        processor._consult_external_reviewers(
            review,
            {
                "_source": "espn",
                "_odds_source": "ESPN / DraftKings",
                "team1": "Lorient",
                "team2": "Lille",
            },
            "PRE-MATCH",
            "espn_1_competition-1",
            {},
            [candidate],
            [candidate],
        )

        reviewer.analyze_match.assert_not_called()
        self.assertFalse(review["approved"])
        self.assertIn("Source des cotes non confirmée", review["reason"])

    def _run_ollama_abstention(
        self,
        candidate: dict[str, object],
        reason: str,
    ) -> dict[str, object]:
        reviewer = Mock()
        reviewer.analyze_match.return_value = {
            "market_key": None,
            "reason": reason,
        }
        processor = GameEventProcessor(ollama_reviewer=reviewer)
        review: dict[str, object] = {
            "approved": False,
            "decision": None,
            "evaluated_markets": [candidate],
        }
        processor._consult_external_reviewers(
            review,
            {"_source": "1xbet", "team1": "Lorient", "team2": "Lille"},
            "PRE-MATCH",
            "xbet-match-1",
            {},
            [candidate],
            [candidate],
        )
        return review

    def test_generic_ollama_abstention_uses_qualified_1xbet_market(self) -> None:
        candidate: dict[str, object] = {
            "market_key": "winner:home",
            "label": "Victoire Lorient",
            "odds": 2.0,
            "qualified": True,
        }

        review = self._run_ollama_abstention(
            candidate,
            "Aucun marché n'a été retenu après analyse complète",
        )

        self.assertTrue(review["approved"])
        self.assertEqual(review["decision"], candidate)
        self.assertEqual(
            review["selection_source"],
            "Terminat-AI (repli après abstention Ollama)",
        )

    def test_ollama_data_abstention_keeps_ticket_blocked(self) -> None:
        candidate: dict[str, object] = {
            "market_key": "winner:home",
            "label": "Victoire Lorient",
            "odds": 2.0,
            "qualified": True,
        }

        review = self._run_ollama_abstention(candidate, "Données insuffisantes")

        self.assertFalse(review["approved"])
        self.assertIsNone(review["decision"])

    def test_critical_odds_anomaly_blocks_local_fallback(self) -> None:
        candidate: dict[str, object] = {
            "market_key": "winner:home",
            "label": "Victoire Lorient",
            "odds": 1001.0,
            "qualified": True,
        }

        review = self._run_ollama_abstention(
            candidate,
            "Aucun marché n'a été retenu après analyse complète",
        )

        self.assertFalse(review["approved"])
        self.assertIsNone(review["decision"])

    def test_ollama_does_not_review_untrusted_espn_markets(self) -> None:
        reviewer = Mock()
        reviewer.analyze_match.return_value = {
            "market_key": "winner:home",
            "reason": "Choix du favori",
        }
        processor = GameEventProcessor(ollama_reviewer=reviewer)
        candidate = {
            "market_key": "winner:home",
            "label": "Victoire Lorient",
            "odds": 2.0,
            "group_id": 1,
            "event_type": 1,
            "qualified": False,
        }
        review = {
            "approved": False,
            "decision": None,
            "evaluated_markets": [candidate],
        }

        processor._consult_external_reviewers(
            review,
            {
                "_source": "espn",
                "_odds_source": "ESPN / DraftKings",
                "team1": "Lorient",
                "team2": "Lille",
            },
            "PRE-MATCH",
            "espn_1_competition-1",
            {},
            [],
            [candidate],
        )

        reviewer.analyze_match.assert_not_called()
        self.assertFalse(review["approved"])
        self.assertIsNone(review["decision"])

    def test_ignores_espn_fallback_instead_of_treating_its_odds_as_1xbet(self) -> None:
        history = Mock()
        history.find_duplicate_source_match.return_value = (
            "xbet-match-1",
            "1xbet",
        )
        processor = GameEventProcessor(history_repository=history)
        processor._record_history = Mock()

        with patch("telegram_bot.analyze_game_event", return_value=object()):
            sent = processor.process_game_event(
                {
                    "id": "espn_1_match-1",
                    "team1": "Home FC",
                    "team2": "Away FC",
                    "nonStarted": True,
                    "timer": {"timeRun": False},
                    "scores": {"scoreOpp1": 0, "scoreOpp2": 0},
                    "eventGroups": [],
                    "_source": "espn",
                    "_sport_id": 1,
                }
            )

        self.assertFalse(sent)
        processor._record_history.assert_not_called()
        self.assertNotIn("xbet-match-1", processor._processed_match_ids)

    def test_final_livescore_sends_only_newly_settled_results(self) -> None:
        history = Mock()
        history.record_livescore_event.return_value = {
            "event_id": "final-event-1",
            "game_id": "xbet-match-1",
            "team1": "Rennes",
            "team2": "Nantes",
            "status": "RECONCILED",
            "result_status": "FINISHED",
            "score1": 2,
            "score2": 0,
        }
        history.settle_sent_predictions_with_results.side_effect = [
            [
                {
                    "market_label": "Victoire Rennes",
                    "odds": 2.4,
                    "prediction_status": "WON",
                }
            ],
            [],
        ]
        sender = Mock(return_value=True)
        processor = GameEventProcessor(sender=sender, history_repository=history)
        event = {"event_id": "final-event-1"}

        processor.process_livescore_event(event)
        processor.process_livescore_event(event)

        sender.assert_called_once()
        message = sender.call_args.args[0]
        self.assertIn("Rennes 2–0 Nantes", message)
        self.assertIn("Victoire Rennes", message)
        self.assertIn("GAGNÉ", message)
        self.assertIn("@2.40", message)
