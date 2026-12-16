from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import time

from football_collector import RealFootballCollector


class RealFootballCollectorRequestTests(TestCase):
    def setUp(self) -> None:
        self.collector = RealFootballCollector(
            "https://1xbet.com/service-api/feed",
            processor=object(),
        )
        self.collector._fallback_session = Mock()

    def test_removes_unsupported_sport_filters_from_feed_url(self) -> None:
        collector = RealFootballCollector(
            "https://1xbet.com/service-api/feed?sportId=3&sportIds=3&count=40",
            processor=object(),
            expected_sport_id=3,
        )

        query = parse_qs(urlsplit(collector._feed_url).query)

        self.assertNotIn("sportId", query)
        self.assertNotIn("sportIds", query)
        self.assertEqual(query["count"], ["40"])

    def test_multisport_mode_accepts_allowed_1xbet_sports(self) -> None:
        collector = RealFootballCollector(
            "https://1xbet.com/service-api/feed",
            processor=object(),
        )
        match = {
            "sport": {"id": 3, "name": "Basketball"},
            "liga": {"id": "nba", "name": "NBA"},
        }

        with patch(
            "football_collector.ALLOWED_SPORT_IDS",
            frozenset({"1", "3", "4", "5"}),
        ):
            self.assertTrue(collector._is_target_match(match))

        self.assertFalse(collector._football_features_enabled)

    def test_tries_mirror_after_primary_http_error(self) -> None:
        response = SimpleNamespace(status_code=200, headers={})

        def get(url: str, **kwargs: object) -> SimpleNamespace:
            if "1xbet.mobi" in url:
                return response
            return SimpleNamespace(status_code=403, headers={})

        self.collector._session = Mock()
        self.collector._session.get.side_effect = get

        result = self.collector._request_with_retry(
            "https://1xbet.com/service-api/feed",
            timeout=3,
        )

        self.assertIs(result, response)
        self.assertEqual(self.collector._preferred_host, "1xbet.mobi")
        requested_hosts = [
            request.args[0]
            for request in self.collector._session.get.call_args_list
        ]
        self.assertEqual(
            requested_hosts,
            [
                "https://1xbet.com/service-api/feed",
                "https://1xbet.mobi/service-api/feed",
            ],
        )

    def test_started_match_is_not_promoted_to_live_without_confirmation(self) -> None:
        normalized = self.collector._normalize_match(
            {
                "_source": "1xbet",
                "sport": {"id": 1, "name": "Football"},
                "opponent1": {"fullName": "Team A"},
                "opponent2": {"fullName": "Team B"},
                "start_ts": time.time() - 120,
                "nonStarted": True,
            }
        )

        self.assertEqual(normalized["status"], "PRE-MATCH")
        self.assertFalse(normalized["status_estimated"])

    def test_preserves_caller_headers_across_retries(self) -> None:
        response = SimpleNamespace(status_code=200, headers={})

        def get(url: str, **kwargs: object) -> SimpleNamespace:
            mobi_requests = sum(
                "1xbet.mobi" in request.args[0]
                for request in self.collector._session.get.call_args_list
            )
            if "1xbet.mobi" in url and mobi_requests > 1:
                return response
            return SimpleNamespace(status_code=503, headers={})

        self.collector._session = Mock()
        self.collector._session.get.side_effect = get
        self.collector._fallback_session.get.return_value = SimpleNamespace(
            status_code=503,
            headers={},
        )

        result = self.collector._request_with_retry(
            "https://1xbet.mobi/service-api/feed",
            headers={"Authorization": "Bearer test", "X-Custom": "kept"},
            timeout=3,
        )

        self.assertIs(result, response)
        calls = self.collector._session.get.call_args_list
        self.assertGreater(len(calls), 3)
        for request in calls:
            headers = request.kwargs["headers"]
            self.assertEqual(headers["Authorization"], "Bearer test")
            self.assertEqual(headers["X-Custom"], "kept")
