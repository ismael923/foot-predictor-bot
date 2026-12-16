"""Variables pré-match calculées depuis l'historique football local."""

from __future__ import annotations

import math
import sqlite3
import threading
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from livescore_results import normalize_team_name
from src.config import HISTORY_DB_PATH

RECENT_MATCH_LIMIT = 5
MODEL_FORM_WINDOW = 8
MIN_TEAM_MATCHES = 3
MODEL_GOALS_FALLBACK = 1.4
ELO_INITIAL_RATING = 1500.0
ELO_HOME_ADVANTAGE = 60.0
ELO_K_FACTOR = 20.0
ELO_SCALE = 400.0
_OU_CACHE_LOCK = threading.Lock()
_OU_SNAPSHOT_CACHE: dict[
    str, tuple[tuple[int, int, int, int], dict[str, Any]]
] = {}
_MAX_CACHED_DATABASES = 4


def _db_file_signature(db_path: Path) -> tuple[int, int, int, int]:
    """Retourne (mtime_ns, size, wal_mtime_ns, wal_size) pour invalider le cache."""
    db_stat = db_path.stat()
    wal_path = Path(f"{db_path}-wal")
    try:
        wal_stat = wal_path.stat()
        wal_sig = (wal_stat.st_mtime_ns, wal_stat.st_size)
    except OSError:
        wal_sig = (0, 0)
    return (db_stat.st_mtime_ns, db_stat.st_size, wal_sig[0], wal_sig[1])


def _load_ou_history_snapshot(history_path: Path) -> dict[str, Any]:
    """Charge et met en cache les matchs terminés et l'état Elo pour O/U 2.5."""
    resolved = history_path.resolve()
    cache_key = str(resolved)
    signature = _db_file_signature(resolved)
    with _OU_CACHE_LOCK:
        cached = _OU_SNAPSHOT_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]

    database_uri = f"{resolved.as_uri()}?mode=ro"
    parsed_rows: list[tuple[str, str, str, int, str, int, int]] = []
    recent_samples: defaultdict[str, deque[tuple[int, int]]] = defaultdict(
        lambda: deque(maxlen=RECENT_MATCH_LIMIT)
    )
    model_samples: defaultdict[str, deque[tuple[int, int]]] = defaultdict(
        lambda: deque(maxlen=MODEL_FORM_WINDOW)
    )
    elo_ratings: dict[str, float] = defaultdict(lambda: ELO_INITIAL_RATING)
    game_ids: set[str] = set()
    max_start_ts = -1
    max_updated_at = ""

    with closing(sqlite3.connect(database_uri, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT game_id, team1, team2, start_ts, updated_at,
                   final_score1, final_score2
            FROM matches_history
            WHERE sport_id = 1
              AND status = 'FINISHED'
              AND final_score1 IS NOT NULL
              AND final_score2 IS NOT NULL
              AND start_ts IS NOT NULL
              AND updated_at IS NOT NULL
            ORDER BY start_ts ASC, updated_at ASC, game_id ASC
            """
        )
        for row in rows:
            first = normalize_team_name(str(row["team1"] or ""))
            second = normalize_team_name(str(row["team2"] or ""))
            if not first or not second or first == second:
                continue
            row_game_id = str(row["game_id"])
            row_start_ts = int(row["start_ts"])
            row_updated_at = str(row["updated_at"])
            score1 = int(row["final_score1"])
            score2 = int(row["final_score2"])
            parsed_rows.append(
                (row_game_id, first, second, row_start_ts, row_updated_at, score1, score2)
            )
            game_ids.add(row_game_id)
            if row_start_ts > max_start_ts:
                max_start_ts = row_start_ts
            if row_updated_at > max_updated_at:
                max_updated_at = row_updated_at

            _update_elo(elo_ratings, first, second, score1, score2)
            recent_samples[first].append((score1, score2))
            model_samples[first].append((score1, score2))
            recent_samples[second].append((score2, score1))
            model_samples[second].append((score2, score1))

    snapshot = {
        "rows": parsed_rows,
        "game_ids": frozenset(game_ids),
        "max_start_ts": max_start_ts,
        "max_updated_at": max_updated_at,
        "recent_samples": {team: list(items) for team, items in recent_samples.items()},
        "model_samples": {team: list(items) for team, items in model_samples.items()},
        "elo_ratings": dict(elo_ratings),
    }
    with _OU_CACHE_LOCK:
        if len(_OU_SNAPSHOT_CACHE) >= _MAX_CACHED_DATABASES:
            _OU_SNAPSHOT_CACHE.pop(next(iter(_OU_SNAPSHOT_CACHE)))
        _OU_SNAPSHOT_CACHE[cache_key] = (signature, snapshot)
    return snapshot


def _timestamp_seconds(value: int | float) -> int:
    if isinstance(value, bool):
        raise ValueError("start_ts doit être un horodatage Unix")
    try:
        timestamp = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("start_ts doit être un horodatage Unix") from exc
    if not math.isfinite(timestamp) or timestamp <= 0:
        raise ValueError("start_ts doit être un horodatage Unix positif")
    if timestamp >= 1_000_000_000_000:
        timestamp /= 1000
    return int(timestamp)


def _valid_odds(value: int | float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} doit être une cote supérieure à 1")
    try:
        odds = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} doit être une cote supérieure à 1") from exc
    if not math.isfinite(odds) or odds <= 1:
        raise ValueError(f"{name} doit être une cote supérieure à 1")
    return odds


def _team_features(samples: list[tuple[int, int]]) -> dict[str, Any]:
    count = len(samples)
    return {
        "matches": count,
        "average_goals_scored": (
            sum(scored for scored, _ in samples) / count if count else None
        ),
        "average_goals_conceded": (
            sum(conceded for _, conceded in samples) / count if count else None
        ),
        "over_25_rate": (
            sum(scored + conceded > 2 for scored, conceded in samples) / count
            if count
            else None
        ),
    }


def _model_goals_average(samples: list[tuple[int, int]], index: int) -> float:
    if len(samples) < MIN_TEAM_MATCHES:
        return MODEL_GOALS_FALLBACK
    return sum(sample[index] for sample in samples) / len(samples)


def _update_elo(
    ratings: dict[str, float],
    home_team: str,
    away_team: str,
    home_goals: int,
    away_goals: int,
) -> None:
    home_rating = ratings.get(home_team, ELO_INITIAL_RATING)
    away_rating = ratings.get(away_team, ELO_INITIAL_RATING)
    elo_diff = home_rating + ELO_HOME_ADVANTAGE - away_rating
    expected_home_score = 1 / (1 + 10 ** (-elo_diff / ELO_SCALE))
    actual_home_score = (
        1.0 if home_goals > away_goals else 0.5 if home_goals == away_goals else 0.0
    )
    rating_change = ELO_K_FACTOR * (actual_home_score - expected_home_score)
    ratings[home_team] = home_rating + rating_change
    ratings[away_team] = away_rating - rating_change


def build_pre_match_features(
    *,
    game_id: str | int,
    start_ts: int | float,
    home_team: str,
    away_team: str,
    over_odds: int | float,
    under_odds: int | float,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Construit les variables O/U sans utiliser de résultat connu après le coup d'envoi."""
    normalized_game_id = str(game_id).strip()
    home_key = normalize_team_name(home_team)
    away_key = normalize_team_name(away_team)
    cutoff = _timestamp_seconds(start_ts)
    over_price = _valid_odds(over_odds, "over_odds")
    under_price = _valid_odds(under_odds, "under_odds")
    if not normalized_game_id:
        raise ValueError("game_id est obligatoire")
    if not home_key or not away_key or home_key == away_key:
        raise ValueError("Les deux équipes doivent être distinctes et identifiables")

    history_path = Path(db_path or HISTORY_DB_PATH).expanduser().resolve()
    if not history_path.is_file():
        raise FileNotFoundError(f"Base d'historique introuvable : {history_path}")
    snapshot = _load_ou_history_snapshot(history_path)
    cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    if (
        cutoff > snapshot["max_start_ts"]
        and cutoff_iso > snapshot["max_updated_at"]
        and normalized_game_id not in snapshot["game_ids"]
    ):
        home_samples = list(snapshot["recent_samples"].get(home_key, ()))
        away_samples = list(snapshot["recent_samples"].get(away_key, ()))
        home_model_samples = list(snapshot["model_samples"].get(home_key, ()))
        away_model_samples = list(snapshot["model_samples"].get(away_key, ()))
        home_elo = snapshot["elo_ratings"].get(home_key, ELO_INITIAL_RATING)
        away_elo = snapshot["elo_ratings"].get(away_key, ELO_INITIAL_RATING)
    else:
        home_samples = []
        away_samples = []
        home_model_samples = []
        away_model_samples = []
        elo_ratings: dict[str, float] = defaultdict(lambda: ELO_INITIAL_RATING)
        for (
            row_game_id,
            first,
            second,
            row_start_ts,
            row_updated_at,
            score1,
            score2,
        ) in snapshot["rows"]:
            if row_start_ts >= cutoff:
                break
            if row_updated_at >= cutoff_iso or row_game_id == normalized_game_id:
                continue

            _update_elo(elo_ratings, first, second, score1, score2)

            if first == home_key:
                home_samples.append((score1, score2))
                home_model_samples.append((score1, score2))
            elif second == home_key:
                home_samples.append((score2, score1))
                home_model_samples.append((score2, score1))

            if first == away_key:
                away_samples.append((score1, score2))
                away_model_samples.append((score1, score2))
            elif second == away_key:
                away_samples.append((score2, score1))
                away_model_samples.append((score2, score1))

            if len(home_samples) > RECENT_MATCH_LIMIT:
                home_samples.pop(0)
            if len(away_samples) > RECENT_MATCH_LIMIT:
                away_samples.pop(0)
            if len(home_model_samples) > MODEL_FORM_WINDOW:
                home_model_samples.pop(0)
            if len(away_model_samples) > MODEL_FORM_WINDOW:
                away_model_samples.pop(0)

        home_elo = elo_ratings.get(home_key, ELO_INITIAL_RATING)
        away_elo = elo_ratings.get(away_key, ELO_INITIAL_RATING)

    home_features = _team_features(home_samples)
    away_features = _team_features(away_samples)
    home_gf = _model_goals_average(home_model_samples, 0)
    home_ga = _model_goals_average(home_model_samples, 1)
    away_gf = _model_goals_average(away_model_samples, 0)
    away_ga = _model_goals_average(away_model_samples, 1)
    elo_diff = home_elo + ELO_HOME_ADVANTAGE - away_elo
    implied_over = 1 / over_price
    implied_under = 1 / under_price
    return {
        "game_id": normalized_game_id,
        "start_ts": cutoff,
        "model_features": {
            "elo_diff": elo_diff,
            "h_gf": home_gf,
            "h_ga": home_ga,
            "a_gf": away_gf,
            "a_ga": away_ga,
            "total_gf_potentiel": home_gf + away_gf,
            "total_ga_potentiel": home_ga + away_ga,
            "m_over_implicite": 1 / over_price,
        },
        "market": {
            "q_over_25": implied_over / (implied_over + implied_under),
        },
        "home": {"name": home_team, **home_features},
        "away": {"name": away_team, **away_features},
        "history": {
            "cutoff_exclusive": cutoff,
            "team_matches_known_before_cutoff": True,
            "ready": (
                home_features["matches"] >= MIN_TEAM_MATCHES
                and away_features["matches"] >= MIN_TEAM_MATCHES
            ),
        },
    }
