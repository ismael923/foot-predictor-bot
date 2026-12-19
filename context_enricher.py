"""Enrichissement contextuel multi-sports (Football, Basketball, Tennis).

Sources gratuites sans clé obligatoire :
- Football : `football_context.ExternalContextProvider` (ESPN + Open-Meteo) + `match_statistics` (eventsstat.com).
- Basketball & Tennis : ESPN Scoreboard, Summary et calendriers d'équipe/joueur
  (`injuries`, `records`, statistiques de match et forme récente).

Connecteurs optionnels via `.env` (activés uniquement si la clé est présente) :
- `API_FOOTBALL_KEY` (API-Football v3 : blessures, cartons, minutes de buts 0-5 min / fin de match).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from html import escape
from typing import Any
from urllib.parse import quote

import requests
from livescore_results import team_names_match

logger = logging.getLogger(__name__)

_ESPN_SUMMARY_URLS = {
    4: "https://site.api.espn.com/apis/site/v2/sports/basketball/{league}/summary",
    5: "https://site.api.espn.com/apis/site/v2/sports/tennis/{league}/summary",
}
_ESPN_SCOREBOARD_URLS = {
    4: "https://site.api.espn.com/apis/site/v2/sports/basketball/{league}/scoreboard",
    5: "https://site.api.espn.com/apis/site/v2/sports/tennis/{league}/scoreboard",
}
_CACHE_TTL_SEC = 300.0
_SCOREBOARD_CACHE_TTL_SEC = 300.0
_MAX_CONTEXT_ADJUSTMENT = 0.05


def _safe_float(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(str(value).replace("%", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def _detect_sport_id(match: Mapping[str, Any]) -> int:
    raw = match.get("_sport_id") or match.get("sport_id")
    if raw is None and isinstance(match.get("sport"), Mapping):
        raw = match["sport"].get("id")
    try:
        if raw is not None:
            sport_id = int(raw)
            if sport_id == 3:
                return 4
            return sport_id
    except (TypeError, ValueError):
        pass
    gid = str(match.get("game_id") or match.get("gameId") or match.get("id") or "")
    if gid.startswith("espn_3_"):
        return 4
    if gid.startswith("espn_4_"):
        return 4
    if gid.startswith("espn_5_"):
        return 5
    return 1


class MultiSportContextEnricher:
    """Enrichit les matchs Football, Basketball et Tennis avec cache TTL."""

    def __init__(self, cache_ttl_sec: float = _CACHE_TTL_SEC) -> None:
        self._ttl = cache_ttl_sec
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._scoreboard_cache: dict[
            str, tuple[float, list[dict[str, Any]]]
        ] = {}
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0",
            }
        )
        self._api_football_key = os.getenv("API_FOOTBALL_KEY", "").strip()
        self._api_football_base = (
            os.getenv("API_FOOTBALL_BASE_URL", "https://v3.football.api-sports.io").strip()
            or "https://v3.football.api-sports.io"
        )

    def _get_cached(self, key: str) -> dict[str, Any] | None:
        entry = self._cache.get(key)
        if entry is not None and entry[0] > time.monotonic():
            return entry[1]
        return None

    def _set_cached(self, key: str, value: dict[str, Any]) -> dict[str, Any]:
        self._cache[key] = (time.monotonic() + self._ttl, value)
        return value

    def build_espn_context(
        self,
        raw_event: Mapping[str, Any],
        normalized: Mapping[str, Any],
        sport_id: int,
        league_slug: str,
        comp_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extrait le contexte réel depuis l'événement ESPN et `/summary` (avec cache)."""
        comp_id = comp_override.get("id") if isinstance(comp_override, Mapping) else None
        raw_id = str(raw_event.get("id") or "")
        cache_key = f"espn:{sport_id}:{league_slug}:{raw_id}:{comp_id or ''}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        comp = comp_override if isinstance(comp_override, Mapping) else (raw_event.get("competitions") or [{}])[0]
        competitors = comp.get("competitors", []) if isinstance(comp, Mapping) else []
        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0] if competitors else {})
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1] if len(competitors) > 1 else {})

        def _extract_record(competitor: Mapping[str, Any]) -> str | None:
            records = competitor.get("records") or []
            if isinstance(records, list) and records:
                summary = records[0].get("summary")
                if isinstance(summary, str) and summary.strip():
                    return summary.strip()
            return None

        ctx: dict[str, Any] = {
            "source": "ESPN",
            "sport_id": sport_id,
            "league_name": str((normalized.get("liga") or {}).get("name") or league_slug),
            "teams": {
                "team1": {
                    "name": normalized.get("team1", "Équipe 1"),
                    "record": _extract_record(home),
                    "injuries": [],
                    "stats": {},
                },
                "team2": {
                    "name": normalized.get("team2", "Équipe 2"),
                    "record": _extract_record(away),
                    "injuries": [],
                    "stats": {},
                },
            },
        }

        if sport_id == 5:
            venue = comp.get("venue") if isinstance(comp, Mapping) else {}
            surface = ""
            if isinstance(venue, Mapping):
                surface = str(venue.get("surface") or venue.get("grass") or "").strip()
            if not surface and isinstance(comp, Mapping):
                notes = comp.get("notes") or []
                if isinstance(notes, list) and notes and isinstance(notes[0], Mapping):
                    surface = str(notes[0].get("headline") or "").strip()
            if not surface and isinstance(raw_event.get("notes"), list) and raw_event["notes"]:
                first_note = raw_event["notes"][0]
                if isinstance(first_note, Mapping):
                    surface = str(first_note.get("headline") or "").strip()
            if surface:
                ctx["surface"] = surface

        summary_tpl = _ESPN_SUMMARY_URLS.get(sport_id)
        if summary_tpl and raw_id:
            try:
                resp = self._session.get(
                    summary_tpl.format(league=league_slug),
                    params={"event": raw_id},
                    timeout=8,
                )
                if resp.status_code == 200:
                    summary = resp.json()
                    self._merge_espn_summary(ctx, summary, sport_id, normalized)
            except Exception as exc:
                logger.debug("ESPN summary indisponible pour %s: %s", raw_id, exc)

        if sport_id in (4, 5):
            self._merge_recent_matches(ctx, comp, sport_id, league_slug)

        return self._set_cached(cache_key, ctx)

    def build_football_api_context(
        self, match: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Interroge API-Football v3 si API_FOOTBALL_KEY est configurée."""
        if not self._api_football_key:
            return None
        team1 = str(match.get("team1") or "").strip()
        team2 = str(match.get("team2") or "").strip()
        if not team1 or not team2:
            return None
        start_ts = match.get("startTs", match.get("start_ts"))
        try:
            date_str = datetime.fromtimestamp(
                float(start_ts), tz=timezone.utc
            ).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError, OverflowError):
            date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cache_key = (
            f"apifb:{date_str}:{team1.casefold()}:{team2.casefold()}"
        )
        is_finished = (
            str(match.get("status") or "").upper() == "FINISHED"
            or match.get("is_finished") is True
        )
        cached = self._get_cached(cache_key)
        if cached is not None and (
            not is_finished
            or (
                cached.get("events_verified") is True
                and isinstance(
                    cached.get("fixture_statistics_verified"), Mapping
                )
                and all(
                    cached["fixture_statistics_verified"].get(metric) is True
                    for metric in ("corners", "fouls")
                )
            )
        ):
            return cached

        headers = {"x-apisports-key": self._api_football_key}
        try:
            if cached is not None and cached.get("fixture_id") is not None:
                result = dict(cached)
                fixture_id = cached["fixture_id"]
                matched_fixture = None
            else:
                resp = self._session.get(
                    f"{self._api_football_base}/fixtures",
                    params={"date": date_str},
                    headers=headers,
                    timeout=8,
                )
                if resp.status_code != 200:
                    return None
                fixtures = (resp.json() or {}).get("response") or []
                matched_fixture = None
                for fx in fixtures:
                    teams = fx.get("teams") or {}
                    h_name = str((teams.get("home") or {}).get("name") or "")
                    a_name = str((teams.get("away") or {}).get("name") or "")
                    if (
                        team_names_match(team1, h_name)
                        and team_names_match(team2, a_name)
                    ) or (
                        team_names_match(team1, a_name)
                        and team_names_match(team2, h_name)
                    ):
                        matched_fixture = fx
                        break
                if not matched_fixture:
                    return None
                fixture_id = (matched_fixture.get("fixture") or {}).get("id")
                if fixture_id is None:
                    return None
                injuries_resp = self._session.get(
                    f"{self._api_football_base}/injuries",
                    params={"fixture": fixture_id},
                    headers=headers,
                    timeout=8,
                )
                injuries = (
                    (injuries_resp.json() or {}).get("response") or []
                    if injuries_resp.status_code == 200
                    else []
                )
                api_teams = matched_fixture.get("teams") or {}
                home_team = api_teams.get("home") or {}
                away_team = api_teams.get("away") or {}
                home_name = str(home_team.get("name") or "")
                away_name = str(away_team.get("name") or "")
                team1_is_home = (
                    True
                    if team_names_match(team1, home_name)
                    else False
                    if team_names_match(team1, away_name)
                    else None
                )
                result = {
                    "source": "API-Football",
                    "fixture_id": fixture_id,
                    "injuries": injuries[:12],
                    "home_team_id": home_team.get("id"),
                    "away_team_id": away_team.get("id"),
                    "team1_is_home": team1_is_home,
                }

            if is_finished:
                events_resp = self._session.get(
                    f"{self._api_football_base}/fixtures/events",
                    params={"fixture": fixture_id},
                    headers=headers,
                    timeout=8,
                )
                if events_resp.status_code == 200:
                    events = (events_resp.json() or {}).get("response")
                    if isinstance(events, list):
                        home_id = result.get("home_team_id")
                        away_id = result.get("away_team_id")
                        team1_is_home = result.get("team1_is_home")
                        if (
                            home_id is None
                            or away_id is None
                            or team1_is_home is None
                        ):
                            fixture_resp = self._session.get(
                                f"{self._api_football_base}/fixtures",
                                params={"id": fixture_id},
                                headers=headers,
                                timeout=8,
                            )
                            if fixture_resp.status_code == 200:
                                fixture_rows = (
                                    (fixture_resp.json() or {}).get("response")
                                    or []
                                )
                                if fixture_rows:
                                    api_teams = (
                                        fixture_rows[0].get("teams") or {}
                                    )
                                    home_team = api_teams.get("home") or {}
                                    away_team = api_teams.get("away") or {}
                                    home_id = home_team.get("id")
                                    away_id = away_team.get("id")
                                    home_name = str(home_team.get("name") or "")
                                    away_name = str(away_team.get("name") or "")
                                    if team_names_match(team1, home_name):
                                        team1_is_home = True
                                    elif team_names_match(team1, away_name):
                                        team1_is_home = False

                        yellow_cards = {"team1": 0, "team2": 0}
                        var_intervention = False
                        has_unmapped_yellow_card = False
                        yellow_cards_verified = True
                        var_verified = True
                        for item in events:
                            if not isinstance(item, Mapping):
                                continue
                            event_time = item.get("time")
                            elapsed = (
                                event_time.get("elapsed")
                                if isinstance(event_time, Mapping)
                                else None
                            )
                            try:
                                if elapsed is None or isinstance(elapsed, bool):
                                    raise ValueError("Temps écoulé absent ou invalide")
                                elapsed_minute = int(elapsed)
                            except (OverflowError, TypeError, ValueError):
                                elapsed_minute = None
                            event_type = str(item.get("type") or "").casefold()
                            detail = str(item.get("detail") or "").casefold()
                            is_yellow_card = (
                                event_type == "card" and "yellow" in detail
                            )
                            if event_type == "var":
                                if elapsed_minute is None:
                                    var_verified = False
                                elif elapsed_minute <= 90:
                                    var_intervention = True
                            if not is_yellow_card:
                                continue
                            if elapsed_minute is None:
                                yellow_cards_verified = False
                                continue
                            if elapsed_minute > 90:
                                continue
                            team = item.get("team")
                            team_id = (
                                team.get("id")
                                if isinstance(team, Mapping)
                                else None
                            )
                            if (
                                home_id is None
                                or away_id is None
                                or team1_is_home is None
                                or team_id not in (home_id, away_id)
                            ):
                                has_unmapped_yellow_card = True
                                continue
                            is_team1 = (
                                team_id == home_id
                                if team1_is_home
                                else team_id == away_id
                            )
                            yellow_cards["team1" if is_team1 else "team2"] += 1
                        result.update(
                            {
                                "events_verified": True,
                                "yellow_cards_verified": (
                                    yellow_cards_verified
                                    and not has_unmapped_yellow_card
                                ),
                                "yellow_cards": yellow_cards,
                                "var_verified": var_verified,
                                "var_intervention": var_intervention,
                            }
                        )
                statistics_verified = {"corners": False, "fouls": False}
                fixture_statistics: dict[str, dict[str, int | None]] = {
                    "corners": {"team1": None, "team2": None},
                    "fouls": {"team1": None, "team2": None},
                }
                statistics_resp = self._session.get(
                    f"{self._api_football_base}/fixtures/statistics",
                    params={"fixture": fixture_id},
                    headers=headers,
                    timeout=8,
                )
                if statistics_resp.status_code == 200:
                    statistics_rows = (
                        (statistics_resp.json() or {}).get("response")
                    )
                    if isinstance(statistics_rows, list):
                        home_id = result.get("home_team_id")
                        away_id = result.get("away_team_id")
                        team1_is_home = result.get("team1_is_home")
                        if (
                            home_id is None
                            or away_id is None
                            or team1_is_home is None
                        ):
                            fixture_resp = self._session.get(
                                f"{self._api_football_base}/fixtures",
                                params={"id": fixture_id},
                                headers=headers,
                                timeout=8,
                            )
                            if fixture_resp.status_code == 200:
                                fixture_rows = (
                                    (fixture_resp.json() or {}).get("response")
                                    or []
                                )
                                if fixture_rows:
                                    api_teams = (
                                        fixture_rows[0].get("teams") or {}
                                    )
                                    home_team = api_teams.get("home") or {}
                                    away_team = api_teams.get("away") or {}
                                    home_id = home_team.get("id")
                                    away_id = away_team.get("id")
                                    home_name = str(home_team.get("name") or "")
                                    away_name = str(away_team.get("name") or "")
                                    if team_names_match(team1, home_name):
                                        team1_is_home = True
                                    elif team_names_match(team1, away_name):
                                        team1_is_home = False

                        team_statistics: dict[Any, dict[str, int]] = {}
                        for row in statistics_rows:
                            if not isinstance(row, Mapping):
                                continue
                            team = row.get("team")
                            team_id = (
                                team.get("id")
                                if isinstance(team, Mapping)
                                else None
                            )
                            raw_statistics = row.get("statistics")
                            if team_id is None or not isinstance(
                                raw_statistics, list
                            ):
                                continue
                            parsed_statistics: dict[str, int] = {}
                            for item in raw_statistics:
                                if not isinstance(item, Mapping):
                                    continue
                                stat_name = str(item.get("type") or "").casefold()
                                metric = {
                                    "corner kicks": "corners",
                                    "corners": "corners",
                                    "fouls": "fouls",
                                }.get(stat_name)
                                value = _safe_float(item.get("value"))
                                if (
                                    metric is not None
                                    and value is not None
                                    and value >= 0
                                    and value.is_integer()
                                ):
                                    parsed_statistics[metric] = int(value)
                            team_statistics[team_id] = parsed_statistics

                        if (
                            home_id is not None
                            and away_id is not None
                            and team1_is_home is not None
                        ):
                            team1_id = home_id if team1_is_home else away_id
                            team2_id = away_id if team1_is_home else home_id
                            for metric in ("corners", "fouls"):
                                team1_value = team_statistics.get(
                                    team1_id, {}
                                ).get(metric)
                                team2_value = team_statistics.get(
                                    team2_id, {}
                                ).get(metric)
                                fixture_statistics[metric] = {
                                    "team1": team1_value,
                                    "team2": team2_value,
                                }
                                statistics_verified[metric] = (
                                    team1_value is not None
                                    and team2_value is not None
                                )
                result.update(
                    {
                        "fixture_statistics": fixture_statistics,
                        "fixture_statistics_verified": statistics_verified,
                    }
                )
            return self._set_cached(cache_key, result)
        except Exception as exc:
            logger.debug("API-Football indisponible: %s", exc)
            return None

    def build_context_for_match(
        self, match: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Relie un événement 1xBet basketball/tennis au scoreboard ESPN du jour."""
        sport_id = _detect_sport_id(match)
        if sport_id not in (4, 5):
            return {}

        league = match.get("liga")
        league_name = ""
        if isinstance(league, Mapping):
            league_name = str(
                league.get("name")
                or league.get("nameEng")
                or league.get("fullName")
                or league.get("fullNameEng")
                or ""
            ).strip()
        team_names = (
            str(match.get("team1") or _opponent_name(match, 1) or "").strip(),
            str(match.get("team2") or _opponent_name(match, 2) or "").strip(),
        )
        base_context = {
            "source": "1xBet / ESPN",
            "sport_id": sport_id,
            "league_name": league_name or None,
            "teams": {
                "team1": {
                    "name": team_names[0],
                    "record": None,
                    "recent_matches": [],
                    "injuries": [],
                    "stats": {},
                },
                "team2": {
                    "name": team_names[1],
                    "record": None,
                    "recent_matches": [],
                    "injuries": [],
                    "stats": {},
                },
            },
        }
        if not all(team_names):
            return base_context

        start_ts = match.get("startTs", match.get("start_ts"))
        try:
            event_date = datetime.fromtimestamp(
                float(start_ts), tz=timezone.utc
            ).strftime("%Y%m%d")
        except (TypeError, ValueError, OSError, OverflowError):
            event_date = datetime.now(timezone.utc).strftime("%Y%m%d")

        for league_slug in _scoreboard_leagues(sport_id, league_name):
            for event in self._fetch_scoreboard(sport_id, league_slug, event_date):
                raw_id = str(event.get("id") or "")
                competitions = event.get("competitions") or []
                if not raw_id or not isinstance(competitions, list):
                    continue
                for comp in competitions:
                    if not isinstance(comp, Mapping):
                        continue
                    competitors = comp.get("competitors") or []
                    orientation = _matchup_orientation(
                        competitors, team_names, sport_id
                    )
                    if orientation is None:
                        continue
                    normalized = {
                        **match,
                        "team1": team_names[0],
                        "team2": team_names[1],
                        "liga": {"name": league_name or league_slug},
                    }
                    context = self.build_espn_context(
                        event,
                        normalized,
                        sport_id,
                        league_slug,
                        comp_override=comp,
                    )
                    if orientation == "reversed":
                        context["teams"]["team1"], context["teams"]["team2"] = (
                            context["teams"]["team2"],
                            context["teams"]["team1"],
                        )
                        context["teams"]["team1"]["name"] = team_names[0]
                        context["teams"]["team2"]["name"] = team_names[1]
                    return context

        return base_context

    def _fetch_scoreboard(
        self, sport_id: int, league_slug: str, event_date: str
    ) -> list[dict[str, Any]]:
        cache_key = f"scoreboard:{sport_id}:{league_slug}:{event_date}"
        cached = self._scoreboard_cache.get(cache_key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]

        url_tpl = _ESPN_SCOREBOARD_URLS.get(sport_id)
        if url_tpl is None:
            return []
        events: list[dict[str, Any]] = []
        try:
            response = self._session.get(
                url_tpl.format(league=quote(league_slug, safe="")),
                params={"dates": event_date, "limit": 1000},
                timeout=8,
            )
            response.raise_for_status()
            payload = response.json()
            raw_events = payload.get("events", []) if isinstance(payload, Mapping) else []
            if isinstance(raw_events, list):
                events = [event for event in raw_events if isinstance(event, dict)]
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning(
                "ESPN scoreboard indisponible pour %s/%s: %s",
                league_slug,
                event_date,
                exc,
            )
        self._scoreboard_cache[cache_key] = (
            time.monotonic() + _SCOREBOARD_CACHE_TTL_SEC,
            events,
        )
        return events

    @staticmethod
    def _merge_espn_summary(
        ctx: dict[str, Any],
        summary: Mapping[str, Any],
        sport_id: int,
        normalized: Mapping[str, Any],
    ) -> None:
        team1_name = str(normalized.get("team1") or "").casefold()
        team2_name = str(normalized.get("team2") or "").casefold()

        injuries_groups = summary.get("injuries") or []
        if isinstance(injuries_groups, list):
            for grp in injuries_groups:
                if not isinstance(grp, Mapping):
                    continue
                grp_team = str((grp.get("team") or {}).get("displayName") or "").casefold()
                target_key = (
                    "team1"
                    if grp_team and (grp_team in team1_name or team1_name in grp_team)
                    else "team2"
                    if grp_team and (grp_team in team2_name or team2_name in grp_team)
                    else None
                )
                if target_key is None:
                    continue
                parsed_inj: list[dict[str, str]] = []
                for item in grp.get("injuries") or []:
                    if not isinstance(item, Mapping):
                        continue
                    athlete = item.get("athlete") or {}
                    name = str(athlete.get("displayName") or athlete.get("shortName") or "").strip()
                    status = str(item.get("status") or "").strip()
                    pos = str((athlete.get("position") or {}).get("abbreviation") or "").strip()
                    if name:
                        parsed_inj.append({"name": name, "status": status, "position": pos})
                if parsed_inj:
                    ctx["teams"][target_key]["injuries"] = parsed_inj[:8]

        leaders = summary.get("leaders") or []
        if isinstance(leaders, list):
            for group in leaders:
                if not isinstance(group, Mapping):
                    continue
                category = str(
                    group.get("name")
                    or group.get("displayName")
                    or group.get("abbreviation")
                    or ""
                ).casefold()
                if not any(
                    term in category
                    for term in (
                        "goal", "buteur", "point", "rebound",
                        "assist", "ace", "break", "serve",
                        "winner", "vainqueur",
                    )
                ):
                    continue
                team = group.get("team")
                team_name = str(
                    (team or {}).get("displayName")
                    or (team or {}).get("name")
                    or ""
                ).casefold()
                target_key = None
                if team_name and team_name == team1_name:
                    target_key = "team1"
                elif team_name and team_name == team2_name:
                    target_key = "team2"
                if target_key is None:
                    continue
                scorers = []
                for leader in group.get("leaders") or []:
                    if not isinstance(leader, Mapping):
                        continue
                    athlete = leader.get("athlete")
                    name = str(
                        (athlete or {}).get("displayName")
                        or (athlete or {}).get("shortName")
                        or ""
                    ).strip()
                    value = leader.get("value")
                    if name:
                        scorers.append(
                            {
                                "name": name,
                                "goals": value,
                                "metric": category,
                                "source": "ESPN",
                            }
                        )
                if scorers:
                    ctx["teams"][target_key]["top_scorers"] = scorers[:5]

        boxscore = summary.get("boxscore") or {}
        if isinstance(boxscore, Mapping) and sport_id == 4:
            for idx, team_box in enumerate((boxscore.get("teams") or [])[:2]):
                if not isinstance(team_box, Mapping):
                    continue
                b_name = str((team_box.get("team") or {}).get("displayName") or "").casefold()
                target_key = (
                    "team1"
                    if b_name and (b_name in team1_name or team1_name in b_name)
                    else "team2"
                    if b_name and (b_name in team2_name or team2_name in b_name)
                    else ("team1" if idx == 0 else "team2")
                )
                stats_map: dict[str, str] = {}
                for st in team_box.get("statistics") or []:
                    if isinstance(st, Mapping) and st.get("name") and st.get("displayValue") is not None:
                        stats_map[str(st["name"])] = str(st["displayValue"])
                if stats_map:
                    ctx["teams"][target_key]["stats"] = stats_map

    def _merge_recent_matches(
        self,
        ctx: dict[str, Any],
        competition: Mapping[str, Any],
        sport_id: int,
        league_slug: str,
    ) -> None:
        competitors = competition.get("competitors") or []
        if not isinstance(competitors, list):
            return
        teams = ctx.get("teams")
        if not isinstance(teams, dict):
            return

        for competitor in competitors:
            if not isinstance(competitor, Mapping):
                continue
            person_key = "athlete" if sport_id == 5 else "team"
            person = competitor.get(person_key)
            if not isinstance(person, Mapping):
                continue
            team_id = str(person.get("id") or "").strip()
            team_name = str(
                person.get("displayName")
                or person.get("name")
                or person.get("shortName")
                or ""
            )
            target_key = next(
                (
                    key
                    for key in ("team1", "team2")
                    if isinstance(teams.get(key), Mapping)
                    and team_names_match(
                        str(teams[key].get("name") or ""), team_name
                    )
                ),
                None,
            )
            if target_key is None:
                side = competitor.get("homeAway")
                target_key = (
                    "team1"
                    if side == "home"
                    else "team2"
                    if side == "away"
                    else None
                )
            if target_key is None:
                continue
            if team_id:
                teams[target_key]["recent_matches"] = self._fetch_recent_matches(
                    sport_id, league_slug, team_id
                )

    def _fetch_recent_matches(
        self, sport_id: int, league_slug: str, team_id: str
    ) -> list[dict[str, Any]]:
        cache_key = f"schedule:{sport_id}:{league_slug}:{team_id}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            matches = cached.get("matches")
            return matches if isinstance(matches, list) else []

        path_segment = "athletes" if sport_id == 5 else "teams"
        url = (
            f"https://site.api.espn.com/apis/site/v2/sports/"
            f"{'tennis' if sport_id == 5 else 'basketball'}/{league_slug}/"
            f"{path_segment}/{quote(team_id, safe='')}/schedule"
        )
        recent: list[dict[str, Any]] = []
        try:
            response = self._session.get(url, timeout=8)
            response.raise_for_status()
            payload = response.json()
            events = payload.get("events", []) if isinstance(payload, Mapping) else []
            if isinstance(events, list):
                for event in events:
                    result = _parse_recent_result(event, team_id, sport_id)
                    if result is not None:
                        recent.append(result)
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.debug(
                "Calendrier ESPN indisponible pour %s/%s/%s: %s",
                league_slug,
                path_segment,
                team_id,
                exc,
            )
        recent.sort(key=lambda item: str(item.get("date") or ""), reverse=True)
        result = recent[:5]
        self._set_cached(cache_key, {"matches": result})
        return result


def _opponent_name(match: Mapping[str, Any], team_number: int) -> str:
    opponent = match.get(f"opponent{team_number}")
    if not isinstance(opponent, Mapping):
        return ""
    return str(
        opponent.get("fullName")
        or opponent.get("fullNameEng")
        or opponent.get("name")
        or ""
    ).strip()


def _scoreboard_leagues(sport_id: int, league_name: str) -> tuple[str, ...]:
    name = league_name.casefold()
    if sport_id == 4:
        if "nba" in name:
            return ("nba",)
        if "ncaa" in name or "college" in name:
            return ("mens-college-basketball",)
        return ("nba", "mens-college-basketball")
    if "wta" in name or "women" in name or "femin" in name:
        return ("wta",)
    if "atp" in name or "men" in name or "homme" in name:
        return ("atp",)
    return ("atp", "wta")


def _matchup_orientation(
    competitors: Any, team_names: tuple[str, str], sport_id: int
) -> str | None:
    if not isinstance(competitors, list) or len(competitors) < 2:
        return None
    names: dict[str, str] = {}
    ordered_names: list[str] = []
    for competitor in competitors:
        if not isinstance(competitor, Mapping):
            continue
        person = competitor.get("athlete") if sport_id == 5 else competitor.get("team")
        if not isinstance(person, Mapping):
            person = competitor.get("team") or competitor.get("athlete") or {}
        name = str(
            person.get("displayName")
            or person.get("name")
            or person.get("shortName")
            or ""
        ).strip()
        if name:
            side = str(competitor.get("homeAway") or "").casefold()
            if side in ("home", "away"):
                names[side] = name
            ordered_names.append(name)
    if "home" in names and "away" in names:
        names_list = [names["home"], names["away"]]
    else:
        names_list = ordered_names[:2]
    if len(names_list) < 2:
        return None
    return (
        "same"
        if team_names_match(team_names[0], names_list[0])
        and team_names_match(team_names[1], names_list[1])
        else "reversed"
        if team_names_match(team_names[0], names_list[1])
        and team_names_match(team_names[1], names_list[0])
        else None
    )


def _parse_recent_result(
    event: Any, team_id: str, sport_id: int
) -> dict[str, Any] | None:
    if not isinstance(event, Mapping):
        return None
    status = event.get("status")
    status_type = status.get("type") if isinstance(status, Mapping) else {}
    if not isinstance(status_type, Mapping) or (
        status_type.get("state") != "post"
        and status_type.get("completed") is not True
    ):
        return None
    competitions = event.get("competitions") or []
    if not isinstance(competitions, list) or not competitions:
        return None
    competitors = competitions[0].get("competitors", [])
    if not isinstance(competitors, list):
        return None

    selected: Mapping[str, Any] | None = None
    opponent: Mapping[str, Any] | None = None
    for competitor in competitors:
        if not isinstance(competitor, Mapping):
            continue
        person_key = "athlete" if sport_id == 5 else "team"
        person = competitor.get(person_key)
        if not isinstance(person, Mapping):
            continue
        if str(person.get("id") or "") == team_id:
            selected = competitor
        else:
            opponent = competitor
    if selected is None or opponent is None:
        return None

    opponent_person = opponent.get("athlete" if sport_id == 5 else "team") or {}
    opponent_name = str(
        opponent_person.get("displayName")
        or opponent_person.get("name")
        or opponent_person.get("shortName")
        or ""
    ).strip()
    if not opponent_name:
        return None

    outcome: str | None = None
    if isinstance(selected.get("winner"), bool):
        outcome = "W" if selected["winner"] else "L"
    else:
        selected_score = _safe_float(selected.get("score"))
        opponent_score = _safe_float(opponent.get("score"))
        if selected_score is not None and opponent_score is not None:
            outcome = "W" if selected_score > opponent_score else "L"
    if outcome is None:
        return None

    selected_score_text = str(selected.get("score") or "").strip()
    opponent_score_text = str(opponent.get("score") or "").strip()
    return {
        "date": str(event.get("date") or ""),
        "opponent": opponent_name,
        "score": (
            f"{selected_score_text}-{opponent_score_text}"
            if selected_score_text and opponent_score_text
            else ""
        ),
        "outcome": outcome,
        "competition": str(event.get("name") or ""),
    }


def _form_and_goals_from_team(team: Mapping[str, Any]) -> tuple[float | None, float | None, float | None]:
    """Retourne (win_rate, avg_goals_scored, avg_goals_conceded) depuis recent_matches ou record."""
    recent = team.get("recent_matches")
    if isinstance(recent, list) and recent:
        pts = 0.0
        scored = 0.0
        conceded = 0.0
        n_outcomes = 0
        n_scores = 0
        for m in recent[:5]:
            if not isinstance(m, Mapping):
                continue
            out = str(m.get("outcome") or "").upper()
            if out == "W":
                pts += 1.0
                n_outcomes += 1
            elif out == "D":
                pts += 0.45
                n_outcomes += 1
            elif out == "L":
                n_outcomes += 1
            sc = str(m.get("score") or "")
            if "-" in sc:
                p1, _, p2 = sc.partition("-")
                s1, s2 = _safe_float(p1), _safe_float(p2)
                if s1 is not None and s2 is not None:
                    scored += s1
                    conceded += s2
                    n_scores += 1
        win_rate = (pts / n_outcomes) if n_outcomes > 0 else None
        avg_gf = (scored / n_scores) if n_scores > 0 else None
        avg_ga = (conceded / n_scores) if n_scores > 0 else None
        return win_rate, avg_gf, avg_ga

    record = str(team.get("record") or "").strip()
    if "-" in record:
        parts = record.split("-")
        w = _safe_float(parts[0])
        l = _safe_float(parts[1])
        if w is not None and l is not None and (w + l) > 0:
            return w / (w + l), None, None
    return None, None, None


def compute_contextual_adjustment(
    match: Mapping[str, Any],
    group_id: int,
    event_type: int,
) -> tuple[float, list[str]]:
    """Calcule un ajustement borné de probabilité [-0.05, +0.05] depuis les facteurs vérifiés."""
    ext = match.get("external_context")
    stats = match.get("match_statistics")
    if not isinstance(ext, Mapping) and not isinstance(stats, Mapping):
        return 0.0, []

    sport_id = _detect_sport_id(match)
    adj = 0.0
    notes: list[str] = []

    teams = ext.get("teams") if isinstance(ext, Mapping) else {}
    t1 = teams.get("team1") if isinstance(teams, Mapping) else {}
    t2 = teams.get("team2") if isinstance(teams, Mapping) else {}

    f1, gf1, ga1 = _form_and_goals_from_team(t1) if isinstance(t1, Mapping) else (None, None, None)
    f2, gf2, ga2 = _form_and_goals_from_team(t2) if isinstance(t2, Mapping) else (None, None, None)
    if f1 is not None and f2 is not None:
        form_diff = f1 - f2
        if abs(form_diff) >= 0.20:
            form_delta = max(-0.025, min(0.025, form_diff * 0.04))
            if group_id == 1 and event_type == 1:
                adj += form_delta
            elif group_id == 1 and event_type == 3:
                adj -= form_delta
            elif group_id == 8 and event_type == 4:
                adj += form_delta * 0.7
            elif group_id == 8 and event_type == 6:
                adj -= form_delta * 0.7
            notes.append(f"Forme récente ({f1:.0%} vs {f2:.0%})")

    if gf1 is not None and ga1 is not None and gf2 is not None and ga2 is not None:
        projected_goals = ((gf1 + ga2) / 2.0) + ((gf2 + ga1) / 2.0)
        if group_id == 17 and event_type in (9, 10):
            if projected_goals >= 3.1:
                adj += 0.02 if event_type == 9 else -0.02
                notes.append(f"Tendance offensive ({projected_goals:.1f} buts/match)")
            elif projected_goals <= 1.8:
                adj += -0.02 if event_type == 9 else 0.02
                notes.append(f"Tendance fermée ({projected_goals:.1f} buts/match)")
        elif group_id in (14, 19):
            both_score_rate = min(gf1, gf2)
            if both_score_rate >= 1.4 and min(ga1, ga2) >= 1.1:
                adj += 0.015
                notes.append("Attaques actives des deux côtés")

    if isinstance(t1, Mapping) and isinstance(t2, Mapping):
        st1 = t1.get("standing") or t1.get("domestic_standing")
        st2 = t2.get("standing") or t2.get("domestic_standing")
        r1 = _safe_float(st1.get("rank")) if isinstance(st1, Mapping) else None
        r2 = _safe_float(st2.get("rank")) if isinstance(st2, Mapping) else None
        if r1 is not None and r2 is not None and abs(r1 - r2) >= 6 and group_id == 1 and event_type in (1, 3):
            rank_delta = 0.015 if r1 < r2 else -0.015
            adj += rank_delta if event_type == 1 else -rank_delta
            notes.append(f"Classement (#{int(r1)} vs #{int(r2)})")

    inj1 = t1.get("injuries") if isinstance(t1, Mapping) else []
    inj2 = t2.get("injuries") if isinstance(t2, Mapping) else []
    out1 = sum(1 for i in (inj1 or []) if isinstance(i, Mapping) and "out" in str(i.get("status", "")).lower())
    out2 = sum(1 for i in (inj2 or []) if isinstance(i, Mapping) and "out" in str(i.get("status", "")).lower())
    if not out1 and isinstance(inj1, list):
        out1 = len(inj1)
    if not out2 and isinstance(inj2, list):
        out2 = len(inj2)

    if sport_id in (1, 4) and group_id == 1 and event_type in (1, 3) and (out1 != out2):
        diff = out2 - out1
        delta = max(-0.03, min(0.03, diff * 0.008))
        if event_type == 1:
            adj += delta
        elif event_type == 3:
            adj -= delta
        if abs(diff) >= 2:
            notes.append(f"Absences ({out1} vs {out2})")

    weather = ext.get("weather") if isinstance(ext, Mapping) else None
    if sport_id == 1 and isinstance(weather, Mapping) and group_id == 17 and event_type in (9, 10):
        rain = _safe_float(weather.get("precipitation_probability_pct")) or 0.0
        wind = _safe_float(weather.get("wind_kmh")) or 0.0
        if rain >= 65 or wind >= 35:
            adj += -0.02 if event_type == 9 else 0.02
            notes.append(f"Météo difficile (pluie {rain:.0f}%, vent {wind:.0f} km/h)")

    if isinstance(stats, Mapping):
        recent = stats.get("recent_form") or {}
        if isinstance(recent, Mapping):
            rt1 = recent.get("team1") or {}
            rt2 = recent.get("team2") or {}
            yc1 = _safe_float(rt1.get("yellow_cards")) if isinstance(rt1, Mapping) else None
            yc2 = _safe_float(rt2.get("yellow_cards")) if isinstance(rt2, Mapping) else None
            if yc1 is not None and yc2 is not None and (yc1 + yc2) >= 5.0:
                notes.append(f"Match engagé ({yc1:g} + {yc2:g} cartons jaunes/match)")

    if sport_id == 5 and isinstance(ext, Mapping) and ext.get("surface"):
        notes.append(f"Surface : {ext['surface']}")

    adj = max(-_MAX_CONTEXT_ADJUSTMENT, min(_MAX_CONTEXT_ADJUSTMENT, adj))
    return round(adj, 4), notes


def format_telegram_context_lines(
    match: Mapping[str, Any],
    ai_review: Mapping[str, Any] | None = None,
) -> list[str]:
    """Formate le bloc HTML '📌 Contexte & Facteurs clés' uniquement avec des données réelles."""
    sport_id = _detect_sport_id(match)
    ext = match.get("external_context")
    stats = match.get("match_statistics")
    items: list[str] = []

    team1 = str(match.get("team1") or "Équipe 1")
    team2 = str(match.get("team2") or "Équipe 2")
    league = match.get("liga")
    league_name = (
        league.get("name")
        or league.get("nameEng")
        or league.get("fullName")
        or league.get("fullNameEng")
        if isinstance(league, Mapping)
        else None
    )
    if not league_name and isinstance(ext, Mapping):
        league_name = ext.get("league_name")
    if league_name:
        items.append(f"• Compétition : {escape(str(league_name))}")

    if isinstance(ext, Mapping):
        teams = ext.get("teams")
        if isinstance(teams, Mapping):
            t1 = teams.get("team1") or {}
            t2 = teams.get("team2") or {}

            parts_form: list[str] = []
            for label, t in ((team1, t1), (team2, t2)):
                if not isinstance(t, Mapping):
                    continue
                seg: list[str] = []
                st = t.get("standing") or t.get("domestic_standing")
                if isinstance(st, Mapping) and st.get("rank"):
                    seg.append(f"#{st['rank']}")
                if t.get("record"):
                    seg.append(str(t["record"]))
                recent = t.get("recent_matches")
                if isinstance(recent, list) and recent:
                    outcomes = "".join(
                        escape(str(m.get("outcome") or "?"))
                        for m in recent[:5]
                        if isinstance(m, Mapping)
                    )
                    if outcomes:
                        seg.append(f"forme {outcomes}")
                if seg:
                    parts_form.append(f"{escape(label)} ({", ".join(escape(s) for s in seg)})")
            if parts_form:
                items.append("• Forme/Bilan : " + " vs ".join(parts_form))

            inj_parts: list[str] = []
            for label, t in ((team1, t1), (team2, t2)):
                if not isinstance(t, Mapping):
                    continue
                inj = t.get("injuries")
                if isinstance(inj, list) and inj:
                    names = [
                        str(i.get("name") or i.get("player") or "")
                        for i in inj[:3]
                        if isinstance(i, Mapping)
                        and (i.get("name") or i.get("player"))
                    ]
                    extra = f" (+{len(inj) - 3})" if len(inj) > 3 else ""
                    if names:
                        inj_parts.append(f"{escape(label)} : {", ".join(escape(n) for n in names)}{extra}")
                    else:
                        inj_parts.append(f"{escape(label)} : {len(inj)} absent(s)")
            if inj_parts:
                items.append(
                    "• Absences : "
                    + " | ".join(inj_parts)
                    + " · sources ESPN / EventsStat"
                )

            scorer_parts: list[str] = []
            for label, team in ((team1, t1), (team2, t2)):
                if not isinstance(team, Mapping):
                    continue
                scorers = team.get("top_scorers")
                if not isinstance(scorers, list) or not scorers:
                    continue
                names = []
                for scorer in scorers[:3]:
                    if not isinstance(scorer, Mapping):
                        continue
                    name = str(scorer.get("name") or "").strip()
                    goals = scorer.get("goals")
                    if not name:
                        continue
                    names.append(
                        f"{escape(name)} ({escape(str(goals))} buts)"
                        if goals is not None
                        else escape(name)
                    )
                if names:
                    scorer_parts.append(
                        f"{escape(label)} : {', '.join(names)}"
                    )
            if scorer_parts:
                items.append("• Butteurs ESPN : " + " | ".join(scorer_parts))

            stat_parts: list[str] = []
            for label, t in ((team1, t1), (team2, t2)):
                team_stats = t.get("stats") if isinstance(t, Mapping) else None
                if not isinstance(team_stats, Mapping) or not team_stats:
                    continue
                values = [
                    f"{escape(str(key))} {escape(str(value))}"
                    for key, value in list(team_stats.items())[:4]
                    if value is not None
                ]
                if values:
                    stat_parts.append(f"{escape(label)} : {', '.join(values)}")
            if stat_parts:
                items.append("• Statistiques EventsStat : " + " | ".join(stat_parts))

            recent_parts: list[str] = []
            for label, t in ((team1, t1), (team2, t2)):
                recent = t.get("recent_matches") if isinstance(t, Mapping) else None
                if not isinstance(recent, list) or not recent:
                    continue
                results = [
                    f"{str(item.get('outcome') or '?')} vs "
                    f"{escape(str(item.get('opponent') or 'adversaire'))}"
                    + (
                        f" ({escape(str(item['score']))})"
                        if item.get("score")
                        else ""
                    )
                    for item in recent[:3]
                    if isinstance(item, Mapping)
                ]
                if results:
                    recent_parts.append(f"{escape(label)} : " + ", ".join(results))
            if recent_parts:
                items.append("• Derniers matchs : " + " | ".join(recent_parts))

        if sport_id == 5 and ext.get("surface"):
            items.append(f"• Surface : {escape(str(ext['surface']))}")

        weather = ext.get("weather")
        if sport_id == 1 and isinstance(weather, Mapping):
            cond = weather.get("conditions")
            temp = weather.get("temperature_c")
            rain = weather.get("precipitation_probability_pct")
            wind = weather.get("wind_kmh")
            w_bits = []
            if cond:
                w_bits.append(str(cond))
            if temp is not None:
                w_bits.append(f"{temp}°C")
            if rain is not None:
                w_bits.append(f"pluie {rain}%")
            if wind is not None:
                w_bits.append(f"vent {wind} km/h")
            if w_bits:
                items.append(
                    "• Météo Open-Meteo : " + escape(" · ".join(w_bits))
                )

    if isinstance(stats, Mapping):
        h2h = stats.get("head_to_head")
        if isinstance(h2h, Mapping) and h2h.get("matches_played"):
            items.append(f"• H2H : {int(h2h['matches_played'])} confrontation(s) répertoriée(s)")
        recent = stats.get("recent_form")
        if isinstance(recent, Mapping):
            rt1 = recent.get("team1") or {}
            rt2 = recent.get("team2") or {}
            if isinstance(rt1, Mapping) and isinstance(rt2, Mapping):
                g1, g2 = rt1.get("goals"), rt2.get("goals")
                if g1 is not None and g2 is not None:
                    unit = "points" if sport_id == 4 else "jeux" if sport_id == 5 else "buts"
                    items.append(
                        f"• Moy. {unit} récents : {escape(team1)} {g1} | {escape(team2)} {g2}"
                    )
                y1, y2 = rt1.get("yellow_cards"), rt2.get("yellow_cards")
                if y1 is not None and y2 is not None:
                    items.append(f"• Cartons jaunes/match : {y1} vs {y2}")

    xbet_intel = match.get("xbet_intelligence")
    if isinstance(xbet_intel, Mapping):
        meta_bits: list[str] = []
        if xbet_intel.get("is_top_league"):
            meta_bits.append("Compétition majeure (Top 1xBet)")
        ev_cnt = int(xbet_intel.get("events_count") or 0)
        if ev_cnt > 0:
            meta_bits.append(f"{ev_cnt} marchés ouverts")
        if xbet_intel.get("has_lineups"):
            meta_bits.append("compositions confirmées")
        if meta_bits:
            items.append("• Liquidité 1xBet : " + escape(" · ".join(meta_bits)))

        period_str = str(xbet_intel.get("period_scores_str") or "").strip()
        period_name = str(xbet_intel.get("current_period_name") or "").strip()
        if period_str:
            p_label = f"{period_name} ({period_str})" if period_name else period_str
            items.append(f"• Périodes LIVE : {escape(p_label)}")

        tablo_lines = xbet_intel.get("tablo_summary_lines")
        if isinstance(tablo_lines, list) and tablo_lines:
            items.append(
                "• Stats LIVE 1xBet : "
                + escape(" | ".join(str(x) for x in tablo_lines[:4]))
            )

    if not items:
        return []
    return ["📌 <b>Contexte &amp; Facteurs clés</b>", *items]
