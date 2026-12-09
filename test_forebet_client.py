import unittest
from unittest.mock import MagicMock, Mock

import requests

from forebet_client import (
    FOREBET_PAGE_URLS,
    FOREBET_GSV_URL,
    FOREBET_LIVE_STREAM_URL,
    ForebetClient,
    parse_forebet_matches,
    parse_forebet_sse,
)


FOREBET_HTML = """
<div class="schema">
  <div class="rcnt tr_1">
    <div class="stcn">
      <img onclick="getstag(this,123,'','Cup Name','cup-name','272')"/>
      <div id="123" class="nofav"></div>
    </div>
    <div class="tnms">
      <span class="homeTeam"><span itemprop="name">Home FC</span></span>
      <span class="awayTeam"><span itemprop="name">Away FC</span></span>
      <time itemprop="startDate" datetime="2026-12-06">
        <span class="date_bah">06/12/2026 14:00</span>
      </time>
    </div>
    <div class="fprc"><span>25</span><span>33</span><span class="fpr">42</span></div>
    <div class="predict_y">
      <span class="forepr">2</span>
      <span class="scrmobpred ex_sc">0<span>-</span>1</span>
    </div>
    <div class="ex_sc tabonly">0 - 1</div>
    <div class="avg_sc">2.22</div>
    <div class="lmin_td"><span>FT</span></div>
    <div class="lscr_td">
      <b class="l_scr">2 - 3</b>
      <span class="ht_scr">(2 - 2)</span>
    </div>
  </div>
  <div class="prsb_det">
    <div class="prsb_frm">
      <div class="prsb_ln">
        <span class="prsb_bx prsb_l"></span>
        <span class="prsb_bx prsb_w"></span>
        <span class="prsb_ps">3rd</span>
      </div>
      <div class="prsb_ln">
        <span class="prsb_bx prsb_d"></span>
        <span class="prsb_bx prsb_w"></span>
        <span class="prsb_ps">2nd</span>
      </div>
    </div>
    <div class="prsb_tx">Away FC have seen under 2.5 goals recently.</div>
  </div>
</div>
"""

FOREBET_SSE = """
event: []
data: {"2567131":{"host_sc":"4","guest_sc":"2","minute":"80","running":true,"ht_home":"1","ht_away":"2"},"2567138":{"host_sc":"2","guest_sc":"0","minute":"87","running":true,"ht_home":"1","ht_away":"0"}}

event: []
data: {"2567131":{"host_sc":"4","guest_sc":"2","minute":"81","running":true,"ht_home":"1","ht_away":"2"}}

"""


class ForebetParserTests(unittest.TestCase):
    def test_parses_forebet_prediction_form_and_final_score(self):
        events = parse_forebet_matches(
            FOREBET_HTML,
            {
                "123": {
                    "host_sc": "2",
                    "guest_sc": "3",
                    "minute": "FT",
                    "running": False,
                    "ht_home": "2",
                    "ht_away": "2",
                }
            },
        )

        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["event_id"], "forebet:123")
        self.assertEqual(event["competition"], "Cup Name")
        self.assertEqual((event["team1"], event["team2"]), ("Home FC", "Away FC"))
        self.assertIsNone(event["start_ts"])
        self.assertEqual(event["status"], "FINISHED")
        self.assertEqual((event["score1"], event["score2"]), (2, 3))
        self.assertEqual(
            (event["half_time_score1"], event["half_time_score2"]), (2, 2)
        )
        self.assertEqual(
            event["forebet"]["probabilities_pct"],
            {"home": 25, "draw": 33, "away": 42},
        )
        self.assertEqual(event["forebet"]["prediction"], "2")
        self.assertEqual(event["forebet"]["predicted_score"], "0-1")
        self.assertEqual(event["forebet"]["average_goals"], 2.22)
        self.assertEqual(event["forebet"]["recent_form"]["home"]["results"], ["L", "W"])
        self.assertEqual(event["forebet"]["recent_form"]["away"]["position"], "2nd")
        self.assertIn("under 2.5 goals", event["forebet"]["trend"])

    def test_running_match_uses_gsv_and_preserves_zero_half_time_score(self):
        events = parse_forebet_matches(
            FOREBET_HTML,
            {
                "123": {
                    "host_sc": "1",
                    "guest_sc": "0",
                    "minute": "45",
                    "running": True,
                    "ht_home": "0",
                    "ht_away": "0",
                }
            },
        )

        self.assertEqual(events[0]["status"], "LIVE")
        self.assertEqual((events[0]["score1"], events[0]["score2"]), (1, 0))
        self.assertEqual(
            (events[0]["half_time_score1"], events[0]["half_time_score2"]),
            (0, 0),
        )

    def test_parses_sse_score_snapshots_and_merges_later_updates(self):
        scores = parse_forebet_sse(FOREBET_SSE.splitlines())

        self.assertEqual(scores["2567131"]["minute"], "81")
        self.assertEqual(scores["2567131"]["host_sc"], "4")
        self.assertEqual(scores["2567138"]["minute"], "87")


class ForebetClientTests(unittest.TestCase):
    def test_fetches_public_pages_and_caches_combined_results(self):
        client = ForebetClient(cache_ttl_seconds=60)
        client._fetch_live_scores = Mock(return_value={})
        gsv_response = Mock()
        gsv_response.json.return_value = {}
        page_response = Mock(text=FOREBET_HTML)
        client._session = Mock()
        client._session.get.side_effect = [
            gsv_response,
            page_response,
            page_response,
            page_response,
        ]

        first = client.fetch_matches()
        second = client.fetch_matches()

        self.assertEqual(len(first), 1)
        self.assertEqual(first, second)
        self.assertEqual(client._session.get.call_count, 4)
        requested_urls = [
            call.args[0] for call in client._session.get.call_args_list
        ]
        self.assertEqual(requested_urls[0], FOREBET_GSV_URL)
        self.assertEqual(requested_urls[1:], list(FOREBET_PAGE_URLS))

    def test_reads_first_live_score_event_from_sse_endpoint(self):
        client = ForebetClient()
        response = MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = None
        response.headers = {"Content-Type": "text/event-stream; charset=utf-8"}
        response.iter_lines.return_value = iter(FOREBET_SSE.splitlines())
        client._session = MagicMock()
        client._session.get.return_value = response

        scores = client._fetch_live_scores()

        self.assertEqual(scores["2567131"]["minute"], "80")
        request = client._session.get.call_args
        self.assertEqual(request.args[0], FOREBET_LIVE_STREAM_URL)
        self.assertEqual(request.kwargs["headers"]["Accept"], "text/event-stream")
        self.assertNotIn("Cookie", request.kwargs["headers"])

    def test_sse_scores_are_joined_to_html_matches_by_forebet_id(self):
        client = ForebetClient()
        client._fetch_live_scores = Mock(
            return_value={
                "123": {
                    "host_sc": "2",
                    "guest_sc": "3",
                    "minute": "FT",
                    "running": False,
                    "ht_home": "2",
                    "ht_away": "2",
                }
            }
        )
        page_response = Mock(text=FOREBET_HTML)
        client._session = Mock()
        client._session.get.return_value = page_response

        events = client.fetch_matches()

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_id"], "forebet:123")
        self.assertEqual((events[0]["score1"], events[0]["score2"]), (2, 3))
        self.assertEqual(events[0]["status"], "FINISHED")
        self.assertEqual(client._session.get.call_count, 3)

    def test_raises_when_all_forebet_pages_are_blocked(self):
        client = ForebetClient()
        blocked = MagicMock()
        blocked.__enter__.return_value = blocked
        blocked.__exit__.return_value = None
        blocked.raise_for_status.side_effect = requests.HTTPError("403 Forbidden")
        client._session = MagicMock()
        client._session.get.return_value = blocked

        with self.assertLogs("forebet_client", level="WARNING"):
            with self.assertRaises(requests.HTTPError):
                client.fetch_matches()
