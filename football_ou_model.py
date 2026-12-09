"""Inférence du modèle football Over/Under 2.5 entraîné."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from football_history_features import build_pre_match_features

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

        model = joblib.load(self.model_path)
        feature_names = getattr(model, "feature_names_in_", None)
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
