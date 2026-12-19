"""Registre unique de toutes les URLs, endpoints, headers et paramètres d'API.

Ce fichier centralise toute la configuration réseau du projet afin d'éviter de
chercher les endpoints dispersés dans les modules historiques. Toutes les valeurs
sont alimentées depuis `src.config` (qui lit `.env`).
"""

from __future__ import annotations

from typing import Any

from src.config import (
    FEED_API_URL,
    GAME_EVENTS_PATH,
    FEED_CF_VIEW,
    FEED_COUNT_EVENTS,
    FEED_FCOUNTRY,
    FEED_GR,
    FEED_GR_MODE,
    FEED_LNG,
    FEED_MARKET_TYPE,
    FEED_REF,
)


# =====================================================================
# 1xBet / feed football
# =====================================================================
class OneXBetEndpoints:
    BASE_FEED_URL: str = FEED_API_URL
    GAME_EVENTS_PATH: str = GAME_EVENTS_PATH
    STATISTICS_PAGE_URL: str = (
        "https://eventsstat.com/fr/statisticpopup/game/football/{game_id}/main"
    )
    DEFAULT_HEADERS: dict[str, str] = {
        "Accept": "application/json",
        "Accept-Language": "fr-FR,fr;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/158.0.0.0 Safari/537.36"
        ),
        "x-app-n": "__BETTING_APP__",
        "x-svc-source": "__BETTING_APP__",
    }
    GAME_EVENTS_PARAMS: dict[str, str] = {
        "cfView": FEED_CF_VIEW,
        "countEvents": FEED_COUNT_EVENTS,
        "fcountry": FEED_FCOUNTRY,
        "gr": FEED_GR,
        "grMode": FEED_GR_MODE,
        "lng": FEED_LNG,
        "marketType": FEED_MARKET_TYPE,
        "ref": FEED_REF,
    }
    SIMULATION_MARKERS_PATTERN: str = (
        r"\b(?:virtual|simulation|simulated|simulator|cyber|esoccer|e[\s-]?soccer|"
        r"efootball|e[\s-]?football)\b|\b(?:fifa|ea\s*fc)\s*20(?:24|25|26)\b"
    )


# =====================================================================
# LiveScore (résultats publics)
# =====================================================================
class LiveScoreEndpoints:
    DATE_URL: str = (
        "https://prod-cdn-mev-api.lsmedia1.com/api/v2/date/soccer/{date}/0"
    )
    HEADERS: dict[str, str] = {
        "Accept": "application/json",
        "Origin": "https://www.livescore.com",
        "Referer": "https://www.livescore.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    FINISHED_STATUSES: frozenset[str] = frozenset(
        {"AET", "AP", "FINAL", "FINISHED", "FT", "FT AET", "FT PEN", "PEN"}
    )
    PRE_MATCH_STATUSES: frozenset[str] = frozenset(
        {"NS", "NOT STARTED", "PRE-MATCH", "SCHEDULED", "TBD"}
    )


# =====================================================================
# ESPN (classements, calendrier, blessures)
# =====================================================================
class EspnEndpoints:
    STANDINGS_URL: str = (
        "https://site.api.espn.com/apis/v2/sports/soccer/{slug}/standings"
    )
    TEAM_SCHEDULE_URL: str = (
        "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{team_id}/schedule"
    )
    TEAM_INJURIES_URL: str = (
        "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{team_id}/injuries"
    )
    HEADERS: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "Terminat-AI/1.0",
    }


# =====================================================================
# Open-Meteo (météo)
# =====================================================================
class OpenMeteoEndpoints:
    GEOCODING_URL: str = (
        "https://geocoding-api.open-meteo.com/v1/search"
        "?name={city}&count=1&language=fr&format=json"
    )
    FORECAST_URL: str = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude={latitude}&longitude={longitude}"
        "&hourly=temperature_2m,precipitation_probability,weather_code,wind_speed_10m"
        "&forecast_days=16&timezone={timezone}"
    )


# =====================================================================
# Telegram
# =====================================================================
class TelegramEndpoints:
    BASE_URL: str = "https://api.telegram.org"
    SEND_MESSAGE: str = "{base}/bot{token}/sendMessage"
    GET_UPDATES: str = "{base}/bot{token}/getUpdates"
    SET_COMMANDS: str = "{base}/bot{token}/setMyCommands"


# =====================================================================
# APIs et CDN pour les logos d'équipes (1xBet, ESPN, TheSportsDB)
# =====================================================================
class TeamLogoEndpoints:
    XBET_CDN_PNG: str = (
        "https://v3.traincdn.com/resized/size100/sfiles/logo_teams/{logo_id}.png"
    )
    XBET_CDN_WEBP: str = (
        "https://v3.traincdn.com/resized/size100/sfiles/logo_teams/{logo_id}.webp"
    )
    ESPN_SEARCH_URL: str = (
        "https://site.web.api.espn.com/apis/common/v3/search"
    )
    THESPORTSDB_SEARCH_URL: str = (
        "https://www.thesportsdb.com/api/v1/json/{api_key}/searchteams.php"
    )
    ALLOWED_IMAGE_HOSTS: frozenset[str] = frozenset(
        {
            "v3.traincdn.com",
            "a.espncdn.com",
            "www.thesportsdb.com",
            "r2.thesportsdb.com",
            "media.api-sports.io",
            "crests.football-data.org",
            "upload.wikimedia.org",
        }
    )
    HEADERS: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "ORYX-Sport-Bot/1.0",
    }


# =====================================================================
# Registre agrégé (accès pratique)
# =====================================================================
ALL_ENDPOINTS: dict[str, dict[str, Any]] = {
    "one_x_bet": OneXBetEndpoints.__dict__,
    "livescore": LiveScoreEndpoints.__dict__,
    "espn": EspnEndpoints.__dict__,
    "open_meteo": OpenMeteoEndpoints.__dict__,
    "telegram": TelegramEndpoints.__dict__,
    "team_logos": TeamLogoEndpoints.__dict__,
}


def get_endpoint(service: str, key: str, default: Any = None) -> Any:
    """Récupère une valeur d'endpoint par service et clé."""
    return ALL_ENDPOINTS.get(service, {}).get(key, default)
