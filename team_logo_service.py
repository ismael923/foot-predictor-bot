"""Service multi-sources de résolution, cache et proxy sécurisé pour les logos d'équipes."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import requests

from src.api_endpoints import TeamLogoEndpoints
from src.config import DATA_DIR, HISTORY_DB_PATH
from team_logo_registry import (
    get_cached_team_logo_entry,
    normalize_logo_cache_key,
    normalize_logo_id,
    save_team_logo_url,
)

logger = logging.getLogger(__name__)

_MEMORY_CACHE_TTL_SEC = 3600.0
_SQLITE_HIT_TTL_SEC = 14 * 24 * 3600.0
_SQLITE_MISS_TTL_SEC = 300.0
_DISK_CACHE_TTL_SEC = 7 * 24 * 3600.0
_MAX_IMAGE_BYTES = 1_048_576
_MAX_MEMORY_IMAGES = 256
_SPORTSDB_MIN_INTERVAL_SEC = 0.25

_CACHE_LOCK = threading.Lock()
_SPORTSDB_LOCK = threading.Lock()
_LAST_SPORTSDB_CALL_AT = 0.0
_URL_MEMORY_CACHE: dict[str, tuple[float, str | None, str]] = {}
_IMAGE_MEMORY_CACHE: OrderedDict[str, tuple[float, bytes, str, str]] = OrderedDict()

_LOGO_CACHE_DIR = Path(DATA_DIR) / "logo_cache"
_STOP_WORDS = {
    "ac",
    "afc",
    "as",
    "bk",
    "cd",
    "cf",
    "club",
    "de",
    "del",
    "fc",
    "fk",
    "hc",
    "hk",
    "if",
    "nk",
    "rc",
    "sc",
    "sk",
    "sv",
    "team",
    "ud",
    "ue",
    "united",
    "us",
}
_EXT_BY_CONTENT_TYPE = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "image/gif": "gif",
}
_CONTENT_TYPE_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".gif": "image/gif",
}


def _normalize_sport(sport: Any) -> str:
    raw = str(sport or "").strip().casefold()
    if "hockey" in raw or "glace" in raw or raw == "2":
        return "hockey"
    if "basket" in raw or raw in {"3", "4"}:
        return "basketball"
    if "tennis" in raw or raw == "5":
        return "tennis"
    return "football"


def _normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    stripped = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(re.findall(r"[a-z0-9]+", stripped))


def _core_tokens(value: Any) -> str:
    tokens = [tok for tok in _normalize_name(value).split() if tok not in _STOP_WORDS]
    return " ".join(tokens) or _normalize_name(value)


def _name_similarity(query: str, candidate: str) -> float:
    q_norm = _normalize_name(query)
    c_norm = _normalize_name(candidate)
    if not q_norm or not c_norm:
        return 0.0
    if q_norm == c_norm:
        return 1.0
    q_core = _core_tokens(query)
    c_core = _core_tokens(candidate)
    if q_core and c_core and q_core == c_core:
        return 0.96
    if len(q_core) >= 4 and (q_core in c_core or c_core in q_core):
        return 0.86
    return max(
        SequenceMatcher(None, q_norm, c_norm).ratio(),
        SequenceMatcher(None, q_core, c_core).ratio(),
    )


def build_xbet_logo_url(
    logo_id: Any, *, size: int = 100, ext: str = "png"
) -> str | None:
    """Construit l'URL CDN 1xBet pour un identifiant de logo validé."""
    normalized_id = normalize_logo_id(logo_id)
    if normalized_id is None:
        return None
    extension = "webp" if ext.lower() == "webp" else "png"
    template = (
        TeamLogoEndpoints.XBET_CDN_WEBP
        if extension == "webp"
        else TeamLogoEndpoints.XBET_CDN_PNG
    )
    url = template.format(logo_id=quote(normalized_id, safe=""))
    if size != 100:
        url = url.replace("/resized/size100/", f"/resized/size{int(size)}/")
    return url


def is_allowed_logo_url(url: Any) -> bool:
    """Vérifie qu'une URL de logo provient uniquement d'un hôte approuvé (anti-SSRF)."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in TeamLogoEndpoints.ALLOWED_IMAGE_HOSTS


def build_team_logo_api_path(
    team_name: str,
    *,
    sport: str = "football",
    logo_id: str | None = None,
    logo_url: str | None = None,
) -> str:
    """Construit l'URL locale /api/team-logo/image consommée par le dashboard."""
    params: dict[str, str] = {
        "name": str(team_name or "Équipe").strip() or "Équipe",
        "sport": _normalize_sport(sport),
    }
    normalized_id = normalize_logo_id(logo_id)
    if normalized_id:
        params["logo_id"] = normalized_id
    if is_allowed_logo_url(logo_url):
        params["url"] = str(logo_url).strip()
    return f"/api/team-logo/image?{urlencode(params)}"


def _parse_sqlite_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _espn_sport_matches(item: Mapping[str, Any], sport_slug: str) -> bool:
    sport_text = " ".join(
        str(item.get(key) or "") for key in ("sport", "league", "uid")
    ).casefold()
    if sport_slug == "hockey":
        return "hockey" in sport_text or "nhl" in sport_text or "s:70" in sport_text
    if sport_slug == "basketball":
        return "basketball" in sport_text or "nba" in sport_text or "s:40" in sport_text
    if sport_slug == "tennis":
        return "tennis" in sport_text or "atp" in sport_text or "wta" in sport_text
    return (
        "soccer" in sport_text
        or "football" in sport_text
        or "s:600" in sport_text
        or not sport_text.strip()
    )


def _espn_logo_from_item(item: Mapping[str, Any], sport_slug: str) -> str | None:
    """Extrait ou reconstruit l'URL officielle a.espncdn.com depuis un résultat ESPN search."""
    # 1. Champs directs éventuels (logo, logos[], images[])
    direct = item.get("logo")
    if is_allowed_logo_url(direct):
        return str(direct).strip()
    for list_key in ("logos", "images"):
        arr = item.get(list_key)
        if isinstance(arr, list):
            for entry in arr:
                if isinstance(entry, Mapping):
                    href = entry.get("href") or entry.get("url")
                    if is_allowed_logo_url(href):
                        return str(href).strip()
    # 2. Reconstruction officielle depuis id / league / abbreviation (schéma ESPN v3 courant)
    team_id = str(item.get("id") or "").strip()
    league = str(item.get("league") or item.get("defaultLeagueSlug") or "").strip().casefold()
    sport = str(item.get("sport") or "").strip().casefold()
    abbr = str(item.get("abbreviation") or "").strip().lower()
    if sport == "soccer" or sport_slug == "football":
        if team_id.isdigit():
            return f"https://a.espncdn.com/i/teamlogos/soccer/500/{team_id}.png"
    if sport == "basketball" or sport_slug == "basketball":
        if "nba" in league and abbr.isalpha():
            return f"https://a.espncdn.com/i/teamlogos/nba/500/{abbr}.png"
        if "wnba" in league and abbr.isalpha():
            return f"https://a.espncdn.com/i/teamlogos/wnba/500/{abbr}.png"
        if team_id.isdigit():
            if "nba" in league:
                return f"https://a.espncdn.com/i/teamlogos/nba/500/{team_id}.png"
            return f"https://a.espncdn.com/i/teamlogos/ncaa/500/{team_id}.png"
    if sport == "hockey" or sport_slug == "hockey":
        if "nhl" in league and abbr.isalpha():
            return f"https://a.espncdn.com/i/teamlogos/nhl/500/{abbr}.png"
        if team_id.isdigit():
            return f"https://a.espncdn.com/i/teamlogos/nhl/500/{team_id}.png"
    return None


def _fetch_logo_from_espn(
    team_name: str, sport_slug: str, timeout: float = 4.0
) -> str | None:
    """Interroge l'API de recherche publique ESPN pour trouver un logo d'équipe."""
    try:
        response = requests.get(
            TeamLogoEndpoints.ESPN_SEARCH_URL,
            params={"query": team_name, "type": "team", "limit": 6},
            headers=TeamLogoEndpoints.HEADERS,
            timeout=timeout,
        )
        if response.status_code != 200:
            return None
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None

    items = payload.get("items") if isinstance(payload, Mapping) else None
    if not isinstance(items, list):
        return None

    best_score = 0.0
    best_url: str | None = None
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if not _espn_sport_matches(item, sport_slug):
            continue
        candidate_url = _espn_logo_from_item(item, sport_slug)
        if not is_allowed_logo_url(candidate_url):
            continue
        score = max(
            _name_similarity(team_name, str(item.get("displayName") or "")),
            _name_similarity(team_name, str(item.get("name") or "")),
            _name_similarity(team_name, str(item.get("shortDisplayName") or "")),
        )
        if score >= 0.62 and score > best_score:
            best_score = score
            best_url = str(candidate_url).strip()
    return best_url


def _sportsdb_sport_matches(team: Mapping[str, Any], sport_slug: str) -> bool:
    sport_raw = str(team.get("strSport") or "").strip().casefold()
    if sport_slug == "hockey":
        return "hockey" in sport_raw
    if sport_slug == "basketball":
        return "basket" in sport_raw
    if sport_slug == "tennis":
        return "tennis" in sport_raw
    return "soccer" in sport_raw or "football" in sport_raw or not sport_raw


def _fetch_logo_from_thesportsdb(
    team_name: str, sport_slug: str, timeout: float = 4.0
) -> str | None:
    """Interroge TheSportsDB (clé gratuite '123' par défaut) en secours."""
    global _LAST_SPORTSDB_CALL_AT
    api_key = os.getenv("THESPORTSDB_API_KEY", "").strip() or "123"
    url = TeamLogoEndpoints.THESPORTSDB_SEARCH_URL.format(api_key=quote(api_key, safe=""))

    with _SPORTSDB_LOCK:
        elapsed = time.monotonic() - _LAST_SPORTSDB_CALL_AT
        if elapsed < _SPORTSDB_MIN_INTERVAL_SEC:
            time.sleep(_SPORTSDB_MIN_INTERVAL_SEC - elapsed)
        _LAST_SPORTSDB_CALL_AT = time.monotonic()

    try:
        response = requests.get(
            url,
            params={"t": team_name},
            headers=TeamLogoEndpoints.HEADERS,
            timeout=timeout,
        )
        if response.status_code != 200:
            return None
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None

    teams = payload.get("teams") if isinstance(payload, Mapping) else None
    if not isinstance(teams, list):
        return None

    best_score = 0.0
    best_url: str | None = None
    for team in teams:
        if not isinstance(team, Mapping):
            continue
        if not _sportsdb_sport_matches(team, sport_slug):
            continue
        candidate_url = team.get("strBadge") or team.get("strLogo")
        if not is_allowed_logo_url(candidate_url):
            continue
        score = max(
            _name_similarity(team_name, str(team.get("strTeam") or "")),
            _name_similarity(team_name, str(team.get("strTeamAlternate") or "")),
            _name_similarity(team_name, str(team.get("strTeamShort") or "")),
        )
        if score >= 0.62 and score > best_score:
            best_score = score
            best_url = str(candidate_url).strip()
    return best_url


_FR_TO_EN_TEAM_ALIASES: dict[str, str] = {
    # NBA (noms français 1xBet -> noms officiels ESPN/NBA)
    "magic d orlando": "Orlando Magic",
    "cavaliers de cleveland": "Cleveland Cavaliers",
    "kings de sacramento": "Sacramento Kings",
    "nuggets de denver": "Denver Nuggets",
    "warriors de golden state": "Golden State Warriors",
    "lakers de los angeles": "Los Angeles Lakers",
    "clippers de los angeles": "LA Clippers",
    "celtics de boston": "Boston Celtics",
    "bulls de chicago": "Chicago Bulls",
    "heat de miami": "Miami Heat",
    "nets de brooklyn": "Brooklyn Nets",
    "knicks de new york": "New York Knicks",
    "raptors de toronto": "Toronto Raptors",
    "pistons de detroit": "Detroit Pistons",
    "pacers de l indiana": "Indiana Pacers",
    "pacers d indiana": "Indiana Pacers",
    "bucks de milwaukee": "Milwaukee Bucks",
    "hawks d atlanta": "Atlanta Hawks",
    "hornets de charlotte": "Charlotte Hornets",
    "wizards de washington": "Washington Wizards",
    "76ers de philadelphie": "Philadelphia 76ers",
    "sixers de philadelphie": "Philadelphia 76ers",
    "rockets de houston": "Houston Rockets",
    "mavericks de dallas": "Dallas Mavericks",
    "spurs de san antonio": "San Antonio Spurs",
    "grizzlies de memphis": "Memphis Grizzlies",
    "pelicans de la nouvelle orleans": "New Orleans Pelicans",
    "suns de phoenix": "Phoenix Suns",
    "jazz de l utah": "Utah Jazz",
    "timberwolves du minnesota": "Minnesota Timberwolves",
    "trail blazers de portland": "Portland Trail Blazers",
    "thunder d oklahoma city": "Oklahoma City Thunder",
    # Football (noms français -> noms officiels)
    "barcelone": "Barcelona",
    "fc barcelone": "Barcelona",
    "gerone": "Girona",
    "seville": "Sevilla",
    "fc seville": "Sevilla",
    "valence": "Valencia",
    "betis seville": "Real Betis",
    "real betis balompie": "Real Betis",
    "deportivo de a coruna": "Deportivo La Coruna",
    "deportivo alaves": "Alaves",
    "athletic bilbao": "Athletic Club",
    "bayern munich": "Bayern Munich",
    "etoile rouge": "Crvena Zvezda",
    "etoile rouge de belgrade": "Crvena Zvezda",
    "inter milan": "Inter",
    "naples": "Napoli",
    "milan ac": "AC Milan",
    "rome": "AS Roma",
    "as rome": "AS Roma",
    "florentine": "Fiorentina",
    "turin": "Torino",
    "genes": "Genoa",
    "bologne": "Bologna",
    "bruges": "Club Brugge",
    "gand": "Gent",
    "anvers": "Royal Antwerp",
    "psg": "Paris Saint-Germain",
    "om": "Marseille",
    "ol": "Lyon",
    # Hockey sur glace (NHL noms français 1xBet -> noms officiels ESPN/NHL)
    "canadiens de montreal": "Montreal Canadiens",
    "bruins de boston": "Boston Bruins",
    "maple leafs de toronto": "Toronto Maple Leafs",
    "senateurs d ottawa": "Ottawa Senators",
    "sabres de buffalo": "Buffalo Sabres",
    "red wings de detroit": "Detroit Red Wings",
    "panthers de la floride": "Florida Panthers",
    "lightning de tampa bay": "Tampa Bay Lightning",
    "rangers de new york": "New York Rangers",
    "islanders de new york": "New York Islanders",
    "devils du new jersey": "New Jersey Devils",
    "flyers de philadelphie": "Philadelphia Flyers",
    "penguins de pittsburgh": "Pittsburgh Penguins",
    "capitals de washington": "Washington Capitals",
    "hurricanes de la caroline": "Carolina Hurricanes",
    "blue jackets de columbus": "Columbus Blue Jackets",
    "blackhawks de chicago": "Chicago Blackhawks",
    "avalanche du colorado": "Colorado Avalanche",
    "stars de dallas": "Dallas Stars",
    "wild du minnesota": "Minnesota Wild",
    "predators de nashville": "Nashville Predators",
    "blues de saint louis": "St. Louis Blues",
    "jets de winnipeg": "Winnipeg Jets",
    "ducks d anaheim": "Anaheim Ducks",
    "flames de calgary": "Calgary Flames",
    "oilers d edmonton": "Edmonton Oilers",
    "kings de los angeles": "Los Angeles Kings",
    "sharks de san jose": "San Jose Sharks",
    "kraken de seattle": "Seattle Kraken",
    "canucks de vancouver": "Vancouver Canucks",
    "golden knights de vegas": "Vegas Golden Knights",
    "utah hockey club": "Utah Hockey Club",
}


def _candidate_search_queries(team_name: str, sport_slug: str) -> list[str]:
    """Génère les variantes de recherche (nom original + traduction FR -> EN)."""
    cleaned = str(team_name or "").strip()
    if not cleaned:
        return []
    queries: list[str] = []
    norm = _normalize_name(cleaned)
    if norm in _FR_TO_EN_TEAM_ALIASES:
        queries.append(_FR_TO_EN_TEAM_ALIASES[norm])

    # Motif français « Nom de Ville » / « Nom d'Ville » -> « Ville Nom »
    m = re.match(
        r"^(.+?)\s+(?:d'|d’|de\s+la\s+|de\s+l'|de\s+l’|du\s+|des\s+|de\s+)(.+)$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if m:
        swapped = f"{m.group(2).strip()} {m.group(1).strip()}"
        if swapped and swapped.casefold() != cleaned.casefold():
            queries.append(swapped)

    # Retirer les suffixes "(Femmes)", "(Women)", "U21", "U20" ou années de fondation (ex. "Monza 1912" -> "Monza")
    stripped_meta = re.sub(
        r"\s*(?:\([^)]*\)|\b(?:women|femmes|u\d{2}|b|ii|reserves?|(?:18|19|20)\d{2})\b)\s*",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    if stripped_meta and stripped_meta.casefold() != cleaned.casefold():
        queries.append(stripped_meta)

    queries.append(cleaned)
    dedup: list[str] = []
    seen: set[str] = set()
    for q in queries:
        key = q.casefold()
        if key not in seen:
            seen.add(key)
            dedup.append(q)
    return dedup


def _is_xbet_placeholder_bytes(url: str, payload: bytes) -> bool:
    """Détecte l'icône grise générique ~928-960 octets renvoyée par v3.traincdn.com."""
    host = (urlsplit(url).hostname or "").lower()
    if host != "v3.traincdn.com":
        return False
    return len(payload) < 1200


def _fetch_logo_from_api_football(
    team_name: str, sport_slug: str, timeout: float = 4.0
) -> str | None:
    """Interroge API-Football v3 si API_FOOTBALL_KEY est configurée."""
    if sport_slug != "football":
        return None
    api_key = os.getenv("API_FOOTBALL_KEY", "").strip()
    if not api_key:
        return None
    base_url = (
        os.getenv("API_FOOTBALL_BASE_URL", "https://v3.football.api-sports.io").strip()
        or "https://v3.football.api-sports.io"
    ).rstrip("/")
    try:
        resp = requests.get(
            f"{base_url}/teams",
            params={"search": team_name},
            headers={"x-apisports-key": api_key, "Accept": "application/json"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
    except (requests.RequestException, ValueError):
        return None

    items = payload.get("response") if isinstance(payload, Mapping) else None
    if not isinstance(items, list):
        return None

    best_score = 0.0
    best_url: str | None = None
    for item in items:
        team = item.get("team") if isinstance(item, Mapping) else None
        if not isinstance(team, Mapping):
            continue
        logo_url = team.get("logo")
        if not is_allowed_logo_url(logo_url):
            continue
        score = _name_similarity(team_name, str(team.get("name") or ""))
        if score >= 0.70 and score > best_score:
            best_score = score
            best_url = str(logo_url).strip()
    return best_url


def _fetch_logo_from_wikipedia(
    team_name: str, sport_slug: str, timeout: float = 3.5
) -> str | None:
    """Recherche le blason officiel d'un club sur Wikipédia (EN puis FR) via Wikimedia."""
    sport_hint = {
        "football": "football",
        "basketball": "basketball",
        "hockey": "ice hockey",
    }.get(sport_slug, "")
    wiki_headers = {
        "User-Agent": "ORYXSportBot/2.0 (Educational Thesis; https://localhost)",
        "Accept": "application/json",
    }
    for lang, hint in (("en", sport_hint), ("fr", "hockey sur glace" if sport_slug == "hockey" else sport_hint)):
        try:
            resp = requests.get(
                f"https://{lang}.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": f"{team_name} {hint}".strip(),
                    "gsrlimit": 4,
                    "prop": "pageimages",
                    "piprop": "thumbnail",
                    "pithumbsize": 160,
                    "format": "json",
                },
                headers=wiki_headers,
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            pages = (resp.json().get("query") or {}).get("pages") or {}
            if not isinstance(pages, Mapping):
                continue
            best_score = 0.0
            best_url: str | None = None
            for page in pages.values():
                if not isinstance(page, Mapping):
                    continue
                title = str(page.get("title") or "")
                thumb = (page.get("thumbnail") or {}).get("source")
                if not is_allowed_logo_url(thumb):
                    continue
                thumb_low = str(thumb).lower()
                if any(bad in thumb_low for bad in ("stadium", "arena", "flag_of_", "kit_", "map_")):
                    continue
                score = _name_similarity(team_name, title)
                if any(good in thumb_low for good in ("logo", "crest", "badge", "emblem", "ecusson", ".svg")):
                    score += 0.12
                if score >= 0.65 and score > best_score:
                    best_score = score
                    best_url = str(thumb).strip()
            if best_url:
                return best_url
        except (requests.RequestException, ValueError):
            continue
    return None


_DIRECT_ESPN_NBA_ABBR: dict[str, str] = {
    "atlanta hawks": "atl", "boston celtics": "bos", "brooklyn nets": "bkn",
    "charlotte hornets": "cha", "chicago bulls": "chi", "cleveland cavaliers": "cle",
    "dallas mavericks": "dal", "denver nuggets": "den", "detroit pistons": "det",
    "golden state warriors": "gs", "houston rockets": "hou", "indiana pacers": "ind",
    "la clippers": "lac", "los angeles clippers": "lac", "los angeles lakers": "lal",
    "memphis grizzlies": "mem", "miami heat": "mia", "milwaukee bucks": "mil",
    "minnesota timberwolves": "min", "new orleans pelicans": "no", "new york knicks": "ny",
    "oklahoma city thunder": "okc", "orlando magic": "orl", "philadelphia 76ers": "phi",
    "phoenix suns": "phx", "portland trail blazers": "por", "sacramento kings": "sac",
    "san antonio spurs": "sa", "toronto raptors": "tor", "utah jazz": "utah",
    "washington wizards": "wsh",
}

_DIRECT_ESPN_NHL_ABBR: dict[str, str] = {
    "anaheim ducks": "ana", "boston bruins": "bos", "buffalo sabres": "buf",
    "calgary flames": "cgy", "carolina hurricanes": "car", "chicago blackhawks": "chi",
    "colorado avalanche": "col", "columbus blue jackets": "cbj", "dallas stars": "dal",
    "detroit red wings": "det", "edmonton oilers": "edm", "florida panthers": "fla",
    "los angeles kings": "la", "minnesota wild": "min", "montreal canadiens": "mtl",
    "nashville predators": "nsh", "new jersey devils": "nj", "new york islanders": "nyi",
    "new york rangers": "nyr", "ottawa senators": "ott", "philadelphia flyers": "phi",
    "pittsburgh penguins": "pit", "san jose sharks": "sj", "seattle kraken": "sea",
    "st louis blues": "stl", "tampa bay lightning": "tb", "toronto maple leafs": "tor",
    "utah hockey club": "utah", "vancouver canucks": "van", "vegas golden knights": "vgk",
    "washington capitals": "wsh", "winnipeg jets": "wpg",
}


def _direct_static_espn_logo(team_name: str, sport_slug: str) -> str | None:
    """Résolution instantanée (0 requête API) des franchises NBA et NHL officielles."""
    for candidate in _candidate_search_queries(team_name, sport_slug):
        norm = _normalize_name(candidate)
        if sport_slug == "basketball" and norm in _DIRECT_ESPN_NBA_ABBR:
            return f"https://a.espncdn.com/i/teamlogos/nba/500/{_DIRECT_ESPN_NBA_ABBR[norm]}.png"
        if sport_slug == "hockey" and norm in _DIRECT_ESPN_NHL_ABBR:
            return f"https://a.espncdn.com/i/teamlogos/nhl/500/{_DIRECT_ESPN_NHL_ABBR[norm]}.png"
    return None


def _resolve_from_remote_apis(
    team_name: str, sport_slug: str
) -> tuple[str | None, str]:
    direct = _direct_static_espn_logo(team_name, sport_slug)
    if direct:
        return direct, "espn-direct"
    queries = _candidate_search_queries(team_name, sport_slug)
    for query in queries[:3]:
        espn_url = _fetch_logo_from_espn(query, sport_slug)
        if espn_url:
            return espn_url, "espn"
    for query in queries[:3]:
        sportsdb_url = _fetch_logo_from_thesportsdb(query, sport_slug)
        if sportsdb_url:
            return sportsdb_url, "thesportsdb"
    if sport_slug == "football" and os.getenv("API_FOOTBALL_KEY", "").strip():
        for query in queries[:1]:
            apifb_url = _fetch_logo_from_api_football(query, sport_slug)
            if apifb_url:
                return apifb_url, "api-football"
    for query in queries[:2]:
        wiki_url = _fetch_logo_from_wikipedia(query, sport_slug)
        if wiki_url:
            return wiki_url, "wikipedia"
    return None, "none"


def resolve_team_logo(
    team_name: str,
    *,
    sport: str = "football",
    logo_id: str | None = None,
    existing_url: str | None = None,
    db_path: Path | None = None,
    allow_remote: bool = True,
) -> dict[str, Any]:
    """Résout la meilleure URL de logo pour une équipe (1xBet, cache, ESPN, TheSportsDB)."""
    cleaned_name = str(team_name or "").strip()
    sport_slug = _normalize_sport(sport)
    normalized_id = normalize_logo_id(logo_id)
    api_path = build_team_logo_api_path(
        cleaned_name or "Équipe",
        sport=sport_slug,
        logo_id=normalized_id,
        logo_url=existing_url if is_allowed_logo_url(existing_url) else None,
    )

    if is_allowed_logo_url(existing_url) and "v3.traincdn.com" not in str(existing_url).lower():
        return {
            "team": cleaned_name,
            "sport": sport_slug,
            "logo_url": str(existing_url).strip(),
            "source": "match",
            "image_url": api_path,
        }

    direct_url = _direct_static_espn_logo(cleaned_name, sport_slug)
    if direct_url:
        return {
            "team": cleaned_name,
            "sport": sport_slug,
            "logo_url": direct_url,
            "source": "espn-direct",
            "image_url": api_path,
        }

    # Ne tape plus sur v3.traincdn.com (CDN 1xBet) pour éviter tout blocage IP 1xBet/Melbet
    # et passe directement par le cache SQLite + ESPN / TheSportsDB / Wikipédia.

    cache_key = normalize_logo_cache_key(cleaned_name, sport_slug)
    if not cache_key:
        return {
            "team": cleaned_name,
            "sport": sport_slug,
            "logo_url": None,
            "source": "fallback",
            "image_url": api_path,
        }

    now = time.monotonic()
    with _CACHE_LOCK:
        mem_entry = _URL_MEMORY_CACHE.get(cache_key)
        if mem_entry is not None and mem_entry[0] > now:
            return {
                "team": cleaned_name,
                "sport": sport_slug,
                "logo_url": mem_entry[1],
                "source": mem_entry[2],
                "image_url": api_path,
            }

    target_db = Path(HISTORY_DB_PATH) if db_path is None else Path(db_path)
    try:
        if target_db.exists():
            with closing(sqlite3.connect(target_db, timeout=5.0)) as conn:
                cached_row = get_cached_team_logo_entry(conn, cleaned_name, sport_slug)
                if cached_row is not None:
                    updated_ts = _parse_sqlite_timestamp(cached_row.get("updated_at"))
                    cached_url = cached_row.get("logo_url")
                    cached_source = str(cached_row.get("source") or "cache")
                    # Ne bloque plus sur les anciens échecs fallback (force la résolution Wikipédia/ESPN)
                    if cached_url and (updated_ts is None or (time.time() - updated_ts) < _SQLITE_HIT_TTL_SEC):
                        with _CACHE_LOCK:
                            _URL_MEMORY_CACHE[cache_key] = (
                                now + _MEMORY_CACHE_TTL_SEC,
                                cached_url,
                                cached_source,
                            )
                        return {
                            "team": cleaned_name,
                            "sport": sport_slug,
                            "logo_url": cached_url,
                            "source": cached_source,
                            "image_url": api_path,
                        }
    except sqlite3.Error:
        logger.debug("Lecture cache SQLite logo impossible pour %s", cleaned_name)

    resolved_url: str | None = None
    source = "fallback"
    if allow_remote:
        remote_url, remote_source = _resolve_from_remote_apis(cleaned_name, sport_slug)
        if remote_url:
            resolved_url = remote_url
            source = remote_source

        with _CACHE_LOCK:
            _URL_MEMORY_CACHE[cache_key] = (
                time.monotonic() + _MEMORY_CACHE_TTL_SEC,
                resolved_url,
                source,
            )
        try:
            target_db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(target_db, timeout=5.0)) as conn, conn:
                save_team_logo_url(
                    conn,
                    cleaned_name,
                    resolved_url,
                    sport=sport_slug,
                    source=source,
                )
        except sqlite3.Error:
            logger.debug("Sauvegarde cache SQLite logo impossible pour %s", cleaned_name)

    return {
        "team": cleaned_name,
        "sport": sport_slug,
        "logo_url": resolved_url,
        "source": source,
        "image_url": api_path,
    }


def _team_initials(team_name: str) -> str:
    tokens = [tok for tok in re.findall(r"[A-Za-z0-9]+", team_name) if tok]
    if not tokens:
        return "OR"
    if len(tokens) == 1:
        return tokens[0][:3].upper()
    return "".join(tok[0] for tok in tokens[:3]).upper()


def render_fallback_crest_svg(team_name: str, sport: str = "football") -> bytes:
    """Génère un blason SVG vectoriel déterministe quand aucun logo distant n'est dispo."""
    cleaned = str(team_name or "ORYX").strip() or "ORYX"
    digest = hashlib.sha256(f"{_normalize_sport(sport)}:{cleaned}".encode("utf-8")).digest()
    hue1 = int.from_bytes(digest[:2], "big") % 360
    hue2 = (hue1 + 38) % 360
    initials = escape(_team_initials(cleaned))
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96" role="img" '
        f'aria-label="Blason {escape(cleaned)}">'
        "<defs>"
        f'<linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="hsl({hue1},62%,42%)"/>'
        f'<stop offset="100%" stop-color="hsl({hue2},58%,22%)"/>'
        "</linearGradient>"
        "</defs>"
        '<path d="M48 6 L84 18 V46 C84 68 67 83 48 90 C29 83 12 68 12 46 V18 Z" '
        'fill="url(#g)" stroke="rgba(255,255,255,0.45)" stroke-width="3"/>'
        '<path d="M48 13 L77 23 V46 C77 64 63 77 48 83 C33 77 19 64 19 46 V23 Z" '
        'fill="none" stroke="rgba(255,255,255,0.18)" stroke-width="1.5"/>'
        '<text x="48" y="55" text-anchor="middle" fill="#f5faf7" '
        'font-family="Inter,Segoe UI,Arial,sans-serif" font-weight="800" '
        f'font-size="24" letter-spacing="1">{initials}</text>'
        "</svg>"
    )
    return svg.encode("utf-8")


def _download_image_bytes(url: str, timeout: float = 5.0) -> tuple[bytes, str] | None:
    if not is_allowed_logo_url(url):
        return None
    try:
        response = requests.get(
            url,
            headers={
                "Accept": "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8",
                "User-Agent": TeamLogoEndpoints.HEADERS["User-Agent"],
            },
            timeout=timeout,
            stream=True,
        )
        if response.status_code != 200:
            return None
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type and not content_type.startswith("image/"):
            return None
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=16_384):
            if not chunk:
                continue
            total += len(chunk)
            if total > _MAX_IMAGE_BYTES:
                return None
            chunks.append(chunk)
        payload = b"".join(chunks)
        if not payload or _is_xbet_placeholder_bytes(url, payload):
            return None
        if not content_type:
            if payload.lstrip().startswith(b"<svg"):
                content_type = "image/svg+xml"
            elif payload.startswith(b"\x89PNG"):
                content_type = "image/png"
            elif payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
                content_type = "image/webp"
            else:
                content_type = "image/png"
        return payload, content_type
    except requests.RequestException:
        return None


def _disk_cache_key(
    team_name: str, sport_slug: str, logo_id: str | None, existing_url: str | None
) -> str:
    raw = f"v4|{sport_slug}|{normalize_logo_cache_key(team_name, sport_slug)}|{logo_id or ''}|{existing_url or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _read_disk_cache(digest: str) -> tuple[bytes, str] | None:
    try:
        if not _LOGO_CACHE_DIR.is_dir():
            return None
        now = time.time()
        for ext, ctype in _CONTENT_TYPE_BY_EXT.items():
            path = _LOGO_CACHE_DIR / f"{digest}{ext}"
            if path.is_file():
                age = now - path.stat().st_mtime
                if age < _DISK_CACHE_TTL_SEC:
                    return path.read_bytes(), ctype
                path.unlink(missing_ok=True)
    except OSError:
        return None
    return None


def _write_disk_cache(digest: str, data: bytes, content_type: str) -> None:
    ext = _EXT_BY_CONTENT_TYPE.get(content_type, "png")
    try:
        _LOGO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (_LOGO_CACHE_DIR / f"{digest}.{ext}").write_bytes(data)
    except OSError:
        pass


def get_team_logo_image(
    team_name: str,
    *,
    sport: str = "football",
    logo_id: str | None = None,
    existing_url: str | None = None,
    db_path: Path | None = None,
) -> tuple[bytes, str, str]:
    """Retourne les octets d'image, le Content-Type et la source pour une équipe."""
    cleaned_name = str(team_name or "Équipe").strip() or "Équipe"
    sport_slug = _normalize_sport(sport)
    normalized_id = normalize_logo_id(logo_id)
    cleaned_existing = str(existing_url).strip() if is_allowed_logo_url(existing_url) else None
    digest = _disk_cache_key(cleaned_name, sport_slug, normalized_id, cleaned_existing)

    now = time.monotonic()
    with _CACHE_LOCK:
        mem_hit = _IMAGE_MEMORY_CACHE.get(digest)
        if mem_hit is not None and mem_hit[0] > now:
            _IMAGE_MEMORY_CACHE.move_to_end(digest)
            return mem_hit[1], mem_hit[2], mem_hit[3]

    disk_hit = _read_disk_cache(digest)
    if disk_hit is not None:
        data, ctype = disk_hit
        with _CACHE_LOCK:
            _IMAGE_MEMORY_CACHE[digest] = (now + _MEMORY_CACHE_TTL_SEC, data, ctype, "disk-cache")
            while len(_IMAGE_MEMORY_CACHE) > _MAX_MEMORY_IMAGES:
                _IMAGE_MEMORY_CACHE.popitem(last=False)
        return data, ctype, "disk-cache"

    resolved = resolve_team_logo(
        cleaned_name,
        sport=sport_slug,
        logo_id=normalized_id,
        existing_url=cleaned_existing,
        db_path=db_path,
        allow_remote=True,
    )
    candidate_urls: list[tuple[str, str]] = []
    if resolved.get("logo_url") and "v3.traincdn.com" not in str(resolved["logo_url"]).lower():
        candidate_urls.append((str(resolved["logo_url"]), str(resolved.get("source") or "api")))

    downloaded: tuple[bytes, str, str] | None = None
    for url, src in candidate_urls:
        result = _download_image_bytes(url)
        if result is not None:
            downloaded = (result[0], result[1], src)
            break

    # Si l'image 1xBet/locale a échoué, bascule vers les APIs publiques ESPN / TheSportsDB
    if downloaded is None and (normalized_id is not None or cleaned_existing is not None):
        fallback_resolved = resolve_team_logo(
            cleaned_name,
            sport=sport_slug,
            logo_id=None,
            existing_url=None,
            db_path=db_path,
            allow_remote=True,
        )
        fallback_url = fallback_resolved.get("logo_url")
        if fallback_url:
            result = _download_image_bytes(str(fallback_url))
            if result is not None:
                downloaded = (
                    result[0],
                    result[1],
                    str(fallback_resolved.get("source") or "api"),
                )

    if downloaded is not None:
        data, ctype, src = downloaded
        _write_disk_cache(digest, data, ctype)
        with _CACHE_LOCK:
            _IMAGE_MEMORY_CACHE[digest] = (time.monotonic() + _MEMORY_CACHE_TTL_SEC, data, ctype, src)
            while len(_IMAGE_MEMORY_CACHE) > _MAX_MEMORY_IMAGES:
                _IMAGE_MEMORY_CACHE.popitem(last=False)
        return data, ctype, src

    svg_bytes = render_fallback_crest_svg(cleaned_name, sport_slug)
    return svg_bytes, "image/svg+xml", "fallback"
