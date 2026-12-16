"""Adapter de match-prediction-engine vers les statistiques du bot."""

from __future__ import annotations

import importlib.util
import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any


_SPORTS = {
    1: "football",
    3: "basketball",
    4: "basketball",
    5: "tennis",
}


class MatchPredictionEngine:
    """Calcule les probabilités avec le moteur externe sans exécuter son CLI."""

    def __init__(
        self,
        repository_path: str | Path = r"D:\AI-Models\match-prediction-engine",
    ) -> None:
        scripts_path = Path(repository_path).resolve() / "scripts"
        module_path = scripts_path / "poisson_model.py"
        if not module_path.is_file():
            raise OSError(f"Moteur probabiliste introuvable : {module_path}")
        if str(scripts_path) not in sys.path:
            sys.path.insert(0, str(scripts_path))

        module_name = "_foot_predictor_match_prediction_engine"
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Impossible de charger {module_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._module: ModuleType = module

    def predict(
        self,
        match: Mapping[str, Any],
        regulation_markets: Sequence[Any],
    ) -> dict[str, Any]:
        sport = self._resolve_sport(match)
        if sport not in {"football", "basketball"}:
            return {
                "status": "unsupported_sport",
                "provider": "match-prediction-engine",
            }

        recent_form = self._recent_form(match)
        samples = recent_form.get("sample_matches")
        if not isinstance(samples, Mapping):
            return {
                "status": "insufficient_history",
                "provider": "match-prediction-engine",
                "reason": "Échantillons récents absents",
            }
        team1_samples = self._positive_int(samples.get("team1"))
        team2_samples = self._positive_int(samples.get("team2"))
        if team1_samples is None or team2_samples is None or min(
            team1_samples, team2_samples
        ) < 3:
            return {
                "status": "insufficient_history",
                "provider": "match-prediction-engine",
                "reason": "Au moins trois matchs récents par équipe sont requis",
                "samples": {
                    "team1": team1_samples,
                    "team2": team2_samples,
                },
            }

        team1_goals = self._finite_number(
            recent_form.get("team1", {}).get("goals")
        )
        team2_goals = self._finite_number(
            recent_form.get("team2", {}).get("goals")
        )
        if team1_goals is None or team2_goals is None or min(
            team1_goals, team2_goals
        ) <= 0:
            return {
                "status": "insufficient_history",
                "provider": "match-prediction-engine",
                "reason": "Moyennes de points/buts récentes absentes",
            }

        profile = self._module.get_profile(sport)
        thresholds = self._market_thresholds(regulation_markets)
        if sport == "football":
            result = self._module.compute_poisson_probabilities(
                home_exp=team1_goals,
                away_exp=team2_goals,
                rho=profile["rho"],
                max_score=profile["max_score"],
                has_draw=True,
                has_btts=True,
                ou_lines=thresholds or profile["ou_lines"],
                spread_lines=profile["spread_lines"],
                scoring_unit=profile["scoring_unit"],
            )
        else:
            result = self._module.compute_normal_probabilities(
                home_exp=team1_goals,
                away_exp=team2_goals,
                has_draw=False,
                ou_lines=thresholds or profile["ou_lines"],
                spread_lines=profile["spread_lines"],
                scoring_unit=profile["scoring_unit"],
            )

        return {
            "status": "ok",
            "provider": "match-prediction-engine",
            "sport": sport,
            "samples": {
                "team1": team1_samples,
                "team2": team2_samples,
            },
            "expected_scoring": result["expected_scoring"],
            "match_result": result["match_result"],
            "over_under": result["over_under"],
            "team_totals": result.get("team_totals", {}),
            "btts": result.get("btts", {}),
            "top_scorelines": result.get("top_scorelines", []),
        }

    @classmethod
    def _resolve_sport(cls, match: Mapping[str, Any]) -> str | None:
        # Prioriser le libellé explicite et les identifiants canoniques pour éviter
        # toute collision avec l'ID brut 1xBet 4 (Tennis) vs canonique 4 (Basketball).
        sport_obj = match.get("sport")
        sport_name = ""
        if isinstance(sport_obj, Mapping):
            sport_name = " ".join(
                str(sport_obj.get(key) or "")
                for key in ("name", "nameEng", "fullName", "fullNameEng")
            )
        else:
            sport_name = str(match.get("sport_name") or sport_obj or "")
        normalized_name = sport_name.strip().casefold()
        if "tennis" in normalized_name:
            return "tennis"
        if "basket" in normalized_name:
            return "basketball"
        if "football" in normalized_name or "soccer" in normalized_name:
            return "football"

        game_id = str(match.get("game_id") or match.get("gameId") or match.get("id") or "")
        if game_id.startswith("espn_4_"):
            return "basketball"
        if game_id.startswith("espn_5_"):
            return "tennis"
        if game_id.startswith("espn_1_"):
            return "football"

        sport_id = cls._sport_id(match)
        return _SPORTS.get(sport_id) if sport_id is not None else None

    @staticmethod
    def _sport_id(match: Mapping[str, Any]) -> int | None:
        raw = match.get("_sport_id", match.get("sport_id"))
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _recent_form(match: Mapping[str, Any]) -> Mapping[str, Any]:
        statistics = match.get("match_statistics")
        if not isinstance(statistics, Mapping):
            return {}
        recent_form = statistics.get("recent_form")
        return recent_form if isinstance(recent_form, Mapping) else {}

    @staticmethod
    def _positive_int(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        integer = int(value)
        return integer if integer > 0 and math.isfinite(float(value)) else None

    @staticmethod
    def _finite_number(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    @staticmethod
    def _market_thresholds(regulation_markets: Sequence[Any]) -> list[float]:
        thresholds: set[float] = set()
        for market in regulation_markets:
            if getattr(market, "group_id", None) != 17:
                continue
            threshold = getattr(market, "threshold", None)
            if isinstance(threshold, (int, float)) and not isinstance(
                threshold, bool
            ) and math.isfinite(float(threshold)):
                thresholds.add(float(threshold))
        return sorted(thresholds)
