"""Inférence du modèle football Over/Under 2.5 entraîné."""

from __future__ import annotations

import json
import sqlite3
import warnings
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas
from sklearn import __version__ as sklearn_version
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from football_history_features import (
    ELO_HOME_ADVANTAGE,
    ELO_INITIAL_RATING,
    ELO_K_FACTOR,
    ELO_SCALE,
    MODEL_FORM_WINDOW,
    build_pre_match_features,
)
from livescore_results import normalize_team_name

MODEL_FEATURES = (
    "elo_diff",
    "h_gf",
    "h_ga",
    "a_gf",
    "a_ga",
    "total_gf_potentiel",
    "total_ga_potentiel",
    "m_over_implicite",
)


class FootballOUModel:
    def __init__(
        self,
        model_path: Path | str | None = None,
        history_db_path: Path | str | None = None,
    ) -> None:
        self.model_path = Path(
            model_path or Path(__file__).with_name("model_ou.joblib")
        ).expanduser().resolve()
        self.history_db_path = (
            None
            if history_db_path is None
            else Path(history_db_path).expanduser().resolve()
        )
        self._model: Any | None = None
        self._dataframe_type: Any | None = None

    def load(self) -> None:
        import joblib
        import pandas

        with warnings.catch_warnings(record=True) as load_warnings:
            warnings.simplefilter("always")
            loaded = joblib.load(self.model_path)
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
                {
                    str(warning.message)
                    for warning in version_warnings
                }
            )
            raise ValueError(
                "Artefact O/U incompatible avec scikit-learn installé : "
                + "; ".join(versions)
            )
        if isinstance(loaded, dict) and isinstance(loaded.get("model"), object):
            model = loaded["model"]
            feature_names = loaded.get("feature_names")
        else:
            model = loaded
            feature_names = getattr(model, "feature_names_in_", None)
        estimators = (
            [step for _, step in model.steps]
            if isinstance(model, Pipeline)
            else [model]
        )
        for estimator in estimators:
            if isinstance(estimator, LogisticRegression) and not hasattr(
                estimator, "multi_class"
            ):
                setattr(estimator, "multi_class", "auto")
        if feature_names is None or tuple(map(str, feature_names)) != MODEL_FEATURES:
            raise ValueError(
                "model_ou.joblib n'attend pas les huit variables O/U prévues"
            )

        classes = getattr(model, "classes_", ())
        if len(classes) != 2 or not (0 in classes and 1 in classes):
            raise ValueError(
                "model_ou.joblib doit exposer les classes binaires 0 (Under) et 1 (Over)"
            )

        self._model = model
        self._dataframe_type = pandas.DataFrame

    def predict(
        self,
        *,
        game_id: str | int,
        start_ts: int | float,
        home_team: str,
        away_team: str,
        over_odds: int | float,
        under_odds: int | float,
    ) -> dict[str, Any]:
        if self._model is None or self._dataframe_type is None:
            raise RuntimeError("Le modèle O/U 2.5 n'est pas chargé")

        features = build_pre_match_features(
            game_id=game_id,
            start_ts=start_ts,
            home_team=home_team,
            away_team=away_team,
            over_odds=over_odds,
            under_odds=under_odds,
            db_path=self.history_db_path,
        )
        history = {
            **features["history"],
            "home_matches": features["home"]["matches"],
            "away_matches": features["away"]["matches"],
        }
        if not features["history"]["ready"]:
            return {
                "status": "insufficient_history",
                "history": history,
                "market": features["market"],
            }

        frame = self._dataframe_type(
            [features["model_features"]],
            columns=MODEL_FEATURES,
        )
        probabilities = self._model.predict_proba(frame)[0]
        class_probabilities = dict(zip(self._model.classes_, probabilities))
        over_probability = float(class_probabilities[1])
        under_probability = float(class_probabilities[0])
        return {
            "status": "ok",
            "over_25_probability": over_probability,
            "under_25_probability": under_probability,
            "history": history,
            "market": features["market"],
            "model_features": features["model_features"],
        }


def train_football_ou_model(
    *,
    history_db_path: Path | str,
    model_path: Path | str,
) -> dict[str, Any]:
    """Entraîne et remplace atomiquement le modèle Over/Under 2.5."""
    history_path = Path(history_db_path).expanduser().resolve()
    artifact = Path(model_path).expanduser().resolve()
    metadata_path = artifact.with_suffix(".json")
    rows = []
    with sqlite3.connect(history_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT game_id, team1, team2, start_ts, final_score1, final_score2,
                   over_odds, under_odds
            FROM (
                SELECT mh.game_id, mh.team1, mh.team2, mh.start_ts,
                       mh.final_score1, mh.final_score2,
                       (
                           SELECT odds FROM regulation_markets_history rm
                           WHERE rm.game_id = mh.game_id
                             AND rm.group_id = 17
                             AND rm.event_type = 9
                             AND ABS(rm.threshold - 2.5) < 0.001
                           LIMIT 1
                       ) AS over_odds,
                       (
                           SELECT odds FROM regulation_markets_history rm
                           WHERE rm.game_id = mh.game_id
                             AND rm.group_id = 17
                             AND rm.event_type = 10
                             AND ABS(rm.threshold - 2.5) < 0.001
                           LIMIT 1
                       ) AS under_odds
                FROM matches_history mh
                WHERE mh.sport_id = 1
                  AND mh.status = 'FINISHED'
                  AND mh.final_score1 IS NOT NULL
                  AND mh.final_score2 IS NOT NULL
                  AND mh.start_ts IS NOT NULL
            )
            ORDER BY start_ts ASC, game_id ASC
            """
        ).fetchall()

    feature_rows = []
    targets = []
    team_history: defaultdict[str, deque[tuple[int, int]]] = defaultdict(
        lambda: deque(maxlen=MODEL_FORM_WINDOW)
    )
    elo: defaultdict[str, float] = defaultdict(lambda: ELO_INITIAL_RATING)
    for row in rows:
        home = normalize_team_name(str(row["team1"] or ""))
        away = normalize_team_name(str(row["team2"] or ""))
        if not home or not away or home == away:
            continue
        home_samples = list(team_history[home])
        away_samples = list(team_history[away])
        home_gf = (
            sum(item[0] for item in home_samples) / len(home_samples)
            if home_samples
            else 1.4
        )
        home_ga = (
            sum(item[1] for item in home_samples) / len(home_samples)
            if home_samples
            else 1.4
        )
        away_gf = (
            sum(item[0] for item in away_samples) / len(away_samples)
            if away_samples
            else 1.4
        )
        away_ga = (
            sum(item[1] for item in away_samples) / len(away_samples)
            if away_samples
            else 1.4
        )
        feature_rows.append(
            [
                elo[home] + ELO_HOME_ADVANTAGE - elo[away],
                home_gf,
                home_ga,
                away_gf,
                away_ga,
                home_gf + away_gf,
                home_ga + away_ga,
                1 / 1.85,
            ]
        )
        targets.append(int(row["final_score1"] + row["final_score2"] > 2.5))

        home_goals = int(row["final_score1"])
        away_goals = int(row["final_score2"])
        team_history[home].append((home_goals, away_goals))
        team_history[away].append((away_goals, home_goals))
        expected_home = 1 / (
            1
            + 10
            ** (
                -(elo[home] + ELO_HOME_ADVANTAGE - elo[away])
                / ELO_SCALE
            )
        )
        actual_home = (
            1.0
            if home_goals > away_goals
            else 0.5
            if home_goals == away_goals
            else 0.0
        )
        change = ELO_K_FACTOR * (actual_home - expected_home)
        elo[home] += change
        elo[away] -= change

    if len(feature_rows) < 30:
        raise RuntimeError(
            f"Historique insuffisant pour entraîner O/U 2.5 : {len(feature_rows)}"
        )

    split = int(len(feature_rows) * 0.8)
    model = Pipeline(
        [
            ("scale", StandardScaler()),
            (
                "classifier",
                LogisticRegression(
                    C=0.2,
                    class_weight="balanced",
                    max_iter=2000,
                    random_state=42,
                ),
            ),
        ]
    )
    features_frame = pandas.DataFrame(
        feature_rows,
        columns=MODEL_FEATURES,
        dtype=np.float32,
    )
    targets_array = np.asarray(targets, dtype=np.int64)
    model.fit(features_frame.iloc[:split], targets_array[:split])
    probabilities = model.predict_proba(features_frame.iloc[split:])
    accuracy = float(
        np.mean(probabilities.argmax(axis=1) == targets_array[split:])
    )
    artifact.parent.mkdir(parents=True, exist_ok=True)
    temporary_artifact = artifact.with_suffix(f"{artifact.suffix}.tmp")
    temporary_metadata = metadata_path.with_suffix(f"{metadata_path.suffix}.tmp")
    metadata = {
        "model_type": "Pipeline(StandardScaler, LogisticRegression)",
        "target": "football_total_goals_over_under_2.5",
        "feature_names": list(MODEL_FEATURES),
        "classes": [0, 1],
        "samples": len(feature_rows),
        "train_samples": split,
        "validation_samples": len(feature_rows) - split,
        "validation_accuracy": accuracy,
        "sklearn_version": sklearn_version,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "source_db": str(history_path),
    }
    joblib.dump(
        {
            "model": model,
            "feature_names": list(MODEL_FEATURES),
            "classes": [0, 1],
            "metadata": metadata,
        },
        temporary_artifact,
        compress=3,
    )
    temporary_metadata.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary_artifact.replace(artifact)
    temporary_metadata.replace(metadata_path)
    return metadata
