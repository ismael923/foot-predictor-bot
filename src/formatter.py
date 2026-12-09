"""Formatteur de diagnostic — affiche couverture des données, statistiques fréquentes vs rares,
et explication claire lorsque les données sont insuffisantes."""

from __future__ import annotations

from typing import Any


def _format_dynamic_summary(
    dynamic: dict[str, list[Any]], total_matches: int
) -> dict[str, Any]:
    """Résumé des champs dynamiques extraits en distinguant fréquents vs rares."""
    if not dynamic:
        return {
            "available": [],
            "missing_description": "Aucune statistique dynamique extraite du match.",
            "frequent": [],
            "rare": [],
        }

    freq_threshold = max(1, total_matches // 4)
    frequent: list[str] = []
    rare: list[str] = []

    for key, values in dynamic.items():
        count = len(values)
        if count >= freq_threshold:
            frequent.append(f"{key} ({count} observations)")
        else:
            rare.append(f"{key} ({count} observations)")

    return {
        "available": sorted(dynamic.keys()),
        "missing_description": None,
        "frequent": frequent,
        "rare": rare,
    }
def format_diagnostic(
    match_id: str,
    league: dict[str, Any],
    team1: dict[str, Any],
    team2: dict[str, Any],
    signals: list[dict[str, Any]],
    *,
    dynamic1: dict[str, list[Any]] | None = None,
    dynamic2: dict[str, list[Any]] | None = None,
) -> str:
    """Générer un rapport de diagnostic complet.

    Sections :
    1. Identification du match et championnat
    2. Couverture des données réelles (disponible vs manquant)
    3. Statistiques fréquentes vs rares pour chaque équipe et le championnat
    4. Signaux sélectionnés (ou message d'insuffisance de données)
    5. Explication détaillée lorsque les données manquent
    """

    lines: list[str] = []

    # --- 1. Identification ---
    lines.append(f"Match ID: {match_id}")
    league_name = league.get("league", "inconnu")
    lines.append(f"Championnat: {league_name}")
    lines.append("")