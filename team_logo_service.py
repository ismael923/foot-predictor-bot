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
_SQLITE_MISS_TTL_SEC = 6 * 3600.0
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
    "cf",
    "club",
    "de",
    "del",
    "fc",
    "fk",
    "rc",
    "sc",
    "sk",
    "sv",
    "team",
    "united",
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
        candidate_url = item.get("logo")
        if not is_allowed_logo_url(candidate_url):
            images = item.get("images")
            if isinstance(images, list):
                for img in images:
                    if isinstance(img, Mapping) and is_allowed_logo_url(img.get("href")):
                        candidate_url = img.get("href")
                        break
        if not is_allowed_logo_url(candidate_url):
            continue
        score = max(
            _name_similarity(team_name, str(item.get("displayName") or "")),
            _name_similarity(team_name, str(item.get("name") or "")),
            _name_similarity(team_name, str(item.get("shortDisplayName") or "")),
        )
        if score >= 0.72 and score > best_score:
            best_score = score
            best_url = str(candidate_url).strip()
    return best_url


def _sportsdb_sport_matches(team: Mapping[str, Any], sport_slug: str) -> bool:
    sport_raw = str(team.get("strSport") or "").strip().casefold()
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
        if score >= 0.72 and score > best_score:
            best_score = score
            best_url = str(candidate_url).strip()
    return best_url


def _resolve_from_remote_apis(
    team_name: str, sport_slug: str
) -> tuple[str | None, str]:
    espn_url = _fetch_logo_from_espn(team_name, sport_slug)
    if espn_url:
        return espn_url, "espn"
    sportsdb_url = _fetch_logo_from_thesportsdb(team_name, sport_slug)
    if sportsdb_url:
        return sportsdb_url, "thesportsdb"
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

    if is_allowed_logo_url(existing_url):
        return {
            "team": cleaned_name,
            "sport": sport_slug,
            "logo_url": str(existing_url).strip(),
            "source": "match",
            "image_url": api_path,
        }

    if normalized_id is not None:
        return {
            "team": cleaned_name,
            "sport": sport_slug,
            "logo_url": build_xbet_logo_url(normalized_id),
            "source": "1xbet",
            "image_url": api_path,
        }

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
                    ttl = _SQLITE_HIT_TTL_SEC if cached_url else _SQLITE_MISS_TTL_SEC
                    if updated_ts is None or (time.time() - updated_ts) < ttl:
                        source = str(cached_row.get("source") or "cache")
                        with _CACHE_LOCK:
                            _URL_MEMORY_CACHE[cache_key] = (
                                now + _MEMORY_CACHE_TTL_SEC,
                                cached_url,
                                source,
                            )
                        return {
                            "team": cleaned_name,
                            "sport": sport_slug,
                            "logo_url": cached_url,
                            "source": source,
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
        if not payload:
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
    raw = f"{sport_slug}|{normalize_logo_cache_key(team_name, sport_slug)}|{logo_id or ''}|{existing_url or ''}"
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
    if resolved.get("logo_url"):
        candidate_urls.append((str(resolved["logo_url"]), str(resolved.get("source") or "api")))
    if normalized_id:
        webp_url = build_xbet_logo_url(normalized_id, ext="webp")
        if webp_url:
            candidate_urls.append((webp_url, "1xbet-webp"))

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
