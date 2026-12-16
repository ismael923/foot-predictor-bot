"""External context provider for real-football match analysis."""

from __future__ import annotations

import time
import unicodedata
import re
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import requests


LEAGUE_SLUGS = {
    "premier league": "eng.1",
    "english premier league": "eng.1",
    "england premier league": "eng.1",
    "english championship": "eng.2",
    "efl championship": "eng.2",
    "bundesliga": "ger.1",
    "german bundesliga": "ger.1",
    "2 bundesliga": "ger.2",
    "bundesliga 2": "ger.2",
    "la liga": "esp.1",
    "spanish la liga": "esp.1",
    "la liga 2": "esp.2",
    "segunda division": "esp.2",
    "ligue 1": "fra.1",
    "french ligue 1": "fra.1",
    "ligue 2": "fra.2",
    "serie a": "ita.1",
    "italian serie a": "ita.1",
    "italian serie b": "ita.2",
    "primeira liga": "por.1",
    "portuguese primeira liga": "por.1",
    "eredivisie": "ned.1",
    "eerste divisie": "ned.2",
    "jupiler pro league": "bel.1",
    "scottish premiership": "sco.1",
    "russian premier league": "rus.1",
    "russia premier league": "rus.1",
    "norwegian eliteserien": "nor.1",
    "norway eliteserien": "nor.1",
    "eliteserien": "nor.1",
    "turkish super lig": "tur.1",
    "turkey super lig": "tur.1",
    "super lig": "tur.1",
    "j league": "jpn.1",
    "j1 league": "jpn.1",
    "japan j league": "jpn.1",
    "japan j1 league": "jpn.1",
    "a league": "aus.1",
    "a league men": "aus.1",
    "australia a league": "aus.1",
    "thai league 1": "tha.1",
    "thailand premier league": "tha.1",
    "uefa champions league": "uefa.champions",
    "champions league": "uefa.champions",
    "uefa europa league": "uefa.europa",
    "uefa conference league": "uefa.europa.conf",
    "afc champions league": "afc.champions",
    "afc champions league elite": "afc.champions",
    "caf champions league": "caf.champions",
    "brazilian serie a": "bra.1",
    "brazilian serie b": "bra.2",
    "argentine primera division": "arg.1",
    "argentine primera nacional": "arg.2",
    "liga mx": "mex.1",
    "major league soccer": "usa.1",
    "scottish championship": "sco.2",
    "scottish premiership": "sco.1",
}

DOMESTIC_LEAGUE_NAMES = {
    "eng.1": "Premier League",
    "eng.2": "English Championship",
    "ger.1": "Bundesliga",
    "ger.2": "2. Bundesliga",
    "esp.1": "La Liga",
    "esp.2": "La Liga 2",
    "fra.1": "Ligue 1",
    "fra.2": "Ligue 2",
    "ita.1": "Serie A",
    "ita.2": "Serie B",
    "por.1": "Primeira Liga",
    "ned.1": "Eredivisie",
    "ned.2": "Eerste Divisie",
    "bel.1": "Pro League",
    "sco.1": "Scottish Premiership",
    "rus.1": "Russian Premier League",
    "bra.2": "Brasileirão Série B",
    "nor.1": "Eliteserien",
    "tur.1": "Süper Lig",
    "jpn.1": "J1 League",
    "aus.1": "A-League",
    "tha.1": "Thai League 1",
    "arg.2": "Primera Nacional",
    "sco.2": "Scottish Championship",
    "bra.1": "Brasileirão Série A",
    "arg.1": "Primera División Argentina",
    "mex.1": "Liga MX",
    "usa.1": "MLS",
}

DOMESTIC_LEAGUE_SLUGS = tuple(DOMESTIC_LEAGUE_NAMES)

_NON_TEAM_TOKENS = {
    "a",
    "ac",
    "afc",
    "as",
    "cf",
    "club",
    "de",
    "del",
    "fc",
    "fk",
    "football",
    "osc",
    "sc",
    "sk",
    "sv",
    "tsg",
    "vfb",
}

_TEAM_NAME_ALIASES = {
    "akhmat": "akhmat grozny",
    "barcelone": "barcelona",
    "bruges": "brugge",
    "inter milan": "internazionale",
    "internazionale milano": "internazionale",
    "sabah baku": "sabah",
    "sporting clube portugal": "sporting cp",
    "sporting portugal": "sporting cp",
}

_WEATHER_CODES = {
    0: "Ciel dégagé",
    1: "Principalement dégagé",
    2: "Partiellement nuageux",
    3: "Couvert",
    45: "Brouillard",
    48: "Brouillard givrant",
    51: "Bruine légère",
    61: "Pluie légère",
    63: "Pluie",
    65: "Pluie forte",
    71: "Neige légère",
    73: "Neige",
    75: "Neige forte",
    80: "Averses légères",
    81: "Averses",
    82: "Averses fortes",
    95: "Orages",
    96: "Orages avec grêle",
    99: "Orages avec forte grêle",
}


def _normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(character for character in text if not unicodedata.combining(character))


def _team_key(value: Any) -> str:
    normalized = _normalize(value)
    tokens = re.findall(r"[a-z0-9]+", normalized)
    key = " ".join(token for token in tokens if token not in _NON_TEAM_TOKENS)
    return _TEAM_NAME_ALIASES.get(key, key)


def _league_key(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _normalize(value)))


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _as_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


class FootballContextProvider:
    def __init__(self, timeout_seconds: float = 8.0) -> None:
        self._timeout = timeout_seconds
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "Terminat-AI/1.0",
            }
        )
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._standings_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}

    def _cached(self, key: str, ttl: float) -> dict[str, Any] | None:
        cached = self._cache.get(key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        return None

    def _get_json(self, url: str) -> dict[str, Any] | None:
        try:
            response = self._session.get(url, timeout=self._timeout)
            response.raise_for_status()
            payload = response.json()
            return payload if isinstance(payload, dict) else None
        except (requests.RequestException, ValueError):
            return None

    def _league_slug(self, match: Mapping[str, Any]) -> str | None:
        league = match.get("liga")
        if isinstance(league, Mapping):
            for key in ("nameEng", "name", "fullNameEng", "fullName"):
                name = _as_text(league.get(key))
                slug = LEAGUE_SLUGS.get(_league_key(name))
                if slug:
                    return slug
        return None

    def _fetch_standings(self, slug: str) -> dict[str, dict[str, Any]]:
        cached = self._standings_cache.get(slug)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]

        payload = self._get_json(
            f"https://site.api.espn.com/apis/v2/sports/soccer/{slug}/standings"
        )
        standings: dict[str, dict[str, Any]] = {}
        if payload:
            children = payload.get("children")
            if isinstance(children, list):
                for child in children:
                    if not isinstance(child, dict):
                        continue
                    standing = child.get("standings")
                    if not isinstance(standing, dict):
                        continue
                    entries = standing.get("entries")
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        team = entry.get("team")
                        if not isinstance(team, dict):
                            continue
                        team_name = _as_text(team.get("displayName") or team.get("name"))
                        stats: dict[str, Any] = {}
                        for item in entry.get("stats") or []:
                            if not isinstance(item, dict):
                                continue
                            name = _as_text(item.get("name"))
                            if name:
                                stats[name] = item.get("displayValue", item.get("value"))
                        note = entry.get("note")
                        rank_value = (
                            note.get("rank")
                            if isinstance(note, dict)
                            else None
                        )
                        if rank_value is None:
                            rank_value = stats.get("rank")
                        rank_number = _number(rank_value)
                        rank = (
                            int(rank_number)
                            if rank_number is not None
                            and rank_number > 0
                            and rank_number.is_integer()
                            else None
                        )
                        logos = team.get("logos")
                        logo_url = None
                        if isinstance(logos, list):
                            for logo_item in logos:
                                if isinstance(logo_item, dict):
                                    href = _as_text(logo_item.get("href"))
                                    if href:
                                        logo_url = href
                                        break
                        standing = {
                            "team": team_name,
                            "team_id": _as_text(team.get("id")) or None,
                            "logo_url": logo_url,
                            "rank": rank,
                            "played": stats.get("gamesPlayed"),
                            "wins": stats.get("wins"),
                            "draws": stats.get("ties"),
                            "losses": stats.get("losses"),
                            "goals_for": stats.get("pointsFor"),
                            "goals_against": stats.get("pointsAgainst"),
                            "goal_difference": stats.get("pointDifferential"),
                            "points": stats.get("points"),
                        }
                        for name in (
                            team_name,
                            team.get("shortDisplayName"),
                            team.get("abbreviation"),
                            team.get("nickname"),
                        ):
                            key = _team_key(name)
                            if key:
                                standings[key] = standing
        self._standings_cache[slug] = (
            time.monotonic() + 30 * 60,
            standings,
        )
        return standings

    @staticmethod
    def _find_standing(
        team_name: str, standings: Mapping[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        key = _team_key(team_name)
        if not key:
            return None
        exact = standings.get(key)
        if exact is not None:
            return exact

        candidates_by_team: dict[str, tuple[float, dict[str, Any]]] = {}
        for candidate_key, standing in standings.items():
            if min(len(key), len(candidate_key)) < 6:
                continue
            similarity = SequenceMatcher(None, key, candidate_key).ratio()
            if similarity >= 0.80:
                team_id = _as_text(standing.get("team_id")) or candidate_key
                current = candidates_by_team.get(team_id)
                if current is None or similarity > current[0]:
                    candidates_by_team[team_id] = (similarity, standing)
        candidates = list(candidates_by_team.values())
        if not candidates:
            return None
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        if (
            len(candidates) > 1
            and candidates[0][0] - candidates[1][0] <= 0.04
        ):
            return None
        return candidates[0][1]

    def _fetch_domestic_standings(self) -> dict[str, dict[str, dict[str, Any]]]:
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = executor.map(
                self._fetch_standings, DOMESTIC_LEAGUE_SLUGS
            )
            return {
                slug: standings
                for slug, standings in zip(DOMESTIC_LEAGUE_SLUGS, results)
                if standings
            }

    @classmethod
    def _find_domestic_standing(
        cls,
        team_name: str,
        league_standings: Mapping[str, Mapping[str, dict[str, Any]]],
    ) -> tuple[str, dict[str, Any]] | None:
        key = _team_key(team_name)
        exact_matches = [
            (slug, standings[key])
            for slug, standings in league_standings.items()
            if key in standings
        ]
        if exact_matches:
            return exact_matches[0] if len(exact_matches) == 1 else None

        matches: list[tuple[str, dict[str, Any]]] = []
        for slug, standings in league_standings.items():
            standing = cls._find_standing(team_name, standings)
            if standing is not None:
                matches.append((slug, standing))
        return matches[0] if len(matches) == 1 else None

    def _fetch_team_schedule(
        self, slug: str, team_id: str
    ) -> list[dict[str, Any]]:
        payload = self._get_json(
            f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{team_id}/schedule"
        )
        if not payload:
            return []
        recent: list[dict[str, Any]] = []
        for event in payload.get("events") or []:
            if not isinstance(event, dict):
                continue
            competition = (
                event.get("competitions")[0]
                if isinstance(event.get("competitions"), list)
                and event["competitions"]
                else {}
            )
            status = event.get("status") if isinstance(event.get("status"), dict) else {}
            status_type = status.get("type") if isinstance(status.get("type"), dict) else {}
            competition_status = (
                competition.get("status")
                if isinstance(competition.get("status"), dict)
                else {}
            )
            competition_status_type = (
                competition_status.get("type")
                if isinstance(competition_status.get("type"), dict)
                else {}
            )
            competitors = competition.get("competitors")
            if not isinstance(competitors, list):
                continue
            own = next(
                (
                    item
                    for item in competitors
                    if isinstance(item, dict)
                    and _as_text(item.get("id")) == team_id
                ),
                None,
            )
            opponent = next(
                (
                    item
                    for item in competitors
                    if isinstance(item, dict)
                    and _as_text(item.get("id")) != team_id
                ),
                None,
            )
            if not isinstance(own, dict) or not isinstance(opponent, dict):
                continue
            top_scorers: list[dict[str, Any]] = []
            for leader_group in own.get("leaders") or []:
                if not isinstance(leader_group, dict):
                    continue
                category = _as_text(
                    leader_group.get("name")
                    or leader_group.get("displayName")
                    or leader_group.get("abbreviation")
                ).casefold()
                if "goal" not in category and "buteur" not in category:
                    continue
                for leader in leader_group.get("leaders") or []:
                    if not isinstance(leader, dict):
                        continue
                    athlete = leader.get("athlete")
                    name = _as_text(
                        (athlete or {}).get("displayName")
                        or (athlete or {}).get("shortName")
                    )
                    if name:
                        top_scorers.append(
                            {
                                "name": name,
                                "goals": leader.get("value"),
                                "source": "ESPN",
                            }
                        )
            own_team = own.get("team") if isinstance(own.get("team"), dict) else {}
            opponent_team = (
                opponent.get("team")
                if isinstance(opponent.get("team"), dict)
                else {}
            )
            own_score = _number(own.get("score"))
            opponent_score = _number(opponent.get("score"))
            if own_score is None or opponent_score is None:
                continue
            if own_score > opponent_score:
                outcome = "W"
            elif own_score < opponent_score:
                outcome = "L"
            else:
                outcome = "D"
            recent_entry = {
                "date": _as_text(event.get("date")),
                "opponent": _as_text(
                    opponent_team.get("displayName")
                    or opponent_team.get("name")
                ),
                "score": f"{int(own_score)}-{int(opponent_score)}",
                "outcome": outcome,
                "home": own.get("homeAway") == "home",
                "venue": (
                    competition.get("venue", {}).get("fullName")
                    if isinstance(competition.get("venue"), dict)
                    else None
                ),
            }
            if top_scorers:
                recent_entry["top_scorers"] = top_scorers[:5]
            recent.append(recent_entry)
        return recent[:5]

    def _fetch_team_injuries(
        self, slug: str, team_id: str
    ) -> list[dict[str, Any]]:
        payload = self._get_json(
            f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{team_id}/injuries"
        )
        if not payload:
            return []

        injuries: list[dict[str, Any]] = []

        def walk(value: Any) -> None:
            if isinstance(value, list):
                for item in value:
                    walk(item)
                return
            if not isinstance(value, dict):
                return
            player_name = _as_text(
                value.get("athleteDisplayName")
                or value.get("fullName")
                or value.get("displayName")
            )
            status = value.get("status")
            if isinstance(status, dict):
                status = status.get("displayName") or status.get("name")
            detail = value.get("details")
            if isinstance(detail, dict):
                detail = detail.get("detail") or detail.get("type")
            if player_name:
                injuries.append(
                    {
                        "player": player_name,
                        "status": _as_text(status) or "Inconnu",
                        "detail": _as_text(detail) or None,
                        "source": "ESPN",
                    }
                )
            for nested in value.values():
                if isinstance(nested, (dict, list)):
                    walk(nested)

        walk(payload)
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for injury in injuries:
            key = _normalize(injury["player"])
            if key and key not in seen:
                seen.add(key)
                unique.append(injury)
        return unique[:12]

    def _fetch_weather(
        self, city: str, start_timestamp: Any
    ) -> dict[str, Any] | None:
        city = city.strip()
        if not city:
            return None
        try:
            timestamp = float(start_timestamp)
        except (TypeError, ValueError):
            timestamp = 0
        if timestamp <= 0:
            return None

        cache_key = f"weather:{_normalize(city)}:{int(timestamp // 3600)}"
        cached = self._cached(cache_key, 3 * 60 * 60)
        if cached is not None:
            return cached

        geocoding = self._get_json(
            "https://geocoding-api.open-meteo.com/v1/search?"
            f"name={quote(city)}&count=1&language=fr&format=json"
        )
        if not geocoding or not geocoding.get("results"):
            return None
        location = geocoding["results"][0]
        latitude = location.get("latitude")
        longitude = location.get("longitude")
        timezone_name = location.get("timezone") or "Europe/Paris"
        match = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        date = match.date().isoformat()

        forecast = self._get_json(
            "https://api.open-meteo.com/v1/forecast?"
            f"latitude={latitude}&longitude={longitude}"
            "&hourly=temperature_2m,precipitation_probability,"
            "weather_code,wind_speed_10m"
            f"&forecast_days=16&timezone={quote(timezone_name)}"
        )
        if not forecast or not isinstance(forecast.get("hourly"), dict):
            return None
        hourly = forecast["hourly"]
        times = hourly.get("time") or []
        target = match.strftime("%Y-%m-%dT%H:00")
        index = times.index(target) if target in times else None
        if index is None:
            candidates = [
                abs(
                    datetime.fromisoformat(_as_text(time_value)).replace(
                        tzinfo=timezone.utc
                    ).timestamp()
                    - timestamp
                )
                for time_value in times
                if isinstance(time_value, str)
                and time_value.startswith(date)
            ]
            if not candidates:
                return None
            closest_timestamp = min(candidates)
            index = [
                abs(
                    datetime.fromisoformat(_as_text(time_value)).replace(
                        tzinfo=timezone.utc
                    ).timestamp()
                    - timestamp
                )
                for time_value in times
            ].index(closest_timestamp)

        def at(key: str) -> Any:
            values = hourly.get(key)
            return values[index] if isinstance(values, list) and index < len(values) else None

        code = at("weather_code")
        weather = {
            "city": location.get("name") or city,
            "temperature_c": at("temperature_2m"),
            "precipitation_probability_pct": at("precipitation_probability"),
            "wind_kmh": at("wind_speed_10m"),
            "conditions": _WEATHER_CODES.get(int(code), "Conditions inconnues")
            if isinstance(code, (int, float))
            else "Conditions inconnues",
            "source": "Open-Meteo",
        }
        self._cache[cache_key] = (
            time.monotonic() + 3 * 60 * 60,
            weather,
        )
        return weather

    def _extract_feed_weather(
        self, match: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        match_info = match.get("matchInfo")
        if not isinstance(match_info, Mapping):
            return None

        def clean_number(value: Any) -> float | None:
            if isinstance(value, bool):
                return None
            text = _as_text(value).replace(",", ".")
            text = text.strip().replace("+", "").replace("°C", "")
            match_number = re.search(r"-?\d+(?:\.\d+)?", text)
            return float(match_number.group()) if match_number else None

        location = _as_text(match_info.get("location"))
        city = ""
        if "(" in location and ")" in location:
            city = location.rsplit("(", 1)[1].split(")", 1)[0].strip()
        if not city:
            city = location.strip()

        temperature = clean_number(match_info.get("temperature"))
        wind = clean_number(match_info.get("weatherWindParam"))
        precipitation = clean_number(
            match_info.get("weatherPrecipitationChance")
        )
        pressure = clean_number(match_info.get("weatherPressure"))
        humidity = clean_number(match_info.get("weatherHumidity"))
        conditions = _as_text(match_info.get("weatherDescription"))
        if not any(
            value is not None
            for value in (
                temperature,
                wind,
                precipitation,
                pressure,
                humidity,
            )
        ) and not conditions:
            return None
        return {
            "city": city or None,
            "temperature_c": temperature,
            "precipitation_probability_pct": precipitation,
            "wind_kmh": (
                round(wind * 3.6, 1) if wind is not None else None
            ),
            "pressure_mmhg": pressure,
            "humidity_pct": humidity,
            "conditions": conditions or "Conditions non renseignées",
            "source": "1xBet matchInfo",
        }

    def _merge_match_statistics(
        self,
        team_context: dict[str, dict[str, Any]],
        match: Mapping[str, Any],
    ) -> None:
        match_statistics = match.get("match_statistics")
        if not isinstance(match_statistics, Mapping):
            return
        lineups = match_statistics.get("lineups")
        if not isinstance(lineups, Mapping):
            return
        for team_key in ("team1", "team2"):
            lineup = lineups.get(team_key)
            if not isinstance(lineup, Mapping):
                continue
            target = team_context.get(team_key)
            if target is None:
                continue
            starters = lineup.get("starters")
            not_in_lineup = lineup.get("not_in_lineup")
            coach = lineup.get("coach")
            if isinstance(starters, list):
                target["lineup"] = [
                    player for player in starters[:30] if isinstance(player, str)
                ]
            if isinstance(not_in_lineup, list):
                target["not_in_lineup"] = [
                    player
                    for player in not_in_lineup[:30]
                    if isinstance(player, str)
                ]
                existing = {
                    _normalize(item["player"])
                    for item in target["injuries"]
                    if isinstance(item, dict)
                }
                for player in target["not_in_lineup"]:
                    if _normalize(player) not in existing:
                        target["injuries"].append(
                            {
                                "player": player,
                                "status": "Absent de la composition",
                                "detail": "Hors de la formation",
                                "source": "EventsStat",
                            }
                        )
            if isinstance(coach, str) and coach.strip():
                target["coach"] = coach.strip()

    def build_context(self, match: Mapping[str, Any]) -> dict[str, Any]:
        slug = self._league_slug(match)
        teams: list[str] = []
        for index in (1, 2):
            opponent = match.get(f"opponent{index}")
            opponent_name = ""
            if isinstance(opponent, Mapping):
                opponent_name = _as_text(
                    opponent.get("fullName")
                    or opponent.get("fullNameEng")
                    or opponent.get("name")
                )
            teams.append(opponent_name or _as_text(match.get(f"team{index}")))

        league = match.get("liga")
        league_name = ""
        if isinstance(league, Mapping):
            league_name = _as_text(
                league.get("name")
                or league.get("nameEng")
                or league.get("fullName")
                or league.get("fullNameEng")
            )

        standings = self._fetch_standings(slug) if slug else {}
        if slug in DOMESTIC_LEAGUE_NAMES:
            domestic_standings = {slug: standings} if standings else {}
        else:
            domestic_standings = self._fetch_domestic_standings()
        team_context: dict[str, dict[str, Any]] = {}
        for index, team_name in enumerate(teams, start=1):
            name = team_name
            standing = self._find_standing(name, standings)
            domestic_match = self._find_domestic_standing(
                name, domestic_standings
            )
            domestic_slug = (
                domestic_match[0] if domestic_match is not None else None
            )
            domestic_standing = (
                domestic_match[1] if domestic_match is not None else None
            )
            data_status = (
                "available"
                if standing is not None or domestic_standing is not None
                else "team_not_matched"
                if slug
                else "league_not_supported"
            )
            team_id = standing.get("team_id") if standing else None
            if team_id is None:
                team_context[f"team{index}"] = {
                    "name": name,
                    "standing": None,
                    "domestic_standing": domestic_standing,
                    "domestic_league": (
                        DOMESTIC_LEAGUE_NAMES.get(domestic_slug)
                        if domestic_slug
                        else None
                    ),
                    "domestic_league_slug": domestic_slug,
                    "recent_matches": [],
                    "injuries": [],
                    "top_scorers": [],
                    "data_status": data_status,
                }
                continue
            recent_matches = (
                self._fetch_team_schedule(slug, team_id) if slug else []
            )
            scorer_totals: dict[str, dict[str, Any]] = {}
            for recent_match in recent_matches:
                for scorer in recent_match.get("top_scorers") or []:
                    if not isinstance(scorer, dict):
                        continue
                    key = _normalize(scorer.get("name"))
                    if not key:
                        continue
                    existing = scorer_totals.setdefault(
                        key,
                        {
                            "name": scorer.get("name"),
                            "goals": 0,
                            "source": "ESPN",
                        },
                    )
                    try:
                        existing["goals"] += float(scorer.get("goals") or 0)
                    except (TypeError, ValueError):
                        pass
            top_scorers = sorted(
                scorer_totals.values(),
                key=lambda item: float(item.get("goals") or 0),
                reverse=True,
            )[:5]
            team_context[f"team{index}"] = {
                "name": name,
                "standing": standing,
                "domestic_standing": domestic_standing,
                "domestic_league": (
                    DOMESTIC_LEAGUE_NAMES.get(domestic_slug)
                    if domestic_slug
                    else None
                ),
                "domestic_league_slug": domestic_slug,
                "recent_matches": recent_matches,
                "injuries": (
                    self._fetch_team_injuries(slug, team_id) if slug else []
                ),
                "top_scorers": top_scorers,
                "data_status": data_status,
            }
        self._merge_match_statistics(team_context, match)

        city = ""
        detail = match.get("detail")
        if isinstance(detail, dict):
            venue = detail.get("venue")
            if isinstance(venue, dict):
                address = venue.get("address")
                if isinstance(address, dict):
                    city = _as_text(address.get("city"))
                city = city or _as_text(venue.get("city"))
        match_info = match.get("matchInfo")
        if isinstance(match_info, Mapping):
            location = _as_text(match_info.get("location"))
            if "(" in location and ")" in location:
                city = location.rsplit("(", 1)[1].split(")", 1)[0].strip()
            elif not city:
                city = location.strip()
        weather = self._extract_feed_weather(match)
        if weather is None:
            weather = self._fetch_weather(
                city,
                match.get("startTs", match.get("start_ts")),
            )
        return {
            "source": "ESPN",
            "league": slug,
            "league_name": league_name or None,
            "domestic_competition": slug in DOMESTIC_LEAGUE_NAMES,
            "status": "available" if slug else "ligue non reconnue par ESPN",
            "weather": weather,
            "teams": team_context,
        }
