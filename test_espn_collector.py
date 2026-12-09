import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from espn_collector import (
    ESPNCollector,
    SPORT_TENNIS_ID,
    _is_stale_unfinished_event,
    _normalize_espn_event,
)


def _soccer_event():
    return {
        "id": "espn-soccer-event",
        "date": "2026-12-02T18:00:00Z",
        "status": {"type": {"state": "pre", "name": "Scheduled"}},
        "competitions": [
            {
                "id": "espn-soccer-competition",
                "date": "2026-12-02T18:00:00Z",
                "competitors": [
                    {
                        "homeAway": "home",
                        "score": "0",
                        "team": {"id": "home", "displayName": "Home"},
                    },
                    {
                        "homeAway": "away",
                        "score": "0",
                        "team": {"id": "away", "displayName": "Away"},
                    },
                ],
                "odds": [
                    {
                        "moneyline": {
                            "home": {"close": {"odds": "-160"}},
                            "draw": {"close": {"odds": "+330"}},
                            "away": {"close": {"odds": "+400"}},
                        },
                        "total": {
                            "over": {"close": {"odds": "-110", "line": "o3.5"}},
                            "under": {"close": {"odds": "-110", "line": "u3.5"}},
                        },
                        "overUnder": "3.5",
                    }
                ],
            }
        ],
    }


class ESPNCollectorTests(unittest.TestCase):
    def test_scoreboard_requests_current_utc_date_and_us_odds(self):
        collector = ESPNCollector(Mock())
        response = Mock()
        response.json.return_value = {"events": [{"id": "event-1"}]}
        collector._session = Mock()
        collector._session.get.return_value = response
        url = "https://site.api.espn.com/scoreboard"

        with patch("espn_collector.datetime") as datetime_mock:
            datetime_mock.now.return_value = datetime(
                2026, 12, 2, tzinfo=timezone.utc
            )
            events = collector._fetch_url(url)

        self.assertEqual(events, [{"id": "event-1"}])
        collector._session.get.assert_called_once_with(
            url,
            params={
                "dates": "20261202",
                "region": "us",
                "lang": "en",
                "limit": 1000,
            },
            timeout=15,
        )

    def test_soccer_normalization_includes_three_way_odds(self):
        normalized = _normalize_espn_event(
            _soccer_event(), 1, "Football", "Premier League"
        )

        self.assertIsNotNone(normalized)
        result_market = next(
            group for group in normalized["eventGroups"] if group["groupId"] == 1
        )
        self.assertEqual(
            [(event["type"], event["cf"]) for event in result_market["events"]],
            [(1, 1.625), (2, 4.3), (3, 5.0)],
        )
        self.assertEqual(
            normalized["eventGroups"][1]["groupId"],
            17,
        )

    def test_tennis_uses_competition_status_and_set_scores(self):
        event = {
            "id": "wta-event",
            "status": {"type": {"state": "pre"}},
        }
        competition = {
            "id": "tennis-match",
            "date": "2026-12-03T15:05:00Z",
            "status": {"type": {"state": "in"}},
            "competitors": [
                {
                    "homeAway": "home",
                    "score": None,
                    "athlete": {"displayName": "Player One"},
                    "linescores": [
                        {"value": 6, "winner": False},
                        {"value": 4},
                    ],
                },
                {
                    "homeAway": "away",
                    "score": None,
                    "athlete": {"displayName": "Player Two"},
                    "linescores": [
                        {"value": 7, "winner": True},
                        {"value": 4},
                    ],
                },
            ],
        }

        normalized = _normalize_espn_event(
            event,
            SPORT_TENNIS_ID,
            "Tennis",
            "WTA",
            comp_override=competition,
        )

        self.assertEqual(normalized["status"], "LIVE")
        self.assertEqual(normalized["scores"]["scoreOpp1"], 0)
        self.assertEqual(normalized["scores"]["scoreOpp2"], 1)

    def test_poll_once_sends_football_events_with_market_quotes_to_processor(self):
        processor = Mock()
        processor.process_game_event.return_value = True
        collector = ESPNCollector(processor)
        collector._context_enricher = None
        event = _soccer_event()
        collector._fetch_url = Mock(
            side_effect=lambda url: [event] if "/soccer/eng.1/" in url else []
        )

        with patch(
            "espn_collector.time.time",
            return_value=datetime(2026, 12, 2, 18, 30, tzinfo=timezone.utc).timestamp(),
        ):
            processed = collector.poll_once()

        self.assertEqual(processed, 1)
        processor.process_game_event.assert_called_once()
        normalized = processor.process_game_event.call_args.args[0]
        self.assertEqual(normalized["_source"], "espn")
        self.assertEqual(
            [item["type"] for item in normalized["eventGroups"][0]["events"]],
            [1, 2, 3],
        )

    def test_poll_once_skips_old_unfinished_events(self):
        processor = Mock()
        collector = ESPNCollector(processor)
        collector._context_enricher = None
        collector._fetch_url = Mock(
            side_effect=lambda url: [_soccer_event()]
            if "/soccer/eng.1/" in url
            else []
        )
        now = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc).timestamp()

        with patch("espn_collector.time.time", return_value=now):
            processed = collector.poll_once()

        self.assertEqual(processed, 0)
        processor.process_game_event.assert_not_called()

    def test_stale_finished_events_are_kept_for_result_settlement(self):
        match = {
            "status": "FINISHED",
            "isFinished": True,
            "startTs": "2026-12-01T10:00:00Z",
        }

        self.assertFalse(
            _is_stale_unfinished_event(
                match,
                now=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc).timestamp(),
            )
        )


if __name__ == "__main__":
    unittest.main()
