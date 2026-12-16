"""Collecteur HTTP pour le football, le basketball et le tennis réels (1xBet)."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import requests
from football_context import FootballContextProvider
from match_statistics import parse_match_statistics_html

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

logger = logging.getLogger(__name__)

GAME_EVENTS_PATH = "/service-api/main-live-feed/v3/gameEvents"
PREMATCH_GAME_EVENTS_PATH = "/service-api/main-line-feed/v3/gameEvents"
GAME_INFO_PATH = "/service-api/main-live-feed/v3/gameInfo"
PREMATCH_DETAIL_PATH = "/service-api/main-line-feed/v3/StageTableWhoWins"
STATISTICS_PAGE_URL = (
    "https://eventsstat.com/fr/statisticpopup/game/football/{game_id}/main"
)
STATISTICS_CACHE_TTL_SEC = 900
STATISTICS_FAILURE_CACHE_TTL_SEC = 300
GAME_INFO_CACHE_TTL_SEC = 900
GAME_INFO_FAILURE_CACHE_TTL_SEC = 60
MAX_STATISTICS_FETCHES_PER_CYCLE = 3
MAX_PENDING_RESULT_CHECKS_PER_CYCLE = 3
PENDING_RESULT_CHECK_INTERVAL_SEC = 60
MAX_LIVE_SCORE_CHECKS_PER_CYCLE = 20
LIVE_SCORE_CHECK_INTERVAL_SEC = 10
LIVE_SCORE_LOOKBACK_SEC = 6 * 60 * 60
LIVESCORE_PENDING_LOOKBACK_SEC = 14 * 24 * 60 * 60
LIVESCORE_PENDING_CHECK_INTERVAL_SEC = 5 * 60
MAX_LIVESCORE_PENDING_DATES_PER_CYCLE = 7
MIN_XBET_MARKET_GROUPS = 2
MIN_XBET_MARKET_QUOTES = 6
MIN_XBET_1X2_OUTCOMES = 3
FOOTBALL_CHAMPIONSHIPS = {
    "118587": "Ligue des champions de l'UEFA",
    "88637": "Premier League",
    "96463": "Bundesliga",
    "127733": "La Liga",
    "12821": "Ligue 1",
}

DEFAULT_LEAGUE_IDS: frozenset[str] | None = None
_XBET_MIRROR_HOSTS: tuple[str, ...] = ("1xbet.mobi", "1xbet.com", "1xbet.sn")

# IDs 1xBet : 1=Football, 3=Basketball, 4=Tennis; 5 reste accepté en ancien format.
SUPPORTED_SPORT_IDS: frozenset[str] = frozenset({"1", "3", "4", "5"})
ALLOWED_SPORT_IDS: frozenset[str] = frozenset(
    os.getenv("ALLOWED_SPORT_IDS", "1,3,4,5").split(",")
)

SIMULATION_MARKERS = re.compile(
    r"\b(?:virtual|simulation|simulated|simulator|cyber|esoccer|e[\s-]?soccer|"
    r"efootball|e[\s-]?football|ebasketball|e[\s-]?basketball|etennis|e[\s-]?tennis)\b",
    re.IGNORECASE,
)


_SUBGAME_CACHE_TTL_SEC = 120.0
_MAX_SUBGAME_FETCHES_PER_CYCLE = 3
_FIRST_HALF_SUBGAME_PATTERN = re.compile(
    r"\b(?:1[eè]re?\s*mi[-\s]*temps|1st\s*half|first\s*half|1\s*half)\b",
    re.IGNORECASE,
)


def _extract_competition_label(match: Mapping[str, Any]) -> str | None:
    """Construit un libellé propre Pays · Championnat depuis un match 1xBet/ESPN."""
    direct = match.get("league_name")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    country = ""
    raw_country = match.get("country")
    if isinstance(raw_country, Mapping):
        for key in ("name", "nameFr", "nameEn", "nameEng", "title"):
            val = raw_country.get(key)
            if isinstance(val, str) and val.strip():
                country = val.strip()
                break
    elif isinstance(raw_country, str) and raw_country.strip():
        country = raw_country.strip()
    if not country:
        for key in ("countryName", "regionName"):
            val = match.get(key)
            if isinstance(val, str) and val.strip():
                country = val.strip()
                break

    league = ""
    liga = match.get("liga")
    if isinstance(liga, Mapping):
        for key in ("name", "fullName", "nameFr", "nameEng", "fullNameEng"):
            val = liga.get(key)
            if isinstance(val, str) and val.strip():
                league = val.strip()
                break
        if not country:
            liga_country = liga.get("country")
            if isinstance(liga_country, Mapping):
                for key in ("name", "nameEng"):
                    val = liga_country.get(key)
                    if isinstance(val, str) and val.strip():
                        country = val.strip()
                        break
            elif isinstance(liga_country, str) and liga_country.strip():
                country = liga_country.strip()
    for key in ("champ", "league", "competition", "competition_name"):
        if league:
            break
        val = match.get(key)
        if isinstance(val, str) and val.strip():
            league = val.strip()
    if not league:
        ext = match.get("external_context")
        if isinstance(ext, Mapping) and isinstance(ext.get("league_name"), str):
            league = ext["league_name"].strip()

    if not league:
        return country or None
    if country and country.casefold() not in league.casefold():
        return f"{country} · {league}"
    return league


def configured_league_ids() -> frozenset[str] | None:
    raw = os.getenv("REAL_FOOTBALL_LEAGUE_IDS", "").strip()
    if not raw or raw.casefold() in {"*", "all"}:
        return None
    ids = frozenset(value.strip() for value in raw.split(",") if value.strip())
    return ids or None


def iter_matches(payload: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        yield payload
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                yield item


def _iter_nested_mappings(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_nested_mappings(item)


def _canonical_sport_id(sport: Any) -> int | None:
    if not isinstance(sport, Mapping):
        return None
    name = " ".join(
        str(sport.get(key) or "")
        for key in ("name", "nameEng", "fullName", "fullNameEng")
    ).casefold()
    if "tennis" in name:
        return 5
    if "basket" in name:
        return 4
    if "football" in name or "soccer" in name:
        return 1
    sport_id = str(sport.get("id") or "")
    return {"1": 1, "3": 4, "4": 5, "5": 5}.get(sport_id)


class RealFootballCollector:
    """Filtre les sports réels 1xBet et normalise chaque match."""

    def __init__(
        self,
        feed_api_url: str,
        processor: Any,
        poll_interval_sec: float = 10.0,
        expected_sport_id: str | int | None = None,
    ) -> None:
        parsed = urlsplit(feed_api_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("FEED_API_URL doit être une URL HTTP ou HTTPS valide")
        if (
            expected_sport_id is not None
            and str(expected_sport_id) not in SUPPORTED_SPORT_IDS
        ):
            raise ValueError("expected_sport_id doit désigner un sport 1xBet autorisé")
        clean_params = parse_qs(parsed.query)
        clean_params.pop("sportId", None)
        clean_params.pop("sportIds", None)
        clean_query = urlencode(
            [
                (key, value)
                for key, values in clean_params.items()
                for value in values
            ]
        )
        self._feed_url = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, clean_query, "")
        )
        self._base_url = f"{parsed.scheme}://{parsed.netloc}"
        self._preferred_host: str | None = None
        self._feed_params = {
            key: values[0]
            for key, values in clean_params.items()
            if values
        }
        self._processor = processor
        self._poll_interval_sec = poll_interval_sec
        self._expected_sport_id = (
            str(expected_sport_id) if expected_sport_id is not None else None
        )
        self._football_features_enabled = self._expected_sport_id == "1"
        self._league_ids = configured_league_ids()
        self._session = (
            curl_requests.Session(impersonate="chrome131")
            if curl_requests is not None
            else requests.Session()
        )
        self._fallback_session = requests.Session()
        self._fallback_session.headers.update(
            {
                "Accept": "application/json",
                "Accept-Language": "fr-FR,fr;q=0.9",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/158.0.0.0 Safari/537.36"
                ),
            }
        )
        session_headers: dict[str, str] = {
            "Accept": "application/json",
            "Accept-Language": "fr-FR,fr;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "x-app-n": "__BETTING_APP__",
            "x-svc-source": "__BETTING_APP__",
        }
        if curl_requests is None:
            session_headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        self._session.headers.update(session_headers)
        bearer_token = os.getenv("API_BEARER_TOKEN", "").strip()
        if bearer_token:
            self._session.headers["Authorization"] = f"Bearer {bearer_token}"
            self._fallback_session.headers["Authorization"] = f"Bearer {bearer_token}"
        self._statistics_session = requests.Session()
        self._statistics_session.headers.update(
            {
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "fr-FR,fr;q=0.9",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/158.0.0.0 Safari/537.36"
                ),
            }
        )
        self._statistics_cache: dict[
            str, tuple[float, dict[str, Any] | None]
        ] = {}
        self._game_info_cache: dict[
            str, tuple[float, dict[str, Any] | None]
        ] = {}
        self._subgame_cache: dict[
            str, tuple[float, list[Mapping[str, Any]] | None]
        ] = {}
        self._statistics_fetches_this_cycle = 0
        self._subgame_fetches_this_cycle = 0
        self._pending_result_last_checked: dict[str, float] = {}
        self._card_var_last_checked: dict[str, float] = {}
        self._live_score_last_checked: dict[str, float] = {}
        self._livescore_date_last_checked: dict[str, float] = {}
        self._espn_results_client: Any | None = None
        self._context_provider = (
            FootballContextProvider() if self._football_features_enabled else None
        )
        self._context_enricher = None
        if self._expected_sport_id in ("1", "3", "4", "5"):
            from context_enricher import MultiSportContextEnricher

            self._context_enricher = MultiSportContextEnricher()
    def _rewrite_mirror_url(self, url: str, host: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))

    def _candidate_request_urls(self, url: str) -> list[str]:
        parts = urlsplit(url)
        host = parts.netloc.lower()
        if host not in _XBET_MIRROR_HOSTS:
            return [url]
        ordered_hosts: list[str] = []
        if self._preferred_host and self._preferred_host in _XBET_MIRROR_HOSTS:
            ordered_hosts.append(self._preferred_host)
        if host not in ordered_hosts:
            ordered_hosts.append(host)
        for mirror in _XBET_MIRROR_HOSTS:
            if mirror not in ordered_hosts:
                ordered_hosts.append(mirror)
        return [self._rewrite_mirror_url(url, h) for h in ordered_hosts]

    def _request_with_retry(self, url: str, **kwargs: Any):
        """Effectue une requete HTTP avec retries limites, miroirs 1xBet et trace."""
        retry_statuses = frozenset({429, 500, 502, 503, 504})
        fallback_statuses = frozenset(
            {400, 401, 403, 405, 406, 429, 500, 502, 503, 504}
        )
        candidate_urls = self._candidate_request_urls(url)
        request_kwargs = dict(kwargs)
        request_headers = dict(request_kwargs.pop("headers", {}) or {})
        base_timeout = request_kwargs.get("timeout", 12)
        request_errors = (requests.RequestException,)
        if curl_requests is not None:
            request_errors += (curl_requests.RequestsError,)

        for attempt in range(3):
            headers = {**request_headers, "X-Request-ID": str(uuid.uuid4())}
            last_response = None
            last_error: Exception | None = None
            retryable_response = False

            for index, target_url in enumerate(candidate_urls):
                target_kwargs = dict(request_kwargs)
                if index:
                    try:
                        target_kwargs["timeout"] = min(float(base_timeout), 8.0)
                    except (TypeError, ValueError):
                        target_kwargs["timeout"] = 8.0
                status = 0
                try:
                    response = self._session.get(
                        target_url,
                        headers=headers,
                        **target_kwargs,
                    )
                except request_errors as exc:
                    last_error = exc
                    response = None

                if response is not None:
                    raw_status = getattr(response, "status_code", 0)
                    try:
                        status = int(raw_status)
                    except (TypeError, ValueError, OverflowError):
                        status = 0
                    if 200 <= status < 400:
                        host = urlsplit(target_url).netloc.lower()
                        if host in _XBET_MIRROR_HOSTS:
                            self._preferred_host = host
                        return response
                    last_response = response
                    if status in retry_statuses:
                        retryable_response = True
                    elif status not in fallback_statuses:
                        return response

                if index == 0 and (
                    response is None or status in fallback_statuses
                ):
                    try:
                        fallback_response = self._fallback_session.get(
                            target_url,
                            headers=headers,
                            **target_kwargs,
                        )
                    except request_errors as exc:
                        last_error = exc
                    else:
                        try:
                            fallback_status = int(
                                getattr(fallback_response, "status_code", 0)
                                or 0
                            )
                        except (TypeError, ValueError, OverflowError):
                            fallback_status = 0
                        if 200 <= fallback_status < 400:
                            host = urlsplit(target_url).netloc.lower()
                            if host in _XBET_MIRROR_HOSTS:
                                self._preferred_host = host
                            return fallback_response
                        last_response = fallback_response
                        if fallback_status in retry_statuses:
                            retryable_response = True

            if not retryable_response and last_response is not None:
                return last_response
            if attempt == 2:
                if last_response is not None:
                    return last_response
                if last_error is not None:
                    raise last_error
                raise RuntimeError("Nombre maximal de tentatives HTTP atteint")

            retry_after = None
            if last_response is not None:
                raw_retry_after = (
                    getattr(last_response, "headers", {}) or {}
                ).get("Retry-After")
                if raw_retry_after is not None:
                    try:
                        retry_after = float(raw_retry_after)
                    except (TypeError, ValueError):
                        retry_after = None
            delay = (
                min(max(retry_after, 0.25), 30.0)
                if retry_after is not None
                else min(0.25 * (2**attempt), 4.0)
            )
            logger.warning(
                "Flux 1xBet temporairement indisponible; nouvelle tentative "
                "%d/3 dans %.2f s",
                attempt + 2,
                delay,
            )
            time.sleep(delay)
        raise RuntimeError("Nombre maximal de tentatives HTTP atteint")

    def _is_target_match(self, match: Mapping[str, Any]) -> bool:
        sport = match.get("sport")
        if not isinstance(sport, Mapping):
            return False
        sport_id = str(sport.get("id", ""))
        canonical_id = _canonical_sport_id(sport)
        if self._expected_sport_id is not None and sport_id != self._expected_sport_id:
            return False
        if (
            self._expected_sport_id is None
            and sport_id not in ALLOWED_SPORT_IDS
            and (canonical_id is None or str(canonical_id) not in ALLOWED_SPORT_IDS)
        ):
            return False
        league = match.get("liga")
        if not isinstance(league, Mapping):
            return False
        league_id = league.get("id")
        if league_id is None or not str(league_id).strip():
            return False
        # Le filtre par ligue ne s'applique qu'au football
        if sport_id == "1" and self._league_ids is not None and str(league_id) not in self._league_ids:
            return False

        labels = [
            str(item.get(field) or "")
            for item in (sport, league)
            for field in ("name", "nameEng", "fullName", "fullNameEng")
        ]
        labels.extend(
            str(match.get(field) or "")
            for field in ("name", "nameEng", "eventName")
        )
        return not any(SIMULATION_MARKERS.search(label) for label in labels)

    def _normalize_match(self, match: Mapping[str, Any]) -> dict[str, Any]:
        normalized = dict(match)
        sport = normalized.get("sport")
        if isinstance(sport, Mapping):
            source_sport_id = sport.get("id")
            canonical_sport_id = _canonical_sport_id(sport)
            normalized["_source_sport_id"] = source_sport_id
            if canonical_sport_id is not None:
                normalized["_sport_id"] = canonical_sport_id
                normalized["sport_id"] = canonical_sport_id
                normalized["sport_name"] = {
                    1: "Football",
                    4: "Basketball",
                    5: "Tennis",
                }[canonical_sport_id]
            else:
                normalized.setdefault("sport_id", source_sport_id)
                normalized.setdefault(
                    "sport_name",
                    sport.get("name")
                    or sport.get("nameEng")
                    or sport.get("fullName"),
                )
        normalized.setdefault("_source", "1xbet")
        competition_label = _extract_competition_label(normalized)
        if competition_label:
            normalized["league_name"] = competition_label
            normalized.setdefault("competition", competition_label)
        sources = [normalized]
        for key in ("event", "scores", "timer"):
            value = normalized.get(key)
            if isinstance(value, Mapping):
                sources.append(value)
        score_timer = normalized.get("scores")
        if isinstance(score_timer, Mapping):
            timer = score_timer.get("timer")
            if isinstance(timer, Mapping):
                sources.append(timer)
        status_values = [
            str(source.get(key) or "").strip().casefold()
            for source in sources
            for key in (
                "status",
                "gameStatus",
                "state",
                "statusName",
                "statusLineStr",
                "statusLine",
            )
        ]
        finished_labels = (
            "ft",
            "final",
            "finished",
            "ended",
            "completed",
            "complete",
            "terminé",
            "termine",
            "fin du match",
        )
        finished = any(
            source.get(key) is True
            for source in sources
            for key in (
                "isFinished",
                "is_finished",
                "finished",
                "isEnded",
                "ended",
                "completed",
            )
        ) or any(
            label in status
            for status in status_values
            for label in finished_labels
        )
        live_labels = (
            "live",
            "in play",
            "in-play",
            "1st half",
            "2nd half",
            "half-time",
            "half time",
            "halftime",
            "mi-temps",
            "en cours",
            "1ère mi-temps",
            "1ere mi-temps",
            "2ème mi-temps",
            "2eme mi-temps",
            "2e mi-temps",
            "prolongation",
            "extra time",
            "penalty shootout",
        )
        live = any(
            source.get("nonStarted") is False
            or source.get("timeRun") is True
            or source.get("isLive") is True
            or source.get("inProgress") is True
            for source in sources
        ) or any(
            label in status
            for status in status_values
            for label in live_labels
        )
        explicit_pre_match = any(
            source.get("nonStarted") is True
            or source.get("timeRun") is False
            for source in sources
        ) or any(
            status in {"pre-match", "not started", "scheduled"}
            for status in status_values
        )

        start_ts = match.get("startTs", match.get("start_ts"))
        try:
            if isinstance(start_ts, bool) or start_ts is None:
                start_ts_value = None
            else:
                start_ts_value = float(start_ts)
        except (TypeError, ValueError, OverflowError):
            if isinstance(start_ts, str):
                try:
                    parsed_start = datetime.fromisoformat(
                        start_ts.strip().replace("Z", "+00:00")
                    )
                    if parsed_start.tzinfo is None:
                        parsed_start = parsed_start.replace(tzinfo=timezone.utc)
                    start_ts_value = parsed_start.timestamp()
                except (TypeError, ValueError, OverflowError, OSError):
                    start_ts_value = None
            else:
                start_ts_value = None
        now = time.time()
        if finished:
            normalized["status"] = "FINISHED"
        elif live:
            normalized["status"] = "LIVE"
        else:
            normalized.setdefault("status", "PRE-MATCH")
        if live:
            normalized["nonStarted"] = False
            normalized["status_estimated"] = False
            timer = normalized.get("timer")
            if isinstance(timer, Mapping) and timer.get("timeRun") is not True:
                normalized["timer"] = {**timer, "timeRun": True}
            scores = normalized.get("scores")
            if isinstance(scores, Mapping):
                score_timer = scores.get("timer")
                if not isinstance(score_timer, Mapping):
                    score_timer = {}
                if score_timer.get("timeRun") is not True:
                    normalized["scores"] = {
                        **scores,
                        "timer": {**score_timer, "timeRun": True},
                    }
        else:
            normalized.setdefault("status_estimated", False)

        if not isinstance(normalized.get("scores"), Mapping) and not finished:
            normalized["scores"] = {
                "scoreOpp1": 0,
                "scoreOpp2": 0,
                "timer": {
                    "timeRun": live,
                    "timeSec": 0,
                },
            }
        elif not finished and not live:
            normalized.setdefault("nonStarted", True)
        return normalized

    @staticmethod
    def _has_final_score(match: Mapping[str, Any]) -> bool:
        scores = match.get("scores")
        if isinstance(scores, Mapping):
            score1 = scores.get("scoreOpp1")
            score2 = scores.get("scoreOpp2")
            if (
                isinstance(score1, (int, float))
                and not isinstance(score1, bool)
                and isinstance(score2, (int, float))
                and not isinstance(score2, bool)
            ):
                return True
        score_data = match.get("SC")
        full_score = (
            score_data.get("FS") if isinstance(score_data, Mapping) else None
        )
        return (
            isinstance(full_score, Mapping)
            and isinstance(full_score.get("S1"), (int, float))
            and not isinstance(full_score.get("S1"), bool)
            and isinstance(full_score.get("S2"), (int, float))
            and not isinstance(full_score.get("S2"), bool)
        )

    def _has_named_teams(self, match: Mapping[str, Any]) -> bool:
        for key in ("opponent1", "opponent2"):
            team = match.get(key)
            if not isinstance(team, Mapping):
                return False
            name = str(team.get("fullName") or team.get("fullNameEng") or "").strip()
            if not name or "�" in name or "domicile" in name.casefold() or "extérieur" in name.casefold():
                return False
        return True

    @staticmethod
    def _xbet_market_quality(
        detail: Mapping[str, Any],
    ) -> tuple[int, int, int]:
        event_groups = detail.get("eventGroups")
        groups = (
            event_groups
            if isinstance(event_groups, list)
            else []
        )
        market_groups = 0
        market_quotes = 0
        one_x_two_outcomes: set[int] = set()

        for group in groups:
            if not isinstance(group, Mapping):
                continue
            group_id = group.get("groupId")
            if isinstance(group_id, bool):
                parsed_group_id = None
            else:
                try:
                    parsed_group_id = int(group_id)
                except (TypeError, ValueError):
                    parsed_group_id = None

            valid_quotes = 0
            group_quote_signatures: set[
                tuple[int, str, tuple[str, ...]]
            ] = set()
            for event in _iter_nested_mappings(group.get("events")):
                if event.get("blocked") is True:
                    continue
                raw_event_type = event.get("type")
                if isinstance(raw_event_type, bool):
                    continue
                try:
                    event_type = int(raw_event_type)
                    odds = float(event.get("cf"))
                except (TypeError, ValueError):
                    continue
                if event_type <= 0 or not math.isfinite(odds) or odds <= 1:
                    continue
                event_params = event.get("eventParams")
                params = (
                    event_params.get("params")
                    if isinstance(event_params, Mapping)
                    else None
                )
                params_key = (
                    tuple(str(value) for value in params)
                    if isinstance(params, (list, tuple))
                    else ()
                )
                signature = (
                    event_type,
                    str(event.get("parameter") or ""),
                    params_key,
                )
                if signature in group_quote_signatures:
                    continue
                group_quote_signatures.add(signature)
                valid_quotes += 1
                if parsed_group_id == 1 and event_type in (1, 2, 3):
                    one_x_two_outcomes.add(event_type)
                elif parsed_group_id == 101 and event_type in (401, 402):
                    one_x_two_outcomes.add(1 if event_type == 401 else 3)

            if valid_quotes:
                market_groups += 1
                market_quotes += valid_quotes

        return market_groups, market_quotes, len(one_x_two_outcomes)

    @staticmethod
    def _has_sufficient_xbet_data(
        quality: tuple[int, int, int],
        sport_id: str | None = None,
    ) -> bool:
        market_groups, market_quotes, one_x_two_outcomes = quality
        # Les sports sans match nul (3/4=Basketball, 4/5=Tennis) n'ont que 2 issues en groupe 1/101.
        min_outcomes = 2 if str(sport_id or "") in {"3", "4", "5"} else MIN_XBET_1X2_OUTCOMES
        return (
            market_groups >= MIN_XBET_MARKET_GROUPS
            and market_quotes >= MIN_XBET_MARKET_QUOTES
            and one_x_two_outcomes >= min_outcomes
        )

    def _fetch_match_detail(
        self, game_id: str, count_events: Any = None
    ) -> Mapping[str, Any] | None:
        count_events_value = "250"
        if isinstance(count_events, (int, float)) and not isinstance(
            count_events, bool
        ):
            count_events_value = str(int(count_events))
        elif isinstance(count_events, str) and count_events.isdigit():
            count_events_value = count_events

        params = {
            "cfView": self._feed_params.get("cfView", "3"),
            "countEvents": count_events_value,
            "fcountry": self._feed_params.get("fcountry", "165"),
            "gameId": game_id,
            "gr": self._feed_params.get("gr", "448"),
            "grMode": self._feed_params.get("grMode", "4"),
            "lng": self._feed_params.get("lng", "fr"),
            "marketType": self._feed_params.get("marketType", "1"),
            "ref": self._feed_params.get("ref", "161"),
        }

        for path in (GAME_EVENTS_PATH, PREMATCH_GAME_EVENTS_PATH):
            try:
                response = self._request_with_retry(
                    f"{self._base_url}{path}",
                    params=params,
                    timeout=12,
                )
                if response.status_code != 200:
                    logger.debug(
                        "Détail 1xBet indisponible pour %s via %s (HTTP %d)",
                        game_id,
                        path,
                        response.status_code,
                    )
                    continue
                payload = response.json()
                if isinstance(payload, Mapping) and payload:
                    return payload
                if isinstance(payload, list) and payload:
                    return {"eventGroups": payload}
            except Exception:
                logger.debug(
                    "Échec du détail 1xBet pour %s via %s",
                    game_id,
                    path,
                    exc_info=True,
                )

        # Dernier recours pour les anciens formats de réponse pré-match.
        try:
            response2 = self._request_with_retry(
                f"{self._base_url}{PREMATCH_DETAIL_PATH}",
                params={
                    "cfView": self._feed_params.get("cfView", "3"),
                    "fcountry": self._feed_params.get("fcountry", "165"),
                    "gr": self._feed_params.get("gr", "448"),
                    "id": game_id,
                    "lng": self._feed_params.get("lng", "fr"),
                    "ref": self._feed_params.get("ref", "161"),
                },
                timeout=12,
            )
            if response2.status_code == 200:
                payload2 = response2.json()
                if isinstance(payload2, Mapping) and payload2:
                    return payload2
                if isinstance(payload2, list) and payload2:
                    return {"eventGroups": payload2}
        except Exception:
            logger.debug(
                "Détail pré-match indisponible pour le match %s",
                game_id,
                exc_info=True,
            )

        return None

    def _fetch_game_info(self, game_id: str) -> dict[str, Any] | None:
        now = time.monotonic()
        cached = self._game_info_cache.get(game_id)
        if cached is not None and cached[0] > now:
            return cached[1]

        try:
            response = self._request_with_retry(
                f"{self._base_url}{GAME_INFO_PATH}",
                params={
                    "fcountry": self._feed_params.get("fcountry", "165"),
                    "gameId": game_id,
                    "gr": self._feed_params.get("gr", "448"),
                    "lng": self._feed_params.get("lng", "fr"),
                    "ref": self._feed_params.get("ref", "161"),
                },
                timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
        except (
            requests.RequestException,
            curl_requests.RequestsError if curl_requests is not None else requests.RequestException,
            ValueError,
        ) as exc:
            logger.debug(
                "Informations 1xBet indisponibles pour %s: %s",
                game_id,
                exc,
            )
            self._game_info_cache[game_id] = (
                now + GAME_INFO_FAILURE_CACHE_TTL_SEC,
                None,
            )
            return None

        if not isinstance(payload, Mapping) or not payload:
            logger.debug("Réponse gameInfo invalide pour le match %s", game_id)
            self._game_info_cache[game_id] = (
                now + GAME_INFO_FAILURE_CACHE_TTL_SEC,
                None,
            )
            return None
        game_info = dict(payload)
        self._game_info_cache[game_id] = (
            now + GAME_INFO_CACHE_TTL_SEC,
            game_info,
        )
        return game_info

    @staticmethod
    def _match_has_team_logo(match: Mapping[str, Any], team_number: int) -> bool:
        if match.get(f"team{team_number}_logo_id") or match.get(
            f"team{team_number}_logo_url"
        ):
            return True
        team = match.get(f"opponent{team_number}")
        return any(
            isinstance(candidate.get("image"), str)
            and bool(candidate["image"].strip())
            or isinstance(candidate.get("logo"), str)
            and bool(candidate["logo"].strip())
            for candidate in _iter_nested_mappings(
                team.get("opps") if isinstance(team, Mapping) else team
            )
        )

    @classmethod
    def _needs_game_info(cls, match: Mapping[str, Any]) -> bool:
        return (
            not (match.get("startTs") or match.get("start_ts"))
            or any(
                not cls._match_has_team_logo(match, team_number)
                for team_number in (1, 2)
            )
        )

    @classmethod
    def _merge_game_info(
        cls,
        match: Mapping[str, Any],
        game_info: Mapping[str, Any],
    ) -> dict[str, Any]:
        merged = dict(match)
        for key in (
            "sport",
            "liga",
            "startTs",
            "start_ts",
            "matchInfoObj",
            "statisticInfo",
            "hasHeadToHead",
            "hasTabloStats",
        ):
            info_value = game_info.get(key)
            current_value = merged.get(key)
            if info_value is None:
                continue
            if isinstance(info_value, Mapping) and isinstance(
                current_value, Mapping
            ):
                merged[key] = {**info_value, **current_value}
            elif current_value in (None, ""):
                merged[key] = info_value

        for team_number in (1, 2):
            key = f"opponent{team_number}"
            info_team = game_info.get(key)
            current_team = merged.get(key)
            if not isinstance(info_team, Mapping):
                continue
            if not isinstance(current_team, Mapping):
                merged[key] = dict(info_team)
                continue
            combined_team = {**info_team, **current_team}
            if not cls._match_has_team_logo(
                {"opponent1": current_team} if team_number == 1
                else {"opponent2": current_team},
                team_number,
            ):
                combined_team["opps"] = info_team.get("opps", [])
            merged[key] = combined_team
        return merged

    def _attach_first_half_subgames(
        self, match: dict[str, Any], detail: Mapping[str, Any] | None
    ) -> None:
        """Récupère les cotes de 1ère mi-temps depuis subGames si disponibles."""
        sport_id = match.get("_sport_id", match.get("sport_id"))
        if sport_id not in (None, 1, "1"):
            return
        raw_subgames: Any = None
        if isinstance(detail, Mapping):
            raw_subgames = detail.get("subGames") or detail.get("subgames")
        if not raw_subgames:
            raw_subgames = match.get("subGames") or match.get("subgames")
        if not isinstance(raw_subgames, list) or not raw_subgames:
            return

        enriched_subgames: list[dict[str, Any]] = []
        now = time.monotonic()
        for sub in raw_subgames:
            if not isinstance(sub, Mapping):
                continue
            title_parts = " ".join(
                str(sub.get(k) or "")
                for k in ("name", "fullName", "title", "nameEng", "nameFr", "subGameName")
            )
            period = sub.get("period")
            is_first_half = (
                period == 1
                or (
                    bool(_FIRST_HALF_SUBGAME_PATTERN.search(title_parts))
                    and "2" not in title_parts.casefold()
                )
            )
            sub_copy = dict(sub)
            if is_first_half and not sub_copy.get("eventGroups"):
                sub_id = sub_copy.get("id") or sub_copy.get("gameId")
                if sub_id is not None:
                    sub_key = str(sub_id)
                    cached = self._subgame_cache.get(sub_key)
                    if cached is not None and cached[0] > now:
                        if cached[1]:
                            sub_copy["eventGroups"] = cached[1]
                    elif self._subgame_fetches_this_cycle < _MAX_SUBGAME_FETCHES_PER_CYCLE:
                        self._subgame_fetches_this_cycle += 1
                        sub_detail = self._fetch_match_detail(sub_key, count_events=80)
                        groups = (
                            list(sub_detail.get("eventGroups", []))
                            if isinstance(sub_detail, Mapping)
                            and isinstance(sub_detail.get("eventGroups"), list)
                            else None
                        )
                        self._subgame_cache[sub_key] = (
                            now + _SUBGAME_CACHE_TTL_SEC,
                            groups,
                        )
                        if groups:
                            sub_copy["eventGroups"] = groups
            enriched_subgames.append(sub_copy)
        if enriched_subgames:
            match["subGames"] = enriched_subgames

    def _fetch_match_statistics(
        self, statistic_info: Any
    ) -> dict[str, Any] | None:
        if not isinstance(statistic_info, Mapping):
            return None
        game_id = statistic_info.get("gameId")
        if not isinstance(game_id, str) or not re.fullmatch(
            r"[a-fA-F0-9]{24}", game_id
        ):
            return None

        now = time.monotonic()
        cached = self._statistics_cache.get(game_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        if self._statistics_fetches_this_cycle >= MAX_STATISTICS_FETCHES_PER_CYCLE:
            return None

        self._statistics_fetches_this_cycle += 1
        try:
            response = self._statistics_session.get(
                STATISTICS_PAGE_URL.format(game_id=game_id),
                timeout=15,
            )
            response.raise_for_status()
            statistics = parse_match_statistics_html(response.text)
            if isinstance(statistics, dict):
                statistics["source"] = "EventsStat"
        except (requests.RequestException, ValueError):
            logger.warning(
                "Statistiques pré-match indisponibles pour %s",
                game_id,
                exc_info=True,
            )
            self._statistics_cache[game_id] = (
                now + STATISTICS_FAILURE_CACHE_TTL_SEC,
                None,
            )
            return None

        if not statistics:
            logger.info("Aucune statistique exploitable trouvée pour %s", game_id)
            self._statistics_cache[game_id] = (
                now + STATISTICS_FAILURE_CACHE_TTL_SEC,
                None,
            )
            return None

        self._statistics_cache[game_id] = (
            now + STATISTICS_CACHE_TTL_SEC,
            statistics,
        )
        return statistics

    def _attach_external_context(
        self, normalized: dict[str, Any]
    ) -> dict[str, Any]:
        if self._context_provider is not None:
            build_context = self._context_provider.build_context
        elif self._context_enricher is not None:
            build_context = self._context_enricher.build_context_for_match
        else:
            return normalized
        context: dict[str, Any] = {}
        try:
            built_context = build_context(normalized)
            if isinstance(built_context, dict):
                context = built_context
        except Exception:
            logger.debug(
                "Contexte externe indisponible pour %s",
                normalized.get("game_id", normalized.get("id")),
                exc_info=True,
            )
        if (
            self._expected_sport_id == "1"
            and self._context_enricher is not None
            and os.getenv("API_FOOTBALL_KEY", "").strip()
        ):
            try:
                api_context = self._context_enricher.build_football_api_context(
                    normalized
                )
                if isinstance(api_context, dict):
                    context["api_football"] = api_context
            except Exception:
                logger.debug(
                    "Contexte API-Football indisponible pour %s",
                    normalized.get("game_id", normalized.get("id")),
                    exc_info=True,
                )
        if context:
            normalized["external_context"] = context
        return normalized

    def _poll_pending_card_var_results(self) -> int:
        get_pending = getattr(
            self._processor, "get_pending_card_var_matches", None
        )
        process_finished = getattr(
            self._processor, "process_finished_game_event", None
        )
        if (
            not callable(get_pending)
            or not callable(process_finished)
            or self._context_enricher is None
            or not os.getenv("API_FOOTBALL_KEY", "").strip()
        ):
            return 0

        pending_matches = get_pending(limit=100)
        if not isinstance(pending_matches, list):
            return 0

        now = time.monotonic()
        checked = 0
        for pending in pending_matches:
            if not isinstance(pending, Mapping):
                continue
            game_id = str(pending.get("game_id") or "")
            team1 = str(pending.get("team1") or "").strip()
            team2 = str(pending.get("team2") or "").strip()
            score1 = pending.get("score1")
            score2 = pending.get("score2")
            if (
                not game_id
                or not team1
                or not team2
                or self._card_var_last_checked.get(game_id, 0)
                > now - PENDING_RESULT_CHECK_INTERVAL_SEC
                or isinstance(score1, bool)
                or not isinstance(score1, int)
                or isinstance(score2, bool)
                or not isinstance(score2, int)
            ):
                continue
            self._card_var_last_checked[game_id] = now
            match = {
                "game_id": game_id,
                "team1": team1,
                "team2": team2,
                "score1": score1,
                "score2": score2,
                "start_ts": pending.get("start_ts"),
                "status": "FINISHED",
                "is_finished": True,
            }
            try:
                api_context = self._context_enricher.build_football_api_context(
                    match
                )
            except Exception:
                logger.debug(
                    "Rattrapage des cartons/VAR indisponible pour %s",
                    game_id,
                    exc_info=True,
                )
                continue
            statistics_verified = (
                api_context.get("fixture_statistics_verified")
                if isinstance(api_context, Mapping)
                else None
            )
            has_verified_statistics = isinstance(
                statistics_verified, Mapping
            ) and any(
                statistics_verified.get(metric) is True
                for metric in ("corners", "fouls")
            )
            if (
                not isinstance(api_context, Mapping)
                or (
                    api_context.get("events_verified") is not True
                    and not has_verified_statistics
                )
            ):
                continue
            match.update(
                {
                    "id": game_id,
                    "gameId": game_id,
                    "sport_id": pending.get("sport_id") or 1,
                    "_sport_id": pending.get("sport_id") or 1,
                    "sport_name": pending.get("sport_name") or "Football",
                    "opponent1": {"fullName": team1},
                    "opponent2": {"fullName": team2},
                    "scores": {
                        "scoreOpp1": score1,
                        "scoreOpp2": score2,
                        "timer": {"timeRun": False},
                    },
                    "external_context": {"api_football": dict(api_context)},
                }
            )
            try:
                process_finished(match)
                checked += 1
            except (TypeError, ValueError):
                logger.warning(
                    "Rattrapage des cartons/VAR invalide pour %s",
                    game_id,
                    exc_info=True,
                )
        return checked

    def _poll_livescore_pending_results(
        self, pending_matches: list[dict[str, Any]]
    ) -> int:
        process_finished = getattr(
            self._processor, "process_finished_game_event", None
        )
        if not callable(process_finished):
            return 0

        now = time.time()
        now_monotonic = time.monotonic()
        dates: set[str] = set()
        earliest_ts = now - LIVESCORE_PENDING_LOOKBACK_SEC
        for pending_match in pending_matches:
            if not isinstance(pending_match, Mapping):
                continue
            start_ts = pending_match.get("start_ts")
            if (
                isinstance(start_ts, (int, float))
                and not isinstance(start_ts, bool)
                and earliest_ts <= float(start_ts) <= now
            ):
                dates.add(
                    datetime.fromtimestamp(
                        float(start_ts), tz=timezone.utc
                    ).strftime("%Y-%m-%d")
                )

        selected_dates = []
        for date in sorted(dates, reverse=True):
            if (
                now_monotonic
                - self._livescore_date_last_checked.get(date, 0)
                >= LIVESCORE_PENDING_CHECK_INTERVAL_SEC
            ):
                selected_dates.append(date)
            if len(selected_dates) >= MAX_LIVESCORE_PENDING_DATES_PER_CYCLE:
                break

        if not selected_dates:
            return 0

        if self._espn_results_client is None:
            try:
                from espn_collector import ESPNCollector

                self._espn_results_client = ESPNCollector(
                    processor=self._processor,
                    poll_interval_sec=30.0,
                )
            except ImportError:
                return 0

        processed = 0
        try:
            from espn_collector import (
                ESPN_FOOTBALL_LEAGUES,
                SPORT_FOOTBALL_ID,
                _normalize_espn_event,
            )
        except ImportError:
            return 0
        for date in selected_dates:
            self._livescore_date_last_checked[date] = now_monotonic
            for league_slug, league_name in ESPN_FOOTBALL_LEAGUES:
                url = (
                    "http://site.api.espn.com/apis/site/v2/sports/soccer/"
                    f"{league_slug}/scoreboard"
                )
                events = self._espn_results_client._fetch_url(url, date)
                for event in events:
                    normalized = _normalize_espn_event(
                        event,
                        SPORT_FOOTBALL_ID,
                        "Football",
                        league_name,
                    )
                    if normalized is None:
                        continue
                    try:
                        if process_finished(normalized):
                            processed += 1
                    except (TypeError, ValueError):
                        logger.warning(
                            "Résultat ESPN historique invalide pour %s",
                            normalized.get("game_id"),
                            exc_info=True,
                        )
        return processed

    def _poll_unlisted_pending_results(
        self, active_game_ids: set[str]
    ) -> int:
        get_pending = getattr(self._processor, "get_unsettled_matches", None)
        process_finished = getattr(
            self._processor, "process_finished_game_event", None
        )
        record_live = getattr(self._processor, "record_live_game_event", None)
        if not callable(get_pending) or not callable(process_finished):
            return 0

        pending_matches = get_pending(limit=500)
        if not isinstance(pending_matches, list) or not pending_matches:
            return 0

        now = time.monotonic()
        now_ts = time.time()
        eligible_live = [
            match
            for match in pending_matches
            if isinstance(match, Mapping)
            and str(match.get("game_id") or "") not in active_game_ids
            and isinstance(match.get("start_ts"), (int, float))
            and not isinstance(match.get("start_ts"), bool)
            and now_ts - LIVE_SCORE_LOOKBACK_SEC
            <= float(match["start_ts"])
            <= now_ts + 2 * 60
            and now
            - self._live_score_last_checked.get(
                str(match.get("game_id") or ""), 0
            )
            >= LIVE_SCORE_CHECK_INTERVAL_SEC
        ]
        processed = 0
        selected_live = eligible_live[:MAX_LIVE_SCORE_CHECKS_PER_CYCLE]
        for pending_match in selected_live:
            game_id = str(pending_match.get("game_id") or "")
            if not game_id:
                continue
            self._live_score_last_checked[game_id] = time.monotonic()

        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {
                executor.submit(
                    self._fetch_match_detail,
                    str(pending_match["game_id"]),
                    pending_match.get("eventsCount"),
                ): pending_match
                for pending_match in selected_live
                if pending_match.get("game_id")
            }
            for future in as_completed(futures):
                pending_match = futures[future]
                game_id = str(pending_match["game_id"])
                detail = future.result()
                if detail is None:
                    continue

                match = dict(pending_match)
                match["id"] = game_id
                if pending_match.get("team1"):
                    match.setdefault(
                        "opponent1", {"fullName": pending_match["team1"]}
                    )
                if pending_match.get("team2"):
                    match.setdefault(
                        "opponent2", {"fullName": pending_match["team2"]}
                    )
                match.update(detail)
                match.setdefault("id", game_id)
                normalized = self._normalize_match(match)
                if normalized.get("status") == "FINISHED":
                    normalized = self._attach_external_context(normalized)
                    if process_finished(normalized):
                        processed += 1
                elif (
                    normalized.get("status") == "LIVE"
                    and normalized.get("status_estimated") is not True
                    and callable(record_live)
                ):
                    record_live(normalized)

        selected_ids = {
            str(match.get("game_id") or "")
            for match in selected_live
        }
        eligible_results = [
            match
            for match in pending_matches
            if isinstance(match, Mapping)
            and str(match.get("game_id") or "") not in active_game_ids
            and str(match.get("game_id") or "") not in selected_ids
            and now
            - self._pending_result_last_checked.get(
                str(match.get("game_id") or ""), 0
            )
            >= PENDING_RESULT_CHECK_INTERVAL_SEC
        ][:MAX_PENDING_RESULT_CHECKS_PER_CYCLE]
        for pending_match in eligible_results:
            game_id = str(pending_match.get("game_id") or "")
            if not game_id:
                continue
            self._pending_result_last_checked[game_id] = time.monotonic()
            detail = self._fetch_match_detail(
                game_id,
                pending_match.get("eventsCount"),
            )
            if detail is None:
                continue
            match = dict(pending_match)
            match["id"] = game_id
            if pending_match.get("team1"):
                match.setdefault(
                    "opponent1", {"fullName": pending_match["team1"]}
                )
            if pending_match.get("team2"):
                match.setdefault(
                    "opponent2", {"fullName": pending_match["team2"]}
                )
            match.update(detail)
            match.setdefault("id", game_id)
            normalized = self._normalize_match(match)
            if normalized.get("status") == "FINISHED":
                normalized = self._attach_external_context(normalized)
                if process_finished(normalized):
                    processed += 1
        if not self._football_features_enabled:
            return processed
        processed += self._poll_livescore_pending_results(pending_matches)
        return processed

    def poll_once(self) -> int:
        self._statistics_fetches_this_cycle = 0
        self._subgame_fetches_this_cycle = 0
        try:
            response = self._request_with_retry(self._feed_url, timeout=15)
            response.raise_for_status()
            payload = response.json()
        except (
            requests.RequestException,
            curl_requests.RequestsError if curl_requests is not None else requests.RequestException,
            ValueError,
        ) as exc:
            logger.warning("Flux 1xBet indisponible : %s", exc)
            processed = self._poll_unlisted_pending_results(set())
            if self._football_features_enabled:
                processed += self._poll_pending_card_var_results()
            return processed

        # Compteurs de diagnostic pour comprendre le filtrage
        total_raw = len(payload) if isinstance(payload, list) else 1
        rejetés_sport = 0
        rejetés_equipes = 0
        rejetés_detail = 0
        rejetés_qualité = 0
        rejetés_score = 0

        processed = 0
        active_game_ids: set[str] = set()
        matches_to_process: list[
            tuple[tuple[int, int, int], dict[str, Any]]
        ] = []
        for match in iter_matches(payload):
            if not self._is_target_match(match):
                rejetés_sport += 1
                continue
            if not self._has_named_teams(match):
                rejetés_equipes += 1
                continue
            game_id = str(match.get("id") or "")
            if not game_id:
                continue
            active_game_ids.add(game_id)
            detail = self._fetch_match_detail(
                game_id,
                match.get("eventsCount"),
            )
            if detail is not None:
                combined = dict(match)
                combined.update(detail)
                combined.setdefault(
                    "id", int(game_id) if game_id.isdigit() else game_id
                )
            else:
                combined = dict(match)
            source_sport = combined.get("sport")
            source_sport_id = (
                str(source_sport.get("id", ""))
                if isinstance(source_sport, Mapping)
                else ""
            )
            needs_multisport_game_info = source_sport_id in ("3", "4", "5")
            if (
                (
                    self._expected_sport_id in ("3", "4", "5")
                    or (
                        self._expected_sport_id is None
                        and needs_multisport_game_info
                    )
                )
                and self._needs_game_info(combined)
            ):
                game_info = self._fetch_game_info(game_id)
                if game_info is not None:
                    combined = self._merge_game_info(combined, game_info)
            normalized = self._normalize_match(combined)
            if normalized.get("status") != "FINISHED":
                self._attach_first_half_subgames(normalized, detail)
            if normalized.get("status") == "FINISHED" and not self._has_final_score(
                normalized
            ):
                logger.warning(
                    "Match terminé %s sans score final confirmé; règlement ignoré",
                    game_id,
                )
                rejetés_score += 1
                continue

            quality = (0, 0, 0)
            if normalized.get("status") != "FINISHED":
                # Le flux games1x2 inclut déjà eventGroups avec les cotes
                # On les utilise directement si le détail live est absent
                quality_source = detail if detail is not None else match
                match_sport_id = str(
                    normalized.get("_sport_id")
                    or normalized.get("sport_id")
                    or ""
                )
                quality = self._xbet_market_quality(quality_source)
                if not self._has_sufficient_xbet_data(quality, match_sport_id):
                    # Dernier recours : vérifier centralBlockEventGroups
                    central = match.get("centralBlockEventGroups")
                    if isinstance(central, list) and central:
                        fake_detail = {"eventGroups": central}
                        quality = self._xbet_market_quality(fake_detail)
                if not self._has_sufficient_xbet_data(quality, match_sport_id):
                    logger.info(
                        "Match %s ignoré : données 1xBet insuffisantes "
                        "(%d groupe(s), %d cote(s), %d/3 issues 1X2)",
                        game_id,
                        *quality,
                    )
                    rejetés_qualité += 1
                    record_live = getattr(
                        self._processor, "record_live_game_event", None
                    )
                    if (
                        normalized.get("status") == "LIVE"
                        and normalized.get("status_estimated") is not True
                        and callable(record_live)
                    ):
                        record_live(normalized)
                    continue
                normalized["xbet_data_quality"] = {
                    "market_groups": quality[0],
                    "market_quotes": quality[1],
                    "one_x_two_outcomes": quality[2],
                }
            matches_to_process.append((quality, normalized))

        # Log de diagnostic : résumé du filtrage
        logger.info(
            "Flux: %d matchs bruts | rejetés sport=%d equipes=%d detail=%d qualite=%d score=%d | retenus=%d",
            total_raw, rejetés_sport, rejetés_equipes, rejetés_detail, rejetés_qualité, rejetés_score, len(matches_to_process)
        )

        matches_to_process.sort(key=lambda item: item[0], reverse=True)
        for _, normalized in matches_to_process:
            if self._football_features_enabled:
                statistics = self._fetch_match_statistics(
                    normalized.get("statisticInfo")
                )
                if statistics is not None:
                    normalized["match_statistics"] = statistics
            normalized = self._attach_external_context(normalized)
            if self._processor.process_game_event(normalized):
                processed += 1
        processed += self._poll_unlisted_pending_results(active_game_ids)
        if self._football_features_enabled:
            processed += self._poll_pending_card_var_results()
        return processed

    async def run(self) -> None:
        sport_label = {
            "1": "football",
            "3": "basketball",
            "4": "tennis",
            "5": "tennis",
        }.get(self._expected_sport_id, "multi-sports")
        if self._expected_sport_id is None:
            scope = "sports autorisés par ALLOWED_SPORT_IDS"
        elif self._football_features_enabled and self._league_ids is None:
            scope = "toutes les compétitions de football du flux"
        elif self._football_features_enabled:
            scope = "ligues suivies: " + ", ".join(
                FOOTBALL_CHAMPIONSHIPS.get(league_id, league_id)
                for league_id in sorted(self._league_ids or ())
            )
        else:
            scope = "filtrage par sport actif"
        logger.info("Collecteur 1xBet %s actif; %s", sport_label, scope)
        while True:
            try:
                count = await asyncio.to_thread(self.poll_once)
                logger.info(
                    "Cycle 1xBet %s terminé : %d pronostic(s) envoyé(s)",
                    sport_label,
                    count,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Erreur dans le collecteur 1xBet %s : %s", sport_label, exc)
            await asyncio.sleep(self._poll_interval_sec)
