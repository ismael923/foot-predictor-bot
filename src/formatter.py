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

    # --- 2. Couverture des données réelles ---
    lines.append("Couverture des données:")
    league_matches = league.get("matches", 0)
    league_with_score = league.get("matches_with_score", 0)
    league_without_score = league.get("matches_without_score", 0)
    lines.append(
        f"  Championnat: {league_matches} match(s) "
        f"({league_with_score} avec score, {league_without_score} sans score)"
    )

    for label, team in (("Domicile", team1), ("Extérieur", team2)):
        team_name = team.get("team", label)
        total = team.get("matches", 0)
        with_score = team.get("matches_with_score", 0)
        without_score = team.get("matches_without_score", 0)
        lines.append(
            f"  {label} ({team_name}): {total} match(s) "
            f"({with_score} avec score, {without_score} sans score)"
        )
    lines.append("")

    # --- 3. Statistiques fréquentes vs rares ---
    lines.append("Statistiques fréquentes vs rares:")
    avg_ft = league.get("avg_goals_per_match_ft")
    avg_ht = league.get("avg_goals_per_match_ht")
    lines.append(
        "  Championnat — Moy. buts FT: "
        + (f"{avg_ft:.2f}" if isinstance(avg_ft, (int, float)) else "indisponible")
        + " | HT: "
        + (f"{avg_ht:.2f}" if isinstance(avg_ht, (int, float)) else "indisponible")
    )
    for label, team, dyn in (
        ("Domicile", team1, dynamic1),
        ("Extérieur", team2, dynamic2),
    ):
        team_name = team.get("team", label)
        gf_ft = team.get("avg_goals_for_ft")
        ga_ft = team.get("avg_goals_against_ft")
        gf_str = f"{gf_ft:.2f}" if isinstance(gf_ft, (int, float)) else "N/A"
        ga_str = f"{ga_ft:.2f}" if isinstance(ga_ft, (int, float)) else "N/A"
        lines.append(f"  {label} ({team_name}) — Buts marqués/encaissés FT: {gf_str} / {ga_str}")
        if dyn is not None:
            summary = _format_dynamic_summary(dyn, int(team.get("matches", 0) or 0))
            if summary["frequent"]:
                lines.append(f"    Fréquents: {', '.join(summary['frequent'])}")
            if summary["rare"]:
                lines.append(f"    Rares: {', '.join(summary['rare'])}")
            if summary["missing_description"]:
                lines.append(f"    {summary['missing_description']}")
    lines.append("")

    # --- 4. Signaux sélectionnés ---
    lines.append("Signaux sélectionnés:")
    if signals:
        for sig in signals:
            market_key = sig.get("market_key", "inconnu")
            avg_odds = sig.get("avg_odds")
            odds_str = f"{avg_odds:.2f}" if isinstance(avg_odds, (int, float)) else "N/A"
            ev_pct = sig.get("ev_pct")
            ev_str = f"{ev_pct:+.2f}%" if isinstance(ev_pct, (int, float)) else "N/A"
            conf = sig.get("confidence")
            conf_str = f"{conf:.0%}" if isinstance(conf, (int, float)) else "N/A"
            reason = sig.get("reason", "")
            lines.append(
                f"  - {market_key} | cote={odds_str} | EV={ev_str} | confiance={conf_str}"
                + (f" ({reason})" if reason else "")
            )
    else:
        lines.append("  Aucun signal retenu — avantage net absent ou données insuffisantes.")

    # --- 5. Données manquantes ---
    missing_notes: list[str] = []
    if league_with_score == 0:
        missing_notes.append("aucun score final historique disponible pour le championnat")
    for label, team in (("domicile", team1), ("extérieur", team2)):
        if (team.get("matches_with_score", 0) or 0) == 0:
            missing_notes.append(f"historique de scores absent pour l'équipe {label}")
    if missing_notes:
        lines.append("")
        lines.append("Données manquantes:")
        for note in missing_notes:
            lines.append(f"  - {note}")

    return "\n".join(lines)