"""Variables pré-match calculées depuis l'historique football local."""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from contextlib import closing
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
    database_uri = f"{history_path.as_uri()}?mode=ro"
    home_samples: list[tuple[int, int]] = []
    away_samples: list[tuple[int, int]] = []
    home_model_samples: list[tuple[int, int]] = []
    away_model_samples: list[tuple[int, int]] = []
    elo_ratings: dict[str, float] = defaultdict(lambda: ELO_INITIAL_RATING)

    with closing(sqlite3.connect(database_uri, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT game_id, team1, team2, final_score1, final_score2
            FROM matches_history
            WHERE sport_id = 1
              AND status = 'FINISHED'
              AND final_score1 IS NOT NULL
              AND final_score2 IS NOT NULL
              AND start_ts IS NOT NULL
              AND start_ts < ?
              AND updated_at < datetime(?, 'unixepoch')
              AND game_id <> ?
            ORDER BY start_ts ASC, updated_at ASC, game_id ASC
            """,
            (cutoff, cutoff, normalized_game_id),
        )
        for row in rows:
            first = normalize_team_name(str(row["team1"] or ""))
            second = normalize_team_name(str(row["team2"] or ""))
            score1 = int(row["final_score1"])
            score2 = int(row["final_score2"])
            if not first or not second or first == second:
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

    home_features = _team_features(home_samples)
    away_features = _team_features(away_samples)
    home_gf = _model_goals_average(home_model_samples, 0)
    home_ga = _model_goals_average(home_model_samples, 1)
    away_gf = _model_goals_average(away_model_samples, 0)
    away_ga = _model_goals_average(away_model_samples, 1)
    elo_diff = (
        elo_ratings.get(home_key, ELO_INITIAL_RATING)
        + ELO_HOME_ADVANTAGE
        - elo_ratings.get(away_key, ELO_INITIAL_RATING)
    )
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
