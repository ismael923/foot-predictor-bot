"""Modèle football 1X2 entraîné depuis l'historique local de production."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
import warnings
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn import __version__ as sklearn_version
from sklearn.ensemble import ExtraTreesClassifier
from sklearn.metrics import log_loss

from livescore_results import normalize_team_name

FEATURE_NAMES = (
    "elo_diff",
    "home_goals_for_last5",
    "home_goals_against_last5",
    "away_goals_for_last5",
    "away_goals_against_last5",
    "home_goals_for_last10",
    "home_goals_against_last10",
    "away_goals_for_last10",
    "away_goals_against_last10",
    "home_win_rate_last10",
    "away_win_rate_last10",
    "home_draw_rate_last10",
    "away_draw_rate_last10",
    "home_rest_days",
    "away_rest_days",
    "h2h_home_win_rate",
)

_ELO_INITIAL = 1500.0
_ELO_HOME_ADVANTAGE = 60.0
_ELO_K_FACTOR = 20.0
_ELO_SCALE = 400.0
_MIN_HISTORY = 1
MIN_TRAINING_SAMPLES = 100
_FEATURE_CACHE_LOCK = threading.Lock()
_FEATURE_SNAPSHOT_CACHE: dict[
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


def _load_history_snapshot(db_path: Path) -> dict[str, Any]:
    """Charge et met en cache l'historique football + l'état Elo complet."""
    resolved = db_path.resolve()
    cache_key = str(resolved)
    signature = _db_file_signature(resolved)
    with _FEATURE_CACHE_LOCK:
        cached = _FEATURE_SNAPSHOT_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]

    database_uri = f"{resolved.as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, timeout=10)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT game_id, team1, team2, start_ts, final_score1, final_score2
            FROM matches_history
            WHERE sport_id = 1
              AND status = 'FINISHED'
              AND final_score1 IS NOT NULL
              AND final_score2 IS NOT NULL
              AND start_ts IS NOT NULL
            ORDER BY start_ts ASC, updated_at ASC, game_id ASC
            """
        ).fetchall()

    parsed_rows: list[tuple[str, str, str, float, int, int]] = []
    team_history: defaultdict[str, deque[tuple[int, int, int, int]]] = defaultdict(
        lambda: deque(maxlen=10)
    )
    elo: defaultdict[str, float] = defaultdict(lambda: _ELO_INITIAL)
    h2h: defaultdict[tuple[str, str], list[int]] = defaultdict(list)
    game_ids: set[str] = set()
    max_start_ts = -1.0

    for row in rows:
        row_home = normalize_team_name(str(row["team1"] or ""))
        row_away = normalize_team_name(str(row["team2"] or ""))
        row_start = _finite_number(row["start_ts"])
        if not row_home or not row_away or row_home == row_away or row_start is None:
            continue
        row_game_id = str(row["game_id"])
        home_goals = int(row["final_score1"])
        away_goals = int(row["final_score2"])
        parsed_rows.append(
            (row_game_id, row_home, row_away, row_start, home_goals, away_goals)
        )
        game_ids.add(row_game_id)
        if row_start > max_start_ts:
            max_start_ts = row_start

        home_result = (
            1 if home_goals > away_goals else 0 if home_goals == away_goals else 2
        )
        away_result = (
            1 if away_goals > home_goals else 0 if away_goals == home_goals else 2
        )
        team_history[row_home].append(
            (home_result, home_goals, away_goals, int(row_start))
        )
        team_history[row_away].append(
            (away_result, away_goals, home_goals, int(row_start))
        )
        h2h[(row_home, row_away)].append(home_result)
        h2h[(row_away, row_home)].append(away_result)
        expected_home = 1 / (
            1
            + 10
            ** (
                -(elo[row_home] + _ELO_HOME_ADVANTAGE - elo[row_away])
                / _ELO_SCALE
            )
        )
        actual_home = (
            1.0 if home_goals > away_goals else 0.5 if home_goals == away_goals else 0.0
        )
        change = _ELO_K_FACTOR * (actual_home - expected_home)
        elo[row_home] += change
        elo[row_away] -= change

    snapshot = {
        "rows": parsed_rows,
        "game_ids": frozenset(game_ids),
        "max_start_ts": max_start_ts,
        "team_history": {team: tuple(items) for team, items in team_history.items()},
        "elo": dict(elo),
        "h2h": {pair: tuple(items) for pair, items in h2h.items()},
    }
    with _FEATURE_CACHE_LOCK:
        if len(_FEATURE_SNAPSHOT_CACHE) >= _MAX_CACHED_DATABASES:
            _FEATURE_SNAPSHOT_CACHE.pop(next(iter(_FEATURE_SNAPSHOT_CACHE)))
        _FEATURE_SNAPSHOT_CACHE[cache_key] = (signature, snapshot)
    return snapshot


@dataclass(frozen=True)
class TrainingResult:
    model_path: Path
    metadata_path: Path
    samples: int
    train_samples: int
    validation_samples: int
    metrics: dict[str, float]


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _mean(values: Sequence[float], fallback: float) -> float:
    return float(np.mean(values)) if values else fallback


def _load_finished_matches(db_path: Path) -> list[dict[str, Any]]:
    database_uri = f"{db_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, timeout=10)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT game_id, team1, team2, start_ts, final_score1, final_score2
            FROM matches_history
            WHERE sport_id = 1
              AND status = 'FINISHED'
              AND team1 IS NOT NULL
              AND team2 IS NOT NULL
              AND final_score1 IS NOT NULL
              AND final_score2 IS NOT NULL
              AND start_ts IS NOT NULL
            ORDER BY start_ts ASC, updated_at ASC, game_id ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def _team_history(
    history: Mapping[str, deque[tuple[int, int, int]]],
    team: str,
    window: int,
) -> list[tuple[int, int, int]]:
    return list(history[team])[-window:]


def _build_training_rows(db_path: Path) -> tuple[np.ndarray, np.ndarray, list[str]]:
    matches = _load_finished_matches(db_path)
    team_history: defaultdict[str, deque[tuple[int, int, int]]] = defaultdict(
        lambda: deque(maxlen=10)
    )
    elo: defaultdict[str, float] = defaultdict(lambda: _ELO_INITIAL)
    h2h: defaultdict[tuple[str, str], list[int]] = defaultdict(list)
    feature_rows: list[list[float]] = []
    targets: list[int] = []
    game_ids: list[str] = []

    for match in matches:
        home = normalize_team_name(str(match["team1"] or ""))
        away = normalize_team_name(str(match["team2"] or ""))
        start_ts = _finite_number(match["start_ts"])
        home_goals = int(match["final_score1"])
        away_goals = int(match["final_score2"])
        if not home or not away or home == away or start_ts is None:
            continue

        home_history = _team_history(team_history, home, 10)
        away_history = _team_history(team_history, away, 10)
        home_history_5 = home_history[-5:]
        away_history_5 = away_history[-5:]
        h2h_results = h2h[(home, away)]

        home_goals_for_5 = _mean(
            [float(item[1]) for item in home_history_5], 1.4
        )
        home_goals_against_5 = _mean(
            [float(item[2]) for item in home_history_5], 1.4
        )
        away_goals_for_5 = _mean(
            [float(item[1]) for item in away_history_5], 1.4
        )
        away_goals_against_5 = _mean(
            [float(item[2]) for item in away_history_5], 1.4
        )
        home_goals_for_10 = _mean(
            [float(item[1]) for item in home_history], 1.4
        )
        home_goals_against_10 = _mean(
            [float(item[2]) for item in home_history], 1.4
        )
        away_goals_for_10 = _mean(
            [float(item[1]) for item in away_history], 1.4
        )
        away_goals_against_10 = _mean(
            [float(item[2]) for item in away_history], 1.4
        )
        home_results = [item[0] for item in home_history]
        away_results = [item[0] for item in away_history]
        feature_rows.append(
            [
                elo[home] + _ELO_HOME_ADVANTAGE - elo[away],
                home_goals_for_5,
                home_goals_against_5,
                away_goals_for_5,
                away_goals_against_5,
                home_goals_for_10,
                home_goals_against_10,
                away_goals_for_10,
                away_goals_against_10,
                (
                    sum(result == 1 for result in home_results)
                    / len(home_results)
                    if home_results
                    else 0.40
                ),
                (
                    sum(result == 1 for result in away_results)
                    / len(away_results)
                    if away_results
                    else 0.30
                ),
                (
                    sum(result == 0 for result in home_results)
                    / len(home_results)
                    if home_results
                    else 0.25
                ),
                (
                    sum(result == 0 for result in away_results)
                    / len(away_results)
                    if away_results
                    else 0.25
                ),
                (
                    min(max((start_ts - home_history[-1][3]) / 86400, 0), 14)
                    if home_history
                    else 7.0
                ),
                (
                    min(max((start_ts - away_history[-1][3]) / 86400, 0), 14)
                    if away_history
                    else 7.0
                ),
                (
                    sum(result == 1 for result in h2h_results)
                    / len(h2h_results)
                    if h2h_results
                    else 0.34
                ),
            ]
        )
        targets.append(
            0 if home_goals > away_goals else 1 if home_goals == away_goals else 2
        )
        game_ids.append(str(match["game_id"]))

        home_result = (
            1 if home_goals > away_goals else 0 if home_goals == away_goals else 2
        )
        away_result = (
            1 if away_goals > home_goals else 0 if away_goals == home_goals else 2
        )
        team_history[home].append((home_result, home_goals, away_goals, int(start_ts)))
        team_history[away].append((away_result, away_goals, home_goals, int(start_ts)))
        h2h[(home, away)].append(home_result)
        h2h[(away, home)].append(away_result)

        expected_home = 1 / (
            1
            + 10
            ** (
                -(elo[home] + _ELO_HOME_ADVANTAGE - elo[away])
                / _ELO_SCALE
            )
        )
        actual_home = (
            1.0 if home_goals > away_goals else 0.5 if home_goals == away_goals else 0.0
        )
        change = _ELO_K_FACTOR * (actual_home - expected_home)
        elo[home] += change
        elo[away] -= change

    if len(feature_rows) < MIN_TRAINING_SAMPLES:
        raise RuntimeError(
            f"Historique insuffisant pour entraîner le modèle : {len(feature_rows)} lignes"
        )
    return (
        np.asarray(feature_rows, dtype=np.float32),
        np.asarray(targets, dtype=np.int64),
        game_ids,
    )


def _expected_calibration_error(
    targets: np.ndarray,
    probabilities: np.ndarray,
    bins: int = 10,
) -> float:
    confidence = probabilities.max(axis=1)
    predictions = probabilities.argmax(axis=1)
    correct = predictions == targets
    edges = np.linspace(0.0, 1.0, bins + 1)
    result = 0.0
    for index in range(bins):
        mask = (confidence >= edges[index]) & (confidence < edges[index + 1])
        if mask.any():
            result += float(mask.mean()) * abs(
                float(confidence[mask].mean()) - float(correct[mask].mean())
            )
    return result


def train_sports_prediction_model(
    *,
    db_path: Path | str,
    model_path: Path | str,
    metadata_path: Path | str | None = None,
) -> TrainingResult:
    """Entraîne chronologiquement un modèle 1X2 et sauvegarde ses artefacts."""
    db = Path(db_path).expanduser().resolve()
    artifact = Path(model_path).expanduser().resolve()
    metadata = (
        Path(metadata_path).expanduser().resolve()
        if metadata_path is not None
        else artifact.with_suffix(".json")
    )
    features, targets, game_ids = _build_training_rows(db)
    split = max(1, int(len(features) * 0.8))
    if split >= len(features) or len(np.unique(targets[:split])) < 3:
        raise RuntimeError("L'échantillon ne permet pas une validation chronologique")

    model = ExtraTreesClassifier(
        n_estimators=400,
        min_samples_leaf=4,
        max_features="sqrt",
        class_weight="balanced",
        random_state=42,
        n_jobs=-1,
    )
    model.fit(features[:split], targets[:split])
    probabilities = model.predict_proba(features[split:])
    predictions = probabilities.argmax(axis=1)
    metrics = {
        "logloss": float(log_loss(targets[split:], probabilities, labels=[0, 1, 2])),
        "brier": float(
            np.mean(
                np.sum(
                    (probabilities - np.eye(3)[targets[split:]]) ** 2,
                    axis=1,
                )
            )
        ),
        "accuracy": float(np.mean(predictions == targets[split:])),
        "ece": _expected_calibration_error(targets[split:], probabilities),
        "validation_samples": float(len(targets) - split),
    }

    artifact.parent.mkdir(parents=True, exist_ok=True)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    temporary_artifact = artifact.with_suffix(f"{artifact.suffix}.tmp")
    temporary_metadata = metadata.with_suffix(f"{metadata.suffix}.tmp")
    joblib.dump(
        {
            "model": model,
            "feature_names": FEATURE_NAMES,
            "classes": [0, 1, 2],
            "trained_at": datetime.now(timezone.utc).isoformat(),
            "source_db": str(db),
            "sklearn_version": sklearn_version,
            "training_game_ids": game_ids[:split],
            "validation_game_ids": game_ids[split:],
            "metrics": metrics,
        },
        temporary_artifact,
        compress=3,
    )
    temporary_metadata.write_text(
        json.dumps(
            {
                "model_type": "ExtraTreesClassifier",
                "target": "football_1x2",
                "classes": {"0": "home", "1": "draw", "2": "away"},
                "feature_names": list(FEATURE_NAMES),
                "source_db": str(db),
                "sklearn_version": sklearn_version,
                "samples": len(features),
                "train_samples": split,
                "validation_samples": len(features) - split,
                "metrics": metrics,
                "trained_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    temporary_artifact.replace(artifact)
    temporary_metadata.replace(metadata)
    return TrainingResult(
        model_path=artifact,
        metadata_path=metadata,
        samples=len(features),
        train_samples=split,
        validation_samples=len(features) - split,
        metrics=metrics,
    )


class SportsPredictionModel:
    """Charge l'artefact produit et calcule les probabilités 1X2."""

    def __init__(
        self,
        *,
        model_path: Path | str,
        history_db_path: Path | str,
    ) -> None:
        self.model_path = Path(model_path).expanduser().resolve()
        self.history_db_path = Path(history_db_path).expanduser().resolve()
        self._model: Any | None = None
        self._metadata: dict[str, Any] = {}
        self._train_lock = threading.Lock()
        self._auto_stop = threading.Event()
        self._auto_thread: threading.Thread | None = None

    def load(self) -> None:
        with warnings.catch_warnings(record=True) as load_warnings:
            warnings.simplefilter("always")
            payload = joblib.load(self.model_path)
        version_warnings = [
            warning
            for warning in load_warnings
            if warning.category.__name__ == "InconsistentVersionWarning"
        ]
        for warning in load_warnings:
            if warning.category.__name__ != "InconsistentVersionWarning":
                warnings.warn(warning.message, warning.category, stacklevel=2)
        if version_warnings:
            versions = sorted(
                {str(warning.message) for warning in version_warnings}
            )
            raise ValueError(
                "Artefact sportif incompatible avec scikit-learn installé : "
                + "; ".join(versions)
            )
        if not isinstance(payload, Mapping):
            raise ValueError("Artefact du modèle sportif invalide")
        model = payload.get("model")
        feature_names = payload.get("feature_names")
        if tuple(feature_names or ()) != FEATURE_NAMES:
            raise ValueError("Les variables du modèle sportif sont incompatibles")
        if model is None:
            raise ValueError("Modèle sportif absent de l'artefact")
        self._model = model
        self._metadata = {
            key: payload[key]
            for key in (
                "trained_at",
                "metrics",
                "source_db",
                "sklearn_version",
            )
            if key in payload
        }

    def predict(
        self,
        *,
        game_id: str | int,
        start_ts: int | float,
        home_team: str,
        away_team: str,
    ) -> dict[str, Any]:
        if self._model is None:
            raise RuntimeError("Le modèle sportif n'est pas chargé")
        features = build_prediction_features(
            game_id=game_id,
            start_ts=start_ts,
            home_team=home_team,
            away_team=away_team,
            db_path=self.history_db_path,
        )
        if features["status"] != "ok":
            return features
        probabilities = self._model.predict_proba(
            np.asarray([features["features"]], dtype=np.float32)
        )[0]
        return {
            "status": "ok",
            "provider": "sports-prediction-model",
            "match_result": {
                "home": float(probabilities[0]),
                "draw": float(probabilities[1]),
                "away": float(probabilities[2]),
            },
            "history": features["history"],
            "model_features": dict(zip(FEATURE_NAMES, features["features"])),
            "trained_at": self._metadata.get("trained_at"),
            "metrics": self._metadata.get("metrics", {}),
        }

    def train(self) -> TrainingResult:
        with self._train_lock:
            result = train_sports_prediction_model(
                db_path=self.history_db_path,
                model_path=self.model_path,
            )
            self.load()
            return result

    def start_auto_training(
        self,
        *,
        interval_seconds: float = 3600,
        on_trained: Any | None = None,
    ) -> None:
        if self._auto_thread is not None and self._auto_thread.is_alive():
            return
        if interval_seconds <= 0:
            raise ValueError("interval_seconds doit être positif")

        def _loop() -> None:
            while not self._auto_stop.wait(interval_seconds):
                try:
                    result = self.train()
                    if callable(on_trained):
                        on_trained(result)
                except (OSError, RuntimeError, ValueError):
                    # La prochaine boucle réessaiera sans interrompre le bot.
                    continue

        self._auto_stop.clear()
        self._auto_thread = threading.Thread(
            target=_loop,
            name="sports-prediction-model-auto-train",
            daemon=True,
        )
        self._auto_thread.start()

    def stop_auto_training(self) -> None:
        self._auto_stop.set()


def build_prediction_features(
    *,
    game_id: str | int,
    start_ts: int | float,
    home_team: str,
    away_team: str,
    db_path: Path | str,
) -> dict[str, Any]:
    """Construit les variables d'un futur match sans utiliser ses résultats."""
    cutoff = _finite_number(start_ts)
    home = normalize_team_name(home_team)
    away = normalize_team_name(away_team)
    if cutoff is None or cutoff <= 0:
        raise ValueError("start_ts doit être un horodatage Unix valide")
    if not home or not away or home == away:
        raise ValueError("Les équipes doivent être distinctes")

    snapshot = _load_history_snapshot(Path(db_path).expanduser())
    target_game_id = str(game_id)
    if cutoff > snapshot["max_start_ts"] and target_game_id not in snapshot["game_ids"]:
        home_history = list(snapshot["team_history"].get(home, ()))
        away_history = list(snapshot["team_history"].get(away, ()))
        home_elo = snapshot["elo"].get(home, _ELO_INITIAL)
        away_elo = snapshot["elo"].get(away, _ELO_INITIAL)
        h2h_results = list(snapshot["h2h"].get((home, away), ()))
    else:
        team_history: defaultdict[str, deque[tuple[int, int, int, int]]] = defaultdict(
            lambda: deque(maxlen=10)
        )
        elo: defaultdict[str, float] = defaultdict(lambda: _ELO_INITIAL)
        h2h: defaultdict[tuple[str, str], list[int]] = defaultdict(list)
        for (
            row_game_id,
            row_home,
            row_away,
            row_start,
            home_goals,
            away_goals,
        ) in snapshot["rows"]:
            if row_start >= cutoff:
                break
            if row_game_id == target_game_id:
                continue
            home_result = (
                1 if home_goals > away_goals else 0 if home_goals == away_goals else 2
            )
            away_result = (
                1 if away_goals > home_goals else 0 if away_goals == home_goals else 2
            )
            team_history[row_home].append(
                (home_result, home_goals, away_goals, int(row_start))
            )
            team_history[row_away].append(
                (away_result, away_goals, home_goals, int(row_start))
            )
            h2h[(row_home, row_away)].append(home_result)
            h2h[(row_away, row_home)].append(away_result)
            expected_home = 1 / (
                1
                + 10
                ** (
                    -(elo[row_home] + _ELO_HOME_ADVANTAGE - elo[row_away])
                    / _ELO_SCALE
                )
            )
            actual_home = (
                1.0 if home_goals > away_goals else 0.5 if home_goals == away_goals else 0.0
            )
            change = _ELO_K_FACTOR * (actual_home - expected_home)
            elo[row_home] += change
            elo[row_away] -= change

        home_history = list(team_history[home])
        away_history = list(team_history[away])
        home_elo = elo[home]
        away_elo = elo[away]
        h2h_results = h2h[(home, away)]

    if len(home_history) < _MIN_HISTORY or len(away_history) < _MIN_HISTORY:
        return {
            "status": "insufficient_history",
            "provider": "sports-prediction-model",
            "history": {
                "home_matches": len(home_history),
                "away_matches": len(away_history),
                "required_matches": _MIN_HISTORY,
            },
        }

    home_5 = home_history[-5:]
    away_5 = away_history[-5:]
    features = [
        home_elo + _ELO_HOME_ADVANTAGE - away_elo,
        _mean([float(item[1]) for item in home_5], 1.4),
        _mean([float(item[2]) for item in home_5], 1.4),
        _mean([float(item[1]) for item in away_5], 1.4),
        _mean([float(item[2]) for item in away_5], 1.4),
        _mean([float(item[1]) for item in home_history], 1.4),
        _mean([float(item[2]) for item in home_history], 1.4),
        _mean([float(item[1]) for item in away_history], 1.4),
        _mean([float(item[2]) for item in away_history], 1.4),
        sum(item[0] == 1 for item in home_history) / len(home_history),
        sum(item[0] == 1 for item in away_history) / len(away_history),
        sum(item[0] == 0 for item in home_history) / len(home_history),
        sum(item[0] == 0 for item in away_history) / len(away_history),
        min(max((cutoff - home_history[-1][3]) / 86400, 0), 14),
        min(max((cutoff - away_history[-1][3]) / 86400, 0), 14),
        (
            sum(result == 1 for result in h2h_results) / len(h2h_results)
            if h2h_results
            else 0.34
        ),
    ]
    return {
        "status": "ok",
        "features": features,
        "history": {
            "home_matches": len(home_history),
            "away_matches": len(away_history),
            "h2h_matches": len(h2h_results),
            "cutoff_exclusive": int(cutoff),
        },
    }
