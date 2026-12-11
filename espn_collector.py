"""Collecteur ESPN pour Basketball (NBA) et Tennis (ATP/WTA).

Utilise l'API publique ESPN scoreboard (aucune clé requise).
Normalise les matchs au format attendu par GameEventProcessor.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

import requests

logger = logging.getLogger(__name__)

ESPN_BASKETBALL_URLS = [
    "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
    "https://site.web.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
]

ESPN_TENNIS_URLS = [
    "https://site.web.api.espn.com/apis/site/v2/sports/tennis/atp/scoreboard",
    "https://site.web.api.espn.com/apis/site/v2/sports/tennis/wta/scoreboard",
]

ESPN_FOOTBALL_LEAGUES = (
    ("eng.1", "Premier League"),
    ("esp.1", "LaLiga"),
    ("ger.1", "Bundesliga"),
    ("fra.1", "Ligue 1"),
    ("ita.1", "Serie A"),
    ("uefa.champions", "UEFA Champions League"),
)

SPORT_FOOTBALL_ID = 1
SPORT_BASKETBALL_ID = 4
SPORT_TENNIS_ID = 5
MAX_UNFINISHED_EVENT_AGE_SEC = 6 * 60 * 60
HISTORICAL_BACKFILL_INTERVAL_SEC = 15 * 60

HEADERS = {
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
    ),
}


def _make_session():
    if curl_requests is not None:
        s = curl_requests.Session(impersonate="chrome131")
    else:
        s = requests.Session()
    s.headers.update(HEADERS)
    return s


def _moneyline_to_decimal(ml_str: str | None) -> float | None:
    """Convertit une cote moneyline américaine en cote décimale."""
    if not ml_str:
        return None
    try:
        ml = float(str(ml_str).replace("+", "").replace(",", ""))
        if ml > 0:
            return round(1 + ml / 100, 3)
        else:
            return round(1 + 100 / abs(ml), 3)
    except (ValueError, ZeroDivisionError):
        return None


def _extract_espn_logo(competitor: dict, team_data: dict, sport_id: int) -> str:
    """Extrait le logo d'équipe (Football/Basket) ou la photo/drapeau du joueur (Tennis)."""
    logo = str(team_data.get("logo") or "").strip()
    if logo:
        return logo
    if sport_id == SPORT_TENNIS_ID:
        athlete = competitor.get("athlete") or {}
        if isinstance(athlete, dict):
            headshot = athlete.get("headshot")
            if isinstance(headshot, dict) and headshot.get("href"):
                return str(headshot["href"]).strip()
            flag = athlete.get("flag")
            if isinstance(flag, dict) and flag.get("href"):
                return str(flag["href"]).strip()
    return ""


def _iter_espn_competitions(event: dict) -> list[dict]:
    """Retourne les compétitions d'un événement ESPN (y compris `groupings` pour le Tennis)."""
    comps = event.get("competitions")
    if isinstance(comps, list) and comps:
        return comps
    result: list[dict] = []
    for grp in event.get("groupings") or []:
        if isinstance(grp, dict) and isinstance(grp.get("competitions"), list):
            result.extend(grp["competitions"])
    return result


def _extract_espn_half_time_scores(home: dict, away: dict) -> tuple[int | None, int | None]:
    """Extrait le score de premiere mi-temps (ou 2 premieres periodes) depuis linescores."""
    def _first_two_sum(competitor: dict) -> int | None:
        linescores = competitor.get("linescores")
        if not isinstance(linescores, list) or len(linescores) < 2:
            return None
        vals: list[int] = []
        for item in linescores[:2]:
            if isinstance(item, dict):
                raw = item.get("value")
                if raw is None:
                    raw = item.get("displayValue")
                if raw is None:
                    raw = item.get("score")
            else:
                raw = item
            if raw is None:
                return None
            try:
                val = int(float(str(raw).strip()))
            except (TypeError, ValueError):
                return None
            if val < 0:
                return None
            vals.append(val)
        return vals[0] + vals[1] if len(vals) == 2 else None

    ht1 = _first_two_sum(home)
    ht2 = _first_two_sum(away)
    if ht1 is not None and ht2 is not None:
        return ht1, ht2
    return None, None


def _extract_espn_score(
    competitor: dict[str, Any],
    sport_id: int,
) -> int | None:
    raw_score = competitor.get("score")
    if raw_score is not None and not isinstance(raw_score, bool):
        try:
            return int(float(str(raw_score).strip()))
        except (TypeError, ValueError):
            pass

    if sport_id != SPORT_TENNIS_ID:
        return None
    linescores = competitor.get("linescores")
    if not isinstance(linescores, list):
        return None
    winners = [
        item["winner"]
        for item in linescores
        if isinstance(item, dict) and isinstance(item.get("winner"), bool)
    ]
    return sum(winner is True for winner in winners) if winners else None


def _odds_entry(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _normalize_espn_event(
    event: dict,
    sport_id: int,
    sport_name: str,
    league_name: str,
    comp_override: dict | None = None,
) -> dict[str, Any] | None:
    """Normalise un événement ESPN au format GameEventProcessor."""
    if comp_override is not None:
        comp = comp_override
    else:
        competitions = _iter_espn_competitions(event)
        if not competitions:
            return None
        comp = competitions[0]
    competitors = comp.get("competitors", [])
    if len(competitors) < 2:
        return None

    home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
    away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1] if len(competitors) > 1 else competitors[0])

    team1_data = home.get("team", {})
    team2_data = away.get("team", {})

    team1_name = str(team1_data.get("displayName") or team1_data.get("name") or "").strip()
    team2_name = str(team2_data.get("displayName") or team2_data.get("name") or "").strip()

    # Pour le tennis, les noms sont dans athlete plutôt que team
    if sport_id == SPORT_TENNIS_ID:
        athlete1 = home.get("athlete", {})
        athlete2 = away.get("athlete", {})
        if athlete1.get("displayName"):
            team1_name = str(athlete1["displayName"]).strip()
        if athlete2.get("displayName"):
            team2_name = str(athlete2["displayName"]).strip()

    _invalid_names = {"", "tbd", "unknown", "équipe 1", "équipe 2", "équipe locale", "équipe visiteuse"}
    if team1_name.casefold() in _invalid_names or team2_name.casefold() in _invalid_names:
        return None

    # Statut
    status_obj = comp.get("status")
    if not isinstance(status_obj, dict):
        status_obj = event.get("status", {})
    state = status_obj.get("type", {}).get("state", "pre")  # pre / in / post
    status_name = status_obj.get("type", {}).get("name", "")
    if state == "in":
        status = "LIVE"
    elif state == "post":
        status = "FINISHED"
    else:
        status = "PRE-MATCH"

    # Score (entiers requis par parse_game_event)
    score1 = _extract_espn_score(home, sport_id)
    score2 = _extract_espn_score(away, sport_id)
    score_confirmed = score1 is not None and score2 is not None
    s1 = score1 if score1 is not None else 0
    s2 = score2 if score2 is not None else 0

    # Cotes (ESPN utilise DraftKings moneyline)
    odds_list = comp.get("odds", [])
    odds_home_decimal = None
    odds_draw_decimal = None
    odds_away_decimal = None
    total_line: float | None = None
    over_decimal: float | None = None
    under_decimal: float | None = None
    spread_home_decimal: float | None = None
    spread_away_decimal: float | None = None
    spread_line: float | None = None

    if odds_list:
        odds_obj = odds_list[0] if isinstance(odds_list[0], dict) else {}
        ml = odds_obj.get("moneyline") or {}
        if not isinstance(ml, dict):
            ml = {}
        ml_home = ml.get("home") or {}
        ml_draw = ml.get("draw") or {}
        ml_away = ml.get("away") or {}
        ml_home_close = ml_home.get("close") or {} if isinstance(ml_home, dict) else {}
        ml_home_open = ml_home.get("open") or {} if isinstance(ml_home, dict) else {}
        ml_draw_close = ml_draw.get("close") or {} if isinstance(ml_draw, dict) else {}
        ml_draw_open = ml_draw.get("open") or {} if isinstance(ml_draw, dict) else {}
        ml_away_close = ml_away.get("close") or {} if isinstance(ml_away, dict) else {}
        ml_away_open = ml_away.get("open") or {} if isinstance(ml_away, dict) else {}
        home_ml = ml_home_close.get("odds") or ml_home_open.get("odds")
        draw_ml = ml_draw_close.get("odds") or ml_draw_open.get("odds")
        away_ml = ml_away_close.get("odds") or ml_away_open.get("odds")
        odds_home_decimal = _moneyline_to_decimal(home_ml)
        odds_draw_decimal = _moneyline_to_decimal(draw_ml)
        odds_away_decimal = _moneyline_to_decimal(away_ml)

        # Over/Under (groupe 17) — ESPN utilise "total" et "overUnder"
        ou = odds_obj.get("total") or {}
        if not isinstance(ou, dict):
            ou = {}
        over = _odds_entry(ou.get("over"))
        under = _odds_entry(ou.get("under"))
        over_ml = _odds_entry(over.get("close")).get("odds") or _odds_entry(over.get("open")).get("odds")
        under_ml = _odds_entry(under.get("close")).get("odds") or _odds_entry(under.get("open")).get("odds")
        over_decimal = _moneyline_to_decimal(over_ml)
        under_decimal = _moneyline_to_decimal(under_ml)
        # Ligne de total : champ "overUnder" (float, ex: 218.5)
        try:
            total_line = float(odds_obj.get("overUnder") or 0) or None
        except (TypeError, ValueError):
            total_line = None
        # Fallback : extraire depuis la ligne textuelle "o218.5"
        if not total_line and over_ml:
            line_txt = ou.get("over", {}).get("close", {}).get("line", "") or ""
            try:
                total_line = float(str(line_txt).lstrip("oOuU")) or None
            except (ValueError, TypeError):
                total_line = None

        # Spread / Handicap (groupe 2) — ESPN utilise "pointSpread"
        sp = odds_obj.get("pointSpread") or {}
        if not isinstance(sp, dict):
            sp = {}
        sp_home = _odds_entry(sp.get("home"))
        sp_away = _odds_entry(sp.get("away"))
        home_sp_ml = _odds_entry(sp_home.get("close")).get("odds") or _odds_entry(sp_home.get("open")).get("odds")
        away_sp_ml = _odds_entry(sp_away.get("close")).get("odds") or _odds_entry(sp_away.get("open")).get("odds")
        spread_home_decimal = _moneyline_to_decimal(home_sp_ml)
        spread_away_decimal = _moneyline_to_decimal(away_sp_ml)
        # Ligne de spread : champ racine "spread" (float, ex: 3.5)
        try:
            raw_sp_line = odds_obj.get("spread")
            spread_line = float(raw_sp_line) if raw_sp_line is not None else None
            # ESPN indique le spread du côté away (favori) → ligne home = +spread
        except (TypeError, ValueError):
            spread_line = None

    # Logo (ESPN donne une URL complète : équipe ou headshot/drapeau athlète en Tennis)
    logo1_url = _extract_espn_logo(home, team1_data, sport_id)
    logo2_url = _extract_espn_logo(away, team2_data, sport_id)

    comp_id = comp.get("id") if isinstance(comp, dict) else None
    raw_eid = event.get("id", "")
    game_id = f"espn_{sport_id}_{comp_id or raw_eid}"
    start_ts = (comp.get("date") if isinstance(comp, dict) else None) or event.get("date", "")

    ht_score1, ht_score2 = _extract_espn_half_time_scores(home, away)
    normalized = {
        "id": game_id,
        "game_id": game_id,
        "sport": {"id": sport_id, "name": sport_name},
        "liga": {"id": league_name.lower(), "name": league_name},
        "opponent1": {"fullName": team1_name, "id": team1_data.get("id", "")},
        "opponent2": {"fullName": team2_name, "id": team2_data.get("id", "")},
        "team1": team1_name,
        "team2": team2_name,
        # Logos ESPN (URL complète, pas d'ID traincdn)
        "team1_logo_url": logo1_url,
        "team2_logo_url": logo2_url,
        "team1_logo_id": None,  # pas d'ID traincdn pour ESPN
        "team2_logo_id": None,
        "status": status,
        "nonStarted": state == "pre",
        "isFinished": state == "post",
        "score1": s1,
        "score2": s2,
        "_score_confirmed": score_confirmed,
        "half_time_score1": ht_score1,
        "half_time_score2": ht_score2,
        "startTs": start_ts,
        "isLive": state == "in",
        "timer": {"timeRun": state == "in"},
        # Cotes (pour l'IA) — 1X2 + Over/Under + Spread si disponibles
        "eventGroups": _build_event_groups(
            odds_home_decimal,
            odds_away_decimal,
            odds_draw=odds_draw_decimal,
            total_line=total_line,
            over_decimal=over_decimal,
            under_decimal=under_decimal,
            spread_home_decimal=spread_home_decimal,
            spread_away_decimal=spread_away_decimal,
            spread_line=spread_line,
            sport_id=sport_id,
        ),
        # Score live (format attendu par parse_game_event)
        "scores": {
            "scoreOpp1": s1,
            "scoreOpp2": s2,
        },
        # Source
        "_source": "espn",
        "_sport_id": sport_id,
    }
    return normalized


def _is_stale_unfinished_event(
    match: dict[str, Any],
    now: float | None = None,
) -> bool:
    if match.get("status") == "FINISHED" or match.get("isFinished") is True:
        return False

    raw_start = match.get("startTs", match.get("start_ts"))
    if isinstance(raw_start, bool) or raw_start is None:
        return False
    try:
        start_timestamp = float(raw_start)
    except (TypeError, ValueError):
        if not isinstance(raw_start, str) or not raw_start.strip():
            return False
        try:
            start = datetime.fromisoformat(raw_start.strip().replace("Z", "+00:00"))
        except ValueError:
            return False
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        start_timestamp = start.timestamp()

    if not start_timestamp:
        return False
    if start_timestamp > 10_000_000_000:
        start_timestamp /= 1000
    current_timestamp = time.time() if now is None else now
    return current_timestamp - start_timestamp > MAX_UNFINISHED_EVENT_AGE_SEC


def _build_event_groups(
    odds1: float | None,
    odds2: float | None,
    *,
    odds_draw: float | None = None,
    total_line: float | None = None,
    over_decimal: float | None = None,
    under_decimal: float | None = None,
    spread_home_decimal: float | None = None,
    spread_away_decimal: float | None = None,
    spread_line: float | None = None,
    sport_id: int = 0,
) -> list[dict]:
    """Construit un eventGroups multi-marchés compatible avec le format 1xBet.

    - Groupe 1  : 1X2 / Moneyline (victoire équipe 1 ou 2)
    - Groupe 17 : Over/Under total points/buts/jeux
    - Groupe 2  : Handicap/Spread (si disponible)
    """
    groups: list[dict] = []

    # --- Groupe 1 : Résultat (1X2 / Moneyline) ---
    if odds1 and odds2:
        result_events = [
            {"type": 1, "cf": round(float(odds1), 3), "isActive": 1},
            {"type": 3, "cf": round(float(odds2), 3), "isActive": 1},
        ]
        if odds_draw and odds_draw > 1.0:
            result_events.insert(
                1,
                {"type": 2, "cf": round(float(odds_draw), 3), "isActive": 1},
            )
        groups.append(
            {
                "groupId": 1,
                "groupName": "Résultat du match",
                "events": result_events,
            }
        )

    # --- Groupe 17 : Over/Under ---
    # Accepté dès qu'on a la ligne ET au moins une cote over/under
    if total_line and total_line > 0 and (over_decimal or under_decimal):
        ou_events: list[dict] = []
        if over_decimal and over_decimal > 1.0:
            ou_events.append({"type": 9, "cf": round(float(over_decimal), 3), "isActive": 1, "threshold": total_line})
        if under_decimal and under_decimal > 1.0:
            ou_events.append({"type": 10, "cf": round(float(under_decimal), 3), "isActive": 1, "threshold": total_line})
        if ou_events:
            # Label adapté au sport
            if sport_id == SPORT_BASKETBALL_ID:
                group_name = f"Total Points (ligne {total_line})"
            elif sport_id == SPORT_TENNIS_ID:
                group_name = f"Total Jeux (ligne {total_line})"
            else:
                group_name = f"Total Buts (ligne {total_line})"
            groups.append(
                {
                    "groupId": 17,
                    "groupName": group_name,
                    "total": total_line,
                    "events": ou_events,
                }
            )

    # --- Groupe 2 : Handicap/Spread ---
    if spread_line is not None and spread_home_decimal and spread_away_decimal:
        groups.append(
            {
                "groupId": 2,
                "groupName": f"Handicap ({spread_line:+g})",
                "handicap": spread_line,
                "events": [
                    {"type": 1, "cf": round(float(spread_home_decimal), 3), "isActive": 1, "handicap": spread_line},
                    {"type": 3, "cf": round(float(spread_away_decimal), 3), "isActive": 1, "handicap": -spread_line},
                ],
            }
        )

    return groups


class ESPNCollector:
    """Collecteur ESPN pour Basketball et Tennis.

    Interroge l'API ESPN scoreboard toutes les `poll_interval_sec` secondes
    et envoie les événements à `processor`.
    """

    def __init__(self, processor: Any, poll_interval_sec: float = 30.0) -> None:
        self._processor = processor
        self._poll_interval_sec = poll_interval_sec
        self._session = _make_session()
        self._historical_backfill_last_run: dict[tuple[str, int], float] = {}
        try:
            from context_enricher import MultiSportContextEnricher
            self._context_enricher = MultiSportContextEnricher()
        except ImportError:
            self._context_enricher = None

    def _fetch_url(self, url: str, date: str | None = None) -> list[dict]:
        """Récupère et parse une URL ESPN scoreboard."""
        params = {
            "dates": (
                date.replace("-", "")
                if date is not None
                else datetime.now(timezone.utc).strftime("%Y%m%d")
            ),
            "region": "us",
            "lang": "en",
            "limit": 1000,
        }
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                r = self._session.get(
                    url,
                    params=params,
                    timeout=15,
                    proxy=None,
                )
                r.raise_for_status()
                d = r.json()
                return d.get("events", [])
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))

        try:
            fallback_session = (
                curl_requests.Session(impersonate="chrome131")
                if curl_requests is not None
                else requests.Session()
            )
            fallback_session.headers.update(HEADERS)
            r = fallback_session.get(
                url,
                params=params,
                timeout=20,
                proxy=None,
            )
            r.raise_for_status()
            d = r.json()
            return d.get("events", [])
        except Exception as exc:
            logger.warning(
                "ESPN fetch failed for %s after retries: %s",
                url,
                exc if last_error is None else last_error,
            )
            return []

    def _fetch_historical_matches(
        self, date: str, sport_id: int
    ) -> list[dict[str, Any]]:
        """Charge les matchs terminés d'une journée pour le sport demandé."""
        normalized_matches: list[dict[str, Any]] = []
        if sport_id == SPORT_FOOTBALL_ID:
            for league_slug, league_name in ESPN_FOOTBALL_LEAGUES:
                url = (
                    "https://site.web.api.espn.com/apis/site/v2/sports/soccer/"
                    f"{league_slug}/scoreboard"
                )
                events = self._fetch_url(url, date)
                for event in events:
                    normalized = _normalize_espn_event(
                        event, SPORT_FOOTBALL_ID, "Football", league_name
                    )
                    if normalized is not None:
                        normalized_matches.append(normalized)
        elif sport_id == SPORT_BASKETBALL_ID:
            for url in ESPN_BASKETBALL_URLS:
                league_name = "NBA" if "nba" in url else "NCAA Basketball"
                for event in self._fetch_url(url, date):
                    normalized = _normalize_espn_event(
                        event,
                        SPORT_BASKETBALL_ID,
                        "Basketball",
                        league_name,
                    )
                    if normalized is not None:
                        normalized_matches.append(normalized)
        elif sport_id == SPORT_TENNIS_ID:
            for url in ESPN_TENNIS_URLS:
                league_name = "ATP" if "atp" in url else "WTA"
                for event in self._fetch_url(url, date):
                    for competition in _iter_espn_competitions(event):
                        normalized = _normalize_espn_event(
                            event,
                            SPORT_TENNIS_ID,
                            "Tennis",
                            league_name,
                            comp_override=competition,
                        )
                        if normalized is not None:
                            normalized_matches.append(normalized)
        return normalized_matches

    def poll_once(self) -> int:
        """Un cycle de collecte ESPN. Retourne le nombre de matchs traités."""
        processed = 0
        total = 0
        stale = 0

        # --- Football ---
        for league_slug, league_name in ESPN_FOOTBALL_LEAGUES:
            url = (
                "https://site.web.api.espn.com/apis/site/v2/sports/soccer/"
                f"{league_slug}/scoreboard"
            )
            for event in self._fetch_url(url):
                normalized = _normalize_espn_event(
                    event, SPORT_FOOTBALL_ID, "Football", league_name
                )
                if normalized is None:
                    continue
                if _is_stale_unfinished_event(normalized):
                    stale += 1
                    continue
                if (
                    normalized.get("status") == "FINISHED"
                    and normalized.get("_score_confirmed") is not True
                ):
                    logger.warning(
                        "ESPN football %s terminé sans score final confirmé; règlement ignoré",
                        normalized.get("game_id"),
                    )
                    continue
                total += 1
                try:
                    if hasattr(self._processor, "process_game_event"):
                        result = self._processor.process_game_event(normalized)
                        if result:
                            processed += 1
                    if normalized.get("isFinished") and hasattr(
                        self._processor, "process_finished_game_event"
                    ):
                        self._processor.process_finished_game_event(normalized)
                except Exception as exc:
                    logger.warning(
                        "ESPN football process error for %s: %s",
                        normalized.get("game_id"),
                        exc,
                    )

        # --- Basketball ---
        for url in ESPN_BASKETBALL_URLS:
            league_name = "NBA" if "nba" in url else "NCAA Basketball"
            league_slug = "nba" if "nba" in url else "mens-college-basketball"
            events = self._fetch_url(url)
            for event in events:
                normalized = _normalize_espn_event(event, SPORT_BASKETBALL_ID, "Basketball", league_name)
                if normalized is None:
                    continue
                if _is_stale_unfinished_event(normalized):
                    stale += 1
                    continue
                if (
                    normalized.get("status") == "FINISHED"
                    and normalized.get("_score_confirmed") is not True
                ):
                    logger.warning(
                        "ESPN basket %s terminé sans score final confirmé; règlement ignoré",
                        normalized.get("game_id"),
                    )
                    continue
                if self._context_enricher is not None and not normalized.get("isFinished"):
                    try:
                        normalized["external_context"] = self._context_enricher.build_espn_context(
                            event, normalized, SPORT_BASKETBALL_ID, league_slug
                        )
                    except Exception as exc:
                        logger.debug("ESPN context basket ignoré: %s", exc)
                total += 1
                try:
                    if hasattr(self._processor, "process_game_event"):
                        result = self._processor.process_game_event(normalized)
                        if result:
                            processed += 1
                    # Settlement des matchs terminés
                    if normalized.get("isFinished") and hasattr(self._processor, "process_finished_game_event"):
                        try:
                            self._processor.process_finished_game_event(normalized)
                        except Exception as exc:
                            logger.warning("ESPN basket settlement error for %s: %s", normalized.get("game_id"), exc)
                except Exception as exc:
                    logger.warning("ESPN basket process error: %s", exc)

        # --- Tennis ---
        for url in ESPN_TENNIS_URLS:
            league_name = "ATP" if "atp" in url else "WTA"
            league_slug = "atp" if "atp" in url else "wta"
            events = self._fetch_url(url)
            for event in events:
                comps = _iter_espn_competitions(event)
                for comp in comps:
                    normalized = _normalize_espn_event(
                        event, SPORT_TENNIS_ID, "Tennis", league_name, comp_override=comp
                    )
                    if normalized is None:
                        continue
                    if _is_stale_unfinished_event(normalized):
                        stale += 1
                        continue
                    if (
                        normalized.get("status") == "FINISHED"
                        and normalized.get("_score_confirmed") is not True
                    ):
                        logger.warning(
                            "ESPN tennis %s terminé sans score final confirmé; règlement ignoré",
                            normalized.get("game_id"),
                        )
                        continue
                    if self._context_enricher is not None and not normalized.get("isFinished"):
                        try:
                            normalized["external_context"] = self._context_enricher.build_espn_context(
                                event, normalized, SPORT_TENNIS_ID, league_slug
                            )
                        except Exception as exc:
                            logger.debug("ESPN context tennis ignoré: %s", exc)
                    total += 1
                    try:
                        if hasattr(self._processor, "process_game_event"):
                            result = self._processor.process_game_event(normalized)
                            if result:
                                processed += 1
                        if normalized.get("isFinished") and hasattr(self._processor, "process_finished_game_event"):
                            try:
                                self._processor.process_finished_game_event(normalized)
                            except Exception as exc:
                                logger.warning("ESPN tennis settlement error for %s: %s", normalized.get("game_id"), exc)
                    except Exception as exc:
                        logger.warning("ESPN tennis process error: %s", exc)

        get_pending = getattr(self._processor, "get_unsettled_matches", None)
        process_finished = getattr(
            self._processor, "process_finished_game_event", None
        )
        if callable(get_pending) and callable(process_finished):
            pending_matches = get_pending(limit=500)
            now = time.time()
            now_monotonic = time.monotonic()
            earliest = now - 14 * 24 * 60 * 60
            current_date = datetime.fromtimestamp(
                now, tz=timezone.utc
            ).strftime("%Y-%m-%d")
            sports_by_date: dict[str, set[int]] = {}
            if isinstance(pending_matches, list):
                for pending in pending_matches:
                    if not isinstance(pending, dict):
                        continue
                    start_ts = pending.get("start_ts")
                    if (
                        isinstance(start_ts, (int, float))
                        and not isinstance(start_ts, bool)
                        and earliest <= float(start_ts) <= now
                    ):
                        sport_id = pending.get("sport_id")
                        sport_name = str(pending.get("sport_name") or "").casefold()
                        game_id = str(pending.get("game_id") or "")
                        if sport_id in (3, SPORT_BASKETBALL_ID) or "basket" in sport_name or game_id.startswith("espn_4_"):
                            sport_id = SPORT_BASKETBALL_ID
                        elif sport_id == SPORT_TENNIS_ID or "tennis" in sport_name or game_id.startswith("espn_5_"):
                            sport_id = SPORT_TENNIS_ID
                        else:
                            sport_id = SPORT_FOOTBALL_ID
                        date = datetime.fromtimestamp(
                            float(start_ts),
                            tz=timezone.utc,
                        ).strftime("%Y-%m-%d")
                        sports_by_date.setdefault(date, set()).add(sport_id)
            for date in sorted(sports_by_date, reverse=True)[:7]:
                if date == current_date:
                    continue
                for sport_id in sorted(sports_by_date[date]):
                    backfill_key = (date, sport_id)
                    last_run = self._historical_backfill_last_run.get(
                        backfill_key
                    )
                    if (
                        last_run is not None
                        and now_monotonic - last_run
                        < HISTORICAL_BACKFILL_INTERVAL_SEC
                    ):
                        continue
                    self._historical_backfill_last_run[backfill_key] = (
                        now_monotonic
                    )
                    for normalized in self._fetch_historical_matches(date, sport_id):
                        if (
                            normalized.get("status") == "FINISHED"
                            and normalized.get("_score_confirmed") is True
                        ):
                            try:
                                if process_finished(normalized):
                                    processed += 1
                            except Exception as exc:
                                logger.warning(
                                    "ESPN rattrapage historique ignoré pour %s: %s",
                                    normalized.get("game_id"),
                                    exc,
                                )

        logger.info(
            "ESPN: %d matchs collectés, %d traités, %d événements périmés ignorés",
            total,
            processed,
            stale,
        )
        return processed

    async def run(self) -> None:
        logger.info(
            "Collecteur ESPN Football+Basketball+Tennis démarré (interval=%gs)",
            self._poll_interval_sec,
        )
        while True:
            try:
                count = await asyncio.to_thread(self.poll_once)
                logger.info("Cycle ESPN terminé: %d pronostic(s)", count)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Erreur dans le collecteur ESPN: %s", exc)
            await asyncio.sleep(self._poll_interval_sec)
