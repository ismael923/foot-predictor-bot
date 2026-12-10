"""Connaissances sportives issues du modèle sportif externe cloné.

La source externe fournit des principes de feature engineering et d'évaluation,
mais ne contient pas les données ni les artefacts entraînés nécessaires à une
inférence autonome. Ce module expose donc uniquement des règles de lecture
utilisables par l'arbitre Ollama.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


SOCCER_MODEL_KNOWLEDGE: dict[str, Any] = {
    "source": "SRock44/sports-prediction-model",
    "status": "feature_and_evaluation_knowledge_only",
    "prediction_type": "three_way_home_draw_away",
    "priority_signals": (
        "Elo ajusté par championnat et avantage domicile",
        "xG pour/contre et différence xG sur 5, 10 et 19 matchs",
        "forme récente, différence de buts, victoires et séries",
        "possession, pression défensive et force des adversaires",
        "repos, congestion du calendrier, classement et enjeux",
        "face-à-face récent, arbitre et mouvement des cotes",
    ),
    "calibration_rules": (
        "Distinguer une fréquence observée d'une probabilité future",
        "Mesurer la calibration avec log-loss, Brier et ECE",
        "Préférer les preuves à plusieurs fenêtres temporelles",
        "Ne pas transformer une cote en preuve sportive",
        "Traiter les données insuffisantes comme une incertitude",
    ),
    "limits": (
        "Aucun modèle entraîné ou base PostgreSQL n'est livré avec cette source",
        "Les probabilités ne doivent pas être inventées",
        "Les informations disponibles restent prioritaires sur cette connaissance",
    ),
}


def sports_model_knowledge_for(
    match_context: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Retourne la connaissance applicable au sport du match."""
    sport = str(match_context.get("sport") or "").casefold()
    sport_id = match_context.get("sport_id")
    if (
        "football" in sport
        or "soccer" in sport
        or sport_id in (1, "1")
    ):
        return dict(SOCCER_MODEL_KNOWLEDGE)
    return None
