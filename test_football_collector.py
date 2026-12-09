import time
import unittest
from unittest.mock import Mock, patch

from football_collector import (
    DEFAULT_LEAGUE_IDS,
    FOOTBALL_CHAMPIONSHIPS,
    GAME_INFO_PATH,
    PREMATCH_GAME_EVENTS_PATH,
    RealFootballCollector,
    STATISTICS_PAGE_URL,
    configured_league_ids,
)
from football_context import FootballContextProvider
from livescore_results import parse_livescore_events, team_names_match


class RealFootballCollectorTests(unittest.TestCase):
    def test_request_with_retry_retries_500_and_preserves_request_id(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        unavailable = Mock(status_code=503, headers={"Retry-After": "0"})
        available = Mock(status_code=200, headers={})
        collector._session = Mock()
        collector._session.get.side_effect = [unavailable, available]

        with patch("football_collector.time.sleep") as sleep:
            response = collector._request_with_retry(
                "https://1xbet.sn/service-api/main-line-feed/test",
                timeout=12,
            )

        self.assertIs(response, available)
        self.assertEqual(collector._session.get.call_count, 2)
        first_headers = collector._session.get.call_args_list[0].kwargs["headers"]
        second_headers = collector._session.get.call_args_list[1].kwargs["headers"]
        self.assertIn("X-Request-ID", first_headers)
        self.assertIn("X-Request-ID", second_headers)
        self.assertNotEqual(first_headers["X-Request-ID"], second_headers["X-Request-ID"])
        sleep.assert_called_once()

    def test_request_with_retry_switches_from_blocked_mirror_to_mobi(self):
        collector = RealFootballCollector(
            "https://1xbet.com/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        blocked = Mock(status_code=403, headers={})
        available = Mock(status_code=200, headers={})
        collector._session = Mock()
        collector._session.get.side_effect = [blocked, available]
        collector._fallback_session = Mock()
        collector._fallback_session.get.return_value = blocked

        response = collector._request_with_retry(
            "https://1xbet.com/service-api/main-line-feed/test",
            timeout=12,
        )

        self.assertIs(response, available)
        attempted_urls = [
            call.args[0]
            for call in collector._session.get.call_args_list
        ]
        self.assertEqual(
            attempted_urls,
            [
                "https://1xbet.com/service-api/main-line-feed/test",
                "https://1xbet.mobi/service-api/main-line-feed/test",
            ],
        )
        self.assertEqual(collector._preferred_host, "1xbet.mobi")

    def test_parses_nested_livescore_results_and_zero_half_time_scores(self):
        payload = {
            "Sctns": [
                {
                    "Ts": {
                        "Cnm": "UEFA Europa League",
                        "Evs": [
                            {
                                "Eid": "event-1",
                                "Est": 1795542300,
                                "Eps": "FT",
                                "Tr1": "1",
                                "Tr2": "0",
                                "Trh1": "0",
                                "Trh2": "0",
                                "T1": [{"Nm": "Bodoe/Glimt"}],
                                "T2": [{"Nm": "LASK"}],
                            },
                            {
                                "Eid": "event-2",
                                "Est": 1795628700,
                                "Eps": "NS",
                                "Tr1": None,
                                "Tr2": None,
                                "T1": [{"Nm": "Arsenal"}],
                                "T2": [{"Nm": "Chelsea"}],
                            },
                        ],
                    }
                }
            ]
        }

        events = parse_livescore_events(payload)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["status"], "FINISHED")
        self.assertEqual(events[0]["competition"], "UEFA Europa League")
        self.assertEqual(events[0]["half_time_score1"], 0)
        self.assertEqual(events[0]["half_time_score2"], 0)
        self.assertEqual(events[1]["status"], "PRE-MATCH")
        self.assertTrue(team_names_match("Bodoe/Glimt", "Bodo/Glimt"))

    def test_livescore_team_aliases_match_provider_names(self):
        aliases = (
            ("Sassuolo Calcio", "Sassuolo"),
            ("SSC Naples", "Napoli"),
            ("Fribourg", "Freiburg"),
            ("RasenBallsport Leipzig", "RB Leipzig"),
            ("Brighton & Hove Albion", "Brighton"),
            ("Olympique de Marseille", "Marseille"),
            ("Man United", "Manchester United"),
            ("Man Utd", "Manchester United"),
            ("Paris SG", "Paris Saint-Germain"),
            ("PSG", "Paris Saint-Germain"),
        )

        for stored_name, livescore_name in aliases:
            with self.subTest(stored_name=stored_name):
                self.assertTrue(team_names_match(stored_name, livescore_name))

    def test_external_context_collects_standings_recent_matches_and_weather(self):
        provider = FootballContextProvider()
        provider._league_slug = lambda match: "eng.1"
        provider._fetch_standings = lambda slug: {
            "arsenal": {
                "team": "Arsenal",
                "team_id": "359",
                "rank": 1,
                "points": "28",
            },
            "chelsea": {
                "team": "Chelsea",
                "team_id": "363",
                "rank": 4,
                "points": "21",
            },
        }
        provider._fetch_team_schedule = lambda slug, team_id: [
            {"opponent": "Away", "score": "2-0", "outcome": "W"}
        ]
        provider._fetch_team_injuries = lambda slug, team_id: [
            {"player": "Joueur clé", "status": "Blessé", "detail": "Genou"}
        ]
        provider._fetch_weather = lambda city, start_timestamp: {
            "city": "London",
            "temperature_c": 12,
            "precipitation_probability_pct": 30,
            "wind_kmh": 18,
            "conditions": "Pluie légère",
        }

        context = provider.build_context(
            {
                "liga": {"name": "Premier League"},
                "opponent1": {"fullName": "Arsenal"},
                "opponent2": {"fullName": "Chelsea"},
                "startTs": 1795510000,
                "detail": {
                    "venue": {
                        "fullName": "Stadium",
                        "address": {"city": "London"},
                    }
                },
            }
        )

        self.assertEqual(context["league"], "eng.1")
        self.assertTrue(context["domestic_competition"])
        self.assertEqual(
            context["teams"]["team1"]["domestic_league"],
            "Premier League",
        )
        self.assertEqual(context["teams"]["team1"]["standing"]["rank"], 1)
        self.assertEqual(
            context["teams"]["team1"]["domestic_standing"]["rank"],
            1,
        )
        self.assertEqual(
            context["teams"]["team1"]["recent_matches"][0]["outcome"], "W"
        )
        self.assertEqual(
            context["teams"]["team2"]["injuries"][0]["status"], "Blessé"
        )
        self.assertEqual(context["weather"]["precipitation_probability_pct"], 30)

    def test_unrecognized_league_still_exposes_feed_weather_and_team_names(self):
        provider = FootballContextProvider()
        provider._fetch_domestic_standings = lambda: {}

        context = provider.build_context(
            {
                "liga": {"nameEng": "Egypt. Premier League"},
                "opponent1": {"fullName": "Tala'ea El-Gaish"},
                "opponent2": {"fullName": "Modern Sport"},
                "matchInfo": {
                    "location": "Stade (Le Caire)",
                    "temperature": "24°C",
                    "weatherDescription": "Ensoleillé",
                },
                "match_statistics": {
                    "lineups": {
                        "team1": {
                            "not_in_lineup": ["Joueur absent"],
                        }
                    }
                },
            }
        )

        self.assertIsNone(context["league"])
        self.assertEqual(context["teams"]["team1"]["name"], "Tala'ea El-Gaish")
        self.assertEqual(context["teams"]["team2"]["name"], "Modern Sport")
        self.assertEqual(context["weather"]["temperature_c"], 24)
        self.assertEqual(
            context["teams"]["team1"]["injuries"][0]["status"],
            "Absent de la composition",
        )

    def test_international_match_exposes_competition_and_domestic_ranks(self):
        provider = FootballContextProvider()
        provider._league_slug = lambda match: "uefa.champions"
        provider._fetch_standings = lambda slug: {
            "arsenal": {
                "team": "Arsenal",
                "team_id": "arsenal",
                "rank": 5,
                "points": "18",
            }
        }
        provider._fetch_domestic_standings = lambda: {
            "eng.1": {
                "arsenal": {
                    "team": "Arsenal",
                    "team_id": "arsenal",
                    "rank": 1,
                    "points": "28",
                }
            }
        }
        provider._fetch_team_schedule = lambda slug, team_id: []
        provider._fetch_team_injuries = lambda slug, team_id: []

        context = provider.build_context(
            {
                "liga": {
                    "nameEng": "UEFA Champions League",
                    "name": "Ligue des champions de l'UEFA",
                },
                "opponent1": {"fullName": "Arsenal"},
                "opponent2": {"fullName": "Chelsea"},
            }
        )

        team = context["teams"]["team1"]
        self.assertEqual(team["standing"]["rank"], 5)
        self.assertEqual(team["domestic_standing"]["rank"], 1)
        self.assertEqual(team["domestic_league"], "Premier League")

    def test_league_name_matching_does_not_confuse_afc_with_uefa(self):
        provider = FootballContextProvider()

        self.assertEqual(
            provider._league_slug(
                {"liga": {"nameEng": "AFC Champions League Elite"}}
            ),
            "afc.champions",
        )
        self.assertIsNone(
            provider._league_slug(
                {"liga": {"nameEng": "Egypt. Premier League"}}
            )
        )

    def test_team_names_from_live_feed_match_provider_standing_aliases(self):
        provider = FootballContextProvider()
        team_standing = {"rank": 4, "team_id": "team-4"}
        standings = {
            "barcelona": {"rank": 8, "team_id": "barcelona"},
            "brugge": {"rank": 11, "team_id": "brugge"},
            "internazionale": {"rank": 3, "team_id": "inter"},
            "lille": {"rank": 7, "team_id": "lille"},
            "sporting cp": {"rank": 12, "team_id": "sporting"},
            "sabah": {"rank": 9, "team_id": "sabah"},
            "akhmat grozny": team_standing,
        }

        feed_names = {
            "Barcelone": "barcelona",
            "Club Bruges": "brugge",
            "Inter Milan": "inter",
            "Lille OSC": "lille",
            "Sporting Clube de Portugal": "sporting",
            "Sabah Baku": "sabah",
            "Akhmat": "team-4",
        }
        for feed_name, expected_team_id in feed_names.items():
            with self.subTest(feed_name=feed_name):
                standing = provider._find_standing(feed_name, standings)
                self.assertIsNotNone(standing)
                self.assertEqual(standing["team_id"], expected_team_id)

    def test_standing_rank_falls_back_to_rank_stat(self):
        provider = FootballContextProvider()
        provider._get_json = lambda url: {
            "children": [
                {
                    "standings": {
                        "entries": [
                            {
                                "team": {"id": "team-1", "displayName": "Team One"},
                                "stats": [
                                    {"name": "rank", "displayValue": "3"},
                                    {"name": "points", "displayValue": "21"},
                                ],
                            }
                        ]
                    }
                }
            ]
        }

        standings = provider._fetch_standings("test.league")

        self.assertEqual(standings["team one"]["rank"], 3)

    def test_domestic_rank_prefers_exact_team_match_over_similar_names(self):
        italian_team = {"team": "Internazionale", "team_id": "inter", "rank": 3}
        brazilian_team = {"team": "Internacional", "team_id": "brazil", "rank": 18}

        match = FootballContextProvider._find_domestic_standing(
            "Inter Milan",
            {
                "ita.1": {"internazionale": italian_team},
                "bra.1": {"internacional": brazilian_team},
            },
        )

        self.assertEqual(match, ("ita.1", italian_team))

    def test_feed_match_info_weather_is_used_without_open_meteo(self):
        provider = FootballContextProvider()
        provider._league_slug = lambda match: "eng.1"
        provider._fetch_standings = lambda slug: {}
        provider._fetch_team_schedule = lambda slug, team_id: []
        provider._fetch_team_injuries = lambda slug, team_id: []
        provider._fetch_weather = lambda city, start_timestamp: None

        context = provider.build_context(
            {
                "liga": {"name": "Premier League"},
                "team1": "Home",
                "team2": "Away",
                "startTs": 1795510000,
                "matchInfo": {
                    "location": "Stadium (London)",
                    "temperature": "+12°C",
                    "weatherDescription": "Ensoleillé",
                    "weatherWindParam": "3.5",
                    "weatherPrecipitationChance": "20",
                    "weatherPressure": "765",
                    "weatherHumidity": "70",
                },
            }
        )

        weather = context["weather"]
        self.assertEqual(weather["source"], "1xBet matchInfo")
        self.assertEqual(weather["city"], "London")
        self.assertEqual(weather["temperature_c"], 12)
        self.assertEqual(weather["precipitation_probability_pct"], 20)
        self.assertEqual(weather["wind_kmh"], 12.6)

    def test_match_statistics_lineups_are_added_as_absences(self):
        provider = FootballContextProvider()
        team_context = {
            "team1": {
                "name": "Home",
                "standing": None,
                "recent_matches": [],
                "injuries": [],
            },
            "team2": {
                "name": "Away",
                "standing": None,
                "recent_matches": [],
                "injuries": [],
            },
        }
        provider._merge_match_statistics(
            team_context,
            {
                "match_statistics": {
                    "lineups": {
                        "team1": {
                            "starters": ["Goalie", "Forward"],
                            "not_in_lineup": ["Star Player"],
                            "coach": "Coach",
                        }
                    }
                }
            },
        )

        self.assertEqual(team_context["team1"]["lineup"], ["Goalie", "Forward"])
        self.assertEqual(
            team_context["team1"]["injuries"][0]["status"],
            "Absent de la composition",
        )

    def test_defaults_include_all_real_football_competitions(self):
        self.assertIsNone(DEFAULT_LEAGUE_IDS)
        self.assertEqual(
            set(FOOTBALL_CHAMPIONSHIPS),
            {"118587", "88637", "96463", "127733", "12821"},
        )
        with patch.dict("os.environ", {"REAL_FOOTBALL_LEAGUE_IDS": ""}):
            self.assertIsNone(configured_league_ids())
        with patch.dict("os.environ", {"REAL_FOOTBALL_LEAGUE_IDS": "all"}):
            self.assertIsNone(configured_league_ids())

    def test_configured_league_ids_override_defaults(self):
        with patch.dict("os.environ", {"REAL_FOOTBALL_LEAGUE_IDS": "118587,96463"}):
            self.assertEqual(configured_league_ids(), frozenset({"118587", "96463"}))

    def test_accepts_unlisted_football_competitions_and_supported_basketball(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        self.assertTrue(
            collector._is_target_match(
                {
                    "sport": {"id": 1, "name": "Football"},
                    "liga": {"id": 7654321, "name": "Championnat national"},
                }
            )
        )

        with patch(
            "football_collector.ALLOWED_SPORT_IDS",
            frozenset({"1", "3", "4", "5"}),
        ):
            self.assertTrue(
                collector._is_target_match(
                    {
                        "sport": {"id": 3, "name": "Basketball"},
                        "liga": {"id": 13589, "name": "NBA"},
                    }
                )
            )
        self.assertFalse(
            collector._is_target_match(
                {
                    "sport": {"id": 1, "name": "Football"},
                    "liga": {"id": 7654322, "name": "Virtual Football"},
                }
            )
        )
        self.assertFalse(
            collector._is_target_match(
                {"liga": {"id": 88637, "name": "Premier League"}}
            )
        )

    def test_match_detail_uses_the_main_live_feed_endpoint(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"id": 768506908}
        collector._session = Mock()
        collector._session.get.return_value = response

        self.assertEqual(
            collector._fetch_match_detail("768506908"),
            {"id": 768506908},
        )

        url, = collector._session.get.call_args.args
        self.assertEqual(
            url,
            "https://1xbet.sn/service-api/main-live-feed/v3/gameEvents",
        )
        self.assertEqual(
            collector._session.get.call_args.kwargs["params"]["countEvents"],
            "250",
        )

    def test_match_detail_uses_exact_event_count_when_available(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"id": 768109043, "eventsCount": 1286}
        collector._session = Mock()
        collector._session.get.return_value = response

        result = collector._fetch_match_detail("768109043", 1286)

        self.assertEqual(result["eventsCount"], 1286)
        self.assertEqual(
            collector._session.get.call_args.kwargs["params"],
            {
                "cfView": "3",
                "countEvents": "1286",
                "fcountry": "165",
                "gameId": "768109043",
                "gr": "448",
                "grMode": "4",
                "lng": "fr",
                "marketType": "1",
                "ref": "161",
            },
        )

    def test_match_detail_falls_back_to_the_prematch_game_events_endpoint(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        live_response = Mock(status_code=204)
        prematch_response = Mock(status_code=200)
        prematch_response.json.return_value = {
            "id": 768109043,
            "eventGroups": [{"groupId": 1, "events": [{"type": 1, "cf": 1.8}]}],
        }
        collector._session = Mock()
        collector._session.get.side_effect = [live_response, prematch_response]

        result = collector._fetch_match_detail("768109043", 1286)

        self.assertEqual(result["id"], 768109043)
        self.assertEqual(len(result["eventGroups"]), 1)
        self.assertEqual(
            collector._session.get.call_args_list[1].args[0],
            f"https://1xbet.sn{PREMATCH_GAME_EVENTS_PATH}",
        )
        self.assertEqual(
            collector._session.get.call_args_list[1].kwargs["params"]["countEvents"],
            "1286",
        )

    def test_normalization_preserves_live_and_finished_status_and_scores(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        live = {
            "id": 101,
            "nonStarted": False,
            "scores": {
                "scoreOpp1": 2,
                "scoreOpp2": 1,
                "timer": {"timeRun": True, "timeSec": 3000},
            },
        }
        finished = {
            "id": 102,
            "isFinished": True,
            "scores": {
                "scoreOpp1": 3,
                "scoreOpp2": 2,
                "timer": {"timeRun": False, "timeSec": 5400},
            },
        }

        normalized_live = collector._normalize_match(live)
        normalized_finished = collector._normalize_match(finished)

        self.assertIs(normalized_live["nonStarted"], False)
        self.assertEqual(normalized_live["scores"]["scoreOpp1"], 2)
        self.assertIs(normalized_finished["isFinished"], True)
        self.assertEqual(normalized_finished["scores"]["scoreOpp2"], 2)
        self.assertEqual(normalized_finished["status"], "FINISHED")

    def test_explicit_live_status_overrides_stale_prematch_timer_flags(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        normalized = collector._normalize_match(
            {
                "id": 103,
                "nonStarted": True,
                "statusLineStr": "Match en cours",
                "timer": {"timeRun": False, "timeSec": 1200},
                "scores": {
                    "scoreOpp1": 0,
                    "scoreOpp2": 0,
                    "timer": {"timeRun": False, "timeSec": 1200},
                },
            }
        )

        self.assertIs(normalized["nonStarted"], False)
        self.assertIs(normalized["timer"]["timeRun"], True)
        self.assertIs(normalized["scores"]["timer"]["timeRun"], True)
        self.assertEqual(
            (normalized["scores"]["scoreOpp1"], normalized["scores"]["scoreOpp2"]),
            (0, 0),
        )

    def test_finished_match_without_score_is_not_given_a_fake_zero_zero(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )

        normalized = collector._normalize_match(
            {"id": 103, "event": {"status": "FT"}}
        )

        self.assertNotIn("scores", normalized)

    def test_marks_unconfirmed_match_live_after_scheduled_start_without_score(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        start_ts = 1_795_551_000
        with patch("football_collector.time.time", return_value=start_ts + 60):
            normalized = collector._normalize_match(
                {"id": 104, "startTs": start_ts}
            )

        self.assertIs(normalized["nonStarted"], False)
        self.assertTrue(normalized["status_estimated"])
        self.assertTrue(normalized["scores"]["timer"]["timeRun"])

    def test_statistics_page_is_fetched_and_cached_by_statistics_game_id(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        response = Mock()
        response.text = "<html>statistics</html>"
        collector._statistics_session = Mock()
        collector._statistics_session.get.return_value = response
        expected = {"recent_form": {"team1": {"shots": 14}}}

        with patch(
            "football_collector.parse_match_statistics_html",
            return_value=expected,
        ):
            first = collector._fetch_match_statistics(
                {"gameId": "6a3512c55e99bd05c63e98c2"}
            )
            second = collector._fetch_match_statistics(
                {"gameId": "6a3512c55e99bd05c63e98c2"}
            )

        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        collector._statistics_session.get.assert_called_once_with(
            STATISTICS_PAGE_URL.format(
                game_id="6a3512c55e99bd05c63e98c2"
            ),
            timeout=15,
        )

    def test_xbet_market_quality_requires_complete_and_sufficient_odds(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
        )
        detail = {
            "eventGroups": [
                {
                    "groupId": 1,
                    "events": [[
                        {"type": 1, "cf": 1.55},
                        {"type": 2, "cf": 3.2},
                        {"type": 3, "cf": 2.28},
                        {"type": 4, "cf": 0},
                    ]],
                },
                {
                    "groupId": 19,
                    "events": [[
                        {"type": 11273, "parameter": 4, "cf": 2.1},
                        {"type": 11274, "parameter": 4, "cf": 1.9},
                        {"type": 11275, "parameter": 4, "cf": 1.8},
                    ]],
                },
            ]
        }

        quality = collector._xbet_market_quality(detail)

        self.assertEqual(quality, (2, 6, 3))
        self.assertTrue(collector._has_sufficient_xbet_data(quality))
        self.assertFalse(collector._has_sufficient_xbet_data((1, 6, 3)))
        self.assertFalse(collector._has_sufficient_xbet_data((2, 5, 3)))
        self.assertFalse(collector._has_sufficient_xbet_data((2, 6, 2)))

    def test_poll_attaches_statistics_to_the_match_sent_for_analysis(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=Mock(),
        )
        feed_response = Mock()
        feed_response.json.return_value = [
            {
                "id": 768506908,
                "sport": {"id": 1},
                "liga": {"id": 88637},
                "opponent1": {"fullName": "Brentford"},
                "opponent2": {"fullName": "Everton"},
                "statisticInfo": {
                    "gameId": "6a3512c55e99bd05c63e98c2",
                },
            }
        ]
        detail_response = Mock()
        detail_response.status_code = 200
        detail_response.json.return_value = {
            "id": 768506908,
            "eventGroups": [
                {
                    "groupId": 1,
                    "events": [[
                        {"type": 1, "cf": 1.55},
                        {"type": 2, "cf": 3.2},
                        {"type": 3, "cf": 2.28},
                    ]],
                },
                {
                    "groupId": 19,
                    "events": [[
                        {"type": 11273, "parameter": 4, "cf": 2.1},
                        {"type": 11274, "parameter": 4, "cf": 1.9},
                        {"type": 11275, "parameter": 4, "cf": 1.8},
                    ]],
                },
            ],
        }
        collector._session = Mock()
        collector._session.get.side_effect = [feed_response, detail_response]
        statistics_response = Mock()
        statistics_response.text = "<html>statistics</html>"
        collector._statistics_session = Mock()
        collector._statistics_session.get.return_value = statistics_response
        expected = {
            "recent_form": {
                "team1": {"shots": 14},
                "team2": {"shots": 15},
            }
        }

        with patch(
            "football_collector.parse_match_statistics_html",
            return_value=expected,
        ):
            processed = collector.poll_once()

        self.assertEqual(processed, 1)
        match = collector._processor.process_game_event.call_args.args[0]
        self.assertEqual(match["match_statistics"], expected)
        self.assertEqual(
            match["xbet_data_quality"],
            {
                "market_groups": 2,
                "market_quotes": 6,
                "one_x_two_outcomes": 3,
            },
        )

    def test_nonfootball_collector_attaches_espn_context(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=Mock(),
            expected_sport_id="3",
        )
        context = {"league_name": "NBA", "teams": {}}
        collector._context_enricher = Mock()
        collector._context_enricher.build_context_for_match.return_value = context
        match = {"game_id": 123, "_sport_id": 4}

        result = collector._attach_external_context(match)

        collector._context_enricher.build_context_for_match.assert_called_once_with(
            match
        )
        self.assertIs(result["external_context"], context)

    def test_retries_finished_card_var_results_when_api_events_become_available(self):
        processor = Mock()
        processor.get_pending_card_var_matches.return_value = [
            {
                "game_id": "finished-cards",
                "team1": "Home",
                "team2": "Away",
                "score1": 1,
                "score2": 0,
                "start_ts": 1_798_761_600,
                "sport_id": 1,
                "sport_name": "Football",
            }
        ]
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
            expected_sport_id="1",
        )
        context = {
            "fixture_id": 1234,
            "events_verified": True,
            "fixture_statistics_verified": {
                "corners": True,
                "fouls": True,
            },
            "yellow_cards_verified": True,
            "yellow_cards": {"team1": 2, "team2": 1},
            "var_verified": True,
            "var_intervention": True,
        }
        collector._context_enricher = Mock()
        collector._context_enricher.build_football_api_context.return_value = (
            context
        )

        with patch.dict("os.environ", {"API_FOOTBALL_KEY": "test-key"}):
            checked = collector._poll_pending_card_var_results()

        self.assertEqual(checked, 1)
        finished_match = processor.process_finished_game_event.call_args.args[0]
        self.assertEqual(finished_match["game_id"], "finished-cards")
        self.assertEqual(
            finished_match["external_context"]["api_football"],
            context,
        )
        self.assertEqual(finished_match["scores"]["scoreOpp1"], 1)

    def test_nonfootball_poll_passes_context_into_analysis(self):
        processor = Mock()
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
            expected_sport_id="3",
        )
        response = Mock()
        response.json.return_value = [
            {
                "id": 123,
                "sport": {"id": 3, "name": "Basketball"},
                "liga": {"id": 1, "name": "NBA"},
                "startTs": time.time() + 3600,
                "opponent1": {"fullName": "Boston Celtics", "image": "home.png"},
                "opponent2": {"fullName": "New York Knicks", "image": "away.png"},
                "eventGroups": [
                    {
                        "groupId": 1,
                        "events": [
                            {"type": 1, "cf": 1.8},
                            {"type": 2, "cf": 12.0},
                            {"type": 3, "cf": 2.0},
                        ],
                    },
                    {
                        "groupId": 19,
                        "events": [
                            {"type": 11273, "parameter": 200, "cf": 1.9},
                            {"type": 11274, "parameter": 200, "cf": 1.9},
                            {"type": 11275, "parameter": 200, "cf": 1.9},
                        ],
                    },
                ],
            }
        ]
        collector._session = Mock()
        collector._session.get.return_value = response
        context = {"league_name": "NBA", "teams": {}}
        collector._context_enricher = Mock()
        collector._context_enricher.build_context_for_match.return_value = context

        processed = collector.poll_once()

        self.assertEqual(processed, 1)
        processed_match = processor.process_game_event.call_args.args[0]
        self.assertIs(processed_match["external_context"], context)

    def test_poll_skips_pre_match_without_sufficient_xbet_market_data(self):
        processor = Mock()
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
        )
        feed_response = Mock()
        feed_response.json.return_value = [
            {
                "id": 768506908,
                "sport": {"id": 1},
                "liga": {"id": 88637},
                "opponent1": {"fullName": "Brentford"},
                "opponent2": {"fullName": "Everton"},
            }
        ]
        detail_response = Mock()
        detail_response.status_code = 200
        detail_response.json.return_value = {
            "id": 768506908,
            "eventGroups": [
                {
                    "groupId": 1,
                    "events": [[
                        {"type": 1, "cf": 1.55},
                        {"type": 2, "cf": 3.2},
                        {"type": 3, "cf": 2.28},
                    ]],
                }
            ],
        }
        collector._session = Mock()
        collector._session.get.side_effect = [feed_response, detail_response]

        self.assertEqual(collector.poll_once(), 0)

        processor.process_game_event.assert_not_called()

    def test_poll_records_live_gameevents_even_when_market_quality_is_low(self):
        processor = Mock()
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
        )
        feed_response = Mock()
        feed_response.json.return_value = [
            {
                "id": 768506908,
                "sport": {"id": 1},
                "liga": {"id": 88637},
                "opponent1": {"fullName": "Brentford"},
                "opponent2": {"fullName": "Everton"},
            }
        ]
        detail_response = Mock(status_code=200)
        detail_response.json.return_value = {
            "id": 768506908,
            "isLive": True,
            "nonStarted": False,
            "scores": {
                "scoreOpp1": 1,
                "scoreOpp2": 0,
                "timer": {"timeRun": True, "timeSec": 1800},
            },
            "eventGroups": [],
        }
        collector._session = Mock()
        collector._session.get.side_effect = [feed_response, detail_response]

        self.assertEqual(collector.poll_once(), 0)

        processor.process_game_event.assert_not_called()
        live_match = processor.record_live_game_event.call_args.args[0]
        self.assertEqual(live_match["status"], "LIVE")
        self.assertEqual(live_match["scores"]["scoreOpp1"], 1)

    def test_refreshes_unlisted_started_matches_from_gameevents(self):
        processor = Mock()
        processor.get_unsettled_matches.return_value = [
            {
                "game_id": "768506908",
                "team1": "Brentford",
                "team2": "Everton",
                "start_ts": int(time.time()) - 30,
            }
        ]
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
        )
        collector._poll_livescore_pending_results = Mock(return_value=0)
        collector._fetch_match_detail = Mock(
            return_value={
                "id": 768506908,
                "isLive": True,
                "nonStarted": False,
                "scores": {
                    "scoreOpp1": 2,
                    "scoreOpp2": 1,
                    "timer": {"timeRun": True, "timeSec": 2500},
                },
            }
        )

        self.assertEqual(collector._poll_unlisted_pending_results(set()), 0)

        live_match = processor.record_live_game_event.call_args.args[0]
        self.assertEqual(live_match["status"], "LIVE")
        self.assertEqual(
            (live_match["scores"]["scoreOpp1"], live_match["scores"]["scoreOpp2"]),
            (2, 1),
        )

    def test_poll_livescore_fallback_reconciles_historical_pending_match(self):
        processor = Mock()
        processor.process_finished_game_event.return_value = True
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
        )
        espn = Mock()
        espn._fetch_url.side_effect = (
            [[{"id": "espn-event"}]] + [[] for _ in range(5)]
        )
        collector._espn_results_client = espn
        normalized = {
            "game_id": "espn_1_1",
            "status": "FINISHED",
            "score1": 0,
            "score2": 1,
        }

        with patch(
            "espn_collector._normalize_espn_event",
            return_value=normalized,
        ):
            processed = collector._poll_livescore_pending_results(
                [
                    {
                        "game_id": "pending-1",
                        "start_ts": int(time.time()) - 24 * 60 * 60,
                        "team1": "Sassuolo",
                        "team2": "Napoli",
                    }
                ]
            )

        self.assertEqual(processed, 1)
        self.assertTrue(espn._fetch_url.called)
        processor.process_finished_game_event.assert_called_once()

    def test_poll_checks_unlisted_pending_matches_for_final_results(self):
        processor = Mock()
        processor.get_unsettled_matches.return_value = [
            {
                "game_id": "768506908",
                "team1": "Brentford",
                "team2": "Everton",
            }
        ]
        processor.process_finished_game_event.return_value = False
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=processor,
        )
        feed_response = Mock()
        feed_response.json.return_value = []
        detail_response = Mock()
        detail_response.status_code = 200
        detail_response.json.return_value = {
            "id": 768506908,
            "isFinished": True,
            "scores": {
                "scoreOpp1": 1,
                "scoreOpp2": 0,
                "timer": {"timeRun": False, "timeSec": 5400},
            },
        }
        collector._session = Mock()
        collector._session.get.side_effect = [feed_response, detail_response]

        self.assertEqual(collector.poll_once(), 0)

        finished_match = processor.process_finished_game_event.call_args.args[0]
        self.assertEqual(finished_match["scores"]["scoreOpp1"], 1)
        self.assertEqual(
            finished_match["opponent1"]["fullName"], "Brentford"
        )

    def test_1xbet_sports_are_mapped_to_canonical_basketball_and_tennis_ids(self):
        examples = (
            (3, "Basketball", 4, "Basketball"),
            (4, "Tennis", 5, "Tennis"),
        )

        for source_id, name, canonical_id, canonical_name in examples:
            with self.subTest(sport=name):
                collector = RealFootballCollector(
                    "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
                    processor=object(),
                    expected_sport_id=source_id,
                )
                match = {
                    "sport": {"id": source_id, "name": name},
                    "liga": {"id": 123, "name": "Test"},
                }

                with patch(
                    "football_collector.ALLOWED_SPORT_IDS",
                    frozenset({"1"}),
                ):
                    self.assertTrue(collector._is_target_match(match))
                normalized = collector._normalize_match(match)

                self.assertEqual(normalized["_sport_id"], canonical_id)
                self.assertEqual(normalized["sport_id"], canonical_id)
                self.assertEqual(normalized["sport_name"], canonical_name)

    def test_game_info_enriches_and_caches_tennis_schedule_and_logos(self):
        collector = RealFootballCollector(
            "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
            processor=object(),
            expected_sport_id="4",
        )
        response = Mock()
        response.json.return_value = {
            "sport": {"id": 4, "name": "Tennis"},
            "startTs": 1796194800,
            "opponent1": {
                "fullName": "Valentin Vanta",
                "opps": [{"image": "/sfiles/logo_teams/player-one.png"}],
            },
            "opponent2": {
                "fullName": "Martin Van Der Meerschen",
                "opps": [{"image": "/sfiles/logo_teams/player-two.png"}],
            },
        }
        collector._session = Mock()
        collector._session.get.return_value = response
        match = {
            "id": 775985510,
            "sport": {"id": 4, "name": "Tennis"},
            "opponent1": {"fullName": "Valentin Vanta"},
            "opponent2": {"fullName": "Martin Van Der Meerschen"},
        }

        game_info = collector._fetch_game_info("775985510")
        cached_game_info = collector._fetch_game_info("775985510")
        merged = collector._merge_game_info(match, game_info)

        self.assertIs(cached_game_info, game_info)
        collector._session.get.assert_called_once()
        self.assertTrue(
            collector._session.get.call_args.args[0].endswith(GAME_INFO_PATH)
        )
        self.assertEqual(merged["startTs"], 1796194800)
        self.assertTrue(collector._match_has_team_logo(merged, 1))
        self.assertTrue(collector._match_has_team_logo(merged, 2))
        self.assertEqual(
            merged["opponent1"]["fullName"],
            "Valentin Vanta",
        )


if __name__ == "__main__":
    unittest.main()
