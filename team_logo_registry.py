"""Persistent, first-seen logo IDs keyed by team name."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any, Protocol


class _SQLiteConnection(Protocol):
    def execute(
        self, sql: str, parameters: Any = ...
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
