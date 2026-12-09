"""Client and parser for the public LiveScore date endpoint."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from typing import Any

import requests

logger = logging.getLogger(__name__)

LIVE_SCORE_DATE_URL = (
    "https://prod-cdn-mev-api.lsmedia1.com/api/v2/date/soccer/{date}/0"
)
LIVE_SCORE_HEADERS = {
    "Accept": "application/json",
    "Origin": "https://www.livescore.com",
    "Referer": "https://www.livescore.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}
FINISHED_STATUSES = {
    "AET",
    "AP",
    "FINAL",
    "FINISHED",
    "FT",
    "FT AET",
    "FT PEN",
    "PEN",
}
PRE_MATCH_STATUSES = {"NS", "NOT STARTED", "PRE-MATCH", "SCHEDULED", "TBD"}
_NAME_ALIASES: dict[str, str] = {
    "barcelone": "barcelona",
    "brighton hove albion": "brighton",
    "bodoe glimt": "bodo glimt",
    "fribourg": "freiburg",
    "inter": "internazionale",
    "man city": "manchester city",
    "man united": "manchester united",
    "man utd": "manchester united",
    "inter milan": "internazionale",
    "internazionale milano": "internazionale",
    "naples": "napoli",
    "olympique de marseille": "marseille",
    "olympique marseille": "marseille",
    "paris sg": "paris saint germain",
    "psg": "paris saint germain",
    "rasenballsport leipzig": "rb leipzig",
    "sassuolo calcio": "sassuolo",
    "ssc naples": "napoli",
    "sporting clube portugal": "sporting cp",
    "sporting lisbon": "sporting cp",
    "wolverhampton": "wolverhampton wanderers",
    "wolves": "wolverhampton wanderers",
}
_TOKEN_ALIASES: dict[str, str] = {"bodoe": "bodo"}
_NON_NAME_TOKENS = {"afc", "as", "cf", "club", "fc", "fk", "sc", "sk"}


def _score(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _team_name(value: Any) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, Mapping):
        value = value.get("Nm") or value.get("name") or value.get("fullName")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _event_status(value: Any, score1: int | None, score2: int | None) -> str:
    status = str(value or "").strip().upper().replace("_", " ")
    if status in FINISHED_STATUSES:
        return "FINISHED"
    if status in PRE_MATCH_STATUSES or score1 is None or score2 is None:
        return "PRE-MATCH"
    return "LIVE"


def parse_livescore_events(payload: Any) -> list[dict[str, Any]]:
    """Extract normalized events from the endpoint's Sctns[].Ts.Evs[] shape."""
    if not isinstance(payload, Mapping):
        raise ValueError("La réponse LiveScore doit être un objet JSON")

    events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    sections = payload.get("Sctns")
    if not isinstance(sections, list):
        return events

    for section in sections:
        if not isinstance(section, Mapping):
            continue
        tournaments = section.get("Ts")
        if isinstance(tournaments, Mapping):
            tournament_list = [tournaments]
        elif isinstance(tournaments, list):
            tournament_list = tournaments
        else:
            continue

        for tournament in tournament_list:
            if not isinstance(tournament, Mapping):
                continue
            competition = str(
                tournament.get("Cnm")
                or tournament.get("CnmT")
                or tournament.get("Csnm")
                or tournament.get("Snm")
                or ""
            ).strip()
            tournament_events = tournament.get("Evs")
            if not isinstance(tournament_events, list):
                continue
            for event in tournament_events:
                if not isinstance(event, Mapping):
                    continue
                event_id = event.get("Eid")
                team1 = _team_name(event.get("T1"))
                team2 = _team_name(event.get("T2"))
                if event_id is None or team1 is None or team2 is None:
                    continue
                event_id = str(event_id).strip()
                if not event_id or event_id in seen_ids:
                    continue
                seen_ids.add(event_id)

                score1 = _score(event.get("Tr1"))
                score2 = _score(event.get("Tr2"))
                half_time_score1 = _score(event.get("Trh1"))
                half_time_score2 = _score(event.get("Trh2"))
                raw_start_ts = event.get("Est")
                if isinstance(raw_start_ts, (int, str)) and not isinstance(
                    raw_start_ts, bool
                ):
                    try:
                        start_ts = int(raw_start_ts)
                    except ValueError:
                        start_ts = None
                else:
                    start_ts = None
                if start_ts is not None and start_ts <= 0:
                    start_ts = None

                events.append(
                    {
                        "event_id": event_id,
                        "competition": competition,
                        "team1": team1,
                        "team2": team2,
                        "start_ts": start_ts,
                        "status": _event_status(
                            event.get("Eps"), score1, score2
                        ),
                        "score1": score1,
                        "score2": score2,
                        "half_time_score1": half_time_score1,
                        "half_time_score2": half_time_score2,
                    }
                )
    return events


def normalize_team_name(name: str) -> str:
    translated = (
        name.strip()
        .replace("ø", "o")
        .replace("Ø", "o")
        .replace("æ", "ae")
        .replace("Æ", "ae")
        .replace("å", "a")
        .replace("Å", "a")
        .replace("ł", "l")
        .replace("Ł", "l")
    )
    ascii_name = (
        unicodedata.normalize("NFKD", translated)
        .encode("ascii", "ignore")
        .decode("ascii")
        .casefold()
    )
    tokens = [
        _TOKEN_ALIASES.get(token, token)
        for token in re.findall(r"[a-z0-9]+", ascii_name)
        if token not in _NON_NAME_TOKENS
    ]
    normalized = " ".join(tokens)
    alias = _NAME_ALIASES.get(normalized)
    return normalized if alias is None else alias


def team_names_match(left: str, right: str) -> bool:
    normalized_left = normalize_team_name(left)
    normalized_right = normalize_team_name(right)
    if not normalized_left or not normalized_right:
        return False
    if normalized_left == normalized_right:
        return True
    return (
        min(len(normalized_left), len(normalized_right)) >= 7
        and SequenceMatcher(None, normalized_left, normalized_right).ratio()
        >= 0.9
    )


class LiveScoreResultsClient:
    """Fetch daily public fixtures and normalize their final/live scores."""

    def __init__(self, timeout_seconds: float = 15.0) -> None:
        self._timeout_seconds = timeout_seconds

    def fetch_date(self, date: str) -> list[dict[str, Any]]:
        response = requests.get(
            LIVE_SCORE_DATE_URL.format(date=date),
            params={
                "paging": "true",
                "direction": "down",
                "locale": "en",
            },
            headers=LIVE_SCORE_HEADERS,
            timeout=self._timeout_seconds,
        )
        response.raise_for_status()
        return parse_livescore_events(response.json())

    def fetch_dates(self, dates: list[str]) -> list[dict[str, Any]]:
        events_by_id: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(5, max(1, len(dates)))) as executor:
            pending = {
                executor.submit(self.fetch_date, date): date for date in dates
            }
            for future in as_completed(pending):
                date = pending[future]
                try:
                    events = future.result()
                except (requests.RequestException, ValueError) as exc:
                    logger.warning(
                        "Résultats LiveScore indisponibles pour %s : %s",
                        date,
                        exc,
                    )
                    continue
                for event in events:
                    events_by_id[event["event_id"]] = event
        return list(events_by_id.values())
