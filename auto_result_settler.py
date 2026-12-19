"""Règlement 100 % automatique multi-sources des résultats terminés.

Sources interrogées (gratuites, sans clé requise par défaut) :
1. BDD locale (`matches_history` déjà FINISHED)
2. LiveScore public (`soccer`, `basketball`, `hockey`, `tennis` avec `paging=false`)
3. ESPN Scoreboard API (`soccer/all`, coupes, NBA, NCAA, Euro/NHL, ATP/WTA)
4. Euroleague / EuroCup API v2 (`api-live.euroleague.net`)
5. TheSportsDB (`searchevents.php` + `searchteams.php` / `eventslast.php`, clé libre `"123"` ou `THESPORTSDB_API_KEY`)
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from collector import HISTORY_DB_PATH, MatchHistoryRepository
from livescore_results import (
    LIVE_SCORE_SPORTS,
    LiveScoreResultsClient,
    normalize_team_name,
    team_names_match,
)

logger = logging.getLogger(__name__)

ESPN_SCOREBOARD_TEMPLATE = (
    "https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard"
)
ESPN_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("football", "soccer/all"),
    ("football", "soccer/por.taca.portugal"),
    ("football", "soccer/ksa.1"),
    ("football", "soccer/ned.cup"),
    ("football", "soccer/uefa.europa.conf"),
    ("football", "soccer/esp.copa_del_rey"),
    ("football", "soccer/eng.league_cup"),
    ("football", "soccer/eng.1"),
    ("football", "soccer/esp.1"),
    ("football", "soccer/fra.1"),
    ("football", "soccer/ger.1"),
    ("football", "soccer/ita.1"),
    ("football", "soccer/uefa.champions"),
    ("football", "soccer/uefa.europa"),
    ("basketball", "basketball/nba"),
    ("basketball", "basketball/mens-college-basketball"),
    ("basketball", "basketball/womens-college-basketball"),
    ("hockey", "hockey/nhl"),
    ("tennis", "tennis/atp"),
    ("tennis", "tennis/wta"),
)
EUROLEAGUE_GAMES_URL = (
    "https://api-live.euroleague.net/v2/competitions/{comp}/seasons/{comp}{season}/games"
)
THESPORTSDB_BASE_URL = "https://www.thesportsdb.com/api/v1/json/{api_key}"

_QUALIFIER_TOKENS = frozenset(
    {
        "b",
        "c",
        "ii",
        "iii",
        "iv",
        "reserves",
        "reserve",
        "u17",
        "u18",
        "u19",
        "u20",
        "u21",
        "u23",
        "w",
        "women",
        "woman",
        "femmes",
        "femenino",
        "fem",
        "ladies",
    }
)

_HTTP_HEADERS = {
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}

_RECONCILE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_LAST_RECONCILE_MONO = 0.0
_MIN_RECONCILE_INTERVAL_SEC = 45.0
_EVENTS_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
_THESPORTSDB_MISS_CACHE: dict[str, float] = {}
_THESPORTSDB_MISS_TTL_SEC = 1800.0


def normalize_match_sport(sport_id: Any = None, sport_name: Any = None) -> str:
    """Normalise un identifiant ou libellé de sport vers football/basketball/hockey/tennis."""
    name = str(sport_name or "").strip().lower()
    if any(tok in name for tok in ("foot", "soccer")):
        return "football"
    if "basket" in name:
        return "basketball"
    if "hock" in name:
        return "hockey"
    if "tenn" in name:
        return "tennis"

    try:
        sid = int(sport_id) if sport_id is not None and not isinstance(sport_id, bool) else 0
    except (TypeError, ValueError):
        sid = 0
    if sid == 1:
        return "football"
    if sid == 2:
        return "hockey"
    if sid in (3, 4):
        return "basketball"
    if sid == 5:
        return "tennis"
    return "football"


def _extract_qualifiers(name: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", str(name or "").lower())
    return {tok for tok in tokens if tok in _QUALIFIER_TOKENS}


def _teams_strictly_match(left: str, right: str) -> bool:
    if not team_names_match(left, right):
        return False
    left_norm = normalize_team_name(left)
    right_norm = normalize_team_name(right)
    if left_norm == right_norm:
        return True
    # Empêche un club pro de matcher une équipe réserve/U21/féminine ("Benfica" vs "Benfica B")
    return _extract_qualifiers(left) == _extract_qualifiers(right)


def match_external_event_pair(
    match_team1: str,
    match_team2: str,
    ext_team1: str,
    ext_team2: str,
) -> tuple[bool, bool]:
    """Retourne `(matched, reverse_order)` en vérifiant strictement les deux équipes."""
    if _teams_strictly_match(match_team1, ext_team1) and _teams_strictly_match(
        match_team2, ext_team2
    ):
        return True, False
    if _teams_strictly_match(match_team1, ext_team2) and _teams_strictly_match(
        match_team2, ext_team1
    ):
        return True, True
    return False, False


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer():
        val = int(value)
        return val if val >= 0 else None
    text = str(value or "").strip()
    if text.isdigit():
        return int(text)
    return None


def _parse_iso_timestamp(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _build_target_dates(pending_matches: list[dict[str, Any]]) -> list[str]:
    now_utc = datetime.now(timezone.utc)
    dates_set: set[str] = {
        now_utc.strftime("%Y%m%d"),
        (now_utc - timedelta(days=1)).strftime("%Y%m%d"),
        (now_utc - timedelta(days=2)).strftime("%Y%m%d"),
    }
    for row in pending_matches:
        start_ts = _safe_int(row.get("start_ts"))
        if start_ts is not None and start_ts > 0:
            dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
            if (now_utc - dt).days <= 10:
                dates_set.add(dt.strftime("%Y%m%d"))
                dates_set.add((dt + timedelta(days=1)).strftime("%Y%m%d"))
    return sorted(dates_set, reverse=True)[:5]


def _get_cached_events(source_key: str, date_key: str) -> list[dict[str, Any]] | None:
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        cached = _EVENTS_CACHE.get((source_key, date_key))
        if cached is not None and cached[0] > now_mono:
            return list(cached[1])
    return None


def _set_cached_events(
    source_key: str, date_key: str, events: list[dict[str, Any]], *, is_recent: bool
) -> None:
    ttl = 180.0 if is_recent else 1800.0
    with _CACHE_LOCK:
        _EVENTS_CACHE[(source_key, date_key)] = (time.monotonic() + ttl, list(events))


def _fetch_livescore_events(
    dates: list[str], needed_sports: set[str]
) -> list[dict[str, Any]]:
    sport_map = {
        "football": "soccer",
        "basketball": "basketball",
        "hockey": "hockey",
        "tennis": "tennis",
    }
    ls_sports = [
        sport_map[s]
        for s in needed_sports
        if s in sport_map and sport_map[s] in LIVE_SCORE_SPORTS
    ] or ["soccer"]

    today_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y%m%d")
    recent_dates = {today_str, yesterday_str}

    results: list[dict[str, Any]] = []
    to_fetch: list[tuple[str, str]] = []
    for sport_slug in ls_sports:
        for d in dates:
            cached = _get_cached_events(f"livescore:{sport_slug}", d)
            if cached is not None:
                results.extend(cached)
            else:
                to_fetch.append((sport_slug, d))

    if to_fetch:
        client = LiveScoreResultsClient(timeout_seconds=12.0)

        def _one(slug: str, d: str) -> tuple[str, str, list[dict[str, Any]]]:
            raw = client.fetch_date(d, sport=slug)
            norm_sport = "football" if slug == "soccer" else slug
            normalized = []
            for ev in raw:
                if str(ev.get("status", "")).upper() != "FINISHED":
                    continue
                s1 = _safe_int(ev.get("score1"))
                s2 = _safe_int(ev.get("score2"))
                if s1 is None or s2 is None:
                    continue
                normalized.append(
                    {
                        "source": f"livescore:{slug}",
                        "sport": norm_sport,
                        "team1": str(ev.get("team1") or ""),
                        "team2": str(ev.get("team2") or ""),
                        "score1": s1,
                        "score2": s2,
                        "half_time_score1": _safe_int(ev.get("half_time_score1")),
                        "half_time_score2": _safe_int(ev.get("half_time_score2")),
                        "start_ts": _safe_int(ev.get("start_ts")),
                        "date": d,
                    }
                )
            return slug, d, normalized

        with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
            futs = [pool.submit(_one, slug, d) for slug, d in to_fetch]
            for fut in as_completed(futs):
                try:
                    slug, d, evs = fut.result()
                except Exception as exc:
                    logger.debug("LiveScore fetch ignoré : %s", exc)
                    continue
                _set_cached_events(
                    f"livescore:{slug}", d, evs, is_recent=(d in recent_dates)
                )
                results.extend(evs)
    return results


def _parse_espn_scoreboard(
    payload: Mapping[str, Any], sport: str, date_str: str
) -> list[dict[str, Any]]:
    events = payload.get("events")
    if not isinstance(events, list):
        return []
    out: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, Mapping):
            continue
        competitions = event.get("competitions")
        comp = competitions[0] if isinstance(competitions, list) and competitions else None
        if not isinstance(comp, Mapping):
            continue
        status_obj = comp.get("status") or event.get("status") or {}
        status_type = status_obj.get("type") if isinstance(status_obj, Mapping) else {}
        completed = bool(status_type.get("completed")) if isinstance(status_type, Mapping) else False
        state = str(status_type.get("state") or "").lower() if isinstance(status_type, Mapping) else ""
        if not (completed or state == "post"):
            continue
        competitors = comp.get("competitors")
        if not isinstance(competitors, list) or len(competitors) < 2:
            continue

        home_c = None
        away_c = None
        for c in competitors:
            if not isinstance(c, Mapping):
                continue
            ha = str(c.get("homeAway") or "").lower()
            if ha == "home" and home_c is None:
                home_c = c
            elif ha == "away" and away_c is None:
                away_c = c
        if home_c is None or away_c is None:
            home_c = competitors[0]
            away_c = competitors[1]

        t1 = str((home_c.get("team") or {}).get("displayName") or (home_c.get("athlete") or {}).get("displayName") or "").strip()
        t2 = str((away_c.get("team") or {}).get("displayName") or (away_c.get("athlete") or {}).get("displayName") or "").strip()
        if not t1 or not t2:
            continue

        s1 = _safe_int(home_c.get("score"))
        s2 = _safe_int(away_c.get("score"))
        if sport == "tennis" and (s1 is None or s2 is None):
            ls1 = home_c.get("linescores")
            ls2 = away_c.get("linescores")
            if isinstance(ls1, list) and isinstance(ls2, list) and len(ls1) == len(ls2) and ls1:
                sets1 = 0
                sets2 = 0
                for a, b in zip(ls1, ls2):
                    v1 = _safe_int(a.get("value") if isinstance(a, Mapping) else None)
                    v2 = _safe_int(b.get("value") if isinstance(b, Mapping) else None)
                    if v1 is not None and v2 is not None and v1 != v2:
                        if v1 > v2:
                            sets1 += 1
                        else:
                            sets2 += 1
                if sets1 + sets2 > 0:
                    s1, s2 = sets1, sets2
        if s1 is None or s2 is None:
            continue

        start_ts = _parse_iso_timestamp(comp.get("date") or event.get("date"))
        out.append(
            {
                "source": f"espn:{sport}",
                "sport": sport,
                "team1": t1,
                "team2": t2,
                "score1": s1,
                "score2": s2,
                "half_time_score1": None,
                "half_time_score2": None,
                "start_ts": start_ts,
                "date": date_str,
            }
        )
    return out


def _fetch_espn_events(
    dates: list[str], needed_sports: set[str]
) -> list[dict[str, Any]]:
    today_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y%m%d")
    recent_dates = {today_str, yesterday_str}

    endpoints = [
        (sp, path) for sp, path in ESPN_ENDPOINTS if sp in needed_sports
    ]
    if not endpoints:
        return []

    results: list[dict[str, Any]] = []
    to_fetch: list[tuple[str, str, str]] = []
    for sp, path in endpoints:
        for d in dates:
            cached = _get_cached_events(f"espn:{path}", d)
            if cached is not None:
                results.extend(cached)
            else:
                to_fetch.append((sp, path, d))

    if to_fetch:
        session = requests.Session()

        def _one(sp: str, path: str, d: str) -> tuple[str, str, list[dict[str, Any]]]:
            url = ESPN_SCOREBOARD_TEMPLATE.format(sport_path=path)
            resp = session.get(
                url,
                params={"dates": d, "limit": "500"},
                headers=_HTTP_HEADERS,
                timeout=10.0,
            )
            resp.raise_for_status()
            evs = _parse_espn_scoreboard(resp.json(), sp, d)
            return path, d, evs

        with ThreadPoolExecutor(max_workers=min(8, len(to_fetch))) as pool:
            futs = [pool.submit(_one, sp, path, d) for sp, path, d in to_fetch]
            for fut in as_completed(futs):
                try:
                    path, d, evs = fut.result()
                except Exception as exc:
                    logger.debug("ESPN scoreboard ignoré : %s", exc)
                    continue
                _set_cached_events(
                    f"espn:{path}", d, evs, is_recent=(d in recent_dates)
                )
                results.extend(evs)
    return results


def _fetch_euroleague_events() -> list[dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    season_year = now_utc.year if now_utc.month >= 8 else now_utc.year - 1
    date_key = now_utc.strftime("%Y%m%d")

    cached = _get_cached_events("euroleague:all", date_key)
    if cached is not None:
        return cached

    out: list[dict[str, Any]] = []
    for comp in ("E", "U"):
        try:
            url = EUROLEAGUE_GAMES_URL.format(comp=comp, season=season_year)
            resp = requests.get(url, headers=_HTTP_HEADERS, timeout=10.0)
            if resp.status_code != 200:
                continue
            payload = resp.json()
            items = payload.get("data") if isinstance(payload, Mapping) else payload
            if not isinstance(items, list):
                continue
            for game in items:
                if not isinstance(game, Mapping):
                    continue
                if not game.get("played"):
                    continue
                local = game.get("local") if isinstance(game.get("local"), Mapping) else {}
                road = game.get("road") if isinstance(game.get("road"), Mapping) else {}
                t1 = str((local.get("club") or {}).get("name") or "").strip()
                t2 = str((road.get("club") or {}).get("name") or "").strip()
                s1 = _safe_int(local.get("score"))
                s2 = _safe_int(road.get("score"))
                if not t1 or not t2 or s1 is None or s2 is None:
                    continue
                start_ts = _parse_iso_timestamp(game.get("date") or game.get("utcDate"))
                if start_ts is not None and abs(int(now_utc.timestamp()) - start_ts) > 10 * 86400:
                    continue
                out.append(
                    {
                        "source": f"euroleague:{comp}",
                        "sport": "basketball",
                        "team1": t1,
                        "team2": t2,
                        "score1": s1,
                        "score2": s2,
                        "half_time_score1": None,
                        "half_time_score2": None,
                        "start_ts": start_ts,
                        "date": date_key,
                    }
                )
        except Exception as exc:
            logger.debug("Euroleague API (%s) ignorée : %s", comp, exc)

    _set_cached_events("euroleague:all", date_key, out, is_recent=True)
    return out


def _thesportsdb_lookup_match(
    match: Mapping[str, Any],
) -> tuple[int, int, bool] | None:
    game_id = str(match.get("game_id") or "")
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        miss_until = _THESPORTSDB_MISS_CACHE.get(game_id, 0.0)
        if miss_until > now_mono:
            return None

    team1 = str(match.get("team1") or "").strip()
    team2 = str(match.get("team2") or "").strip()
    if not team1 or not team2:
        return None

    api_key = os.getenv("THESPORTSDB_API_KEY", "123").strip() or "123"
    base = THESPORTSDB_BASE_URL.format(api_key=api_key)
    match_sport = normalize_match_sport(match.get("sport_id"), match.get("sport_name"))
    match_start = _safe_int(match.get("start_ts"))

    def _scan_events(events: Any) -> tuple[int, int, bool] | None:
        if not isinstance(events, list):
            return None
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            ev_sport = normalize_match_sport(None, ev.get("strSport"))
            if ev_sport != match_sport:
                continue
            status_txt = str(ev.get("strStatus") or "").strip().upper()
            if status_txt and status_txt not in (
                "FT",
                "AET",
                "AP",
                "FINISHED",
                "MATCH FINISHED",
                "FINAL",
                "AOT",
                "OT",
            ):
                continue
            s1 = _safe_int(ev.get("intHomeScore"))
            s2 = _safe_int(ev.get("intAwayScore"))
            if s1 is None or s2 is None:
                continue
            et1 = str(ev.get("strHomeTeam") or "").strip()
            et2 = str(ev.get("strAwayTeam") or "").strip()
            if not et1 or not et2:
                continue
            matched, reversed_order = match_external_event_pair(team1, team2, et1, et2)
            if not matched:
                continue
            ev_ts = _parse_iso_timestamp(ev.get("strTimestamp") or ev.get("dateEvent"))
            if match_start and ev_ts and abs(ev_ts - match_start) > 172800:
                continue
            return (s2, s1, True) if reversed_order else (s1, s2, False)
        return None

    try:
        for query in (f"{team1}_vs_{team2}", f"{team2}_vs_{team1}"):
            resp = requests.get(
                f"{base}/searchevents.php",
                params={"e": query},
                headers=_HTTP_HEADERS,
                timeout=8.0,
            )
            if resp.status_code == 200:
                hit = _scan_events((resp.json() or {}).get("event"))
                if hit is not None:
                    return hit

        resp_team = requests.get(
            f"{base}/searchteams.php",
            params={"t": team1},
            headers=_HTTP_HEADERS,
            timeout=8.0,
        )
        if resp_team.status_code == 200:
            teams = (resp_team.json() or {}).get("teams")
            if isinstance(teams, list) and teams:
                id_team = teams[0].get("idTeam")
                if id_team:
                    resp_last = requests.get(
                        f"{base}/eventslast.php",
                        params={"id": str(id_team)},
                        headers=_HTTP_HEADERS,
                        timeout=8.0,
                    )
                    if resp_last.status_code == 200:
                        hit = _scan_events((resp_last.json() or {}).get("results"))
                        if hit is not None:
                            return hit
    except Exception as exc:
        logger.debug("TheSportsDB lookup ignoré pour %s : %s", game_id, exc)

    with _CACHE_LOCK:
        _THESPORTSDB_MISS_CACHE[game_id] = time.monotonic() + _THESPORTSDB_MISS_TTL_SEC
    return None


def _event_matches_pending(
    pending: Mapping[str, Any], ext: Mapping[str, Any], now_ts: int
) -> tuple[bool, bool]:
    p_sport = normalize_match_sport(pending.get("sport_id"), pending.get("sport_name"))
    if p_sport != ext.get("sport"):
        return False, False

    ext_ts = _safe_int(ext.get("start_ts"))
    if ext_ts is not None and ext_ts > now_ts + 300:
        return False, False

    p_ts = _safe_int(pending.get("start_ts"))
    if p_ts is not None and p_ts > 0 and ext_ts is not None and ext_ts > 0:
        if abs(ext_ts - p_ts) > 86400:
            return False, False

    return match_external_event_pair(
        str(pending.get("team1") or ""),
        str(pending.get("team2") or ""),
        str(ext.get("team1") or ""),
        str(ext.get("team2") or ""),
    )


def auto_reconcile_pending_results(
    db_path: str | Path = HISTORY_DB_PATH,
    *,
    force: bool = False,
    max_matches: int = 500,
    enable_thesportsdb_fallback: bool = True,
) -> dict[str, Any]:
    """Vérifie et règle automatiquement tous les matchs & pronostics en attente."""
    global _LAST_RECONCILE_MONO
    with _RECONCILE_LOCK:
        now_mono = time.monotonic()
        if not force and (now_mono - _LAST_RECONCILE_MONO) < _MIN_RECONCILE_INTERVAL_SEC:
            return {
                "skipped": True,
                "reason": "throttled",
                "newly_settled_predictions": [],
                "settled_matches": 0,
                "pending_checked": 0,
            }
        _LAST_RECONCILE_MONO = now_mono

        repo = MatchHistoryRepository(db_path)
        newly_settled: list[dict[str, Any]] = []
        settled_by_source: dict[str, int] = {}
        settled_game_ids: set[str] = set()

        try:
            # 1. Rattrapage local immédiat si matches_history est déjà FINISHED
            reconciled_local = repo.reconcile_pending_predictions()
            local_settled = (
                reconciled_local.get("settled_predictions")
                if isinstance(reconciled_local, Mapping)
                else None
            ) or []
            if local_settled:
                newly_settled.extend(
                    item for item in local_settled if isinstance(item, Mapping)
                )
                settled_by_source["local_db"] = len(local_settled)

            pending_rows = repo.get_pending_prediction_matches(limit=max_matches)
            unsettled_rows = repo.get_unsettled_matches(limit=max_matches)

            merged_by_id: dict[str, dict[str, Any]] = {}
            for row in pending_rows:
                gid = str(row.get("game_id") or "")
                if gid:
                    merged_by_id[gid] = dict(row)
            for row in unsettled_rows:
                gid = str(row.get("game_id") or "")
                if gid and gid not in merged_by_id:
                    merged_by_id[gid] = dict(row)

            now_ts = int(time.time())
            candidates: list[dict[str, Any]] = []
            for gid, row in merged_by_id.items():
                status_upper = str(row.get("status") or "").upper()
                s1 = _safe_int(row.get("score1"))
                s2 = _safe_int(row.get("score2"))
                if status_upper == "FINISHED" and s1 is not None and s2 is not None:
                    applied = repo.apply_external_final_score(
                        gid, s1, s2, source="local_matches_history"
                    )
                    if applied:
                        newly_settled.extend(applied)
                        settled_by_source["local_db"] = (
                            settled_by_source.get("local_db", 0) + len(applied)
                        )
                    settled_game_ids.add(gid)
                    continue

                start_ts = _safe_int(row.get("start_ts"))
                # On ne cherche un score final externe que si le match a commencé depuis >= 75 min (ou sans start_ts)
                if start_ts is not None and start_ts > 0 and (now_ts - start_ts) < 4500:
                    continue
                candidates.append(row)

            if not candidates:
                repo.archive_finished_matches()
                summary = repo.sync_settled_predictions_db()
                return {
                    "skipped": False,
                    "pending_checked": len(merged_by_id),
                    "candidates": 0,
                    "settled_matches": len(settled_game_ids),
                    "newly_settled_count": len(newly_settled),
                    "newly_settled_predictions": newly_settled,
                    "by_source": settled_by_source,
                    "summary": summary,
                }

            needed_sports = {
                normalize_match_sport(r.get("sport_id"), r.get("sport_name"))
                for r in candidates
            }
            target_dates = _build_target_dates(candidates)

            external_events: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_ls = pool.submit(_fetch_livescore_events, target_dates, needed_sports)
                f_espn = pool.submit(_fetch_espn_events, target_dates, needed_sports)
                f_el = (
                    pool.submit(_fetch_euroleague_events)
                    if "basketball" in needed_sports
                    else None
                )
                for fut in (f_ls, f_espn, f_el):
                    if fut is None:
                        continue
                    try:
                        external_events.extend(fut.result())
                    except Exception as exc:
                        logger.warning("Collecte source résultats ignorée : %s", exc)

            remaining: list[dict[str, Any]] = []
            for row in candidates:
                gid = str(row.get("game_id") or "")
                matched_ev = None
                reverse_order = False
                for ev in external_events:
                    ok, rev = _event_matches_pending(row, ev, now_ts)
                    if ok:
                        matched_ev = ev
                        reverse_order = rev
                        break
                if matched_ev is None:
                    remaining.append(row)
                    continue

                s1 = int(matched_ev["score1"])
                s2 = int(matched_ev["score2"])
                ht1 = matched_ev.get("half_time_score1")
                ht2 = matched_ev.get("half_time_score2")
                if reverse_order:
                    s1, s2 = s2, s1
                    ht1, ht2 = ht2, ht1

                src_label = str(matched_ev.get("source") or "external")
                applied = repo.apply_external_final_score(
                    gid,
                    s1,
                    s2,
                    half_time_score1=ht1,
                    half_time_score2=ht2,
                    source=src_label,
                )
                settled_game_ids.add(gid)
                settled_by_source[src_label] = settled_by_source.get(src_label, 0) + 1
                if applied:
                    newly_settled.extend(applied)

            # Repli TheSportsDB uniquement pour les matchs qui ont des pronostics PENDING > 2h30 après le coup d'envoi
            if enable_thesportsdb_fallback and remaining:
                pending_gids = {str(r.get("game_id") or "") for r in pending_rows}
                tsdb_candidates = [
                    r
                    for r in remaining
                    if str(r.get("game_id") or "") in pending_gids
                    and (
                        _safe_int(r.get("start_ts")) is None
                        or (now_ts - int(_safe_int(r.get("start_ts")) or 0)) >= 9000
                    )
                ][:15]
                for row in tsdb_candidates:
                    gid = str(row.get("game_id") or "")
                    hit = _thesportsdb_lookup_match(row)
                    if hit is None:
                        continue
                    s1, s2, _ = hit
                    applied = repo.apply_external_final_score(
                        gid, s1, s2, source="thesportsdb"
                    )
                    settled_game_ids.add(gid)
                    settled_by_source["thesportsdb"] = (
                        settled_by_source.get("thesportsdb", 0) + 1
                    )
                    if applied:
                        newly_settled.extend(applied)

            archive = repo.archive_finished_matches()
            summary = repo.sync_settled_predictions_db()
            return {
                "skipped": False,
                "pending_checked": len(merged_by_id),
                "candidates": len(candidates),
                "external_events_loaded": len(external_events),
                "settled_matches": len(settled_game_ids),
                "newly_settled_count": len(newly_settled),
                "newly_settled_predictions": newly_settled,
                "by_source": settled_by_source,
                "archive": archive,
                "summary": summary,
            }
        finally:
            repo.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    report = auto_reconcile_pending_results(force=True, max_matches=1000)
    print(
        {
            k: v
            for k, v in report.items()
            if k != "newly_settled_predictions"
        }
    )
