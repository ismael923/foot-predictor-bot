from unittest import TestCase
from unittest.mock import Mock

from espn_collector import ESPNCollector, _normalize_espn_event
from football_history_features import MIN_TEAM_MATCHES
from livescore_results import normalize_team_name
from sports_prediction_model import MIN_TRAINING_SAMPLES


class ESPNHistoryResearchTests(TestCase):
    def test_normalizes_and_labels_available_provider_odds(self) -> None:
        match = _normalize_espn_event(
            {
                "id": "event-1",
                "date": "2030-01-01T20:00:00Z",
                "competitions": [
                    {
                        "id": "competition-1",
                        "date": "2030-01-01T20:00:00Z",
                        "competitors": [
                            {
                                "homeAway": "home",
                                "team": {"displayName": "Lorient"},
                            },
                            {
                                "homeAway": "away",
                                "team": {"displayName": "Lille"},
                            },
                        ],
                        "status": {"type": {"state": "pre"}},
                        "odds": [
                            {
                                "provider": {"name": "DraftKings"},
                                "moneyline": {
                                    "home": {"close": {"odds": "-110"}},
                                    "draw": {"close": {"odds": "+250"}},
                                    "away": {"close": {"odds": "+180"}},
                                },
                            }
                        ],
                    }
                ],
            },
            1,
            "Football",
            "Ligue 1",
        )

        self.assertIsNotNone(match)
        self.assertEqual(match["_source"], "espn")
        self.assertEqual(match["_odds_source"], "ESPN / DraftKings")
        self.assertTrue(match["eventGroups"])

    def test_normalizes_live_clock_and_period(self) -> None:
        match = _normalize_espn_event(
            {
                "id": "event-live",
                "competitions": [
                    {
                        "competitors": [
                            {"homeAway": "home", "team": {"displayName": "Lorient"}},
                            {"homeAway": "away", "team": {"displayName": "Lille"}},
                        ],
                        "status": {
                            "displayClock": "34:12",
                            "period": 2,
                            "type": {"state": "in", "detail": "2nd Half"},
                        },
                    }
                ],
            },
            1,
            "Football",
            "Ligue 1",
        )

        self.assertIsNotNone(match)
        self.assertEqual(match["status"], "LIVE")
        self.assertEqual(match["statusLineStr"], "P2 · 34:12")

    def test_researches_real_results_when_a_team_lacks_recent_history(self) -> None:
        class HistoryRepository:
            team_counts = {
                normalize_team_name("Home FC"): 2,
                normalize_team_name("Away FC"): 3,
            }
            lookups: list[tuple[tuple[str, str], int, int]] = []

            def get_team_finished_match_counts(
                self,
                team_names: tuple[str, str],
                before_ts: int,
                sport_id: int,
            ) -> dict[str, int]:
                self.lookups.append((team_names, before_ts, sport_id))
                return dict(self.team_counts)

        repository = HistoryRepository()

        class Processor:
            _history_repository = repository

            def process_finished_game_event(self, match: dict[str, object]) -> bool:
                if match.get("team1") != "Home FC":
                    raise AssertionError("Le résultat doit concerner une équipe recherchée")
                repository.team_counts[normalize_team_name("Home FC")] += 1
                return True

        collector = ESPNCollector(processor=Processor())
        collector._fetch_historical_matches = Mock(
            return_value=[
                {
                    "status": "FINISHED",
                    "_score_confirmed": True,
                    "team1": "Home FC",
                    "team2": "Other FC",
                    "game_id": "confirmed",
                },
                {
                    "status": "FINISHED",
                    "_score_confirmed": False,
                    "team1": "Home FC",
                    "team2": "Away FC",
                    "game_id": "unconfirmed",
                },
            ]
        )

        processed = collector._research_team_history_if_needed(
            {
                "team1": "Home FC",
                "team2": "Away FC",
                "startTs": "2026-12-13T00:00:00Z",
            },
            "eng.1",
        )

        self.assertEqual(processed, 1)
        self.assertEqual(
            repository.team_counts[normalize_team_name("Home FC")],
            MIN_TEAM_MATCHES,
        )
        self.assertEqual(repository.lookups[0][2], 1)
        collector._fetch_historical_matches.assert_called_once()
        self.assertEqual(
            collector._fetch_historical_matches.call_args.kwargs["league_slug"],
            "eng.1",
        )

    def test_fetches_only_confirmed_results_until_history_is_sufficient(self) -> None:
        class HistoryRepository:
            count = MIN_TRAINING_SAMPLES - 1

            def get_finished_match_count(self, sport_id: int) -> int:
                self.assert_sport_id = sport_id
                return self.count

        repository = HistoryRepository()

        class Processor:
            _history_repository = repository

            def process_finished_game_event(self, match: dict[str, object]) -> bool:
                if match.get("status") != "FINISHED":
                    raise AssertionError("Un seul résultat terminé est accepté")
                repository.count += 1
                return True

        collector = ESPNCollector(processor=Processor())
        collector._fetch_historical_matches = Mock(
            return_value=[
                {"status": "FINISHED", "_score_confirmed": True, "game_id": "real"},
                {"status": "FINISHED", "_score_confirmed": False, "game_id": "unknown"},
            ]
        )

        processed = collector._research_football_history_if_needed()

        self.assertEqual(processed, 1)
        self.assertEqual(repository.count, MIN_TRAINING_SAMPLES)
        self.assertEqual(repository.assert_sport_id, 1)
        collector._fetch_historical_matches.assert_called_once()

    def test_skips_external_research_when_enough_history_exists(self) -> None:
        repository = Mock()
        repository.get_finished_match_count.return_value = MIN_TRAINING_SAMPLES
        processor = Mock()
        processor._history_repository = repository
        collector = ESPNCollector(processor=processor)
        collector._fetch_historical_matches = Mock()

        self.assertEqual(collector._research_football_history_if_needed(), 0)
        collector._fetch_historical_matches.assert_not_called()
