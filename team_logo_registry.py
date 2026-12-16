"""Persistent, first-seen logo IDs keyed by team name."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from typing import Any, Protocol


class _SQLiteConnection(Protocol):
    def execute(
        self, sql: str, parameters: Any = ..., /
    ) -> sqlite3.Cursor: ...


def normalize_logo_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    logo_id = str(value) if isinstance(value, (str, int)) else ""
    if not logo_id.isascii():
        return None
    if logo_id.isdigit() and len(logo_id) <= 12:
        return logo_id
    if len(logo_id) == 32 and all(
        character in "0123456789abcdefABCDEF" for character in logo_id
    ):
        return logo_id
    return None


def _normalize_team_name(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def ensure_team_logo_registry(connection: _SQLiteConnection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS team_logo_registry (
            team_name TEXT PRIMARY KEY,
            logo_id TEXT NOT NULL,
            locked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    match_history_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'matches_history'"
    ).fetchone()
    if match_history_exists is None:
        return
    rows = connection.execute(
        """
        SELECT team, logo, COUNT(*) AS uses, MAX(updated_at) AS latest
        FROM (
            SELECT team1 AS team, team1_logo_id AS logo, updated_at
            FROM matches_history
            UNION ALL
            SELECT team2 AS team, team2_logo_id AS logo, updated_at
            FROM matches_history
        )
        WHERE team IS NOT NULL AND logo IS NOT NULL
        GROUP BY team, logo
        ORDER BY team, uses DESC, latest DESC, logo
        """
    ).fetchall()
    locked_teams: set[str] = set()
    for team_name, logo_value, _, _ in rows:
        normalized_name = _normalize_team_name(team_name)
        logo_id = normalize_logo_id(logo_value)
        if not normalized_name or not logo_id or normalized_name in locked_teams:
            continue
        connection.execute(
            """
            INSERT OR IGNORE INTO team_logo_registry (team_name, logo_id)
            VALUES (?, ?)
            """,
            (normalized_name, logo_id),
        )
        locked_teams.add(normalized_name)


def lock_team_logo_id(
    connection: _SQLiteConnection, team_name: Any, proposed_logo_id: Any
) -> str | None:
    normalized_name = _normalize_team_name(team_name)
    if not normalized_name:
        return None

    row = connection.execute(
        "SELECT logo_id FROM team_logo_registry WHERE team_name = ?",
        (normalized_name,),
    ).fetchone()
    if row is not None:
        return normalize_logo_id(row[0])

    logo_id = normalize_logo_id(proposed_logo_id)
    if logo_id is None:
        return None
    connection.execute(
        """
        INSERT OR IGNORE INTO team_logo_registry (team_name, logo_id)
        VALUES (?, ?)
        """,
        (normalized_name, logo_id),
    )
    row = connection.execute(
        "SELECT logo_id FROM team_logo_registry WHERE team_name = ?",
        (normalized_name,),
    ).fetchone()
    return normalize_logo_id(row[0]) if row is not None else logo_id


def get_locked_team_logos(
    connection: _SQLiteConnection, team_names: Iterable[str]
) -> dict[str, str]:
    normalized_name_set = set()
    for value in team_names:
        normalized_name = _normalize_team_name(value)
        if normalized_name:
            normalized_name_set.add(normalized_name)
    normalized_names = sorted(normalized_name_set)
    if not normalized_names:
        return {}

    table_exists = connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'team_logo_registry'
        """
    ).fetchone()
    if table_exists is None:
        ensure_team_logo_registry(connection)
    else:
        row = connection.execute(
            "SELECT 1 FROM team_logo_registry LIMIT 1"
        ).fetchone()
        if row is None:
            ensure_team_logo_registry(connection)

    placeholders = ", ".join("?" for _ in normalized_names)
    rows = connection.execute(
        f"""
        SELECT team_name, logo_id
        FROM team_logo_registry
        WHERE team_name IN ({placeholders})
        """,
        tuple(normalized_names),
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def _normalize_sport_slug(sport: Any) -> str:
    raw = str(sport or "").strip().casefold()
    if "basket" in raw or raw in {"3", "4"}:
        return "basketball"
    if "tennis" in raw or raw == "5":
        return "tennis"
    return "football"


def normalize_logo_cache_key(team_name: Any, sport: Any = "football") -> str:
    """Construit une clé canonique de cache pour une équipe et un sport."""
    raw = str(team_name or "").strip()
    if not raw:
        return ""
    decomposed = unicodedata.normalize("NFKD", raw).casefold()
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z0-9]+", stripped)
    if not tokens:
        return ""
    return f"{_normalize_sport_slug(sport)}:{' '.join(tokens)}"


def ensure_team_logo_url_cache(connection: _SQLiteConnection) -> None:
    """Crée si nécessaire la table de cache persistant des URLs de logos."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS team_logo_url_cache (
            cache_key TEXT PRIMARY KEY,
            team_name TEXT NOT NULL,
            sport TEXT NOT NULL DEFAULT 'football',
            logo_url TEXT,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def get_cached_team_logo_entry(
    connection: _SQLiteConnection, team_name: str, sport: str = "football"
) -> dict[str, Any] | None:
    """Retourne l'entrée en cache SQLite pour une équipe donnée, ou None."""
    cache_key = normalize_logo_cache_key(team_name, sport)
    if not cache_key:
        return None
    table_exists = connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'team_logo_url_cache'
        """
    ).fetchone()
    if table_exists is None:
        return None
    row = connection.execute(
        """
        SELECT logo_url, source, updated_at
        FROM team_logo_url_cache
        WHERE cache_key = ?
        """,
        (cache_key,),
    ).fetchone()
    if row is None:
        return None
    return {
        "logo_url": row[0],
        "source": row[1],
        "updated_at": row[2],
    }


def get_cached_team_logo_urls(
    connection: _SQLiteConnection,
    team_names: Iterable[str],
    sport: str = "football",
) -> dict[str, str]:
    """Retourne les URLs de logos en cache pour une liste de noms d'équipes."""
    table_exists = connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'team_logo_url_cache'
        """
    ).fetchone()
    if table_exists is None:
        return {}

    key_to_names: dict[str, list[str]] = {}
    for value in team_names:
        name = _normalize_team_name(value)
        if not name:
            continue
        cache_key = normalize_logo_cache_key(name, sport)
        if cache_key:
            key_to_names.setdefault(cache_key, []).append(name)
    if not key_to_names:
        return {}

    keys = sorted(key_to_names)
    placeholders = ", ".join("?" for _ in keys)
    rows = connection.execute(
        f"""
        SELECT cache_key, logo_url
        FROM team_logo_url_cache
        WHERE cache_key IN ({placeholders})
          AND logo_url IS NOT NULL
          AND TRIM(logo_url) != ''
        """,
        tuple(keys),
    ).fetchall()
    result: dict[str, str] = {}
    for cache_key, logo_url in rows:
        for original_name in key_to_names.get(cache_key, ()):
            result[original_name] = str(logo_url)
    return result


def save_team_logo_url(
    connection: _SQLiteConnection,
    team_name: str,
    logo_url: str | None,
    *,
    sport: str = "football",
    source: str = "api",
) -> None:
    """Enregistre ou met à jour l'URL de logo résolue dans SQLite."""
    normalized_name = _normalize_team_name(team_name)
    sport_slug = _normalize_sport_slug(sport)
    cache_key = normalize_logo_cache_key(normalized_name, sport_slug)
    if not normalized_name or not cache_key:
        return
    ensure_team_logo_url_cache(connection)
    cleaned_url = str(logo_url).strip() if isinstance(logo_url, str) and logo_url.strip() else None
    connection.execute(
        """
        INSERT INTO team_logo_url_cache (cache_key, team_name, sport, logo_url, source, updated_at)
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(cache_key) DO UPDATE SET
            team_name = excluded.team_name,
            sport = excluded.sport,
            logo_url = excluded.logo_url,
            source = excluded.source,
            updated_at = CURRENT_TIMESTAMP
        """,
        (cache_key, normalized_name, sport_slug, cleaned_url, str(source or "api")),
    )
