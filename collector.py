"""Persistance de l'historique des matchs et pronostics."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from livescore_results import normalize_team_name, team_names_match
from src.config import (
    HISTORY_DB_PATH as _CFG_HISTORY_DB_PATH,
    SQLITE_JOURNAL_MODE,
)
from team_logo_registry import (
    ensure_team_logo_registry,
    lock_team_logo_id,
    normalize_logo_id,
)

logger = logging.getLogger(__name__)
HISTORY_DB_PATH = Path(_CFG_HISTORY_DB_PATH)
LIVESCORE_MATCH_START_TOLERANCE_SEC = 6 * 60 * 60


def _history_logo_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        logger.debug("URL de logo invalide ignorée: %r", candidate)
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        logger.debug("URL de logo invalide ignorée: %r", candidate)
        return None
    return candidate


def _match_start_timestamp(match: Mapping[str, Any]) -> int | None:
    for key in ("startTs", "start_ts", "kickoff", "startTime"):
        value = match.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            timestamp = float(value)
        except (OverflowError, TypeError, ValueError):
            if not isinstance(value, str):
                continue
            try:
                start = datetime.fromisoformat(
                    value.strip().replace("Z", "+00:00")
                )
            except ValueError:
                if value.strip():
                    logger.debug("Horaire de match invalide ignoré: %r", value)
                continue
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            try:
                timestamp = start.timestamp()
            except (OSError, OverflowError, ValueError):
                logger.debug("Horaire de match hors limites ignoré: %r", value)
                continue
        if not math.isfinite(timestamp) or timestamp <= 0:
            continue
        if timestamp > 1_000_000_000_000:
            timestamp /= 1000
        try:
            return int(timestamp)
        except (OverflowError, ValueError):
            logger.debug("Horaire de match hors limites ignoré: %r", value)
    return None


class MatchHistoryRepository:
    """Persist match history, sent tickets, outcomes, and cycle statistics."""

    class _TrackedConnection:
        def __init__(self, connection: sqlite3.Connection, registry: set[sqlite3.Connection]) -> None:
            self._connection = connection
            self._registry = registry

        def __getattr__(self, name: str) -> Any:
            return getattr(self._connection, name)

        def execute(
            self, sql: str, parameters: Any = (), /
        ) -> sqlite3.Cursor:
            if self._connection is None:
                raise sqlite3.ProgrammingError("Connexion SQLite fermée")
            return self._connection.execute(sql, parameters)

        def __enter__(self) -> "MatchHistoryRepository._TrackedConnection":
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            try:
                if self._connection is not None:
                    if exc_type is None:
                        self._connection.commit()
                    else:
                        self._connection.rollback()
            finally:
                self.close()

        def close(self) -> None:
            if self._connection is None:
                return
            connection = self._connection
            self._connection = None
            self._registry.discard(connection)
            connection.close()

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        initialize: bool = True,
    ) -> None:
        self.db_path = HISTORY_DB_PATH if db_path is None else Path(db_path)
        self._open_connections: set[sqlite3.Connection] = set()
        if initialize:
            self._initialize()

    def _connect(self, *args: Any, **kwargs: Any) -> "MatchHistoryRepository._TrackedConnection":
        kwargs.setdefault("timeout", 10.0)
        connection = sqlite3.connect(*args, **kwargs)
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute(f"PRAGMA journal_mode = {SQLITE_JOURNAL_MODE}")
        self._open_connections.add(connection)
        return self._TrackedConnection(connection, self._open_connections)

    def __enter__(self) -> "MatchHistoryRepository":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        while self._open_connections:
            connection = self._open_connections.pop()
            try:
                connection.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect(self.db_path)) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS matches_history (
                    game_id TEXT UNIQUE NOT NULL,
                    sport_id INTEGER,
                    sport_name TEXT,
                    source TEXT,
                    league_name TEXT,
                    match_number TEXT,
                    team1 TEXT,
                    team2 TEXT,
                    team1_logo_id TEXT,
                    team2_logo_id TEXT,
                    team1_logo_url TEXT,
                    team2_logo_url TEXT,
                    start_ts INTEGER,
                    hour_of_day INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    current_score1 INTEGER,
                    current_score2 INTEGER,
                    current_time_sec REAL,
                    current_status_line TEXT,
                    half_time_score1 INTEGER,
                    half_time_score2 INTEGER,
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    total_goals INTEGER,
                    went_to_sudden_death INTEGER,
                    fav_team TEXT,
                    fav_odds REAL,
                    center_total_line REAL,
                    over_odds REAL,
                    under_odds REAL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            match_history_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(matches_history)")
            }
            if "team1_logo_id" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN team1_logo_id TEXT"
                )
            if "team2_logo_id" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN team2_logo_id TEXT"
                )
            if "team1_logo_url" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN team1_logo_url TEXT"
                )
            if "team2_logo_url" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN team2_logo_url TEXT"
                )
            if "start_ts" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN start_ts INTEGER"
                )
            if "sport_id" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN sport_id INTEGER"
                )
            if "sport_name" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN sport_name TEXT"
                )
            if "source" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN source TEXT"
                )
            if "league_name" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN league_name TEXT"
                )
            if "current_score1" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN current_score1 INTEGER"
                )
            if "current_score2" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN current_score2 INTEGER"
                )
            if "current_time_sec" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN current_time_sec REAL"
                )
            if "current_status_line" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN current_status_line TEXT"
                )
            if "half_time_score1" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN half_time_score1 INTEGER"
                )
            if "half_time_score2" not in match_history_columns:
                connection.execute(
                    "ALTER TABLE matches_history ADD COLUMN half_time_score2 INTEGER"
                )
            ensure_team_logo_registry(connection)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS regulation_markets_history (
                    game_id TEXT NOT NULL,
                    market_key TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    event_type INTEGER NOT NULL,
                    threshold REAL,
                    label TEXT NOT NULL,
                    group_label TEXT NOT NULL,
                    outcome_label TEXT NOT NULL,
                    is_extra_penalties INTEGER NOT NULL DEFAULT 0,
                    is_center INTEGER NOT NULL DEFAULT 0,
                    odds REAL NOT NULL,
                    prematch_odds REAL,
                    status TEXT NOT NULL,
                    hour_of_day INTEGER NOT NULL,
                    cycle_regime TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (game_id, market_key)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS exact_score_predictions (
                    game_id TEXT NOT NULL,
                    phase TEXT NOT NULL CHECK (phase IN ('PRE-MATCH', 'LIVE')),
                    predicted_score1 INTEGER NOT NULL,
                    predicted_score2 INTEGER NOT NULL,
                    odds REAL NOT NULL,
                    probability_pct REAL NOT NULL,
                    hour_of_day INTEGER NOT NULL,
                    prediction_status TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK (prediction_status IN ('PENDING', 'WON', 'LOST')),
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    settled_at TEXT,
                    ai_displayed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (
                        game_id, phase, predicted_score1, predicted_score2
                    )
                )
                """
            )
            exact_score_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(exact_score_predictions)"
                )
            }
            if "ai_displayed" not in exact_score_columns:
                connection.execute(
                    """
                    ALTER TABLE exact_score_predictions
                    ADD COLUMN ai_displayed INTEGER NOT NULL DEFAULT 0
                    """
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_exact_score_predictions_training
                ON exact_score_predictions(
                    prediction_status, ai_displayed, phase, odds
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS half_time_score_predictions (
                    game_id TEXT NOT NULL,
                    phase TEXT NOT NULL CHECK (phase IN ('PRE-MATCH', 'LIVE')),
                    predicted_score1 INTEGER NOT NULL,
                    predicted_score2 INTEGER NOT NULL,
                    odds REAL,
                    probability_pct REAL NOT NULL,
                    hour_of_day INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    prediction_status TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK (prediction_status IN ('PENDING', 'WON', 'LOST')),
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    settled_at TEXT,
                    PRIMARY KEY (
                        game_id, phase, predicted_score1, predicted_score2
                    )
                )
                """
            )
            market_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(regulation_markets_history)"
                )
            }
            if "is_center" not in market_columns:
                connection.execute(
                    """
                    ALTER TABLE regulation_markets_history
                    ADD COLUMN is_center INTEGER NOT NULL DEFAULT 0
                    """
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_matches_history_recent
                ON matches_history(updated_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_matches_history_hour
                ON matches_history(hour_of_day, updated_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_matches_history_team1
                ON matches_history(team1 COLLATE NOCASE, updated_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_matches_history_team2
                ON matches_history(team2 COLLATE NOCASE, updated_at DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_regulation_markets_game
                ON regulation_markets_history(game_id, group_id)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sent_predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'LIVE',
                    market_key TEXT NOT NULL,
                    market_label TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    event_type INTEGER NOT NULL,
                    threshold REAL,
                    odds REAL NOT NULL,
                    confidence_pct REAL NOT NULL,
                    delivery_status TEXT NOT NULL DEFAULT 'SENDING',
                    prediction_status TEXT NOT NULL DEFAULT 'PENDING',
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    settled_at TEXT,
                    UNIQUE(game_id, phase, market_key)
                )
                """
            )
            prediction_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(sent_predictions)"
                )
            }
            has_match_phase_unique = False
            for index in connection.execute(
                "PRAGMA index_list(sent_predictions)"
            ).fetchall():
                if not index[2]:
                    continue
                index_columns = [
                    row[2]
                    for row in connection.execute(
                        f"PRAGMA index_info({index[1]})"
                    ).fetchall()
                ]
                if index_columns == ["game_id", "phase"]:
                    has_match_phase_unique = True
                    break
            if "phase" not in prediction_columns or has_match_phase_unique:
                connection.execute(
                    "DROP INDEX IF EXISTS idx_sent_predictions_status"
                )
                connection.execute(
                    "ALTER TABLE sent_predictions RENAME TO sent_predictions_legacy"
                )
                connection.execute(
                    """
                    CREATE TABLE sent_predictions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        game_id TEXT NOT NULL,
                        phase TEXT NOT NULL DEFAULT 'LIVE',
                        market_key TEXT NOT NULL,
                        market_label TEXT NOT NULL,
                        group_id INTEGER NOT NULL,
                        event_type INTEGER NOT NULL,
                        threshold REAL,
                        odds REAL NOT NULL,
                        confidence_pct REAL NOT NULL,
                        delivery_status TEXT NOT NULL DEFAULT 'SENDING',
                        prediction_status TEXT NOT NULL DEFAULT 'PENDING',
                        final_score1 INTEGER,
                        final_score2 INTEGER,
                        sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        settled_at TEXT,
                        UNIQUE(game_id, phase, market_key)
                    )
                    """
                )
                phase_expression = (
                    "'LIVE'" if "phase" not in prediction_columns else "phase"
                )
                connection.execute(
                    f"""
                    INSERT INTO sent_predictions (
                        id, game_id, phase, market_key, market_label, group_id,
                        event_type, threshold, odds, confidence_pct,
                        delivery_status, prediction_status, final_score1,
                        final_score2, sent_at, settled_at
                    )
                    SELECT
                        id, game_id, {phase_expression}, market_key, market_label, group_id,
                        event_type, threshold, odds, confidence_pct,
                        delivery_status, prediction_status, final_score1,
                        final_score2, sent_at, settled_at
                    FROM sent_predictions_legacy
                    """
                )
                connection.execute("DROP TABLE sent_predictions_legacy")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_sent_predictions_status
                ON sent_predictions(prediction_status, sent_at DESC)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS live_signal_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id TEXT NOT NULL,
                    match_number TEXT,
                    team1 TEXT,
                    team2 TEXT,
                    trigger_time_sec REAL,
                    score1_at_trigger INTEGER,
                    score2_at_trigger INTEGER,
                    drop_pct REAL NOT NULL,
                    market_key TEXT NOT NULL,
                    market_label TEXT NOT NULL,
                    odds_at_trigger REAL NOT NULL,
                    estimated_prob REAL,
                    approved INTEGER NOT NULL DEFAULT 0
                        CHECK (approved IN (0, 1)),
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    outcome TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK (outcome IN ('WON', 'LOST', 'VOID', 'PENDING')),
                    group_id INTEGER,
                    event_type INTEGER,
                    threshold REAL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_live_signal_snapshots_category
                ON live_signal_snapshots(drop_pct, odds_at_trigger, outcome)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_live_signal_snapshots_game
                ON live_signal_snapshots(game_id, outcome)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_analysis_history (
                    game_id TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    approved INTEGER NOT NULL CHECK (approved IN (0, 1)),
                    market_key TEXT,
                    reason TEXT,
                    review_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (game_id, phase)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ollama_prediction_feedback (
                    game_id TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    market_key TEXT NOT NULL,
                    group_id INTEGER NOT NULL,
                    event_type INTEGER NOT NULL,
                    threshold REAL,
                    odds REAL,
                    outcome TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK (outcome IN ('PENDING', 'WON', 'LOST', 'VOID')),
                    final_score1 INTEGER,
                    final_score2 INTEGER,
                    picked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    settled_at TEXT,
                    PRIMARY KEY (game_id, phase)
                )
                """
            )
            ollama_feedback_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(ollama_prediction_feedback)"
                )
            }
            if "odds" not in ollama_feedback_columns:
                connection.execute(
                    "ALTER TABLE ollama_prediction_feedback ADD COLUMN odds REAL"
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ollama_prediction_feedback_training
                ON ollama_prediction_feedback(outcome, market_key)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS livescore_events (
                    event_id TEXT PRIMARY KEY,
                    game_id TEXT,
                    competition TEXT,
                    team1 TEXT NOT NULL,
                    team2 TEXT NOT NULL,
                    start_ts INTEGER,
                    status TEXT NOT NULL,
                    score1 INTEGER,
                    score2 INTEGER,
                    half_time_score1 INTEGER,
                    half_time_score2 INTEGER,
                    reconciliation_status TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            livescore_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(livescore_events)"
                )
            }
            if "game_id" not in livescore_columns:
                connection.execute(
                    "ALTER TABLE livescore_events ADD COLUMN game_id TEXT"
                )
            if "linked_game_id" in livescore_columns:
                connection.execute(
                    """
                    UPDATE livescore_events
                    SET game_id = COALESCE(game_id, linked_game_id)
                    """
                )

    def find_duplicate_source_match(
        self, match: Mapping[str, Any]
    ) -> tuple[str, str | None] | None:
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        source = match.get("_source")
        team1 = str(match.get("team1") or "").strip()
        team2 = str(match.get("team2") or "").strip()
        sport_id = _history_int(
            match.get("_sport_id", match.get("sport_id"))
        )
        start_ts = _match_start_timestamp(match)
        if (
            game_id is None
            or not isinstance(source, str)
            or not source
            or not team1
            or not team2
        ):
            return None

        with closing(self._connect(self.db_path, timeout=5)) as connection:
            rows = connection.execute(
                """
                SELECT game_id, source, team1, team2, start_ts, sport_id,
                       updated_at
                FROM matches_history
                WHERE game_id != ?
                  AND status IN ('LIVE', 'PRE-MATCH')
                  AND updated_at >= datetime('now', '-24 hours')
                  AND (? IS NULL OR sport_id = ? OR sport_id IS NULL)
                ORDER BY updated_at DESC
                LIMIT 500
                """,
                (str(game_id), sport_id, sport_id),
            ).fetchall()

        for row in rows:
            existing_source = row[1]
            if existing_source and existing_source == source:
                continue
            existing_sport_id = _history_int(row[5])
            if (
                sport_id is not None
                and existing_sport_id is not None
                and existing_sport_id != sport_id
            ):
                continue
            same_order = team_names_match(team1, str(row[2] or "")) and (
                team_names_match(team2, str(row[3] or ""))
            )
            reverse_order = team_names_match(team1, str(row[3] or "")) and (
                team_names_match(team2, str(row[2] or ""))
            )
            if not (same_order or reverse_order):
                continue

            existing_start_ts = _history_int(row[4])
            if start_ts is not None and existing_start_ts is not None:
                if abs(start_ts - existing_start_ts) > 6 * 60 * 60:
                    continue
            else:
                try:
                    updated_at = datetime.fromisoformat(
                        str(row[6]).replace("Z", "+00:00")
                    )
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    age_sec = (
                        datetime.now(timezone.utc) - updated_at
                    ).total_seconds()
                except (TypeError, ValueError):
                    continue
                if age_sec < 0 or age_sec > 30 * 60:
                    continue
            return str(row[0]), existing_source
        return None

    def record_match(
        self,
        match: Mapping[str, Any],
        *,
        fav_team: str | None,
        fav_odds: float | None,
        center_total_line: float | None,
        over_odds: float | None,
        under_odds: float | None,
        regulation_markets: Iterable[Mapping[str, Any]] = (),
        cycle_regime: str | None = None,
    ) -> None:
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        if game_id is None:
            raise ValueError("Un identifiant de match est requis pour l'historique")

        score1 = _history_int(match.get("score1"))
        score2 = _history_int(match.get("score2"))
        half_time_score1 = _history_int(match.get("half_time_score1"))
        half_time_score2 = _history_int(match.get("half_time_score2"))
        if half_time_score1 is None or half_time_score2 is None:
            half_time_score = _history_score_pair(match.get("half_time_score"))
            if half_time_score is not None:
                half_time_score1, half_time_score2 = half_time_score
        is_finished = (
            str(match.get("status", "")).upper() == "FINISHED"
            or match.get("is_finished") is True
        )
        final_score1 = score1 if is_finished else None
        final_score2 = score2 if is_finished else None
        total_goals = (
            score1 + score2
            if is_finished and score1 is not None and score2 is not None
            else None
        )
        went_to_sudden_death = (
            int(
                (score1 >= 5 and score2 >= 5) or total_goals >= 10
            )
            if total_goals is not None and score1 is not None and score2 is not None
            else None
        )
        match_number = match.get("match_number", match.get("dopInfo"))
        team1_logo_candidate = normalize_logo_id(match.get("team1_logo_id"))
        team2_logo_candidate = normalize_logo_id(match.get("team2_logo_id"))
        team1_logo_url = _history_logo_url(match.get("team1_logo_url"))
        team2_logo_url = _history_logo_url(match.get("team2_logo_url"))
        start_ts = _match_start_timestamp(match)
        sport_id = _history_int(
            match.get("_sport_id", match.get("sport_id"))
        )
        sport = match.get("sport")
        sport_name = match.get("sport_name")
        if not isinstance(sport_name, str) and isinstance(sport, Mapping):
            sport_name = sport.get("name") or sport.get("nameEng")
        if not isinstance(sport_name, str):
            sport_name = None
        source = match.get("_source")
        if not isinstance(source, str):
            source = None
        league_name = match.get("league_name") or match.get("competition")
        if not isinstance(league_name, str) or not league_name.strip():
            liga = match.get("liga")
            league_name = (
                liga.get("name") or liga.get("fullName") or liga.get("nameEng")
                if isinstance(liga, Mapping)
                else None
            )
        league_name = (
            league_name.strip()[:120]
            if isinstance(league_name, str) and league_name.strip()
            else None
        )
        status = str(match.get("status", "UNKNOWN"))
        is_live = status.upper() == "LIVE"
        current_time_sec = (
            _history_float(match.get("timeSec")) if is_live else None
        )
        if current_time_sec is not None and (
            not math.isfinite(current_time_sec) or current_time_sec < 0
        ):
            current_time_sec = None
        raw_status_line = match.get("statusLineStr")
        current_status_line = (
            raw_status_line.strip()[:80]
            if is_live and isinstance(raw_status_line, str) and raw_status_line.strip()
            else None
        )

        market_rows = list(regulation_markets)
        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            team1_logo_id = lock_team_logo_id(
                connection, match.get("team1"), team1_logo_candidate
            )
            team2_logo_id = lock_team_logo_id(
                connection, match.get("team2"), team2_logo_candidate
            )
            connection.execute(
                """
                INSERT INTO matches_history (
                    game_id, sport_id, sport_name, source, league_name, match_number,
                    team1, team2, team1_logo_id,
                    team2_logo_id, team1_logo_url, team2_logo_url, start_ts,
                    hour_of_day, status,
                    current_score1, current_score2, current_time_sec,
                    current_status_line, half_time_score1, half_time_score2,
                    final_score1, final_score2, total_goals, went_to_sudden_death,
                    fav_team, fav_odds, center_total_line, over_odds, under_odds,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(game_id) DO UPDATE SET
                    sport_id = COALESCE(excluded.sport_id, matches_history.sport_id),
                    sport_name = COALESCE(excluded.sport_name, matches_history.sport_name),
                    source = COALESCE(excluded.source, matches_history.source),
                    league_name = COALESCE(excluded.league_name, matches_history.league_name),
                    match_number = COALESCE(excluded.match_number, matches_history.match_number),
                    team1 = COALESCE(excluded.team1, matches_history.team1),
                    team2 = COALESCE(excluded.team2, matches_history.team2),
                    team1_logo_id = COALESCE(matches_history.team1_logo_id, excluded.team1_logo_id),
                    team2_logo_id = COALESCE(matches_history.team2_logo_id, excluded.team2_logo_id),
                    team1_logo_url = COALESCE(excluded.team1_logo_url, matches_history.team1_logo_url),
                    team2_logo_url = COALESCE(excluded.team2_logo_url, matches_history.team2_logo_url),
                    start_ts = COALESCE(excluded.start_ts, matches_history.start_ts),
                    status = excluded.status,
                    current_score1 = COALESCE(
                        excluded.current_score1,
                        matches_history.current_score1
                    ),
                    current_score2 = COALESCE(
                        excluded.current_score2,
                        matches_history.current_score2
                    ),
                    current_time_sec = CASE
                        WHEN excluded.status = 'LIVE' THEN COALESCE(
                            excluded.current_time_sec,
                            matches_history.current_time_sec
                        )
                        ELSE NULL
                    END,
                    current_status_line = CASE
                        WHEN excluded.status = 'LIVE' THEN COALESCE(
                            excluded.current_status_line,
                            matches_history.current_status_line
                        )
                        ELSE NULL
                    END,
                    half_time_score1 = COALESCE(
                        excluded.half_time_score1,
                        matches_history.half_time_score1
                    ),
                    half_time_score2 = COALESCE(
                        excluded.half_time_score2,
                        matches_history.half_time_score2
                    ),
                    final_score1 = COALESCE(excluded.final_score1, matches_history.final_score1),
                    final_score2 = COALESCE(excluded.final_score2, matches_history.final_score2),
                    total_goals = COALESCE(excluded.total_goals, matches_history.total_goals),
                    went_to_sudden_death = COALESCE(
                        excluded.went_to_sudden_death,
                        matches_history.went_to_sudden_death
                    ),
                    fav_team = COALESCE(excluded.fav_team, matches_history.fav_team),
                    fav_odds = COALESCE(excluded.fav_odds, matches_history.fav_odds),
                    center_total_line = COALESCE(
                        excluded.center_total_line,
                        matches_history.center_total_line
                    ),
                    over_odds = COALESCE(excluded.over_odds, matches_history.over_odds),
                    under_odds = COALESCE(excluded.under_odds, matches_history.under_odds),
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    str(game_id),
                    sport_id,
                    sport_name,
                    source,
                    league_name,
                    None if match_number is None else str(match_number),
                    match.get("team1"),
                    match.get("team2"),
                    team1_logo_id,
                    team2_logo_id,
                    team1_logo_url,
                    team2_logo_url,
                    start_ts,
                    datetime.now().hour,
                    status,
                    score1,
                    score2,
                    current_time_sec,
                    current_status_line,
                    half_time_score1,
                    half_time_score2,
                    final_score1,
                    final_score2,
                    total_goals,
                    went_to_sudden_death,
                    fav_team,
                    fav_odds,
                    center_total_line,
                    over_odds,
                    under_odds,
                ),
            )
            for quote in market_rows:
                market_key = quote.get("key")
                group_id = _history_int(quote.get("group_id"))
                event_type = _history_int(quote.get("event_type"))
                odds = _history_float(quote.get("odds"))
                if (
                    not isinstance(market_key, str)
                    or not market_key
                    or group_id is None
                    or event_type is None
                    or odds is None
                    or odds <= 1
                ):
                    continue
                quote_status = str(match.get("status", "UNKNOWN"))
                connection.execute(
                    """
                    INSERT INTO regulation_markets_history (
                        game_id, market_key, group_id, event_type, threshold,
                        label, group_label, outcome_label, is_extra_penalties,
                        is_center, odds, prematch_odds, status, hour_of_day,
                        cycle_regime, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(game_id, market_key) DO UPDATE SET
                        group_id = excluded.group_id,
                        event_type = excluded.event_type,
                        threshold = excluded.threshold,
                        label = excluded.label,
                        group_label = excluded.group_label,
                        outcome_label = excluded.outcome_label,
                        is_extra_penalties = excluded.is_extra_penalties,
                        is_center = excluded.is_center,
                        odds = excluded.odds,
                        prematch_odds = CASE
                            WHEN excluded.status = 'PRE-MATCH'
                            THEN COALESCE(
                                regulation_markets_history.prematch_odds,
                                excluded.odds
                            )
                            ELSE regulation_markets_history.prematch_odds
                        END,
                        cycle_regime = COALESCE(
                            regulation_markets_history.cycle_regime,
                            excluded.cycle_regime
                        ),
                        status = excluded.status,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        str(game_id),
                        market_key,
                        group_id,
                        event_type,
                        _history_float(quote.get("threshold")),
                        str(quote.get("label") or market_key),
                        str(quote.get("group_label") or ""),
                        str(quote.get("outcome_label") or ""),
                        int(bool(quote.get("is_extra_penalties"))),
                        int(bool(quote.get("is_center"))),
                        odds,
                        odds if quote_status == "PRE-MATCH" else None,
                        quote_status,
                        datetime.now().hour,
                        cycle_regime,
                    ),
                )
            connection.execute(
                """
                UPDATE regulation_markets_history
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE game_id = ?
                """,
                (str(match.get("status", "UNKNOWN")), str(game_id)),
            )
        if is_finished:
            self.settle_live_signal_snapshots(match)

    def get_unsettled_matches(self, limit: int = 500) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("La limite des matchs à régler doit être positive")
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            rows = connection.execute(
                """
                SELECT game_id, team1, team2, status, current_score1,
                       current_score2, start_ts, sport_id, sport_name
                FROM matches_history
                WHERE UPPER(status) != 'FINISHED'
                ORDER BY updated_at DESC, game_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "game_id": row[0],
                "team1": row[1],
                "team2": row[2],
                "status": row[3],
                "score1": row[4],
                "score2": row[5],
                "start_ts": row[6],
                "sport_id": row[7],
                "sport_name": row[8],
            }
            for row in rows
        ]

    def get_pending_card_var_matches(
        self, limit: int = 100
    ) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("La limite des matchs à régler doit être positive")
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            rows = connection.execute(
                """
                SELECT m.game_id, m.team1, m.team2, m.current_score1,
                       m.current_score2, m.start_ts, m.sport_id, m.sport_name
                FROM matches_history AS m
                WHERE UPPER(m.status) = 'FINISHED'
                  AND EXISTS (
                    SELECT 1
                    FROM sent_predictions AS p
                    WHERE p.game_id = m.game_id
                      AND p.delivery_status = 'SENT'
                      AND p.prediction_status = 'PENDING'
                      AND (
                        p.market_key LIKE 'yellow-cards:%'
                        OR p.market_key LIKE 'corners:%'
                        OR p.market_key LIKE 'fouls:%'
                        OR p.market_key IN ('var:yes', 'var:no')
                      )
                  )
                ORDER BY m.updated_at DESC, m.game_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "game_id": row[0],
                "team1": row[1],
                "team2": row[2],
                "score1": row[3],
                "score2": row[4],
                "start_ts": row[5],
                "sport_id": row[6],
                "sport_name": row[7],
            }
            for row in rows
        ]

    def record_livescore_event(
        self, event: Mapping[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(event, Mapping):
            raise TypeError("L'événement LiveScore doit être un objet")

        event_id = str(event.get("event_id") or "").strip()
        team1 = str(event.get("team1") or "").strip()
        team2 = str(event.get("team2") or "").strip()
        status = str(event.get("status") or "").strip().upper()
        if not event_id or not team1 or not team2:
            raise ValueError("L'identifiant et les deux équipes LiveScore sont requis")
        if status not in {"PRE-MATCH", "LIVE", "FINISHED"}:
            raise ValueError("Statut LiveScore invalide")

        raw_score1 = event.get("score1")
        raw_score2 = event.get("score2")
        score1 = None if isinstance(raw_score1, bool) else _history_int(raw_score1)
        score2 = None if isinstance(raw_score2, bool) else _history_int(raw_score2)
        if score1 is not None and score1 < 0:
            score1 = None
        if score2 is not None and score2 < 0:
            score2 = None
        if status == "FINISHED" and (score1 is None or score2 is None):
            raise ValueError("Un score final LiveScore complet est requis")

        raw_half_time_score1 = event.get("half_time_score1")
        raw_half_time_score2 = event.get("half_time_score2")
        half_time_score1 = (
            None
            if isinstance(raw_half_time_score1, bool)
            else _history_int(raw_half_time_score1)
        )
        half_time_score2 = (
            None
            if isinstance(raw_half_time_score2, bool)
            else _history_int(raw_half_time_score2)
        )
        if half_time_score1 is not None and half_time_score1 < 0:
            half_time_score1 = None
        if half_time_score2 is not None and half_time_score2 < 0:
            half_time_score2 = None
        start_ts = event.get("start_ts")
        start_ts = None if isinstance(start_ts, bool) else _history_int(start_ts)
        if start_ts is not None and start_ts > 1_000_000_000_000:
            start_ts //= 1000
        if start_ts is not None and start_ts <= 0:
            start_ts = None

        result: dict[str, Any] = {
            "event_id": event_id,
            "game_id": None,
            "status": "UNMATCHED",
            "result_status": status,
            "score1": score1,
            "score2": score2,
        }
        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            previous = connection.execute(
                "SELECT game_id FROM livescore_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            match_rows = []
            if previous is not None and previous[0] is not None:
                result["game_id"] = str(previous[0])
                match_row = connection.execute(
                    """
                    SELECT game_id, team1, team2, status, final_score1,
                           final_score2, start_ts
                    FROM matches_history
                    WHERE game_id = ?
                    """,
                    (previous[0],),
                ).fetchone()
                if match_row is not None:
                    match_rows = [match_row]
            else:
                match_rows = connection.execute(
                    """
                    SELECT game_id, team1, team2, status, final_score1,
                           final_score2, start_ts
                    FROM matches_history
                    WHERE UPPER(status) != 'FINISHED'
                      AND team1 IS NOT NULL AND team2 IS NOT NULL
                    """
                ).fetchall()
                matching_rows = []
                for row in match_rows:
                    if not isinstance(row[1], str) or not isinstance(row[2], str):
                        continue
                    same_order = team_names_match(team1, row[1]) and team_names_match(
                        team2, row[2]
                    )
                    reverse_order = team_names_match(
                        team1, row[2]
                    ) and team_names_match(team2, row[1])
                    if same_order or reverse_order:
                        match_start_ts = _history_int(row[6])
                        if (
                            start_ts is not None
                            and match_start_ts is not None
                            and abs(start_ts - match_start_ts)
                            > LIVESCORE_MATCH_START_TOLERANCE_SEC
                        ):
                            continue
                        matching_rows.append((row, not same_order))
                match_rows = matching_rows

            mapped_row = None
            reverse_order = False
            if previous is not None and previous[0] is not None and match_rows:
                mapped_row = match_rows[0]
                same_order = team_names_match(team1, mapped_row[1]) and team_names_match(
                    team2, mapped_row[2]
                )
                reverse_order = not same_order and team_names_match(
                    team1, mapped_row[2]
                ) and team_names_match(team2, mapped_row[1])
                if not same_order and not reverse_order:
                    result["status"] = "CONFLICT"
                    mapped_row = None
            elif len(match_rows) == 1:
                mapped_row, reverse_order = match_rows[0]
            elif len(match_rows) > 1:
                result["status"] = "AMBIGUOUS"

            if mapped_row is not None:
                (
                    game_id,
                    match_team1,
                    match_team2,
                    match_status,
                    final1,
                    final2,
                    _match_start_ts,
                ) = mapped_row
                mapped_score1, mapped_score2 = score1, score2
                mapped_half1, mapped_half2 = half_time_score1, half_time_score2
                if reverse_order:
                    mapped_score1, mapped_score2 = mapped_score2, mapped_score1
                    mapped_half1, mapped_half2 = mapped_half2, mapped_half1
                result["game_id"] = str(game_id)
                result["team1"] = match_team1
                result["team2"] = match_team2
                if (
                    status == "FINISHED"
                    and str(match_status).upper() == "FINISHED"
                    and (final1 != mapped_score1 or final2 != mapped_score2)
                ):
                    result["status"] = "CONFLICT"
                else:
                    result["status"] = (
                        "RECONCILED" if status == "FINISHED" else "LINKED"
                    )
                    result["result_status"] = (
                        "FINISHED"
                        if str(match_status).upper() == "FINISHED"
                        else status
                    )
                    if str(match_status).upper() == "FINISHED":
                        result["score1"] = final1
                        result["score2"] = final2
                    else:
                        result["score1"] = mapped_score1
                        result["score2"] = mapped_score2
                        if status == "FINISHED":
                            if mapped_score1 is None or mapped_score2 is None:
                                raise ValueError(
                                    "Un score final complet est requis pour rapprocher le match"
                                )
                            total_goals = mapped_score1 + mapped_score2
                            went_to_sudden_death = int(
                                (mapped_score1 >= 5 and mapped_score2 >= 5)
                                or total_goals >= 10
                            )
                            connection.execute(
                                """
                                UPDATE matches_history
                                SET status = 'FINISHED',
                                    current_score1 = ?,
                                    current_score2 = ?,
                                    half_time_score1 = COALESCE(?, half_time_score1),
                                    half_time_score2 = COALESCE(?, half_time_score2),
                                    final_score1 = ?,
                                    final_score2 = ?,
                                    total_goals = ?,
                                    went_to_sudden_death = ?,
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE game_id = ?
                                """,
                                (
                                    mapped_score1,
                                    mapped_score2,
                                    mapped_half1,
                                    mapped_half2,
                                    mapped_score1,
                                    mapped_score2,
                                    total_goals,
                                    went_to_sudden_death,
                                    str(game_id),
                                ),
                            )
                            connection.execute(
                                """
                                UPDATE regulation_markets_history
                                SET status = 'FINISHED',
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE game_id = ?
                                """,
                                (str(game_id),),
                            )
                        elif status == "LIVE":
                            connection.execute(
                                """
                                UPDATE matches_history
                                SET status = 'LIVE',
                                    current_score1 = COALESCE(?, current_score1),
                                    current_score2 = COALESCE(?, current_score2),
                                    half_time_score1 = COALESCE(?, half_time_score1),
                                    half_time_score2 = COALESCE(?, half_time_score2),
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE game_id = ?
                                """,
                                (
                                    mapped_score1,
                                    mapped_score2,
                                    mapped_half1,
                                    mapped_half2,
                                    str(game_id),
                                ),
                            )

            connection.execute(
                """
                INSERT INTO livescore_events (
                    event_id, game_id, competition, team1, team2, start_ts,
                    status, score1, score2, half_time_score1, half_time_score2,
                    reconciliation_status, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(event_id) DO UPDATE SET
                    game_id = excluded.game_id,
                    competition = excluded.competition,
                    team1 = excluded.team1,
                    team2 = excluded.team2,
                    start_ts = excluded.start_ts,
                    status = excluded.status,
                    score1 = excluded.score1,
                    score2 = excluded.score2,
                    half_time_score1 = excluded.half_time_score1,
                    half_time_score2 = excluded.half_time_score2,
                    reconciliation_status = excluded.reconciliation_status,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    event_id,
                    result["game_id"],
                    str(event.get("competition") or ""),
                    team1,
                    team2,
                    start_ts,
                    status,
                    score1,
                    score2,
                    half_time_score1,
                    half_time_score2,
                    result["status"],
                ),
            )
        return result

    def record_exact_score_predictions(
        self,
        match: Mapping[str, Any],
        predictions: Iterable[Any],
    ) -> int:
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        phase = str(match.get("status", "")).upper()
        if game_id is None or phase not in ("PRE-MATCH", "LIVE"):
            raise ValueError("Match PRE-MATCH/LIVE requis pour enregistrer les scores exacts")

        rows = []
        hour = _history_int(match.get("hour_of_day"))
        if hour is None:
            hour = datetime.now().hour
        for prediction in predictions:
            if isinstance(prediction, Mapping):
                score = prediction.get("score")
                odds = _history_float(prediction.get("odds"))
                probability_pct = _history_float(
                    prediction.get(
                        "confidence_pct", prediction.get("probability_pct")
                    )
                )
            else:
                score = getattr(prediction, "score", None)
                odds = _history_float(getattr(prediction, "odds", None))
                probability_pct = _history_float(
                    getattr(prediction, "probability_pct", None)
                )
            if isinstance(score, str):
                score_parts = score.split("-", 1)
                if len(score_parts) == 2:
                    score = tuple(score_parts)
            if (
                not isinstance(score, tuple)
                or len(score) != 2
                or any((val := _history_int(value)) is None or val < 0 for value in score)
                or odds is None
                or odds <= 1
                or probability_pct is None
                or not 0 <= probability_pct <= 100
            ):
                continue
            rows.append(
                (
                    str(game_id),
                    phase,
                    int(score[0]),
                    int(score[1]),
                    odds,
                    probability_pct,
                    hour,
                )
            )

        if not rows:
            return 0
        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            connection.executemany(
                """
                INSERT INTO exact_score_predictions (
                    game_id, phase, predicted_score1, predicted_score2,
                    odds, probability_pct, hour_of_day, ai_displayed
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(
                    game_id, phase, predicted_score1, predicted_score2
                ) DO NOTHING
                """,
                rows,
            )
            return connection.total_changes

    def settle_exact_score_predictions(
        self, match: Mapping[str, Any]
    ) -> int:
        if str(match.get("status", "")).upper() != "FINISHED":
            raise ValueError("Les scores exacts ne peuvent être réglés qu'à FINISHED")
        score1 = _history_int(match.get("score1"))
        score2 = _history_int(match.get("score2"))
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        if score1 is None or score2 is None or game_id is None:
            raise ValueError("Score final invalide pour le règlement des scores exacts")

        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            cursor = connection.execute(
                """
                UPDATE exact_score_predictions
                SET prediction_status = CASE
                        WHEN predicted_score1 = ? AND predicted_score2 = ?
                        THEN 'WON' ELSE 'LOST'
                    END,
                    final_score1 = ?,
                    final_score2 = ?,
                    settled_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE game_id = ? AND prediction_status = 'PENDING'
                """,
                (score1, score2, score1, score2, str(game_id)),
            )
        return cursor.rowcount

    def settle_half_time_exact_score_predictions(
        self, match: Mapping[str, Any]
    ) -> int:
        if str(match.get("status", "")).upper() != "FINISHED":
            raise ValueError(
                "Les scores de mi-temps ne peuvent être réglés qu'à FINISHED"
            )
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        score_pair = _history_score_pair(match.get("half_time_score"))
        if score_pair is None:
            score1 = _history_int(match.get("half_time_score1"))
            score2 = _history_int(match.get("half_time_score2"))
            if score1 is not None and score2 is not None:
                score_pair = (score1, score2)
        if game_id is None or score_pair is None:
            return 0

        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            cursor = connection.execute(
                """
                UPDATE half_time_score_predictions
                SET prediction_status = CASE
                        WHEN predicted_score1 = ? AND predicted_score2 = ?
                        THEN 'WON' ELSE 'LOST'
                    END,
                    final_score1 = ?,
                    final_score2 = ?,
                    settled_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE game_id = ? AND prediction_status = 'PENDING'
                """,
                (*score_pair, *score_pair, str(game_id)),
            )
        return cursor.rowcount

    def record_ai_analysis(
        self, match: Mapping[str, Any], review: Mapping[str, Any]
    ) -> None:
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        phase = str(match.get("status", "")).upper()
        if game_id is None or not phase:
            raise ValueError("Match et phase requis pour enregistrer l'analyse IA")
        decision = review.get("decision")
        market_key = (
            decision.get("market_key")
            if isinstance(decision, Mapping)
            and isinstance(decision.get("market_key"), str)
            else None
        )
        reason = review.get("reason")
        review_json = json.dumps(review, ensure_ascii=False, separators=(",", ":"))
        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            connection.execute(
                """
                INSERT INTO ai_analysis_history (
                    game_id, phase, approved, market_key, reason, review_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, phase) DO UPDATE SET
                    approved = excluded.approved,
                    market_key = excluded.market_key,
                    reason = excluded.reason,
                    review_json = excluded.review_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    str(game_id),
                    phase,
                    int(review.get("approved") is True),
                    market_key,
                    str(reason) if reason is not None else None,
                    review_json,
                ),
            )
            diagnostics = review.get("ai_diagnostics")
            ollama_selection = next(
                (
                    item
                    for item in diagnostics
                    if isinstance(item, Mapping)
                    and str(item.get("provider", "")).casefold() == "ollama"
                    and item.get("status") == "sélection"
                ),
                None,
            ) if isinstance(diagnostics, (list, tuple)) else None
            if ollama_selection is not None:
                selected_key = ollama_selection.get("market_key")
                group_id = _history_int(ollama_selection.get("group_id"))
                event_type = _history_int(ollama_selection.get("event_type"))
                threshold = _history_float(ollama_selection.get("threshold"))
                if (
                    isinstance(selected_key, str)
                    and selected_key
                    and group_id is not None
                    and event_type is not None
                ):
                    connection.execute(
                        """
                        INSERT INTO ollama_prediction_feedback (
                            game_id, phase, market_key, group_id, event_type,
                            threshold, odds
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(game_id, phase) DO UPDATE SET
                            market_key = excluded.market_key,
                            group_id = excluded.group_id,
                            event_type = excluded.event_type,
                            threshold = excluded.threshold,
                            odds = excluded.odds,
                            picked_at = CURRENT_TIMESTAMP
                        WHERE ollama_prediction_feedback.outcome = 'PENDING'
                        """,
                        (
                            str(game_id),
                            phase,
                            selected_key,
                            group_id,
                            event_type,
                            threshold,
                            _history_float(ollama_selection.get("odds")),
                        ),
                    )

    def reconcile_pending_predictions(self) -> dict[str, Any]:
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            finished_matches = connection.execute(
                """
                SELECT game_id, team1, team2, final_score1, final_score2,
                       half_time_score1, half_time_score2
                FROM matches_history
                WHERE status = 'FINISHED'
                  AND final_score1 IS NOT NULL
                  AND final_score2 IS NOT NULL
                """
            ).fetchall()
            unmatched_finished_events = connection.execute(
                """
                SELECT event_id, competition, team1, team2, start_ts,
                       status, score1, score2, half_time_score1,
                       half_time_score2
                FROM livescore_events
                WHERE game_id IS NULL
                  AND status = 'FINISHED'
                  AND score1 IS NOT NULL
                  AND score2 IS NOT NULL
                """
            ).fetchall()
            uncertain = connection.execute(
                """
                SELECT COUNT(*) FROM sent_predictions
                WHERE delivery_status = 'SENDING'
                """
            ).fetchone()

        tickets = exact_scores = half_time_scores = 0
        settled_predictions: list[dict[str, Any]] = []
        for row in finished_matches:
            match = {
                "game_id": row[0],
                "team1": row[1],
                "team2": row[2],
                "status": "FINISHED",
                "score1": row[3],
                "score2": row[4],
                "half_time_score1": row[5],
                "half_time_score2": row[6],
            }
            match_results = self.settle_sent_predictions_with_results(match)
            tickets += len(match_results)
            settled_predictions.extend(match_results)
            exact_scores += self.settle_exact_score_predictions(match)
            half_time_scores += self.settle_half_time_exact_score_predictions(match)
        for row in unmatched_finished_events:
            result = self.record_livescore_event(
                {
                    "event_id": row[0],
                    "competition": row[1],
                    "team1": row[2],
                    "team2": row[3],
                    "start_ts": row[4],
                    "status": row[5],
                    "score1": row[6],
                    "score2": row[7],
                    "half_time_score1": row[8],
                    "half_time_score2": row[9],
                }
            )
            if (
                result.get("status") != "RECONCILED"
                or result.get("result_status") != "FINISHED"
                or result.get("game_id") is None
            ):
                continue
            match = {
                "game_id": result["game_id"],
                "team1": result.get("team1", row[2]),
                "team2": result.get("team2", row[3]),
                "status": "FINISHED",
                "score1": result["score1"],
                "score2": result["score2"],
                "half_time_score1": row[8],
                "half_time_score2": row[9],
            }
            match_results = self.settle_sent_predictions_with_results(match)
            tickets += len(match_results)
            settled_predictions.extend(match_results)
            exact_scores += self.settle_exact_score_predictions(match)
            half_time_scores += self.settle_half_time_exact_score_predictions(match)
        return {
            "tickets": tickets,
            "exact_scores": exact_scores,
            "half_time_scores": half_time_scores,
            "ambiguous_deliveries": int(uncertain[0] if uncertain else 0),
            "settled_predictions": settled_predictions,
        }

    def record_live_signal_snapshot(
        self,
        match: Mapping[str, Any],
        *,
        trigger_time_sec: float | None,
        score1_at_trigger: int | None,
        score2_at_trigger: int | None,
        drop_pct: float,
        market_key: str,
        market_label: str,
        odds_at_trigger: float,
        estimated_prob: float | None,
        group_id: int | None = None,
        event_type: int | None = None,
        threshold: float | None = None,
    ) -> int:
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        drop = _history_float(drop_pct)
        odds = _history_float(odds_at_trigger)
        probability = (
            None if estimated_prob is None else _history_float(estimated_prob)
        )
        if (
            game_id is None
            or not market_key
            or not market_label
            or drop is None
            or drop <= 0
            or odds is None
            or odds <= 1
            or (probability is not None and not 0 <= probability <= 1)
        ):
            raise ValueError("Instantané de signal LIVE invalide")

        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            cursor = connection.execute(
                """
                INSERT INTO live_signal_snapshots (
                    game_id, match_number, team1, team2, trigger_time_sec,
                    score1_at_trigger, score2_at_trigger, drop_pct, market_key,
                    market_label, odds_at_trigger, estimated_prob, approved,
                    group_id, event_type, threshold
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    str(game_id),
                    (
                        None
                        if match.get("match_number", match.get("dopInfo")) is None
                        else str(match.get("match_number", match.get("dopInfo")))
                    ),
                    match.get("team1"),
                    match.get("team2"),
                    _history_float(trigger_time_sec),
                    _history_int(score1_at_trigger),
                    _history_int(score2_at_trigger),
                    drop,
                    market_key,
                    market_label,
                    odds,
                    probability,
                    _history_int(group_id),
                    _history_int(event_type),
                    _history_float(threshold),
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite n'a pas retourné l'identifiant du signal")
            return int(cursor.lastrowid)

    def update_live_signal_snapshot(
        self,
        snapshot_id: int,
        *,
        estimated_prob: float | None = None,
        approved: bool | None = None,
    ) -> None:
        probability = (
            None if estimated_prob is None else _history_float(estimated_prob)
        )
        if probability is not None and not 0 <= probability <= 1:
            raise ValueError("La probabilité estimée doit être comprise entre 0 et 1")
        if approved is None and estimated_prob is None:
            raise ValueError("Aucune mise à jour d'instantané n'a été fournie")

        updates = []
        values: list[Any] = []
        if estimated_prob is not None:
            updates.append("estimated_prob = ?")
            values.append(probability)
        if approved is not None:
            updates.append("approved = ?")
            values.append(int(approved))
        values.append(snapshot_id)
        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            cursor = connection.execute(
                "UPDATE live_signal_snapshots SET "
                + ", ".join(updates)
                + " WHERE id = ?",
                values,
            )
        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Instantané LIVE {snapshot_id} introuvable pour mise à jour"
            )

    def settle_live_signal_snapshots(
        self, match: Mapping[str, Any]
    ) -> int:
        if str(match.get("status", "")).upper() != "FINISHED":
            raise ValueError("Les signaux LIVE ne peuvent être réglés qu'à FINISHED")
        score1 = _history_int(match.get("score1"))
        score2 = _history_int(match.get("score2"))
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        if score1 is None or score2 is None or game_id is None:
            raise ValueError("Score final invalide pour le règlement du signal LIVE")

        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            snapshots = connection.execute(
                """
                SELECT id, market_key, group_id, event_type, threshold
                FROM live_signal_snapshots
                WHERE game_id = ? AND outcome = 'PENDING'
                """,
                (str(game_id),),
            ).fetchall()
            updates = [
                (
                    self._prediction_result(
                        group_id,
                        event_type,
                        threshold,
                        score1,
                        score2,
                        market_key=market_key,
                    ),
                    score1,
                    score2,
                    snapshot_id,
                )
                for snapshot_id, market_key, group_id, event_type, threshold in snapshots
            ]
            connection.executemany(
                """
                UPDATE live_signal_snapshots
                SET outcome = ?, final_score1 = ?, final_score2 = ?
                WHERE id = ? AND outcome = 'PENDING'
                """,
                updates,
            )
        return len(updates)

    def get_live_signal_statistics(self) -> dict[str, int | float | None]:
        try:
            with closing(self._connect(self.db_path, timeout=5)) as connection:
                row = connection.execute(
                    """
                    SELECT COUNT(*),
                           SUM(approved = 1),
                           SUM(approved = 1 AND outcome = 'WON'),
                           SUM(approved = 1 AND outcome = 'LOST'),
                           SUM(approved = 1 AND outcome = 'VOID'),
                           SUM(approved = 1 AND outcome = 'PENDING')
                    FROM live_signal_snapshots
                    """
                ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error).lower():
                raise
            row = (0, 0, 0, 0, 0, 0)
        detected, sent, wins, losses, voids, pending = row or (0, 0, 0, 0, 0, 0)
        wins = int(wins or 0)
        losses = int(losses or 0)
        settled = wins + losses
        return {
            "detected": int(detected or 0),
            "sent": int(sent or 0),
            "won": wins,
            "lost": losses,
            "void": int(voids or 0),
            "pending": int(pending or 0),
            "win_rate_pct": wins / settled * 100 if settled else None,
        }

    def get_cycle_statistics(self, hour_of_day: int | None = None) -> dict[str, Any]:
        current_hour = datetime.now().hour if hour_of_day is None else hour_of_day
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            recent = connection.execute(
                """
                SELECT total_goals, went_to_sudden_death
                FROM matches_history
                WHERE total_goals IS NOT NULL
                ORDER BY updated_at DESC, game_id DESC
                LIMIT 15
                """
            ).fetchall()
            hour_rows = connection.execute(
                """
                SELECT went_to_sudden_death
                FROM matches_history
                WHERE hour_of_day = ? AND total_goals IS NOT NULL
                """,
                (current_hour,),
            ).fetchall()

        recent_count = len(recent)
        recent_sudden = sum(bool(row[1]) for row in recent)
        hour_count = len(hour_rows)
        hour_sudden = sum(bool(row[0]) for row in hour_rows)
        short_count = sum(row[0] <= 7 for row in recent)
        over_count = sum(row[0] >= 9 for row in recent)

        if recent and (recent_sudden > 0 or over_count > recent_count / 2):
            regime = "CYCLE PROLONGATIONS (Over / Mort Subite)"
        elif recent and short_count > recent_count / 2:
            regime = "CYCLE COURT (Under)"
        else:
            regime = "CYCLE MIXTE"

        return {
            "regime": regime,
            "recent_count": recent_count,
            "recent_sudden_death_pct": (
                recent_sudden / recent_count * 100 if recent_count else 0.0
            ),
            "recent_average_goals": (
                sum(row[0] for row in recent) / recent_count if recent_count else None
            ),
            "current_hour": current_hour,
            "hour_match_count": hour_count,
            "hour_sudden_death_pct": (
                hour_sudden / hour_count * 100 if hour_count else 0.0
            ),
        }

    def get_recent_matches(self, limit: int = 15) -> list[tuple[Any, ...]]:
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            return connection.execute(
                """
                SELECT game_id, match_number, team1, final_score1, final_score2,
                       team2, total_goals, went_to_sudden_death, updated_at
                FROM matches_history
                WHERE total_goals IS NOT NULL
                ORDER BY updated_at DESC, game_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def get_match_count(self) -> int:
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            result = connection.execute(
                "SELECT COUNT(*) FROM matches_history"
            ).fetchone()
        return int(result[0] if result is not None else 0)

    def get_finished_match_count(self, sport_id: int) -> int:
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            result = connection.execute(
                """
                SELECT COUNT(*)
                FROM matches_history
                WHERE sport_id = ?
                  AND status = 'FINISHED'
                  AND team1 IS NOT NULL
                  AND team2 IS NOT NULL
                  AND final_score1 IS NOT NULL
                  AND final_score2 IS NOT NULL
                  AND start_ts IS NOT NULL
                """,
                (sport_id,),
            ).fetchone()
        return int(result[0] if result is not None else 0)

    def get_team_finished_match_counts(
        self,
        team_names: tuple[str, str],
        before_ts: int,
        sport_id: int = 1,
    ) -> dict[str, int]:
        normalized_names = tuple(normalize_team_name(name) for name in team_names)
        counts = dict.fromkeys(normalized_names, 0)
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            rows = connection.execute(
                """
                SELECT team1, team2
                FROM matches_history
                WHERE sport_id = ?
                  AND status = 'FINISHED'
                  AND final_score1 IS NOT NULL
                  AND final_score2 IS NOT NULL
                  AND start_ts < ?
                """,
                (sport_id, before_ts),
            ).fetchall()
        for team1, team2 in rows:
            normalized_team1 = normalize_team_name(str(team1 or ""))
            normalized_team2 = normalize_team_name(str(team2 or ""))
            for name in counts:
                if name and name in (normalized_team1, normalized_team2):
                    counts[name] += 1
        return counts

    def has_sent_prediction(
        self, game_id: str | int, phase: str | None = "LIVE"
    ) -> bool:
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            if phase is None:
                row = connection.execute(
                    "SELECT 1 FROM sent_predictions WHERE game_id = ?",
                    (str(game_id),),
                ).fetchone()
                return row is not None
            normalized_phase = str(phase).upper()
            if normalized_phase not in ("LIVE", "PRE-MATCH"):
                raise ValueError("Phase de pronostic invalide")
            row = connection.execute(
                "SELECT 1 FROM sent_predictions WHERE game_id = ? AND phase = ?",
                (str(game_id), normalized_phase),
            ).fetchone()
        return row is not None

    def has_sent_any_prediction(self, game_id: str | int) -> bool:
        return self.has_sent_prediction(game_id, phase=None)

    def get_reserved_predictions(
        self, game_id: str | int, phase: str
    ) -> list[dict[str, Any]]:
        normalized_phase = str(phase).upper()
        if normalized_phase not in ("LIVE", "PRE-MATCH"):
            raise ValueError("Phase de pronostic invalide")
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            rows = connection.execute(
                """
                SELECT market_key, market_label, group_id, delivery_status
                FROM sent_predictions
                WHERE game_id = ? AND phase = ?
                  AND delivery_status IN ('SENDING', 'SENT')
                ORDER BY id
                """,
                (str(game_id), normalized_phase),
            ).fetchall()
        return [
            {
                "market_key": row[0],
                "market_label": row[1],
                "group_id": row[2],
                "delivery_status": row[3],
            }
            for row in rows
        ]

    def get_reserved_predictions_for_teams(
        self,
        team1: str,
        team2: str,
        phase: str,
        *,
        start_ts: int | None = None,
        lookback_hours: int = 36,
    ) -> list[dict[str, Any]]:
        """Retourne les tickets déjà réservés/envoyés pour la même affiche (quel que soit le game_id)."""
        t1 = str(team1 or "").strip().casefold()
        t2 = str(team2 or "").strip().casefold()
        if not t1 or not t2:
            return []
        normalized_phase = str(phase).upper()
        if normalized_phase not in ("LIVE", "PRE-MATCH"):
            raise ValueError("Phase de pronostic invalide")
        window_expr = f"-{max(1, int(lookback_hours))} hours"
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            if isinstance(start_ts, (int, float)) and not isinstance(start_ts, bool) and start_ts > 0:
                rows = connection.execute(
                    """
                    SELECT sp.market_key, sp.market_label, sp.group_id, sp.delivery_status, sp.game_id
                    FROM sent_predictions sp
                    JOIN matches_history mh ON mh.game_id = sp.game_id
                    WHERE sp.phase = ?
                      AND sp.delivery_status IN ('SENDING', 'SENT')
                      AND (
                          (LOWER(TRIM(mh.team1)) = ? AND LOWER(TRIM(mh.team2)) = ?)
                          OR (LOWER(TRIM(mh.team1)) = ? AND LOWER(TRIM(mh.team2)) = ?)
                      )
                      AND (
                          (mh.start_ts IS NOT NULL AND ABS(mh.start_ts - ?) <= 86400)
                          OR mh.updated_at >= datetime('now', ?)
                      )
                    ORDER BY sp.id
                    """,
                    (normalized_phase, t1, t2, t2, t1, int(start_ts), window_expr),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT sp.market_key, sp.market_label, sp.group_id, sp.delivery_status, sp.game_id
                    FROM sent_predictions sp
                    JOIN matches_history mh ON mh.game_id = sp.game_id
                    WHERE sp.phase = ?
                      AND sp.delivery_status IN ('SENDING', 'SENT')
                      AND (
                          (LOWER(TRIM(mh.team1)) = ? AND LOWER(TRIM(mh.team2)) = ?)
                          OR (LOWER(TRIM(mh.team1)) = ? AND LOWER(TRIM(mh.team2)) = ?)
                      )
                      AND mh.updated_at >= datetime('now', ?)
                    ORDER BY sp.id
                    """,
                    (normalized_phase, t1, t2, t2, t1, window_expr),
                ).fetchall()
        return [
            {
                "market_key": row[0],
                "market_label": row[1],
                "group_id": row[2],
                "delivery_status": row[3],
                "game_id": row[4],
            }
            for row in rows
        ]

    def reserve_sent_prediction(
        self,
        match: Mapping[str, Any],
        decision: Mapping[str, Any],
    ) -> bool:
        if str(match.get("status", "")).upper() not in ("LIVE", "PRE-MATCH"):
            raise ValueError(
                "Un ticket ne peut être enregistré que pour un match LIVE ou PRE-MATCH"
            )
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        phase = str(match.get("status", "")).upper()
        group_id = _history_int(decision.get("group_id"))
        event_type = _history_int(decision.get("event_type"))
        odds = _history_float(decision.get("odds"))
        confidence = _history_float(decision.get("confidence_pct"))
        market_key = decision.get("market_key")
        label = decision.get("label")
        if (
            game_id is None
            or not isinstance(market_key, str)
            or not market_key
            or not isinstance(label, str)
            or not label
            or group_id is None
            or event_type is None
            or odds is None
            or odds <= 1
            or confidence is None
            or not 0 <= confidence <= 100
        ):
            raise ValueError("Informations du ticket invalides")

        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            cursor = connection.execute(
                """
                INSERT INTO sent_predictions (
                    game_id, phase, market_key, market_label, group_id,
                    event_type, threshold, odds, confidence_pct, delivery_status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'SENDING')
                ON CONFLICT(game_id, phase, market_key) DO NOTHING
                """,
                (
                    str(game_id),
                    phase,
                    market_key,
                    label,
                    group_id,
                    event_type,
                    _history_float(decision.get("threshold")),
                    odds,
                    confidence,
                ),
            )
        return cursor.rowcount == 1

    def mark_prediction_sent(
        self,
        game_id: str | int,
        phase: str = "LIVE",
        market_key: str | None = None,
    ) -> None:
        normalized_phase = str(phase).upper()
        if normalized_phase not in ("LIVE", "PRE-MATCH"):
            raise ValueError("Phase de pronostic invalide")
        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            cursor = connection.execute(
                """
                UPDATE sent_predictions
                SET delivery_status = 'SENT'
                WHERE game_id = ? AND phase = ? AND delivery_status = 'SENDING'
                  AND (? IS NULL OR market_key = ?)
                """,
                (str(game_id), normalized_phase, market_key, market_key),
            )
        if cursor.rowcount < 1:
            raise RuntimeError(
                f"Impossible de confirmer l'envoi du ticket du match {game_id}"
            )

    def settle_sent_predictions(self, match: Mapping[str, Any]) -> int:
        return len(self.settle_sent_predictions_with_results(match))

    def settle_sent_predictions_with_results(
        self, match: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        if str(match.get("status", "")).upper() != "FINISHED":
            raise ValueError("Les tickets ne peuvent être réglés qu'à FINISHED")
        score1 = _history_int(match.get("score1"))
        score2 = _history_int(match.get("score2"))
        game_id = match.get("game_id", match.get("gameId", match.get("id")))
        if score1 is None or score2 is None or game_id is None:
            raise ValueError("Score final invalide pour le règlement du ticket")
        external_context = match.get("external_context")
        api_context = (
            external_context.get("api_football")
            if isinstance(external_context, Mapping)
            else None
        )
        yellow_cards = (
            api_context.get("yellow_cards")
            if isinstance(api_context, Mapping)
            and api_context.get("yellow_cards_verified") is True
            else None
        )
        var_intervention = (
            api_context.get("var_intervention")
            if isinstance(api_context, Mapping)
            and api_context.get("var_verified") is True
            else None
        )
        fixture_statistics = (
            api_context.get("fixture_statistics")
            if isinstance(api_context, Mapping)
            else None
        )
        fixture_statistics_verified = (
            api_context.get("fixture_statistics_verified")
            if isinstance(api_context, Mapping)
            else None
        )

        ht_pair = _history_score_pair(match.get("half_time_score"))
        ht1 = _history_int(match.get("half_time_score1"))
        ht2 = _history_int(match.get("half_time_score2"))
        if ht_pair is not None and (ht1 is None or ht2 is None):
            ht1, ht2 = ht_pair
        league_name = match.get("league_name") or match.get("competition")
        if not isinstance(league_name, str) or not league_name.strip():
            league_name = None
        else:
            league_name = league_name.strip()

        with closing(self._connect(self.db_path, timeout=5)) as connection, connection:
            mh_cols = {
                row[1]
                for row in connection.execute("PRAGMA table_info(matches_history)")
            }
            if (ht1 is None or ht2 is None or league_name is None) and "half_time_score1" in mh_cols:
                extra_col = ", league_name" if "league_name" in mh_cols else ", NULL AS league_name"
                mh_row = connection.execute(
                    f"SELECT half_time_score1, half_time_score2{extra_col} FROM matches_history WHERE game_id = ?",
                    (str(game_id),),
                ).fetchone()
                if mh_row is not None:
                    if ht1 is None or ht2 is None:
                        ht1 = _history_int(mh_row[0])
                        ht2 = _history_int(mh_row[1])
                    if league_name is None and isinstance(mh_row[2], str) and mh_row[2].strip():
                        league_name = mh_row[2].strip()

            predictions = connection.execute(
                """
                SELECT id, market_key, market_label, group_id, event_type, threshold,
                       odds
                FROM sent_predictions
                WHERE game_id = ? AND delivery_status = 'SENT'
                  AND prediction_status = 'PENDING'
                """,
                (str(game_id),),
            ).fetchall()
            settlement_updates = [
                (
                    self._prediction_result(
                        group_id,
                        event_type,
                        threshold,
                        score1,
                        score2,
                        market_key=market_key,
                        market_label=market_label,
                        yellow_cards=yellow_cards,
                        var_intervention=var_intervention,
                        fixture_statistics=fixture_statistics,
                        fixture_statistics_verified=fixture_statistics_verified,
                        half_time_score1=ht1,
                        half_time_score2=ht2,
                    ),
                    score1,
                    score2,
                    prediction_id,
                )
                for (
                    prediction_id,
                    market_key,
                    market_label,
                    group_id,
                    event_type,
                    threshold,
                    _odds,
                ) in predictions
            ]
            settled_results = [
                {
                    "game_id": str(game_id),
                    "team1": str(match.get("team1") or ""),
                    "team2": str(match.get("team2") or ""),
                    "league_name": league_name or "",
                    "half_time_score1": ht1,
                    "half_time_score2": ht2,
                    "market_key": prediction[1],
                    "market_label": prediction[2],
                    "odds": prediction[6],
                    "prediction_status": update[0],
                    "final_score1": update[1],
                    "final_score2": update[2],
                }
                for prediction, update in zip(predictions, settlement_updates)
                if update[0] is not None
            ]
            updates = [
                update
                for update in settlement_updates
                if update[0] is not None
            ]
            connection.executemany(
                """
                UPDATE sent_predictions
                SET prediction_status = ?, final_score1 = ?, final_score2 = ?,
                    settled_at = CURRENT_TIMESTAMP
                WHERE id = ? AND delivery_status = 'SENT'
                  AND prediction_status = 'PENDING'
                """,
                updates,
            )
            ollama_predictions = connection.execute(
                """
                SELECT game_id, phase, market_key, group_id, event_type, threshold
                FROM ollama_prediction_feedback
                WHERE game_id = ? AND outcome = 'PENDING'
                """,
                (str(game_id),),
            ).fetchall()
            ollama_settlement_updates = [
                (
                    self._prediction_result(
                        group_id,
                        event_type,
                        threshold,
                        score1,
                        score2,
                        market_key=market_key,
                        yellow_cards=yellow_cards,
                        var_intervention=var_intervention,
                        fixture_statistics=fixture_statistics,
                        fixture_statistics_verified=fixture_statistics_verified,
                        half_time_score1=ht1,
                        half_time_score2=ht2,
                    ),
                    score1,
                    score2,
                    ollama_game_id,
                    ollama_phase,
                )
                for (
                    ollama_game_id,
                    ollama_phase,
                    market_key,
                    group_id,
                    event_type,
                    threshold,
                ) in ollama_predictions
            ]
            ollama_updates = [
                update
                for update in ollama_settlement_updates
                if update[0] is not None
            ]
            connection.executemany(
                """
                UPDATE ollama_prediction_feedback
                SET outcome = ?, final_score1 = ?, final_score2 = ?,
                    settled_at = CURRENT_TIMESTAMP
                WHERE game_id = ? AND phase = ? AND outcome = 'PENDING'
                """,
                ollama_updates,
            )
        return settled_results

    @staticmethod
    def _prediction_result(
        group_id: int,
        event_type: int,
        threshold: float | None,
        score1: int,
        score2: int,
        market_key: str | None = None,
        market_label: str | None = None,
        yellow_cards: Mapping[str, Any] | None = None,
        var_intervention: bool | None = None,
        fixture_statistics: Mapping[str, Any] | None = None,
        fixture_statistics_verified: Mapping[str, Any] | None = None,
        half_time_score1: int | None = None,
        half_time_score2: int | None = None,
    ) -> str | None:
        normalized_key = (market_key or "").casefold()
        if normalized_key.startswith("ht-total:"):
            if half_time_score1 is None or half_time_score2 is None:
                return None
            parts = normalized_key.split(":")
            if len(parts) != 3 or parts[1] not in {"over", "under"}:
                return "VOID"
            try:
                line = float(parts[2])
            except ValueError:
                return "VOID"
            ht_total = half_time_score1 + half_time_score2
            if ht_total == line:
                return "VOID"
            won = ht_total > line if parts[1] == "over" else ht_total < line
            return "WON" if won else "LOST"
        if normalized_key.startswith("goal-range:"):
            parts = normalized_key.split(":")
            if len(parts) != 4 or parts[3] not in {"yes", "no"}:
                return "VOID"
            try:
                low, high = int(parts[1]), int(parts[2])
            except ValueError:
                return "VOID"
            total = score1 + score2
            in_range = low <= total <= high
            won = in_range if parts[3] == "yes" else not in_range
            return "WON" if won else "LOST"
        if normalized_key.startswith("yellow-cards:"):
            if not isinstance(yellow_cards, Mapping):
                return None
            parts = normalized_key.split(":")
            if len(parts) != 4 or parts[1] not in {"match", "team1", "team2"}:
                return None
            if parts[2] not in {"over", "under"}:
                return None
            try:
                line = float(parts[3])
            except ValueError:
                return None
            if not math.isfinite(line) or line < 0:
                return None
            if parts[1] == "match":
                card_count = _history_int(yellow_cards.get("team1"))
                second_team_count = _history_int(yellow_cards.get("team2"))
                if card_count is None or second_team_count is None:
                    return None
                card_count += second_team_count
            else:
                card_count = _history_int(yellow_cards.get(parts[1]))
                if card_count is None:
                    return None
            if card_count == line:
                return "VOID"
            won = card_count > line if parts[2] == "over" else card_count < line
            return "WON" if won else "LOST"
        if normalized_key.startswith(("corners:", "fouls:")):
            parts = normalized_key.split(":")
            metric = parts[0]
            if (
                len(parts) != 4
                or parts[1] not in {"match", "team1", "team2"}
                or parts[2] not in {"over", "under"}
                or not isinstance(fixture_statistics, Mapping)
                or not isinstance(fixture_statistics_verified, Mapping)
                or fixture_statistics_verified.get(metric) is not True
            ):
                return None
            try:
                line = float(parts[3])
            except ValueError:
                return None
            if not math.isfinite(line) or line < 0:
                return None
            metric_statistics = fixture_statistics.get(metric)
            if not isinstance(metric_statistics, Mapping):
                return None
            first_count = _history_int(metric_statistics.get("team1"))
            second_count = _history_int(metric_statistics.get("team2"))
            if first_count is None or second_count is None:
                return None
            count = (
                first_count + second_count
                if parts[1] == "match"
                else first_count
                if parts[1] == "team1"
                else second_count
            )
            if count == line:
                return "VOID"
            won = count > line if parts[2] == "over" else count < line
            return "WON" if won else "LOST"
        if normalized_key in {"var:yes", "var:no"}:
            if not isinstance(var_intervention, bool):
                return None
            predicted_intervention = normalized_key == "var:yes"
            return (
                "WON"
                if var_intervention == predicted_intervention
                else "LOST"
            )
        if group_id == 1:
            won = {
                1: score1 > score2,
                2: score1 == score2,
                3: score2 > score1,
            }.get(event_type)
            if won is None:
                return "VOID"
            return "WON" if won else "LOST"
        if group_id == 19 and (
            (market_key or "").casefold().startswith("btts:")
            or "les deux équipes marquent" in (market_label or "").casefold()
            or "les deux equipes marquent" in (market_label or "").casefold()
            or "both teams to score" in (market_label or "").casefold()
        ):
            key_outcome = (market_key or "").rsplit(":", 1)[-1].casefold()
            event_outcome = {
                180: "oui",
                181: "non",
                1: "oui",
                2: "non",
            }.get(event_type)
            if (
                key_outcome in {"oui", "yes", "true"}
                and event_outcome is not None
                and event_outcome != "oui"
            ) or (
                key_outcome in {"non", "no", "false"}
                and event_outcome is not None
                and event_outcome != "non"
            ):
                return "VOID"
            if key_outcome in {"oui", "yes", "true"}:
                predicted_btts = True
            elif key_outcome in {"non", "no", "false"}:
                predicted_btts = False
            elif event_outcome == "oui":
                predicted_btts = True
            elif event_outcome == "non":
                predicted_btts = False
            else:
                return "VOID"
            actual_btts = score1 > 0 and score2 > 0
            return "WON" if actual_btts == predicted_btts else "LOST"
        if group_id == 8:
            won = {
                4: score1 >= score2,
                5: score1 != score2,
                6: score2 >= score1,
            }.get(event_type)
            if won is None:
                return "VOID"
            return "WON" if won else "LOST"
        if group_id == 2 and threshold is not None:
            difference = (
                score1 + threshold - score2
                if event_type == 7
                else score2 + threshold - score1
                if event_type == 8
                else None
            )
            if difference is not None:
                if difference == 0:
                    return "VOID"
                return "WON" if difference > 0 else "LOST"
        if group_id == 17 and threshold is not None:
            total = score1 + score2
            if event_type == 9:
                if total == threshold:
                    return "VOID"
                return "WON" if total > threshold else "LOST"
            if event_type == 10:
                if total == threshold:
                    return "VOID"
                return "WON" if total < threshold else "LOST"
        if group_id == 19 and threshold is not None:
            return "VOID"
        if group_id in (15, 62) and threshold is not None:
            team_score = score1 if group_id == 15 else score2
            if event_type in (11, 13):
                if team_score == threshold:
                    return "VOID"
                return "WON" if team_score > threshold else "LOST"
            if event_type in (12, 14):
                if team_score == threshold:
                    return "VOID"
                return "WON" if team_score < threshold else "LOST"
        if group_id in (1094, 21, 65, 2769) or (
            (market_key or "").casefold().startswith("extra-penalties:")
            and event_type in (2210, 2211, 180, 181)
        ):
            total = score1 + score2
            went_to_sudden_death = (score1 >= 5 and score2 >= 5) or total >= 10
            if event_type in (2210, 180):
                return "WON" if went_to_sudden_death else "LOST"
            if event_type in (2211, 181):
                return "WON" if not went_to_sudden_death else "LOST"

        # ── Group 14: Les deux équipes marquent (BTTS) ─────────────────────
        # event_type 183 = Oui, event_type 182 = Non
        if group_id == 14:
            btts = (score1 > 0 and score2 > 0)
            if event_type == 183:
                return "WON" if btts else "LOST"
            if event_type == 182:
                return "WON" if not btts else "LOST"

        # ── Group 2270: Total pair / impair ───────────────────────────────
        # event_type 2511 = Pair, event_type 2512 = Impair
        if group_id == 2270:
            total = score1 + score2
            is_even = (total % 2 == 0)
            if event_type == 2511:
                return "WON" if is_even else "LOST"
            if event_type == 2512:
                return "WON" if not is_even else "LOST"

        # ── Group 2866 & 2867: Équipe gagne sans prendre de but (Clean sheet win)
        # 2866: Équipe 1 (200=Oui, 205=Non)
        # 2867: Équipe 2 (195=Oui, 210=Non)
        if group_id == 2866:
            clean_win = (score1 > score2 and score2 == 0)
            if event_type == 200:
                return "WON" if clean_win else "LOST"
            if event_type == 205:
                return "WON" if not clean_win else "LOST"
        if group_id == 2867:
            clean_win = (score2 > score1 and score1 == 0)
            if event_type == 195:
                return "WON" if clean_win else "LOST"
            if event_type == 210:
                return "WON" if not clean_win else "LOST"

        # ── Group 776: Équipe marque ses penalties ────────────────────────
        # 1422 / 1423 : Équipe 1 (Plus / Moins de 4.5 ou 4 penalties marqués)
        # 1424 / 1425 : Équipe 2 (Plus / Moins de 4.5 ou 4 penalties marqués)
        if group_id == 776:
            thresh = 3.5 if threshold is None else threshold
            if event_type == 1422:
                return "WON" if score1 > thresh else "LOST"
            if event_type == 1423:
                return "WON" if score1 < thresh else "LOST"
            if event_type == 1424:
                return "WON" if score2 > thresh else "LOST"
            if event_type == 1425:
                return "WON" if score2 < thresh else "LOST"

        return "VOID"

    def get_prediction_statistics(self) -> dict[str, int | float | None]:
        with closing(self._connect(self.db_path, timeout=5)) as connection:
            row = connection.execute(
                """
                SELECT COUNT(*),
                       SUM(prediction_status = 'WON'),
                       SUM(prediction_status = 'LOST'),
                       SUM(prediction_status = 'VOID'),
                       SUM(prediction_status = 'PENDING')
                FROM sent_predictions
                WHERE delivery_status = 'SENT'
                """
            ).fetchone()
            uncertain_row = connection.execute(
                """
                SELECT COUNT(*) FROM sent_predictions
                WHERE delivery_status = 'SENDING'
                """
            ).fetchone()
        total, wins, losses, voids, pending = row or (0, 0, 0, 0, 0)
        wins = int(wins or 0)
        losses = int(losses or 0)
        settled = wins + losses
        return {
            "sent": int(total or 0),
            "won": wins,
            "lost": losses,
            "void": int(voids or 0),
            "pending": int(pending or 0),
            "delivery_uncertain": int(
                uncertain_row[0] if uncertain_row is not None else 0
            ),
            "win_rate_pct": wins / settled * 100 if settled else None,
        }


def _history_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _history_score_pair(value: Any) -> tuple[int, int] | None:
    if isinstance(value, Mapping):
        pairs = (
            ("S1", "S2"),
            ("score1", "score2"),
            ("scoreOpp1", "scoreOpp2"),
            ("home", "away"),
            ("team1", "team2"),
        )
        for left_key, right_key in pairs:
            left = _history_int(value.get(left_key))
            right = _history_int(value.get(right_key))
            if left is not None and right is not None and left >= 0 and right >= 0:
                return left, right
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        left = _history_int(value[0])
        right = _history_int(value[1])
        if left is not None and right is not None and left >= 0 and right >= 0:
            return left, right
        return None
    if isinstance(value, str):
        parts = value.strip().replace(":", "-").split("-", 1)
        if len(parts) == 2:
            left = _history_int(parts[0].strip())
            right = _history_int(parts[1].strip())
            if left is not None and right is not None and left >= 0 and right >= 0:
                return left, right
    return None


def _history_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


