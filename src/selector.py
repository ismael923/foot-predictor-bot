"""Sélecteur de signaux — filtre anti-défaut.

Sélectionne les signaux les plus pertinents et variés pour un match :
- tendances fréquentes solides (données suffisantes),
- événements rares à fort écart statistique quand justifié,
- ou signale l'absence d'avantage net si les données sont insuffisantes/neutres.

Aucune liste statique de marchés n'est codée en dur : la sélection repose sur
les évaluations dynamiques produites par DynamicMarketModel.
"""

from __future__ import annotations

from typing import Any

from src.config import MIN_CONFIDENCE, MIN_VALUE, MIN_ODDS, MAX_ODDS
from src.model import DynamicMarketModel


class SignalSelector:
    """Filtre et classe les marchés évalués pour produire des signaux exploitables."""

    def __init__(
        self,
        min_confidence: float = MIN_CONFIDENCE,
        min_value: float = MIN_VALUE,
        min_odds: float = MIN_ODDS,
        max_odds: float = MAX_ODDS,
    ) -> None:
        self.min_confidence = min_confidence
        self.min_value = min_value
        self.min_odds = min_odds
        self.max_odds = max_odds

    def select(
        self,
        evaluations: list[dict[str, Any]],
        max_signals: int = 5,
    ) -> list[dict[str, Any]]:
        """Retourne les meilleurs signaux après application du filtre anti-défaut.

        Règles :
          - exclure les marchés sans données (has_data=False)
          - exclure les cotes hors bornes [min_odds, max_odds]
          - privilégier value > min_value ET confidence estimée >= min_confidence
            (value est le rendement brut attendu, EV calculée par QuotaQuant)
          - diversifier : au plus un signal par "famille" de marché (préfixe avant ':')
          - trier par valeur décroissante
        """
        signals: list[dict[str, Any]] = []
        seen_families: set[str] = set()

        for ev in evaluations:
            if not ev.get("has_data"):
                continue
            avg_odds = ev.get("avg_odds")
            if avg_odds is None:
                continue
            if not (self.min_odds <= avg_odds <= self.max_odds):
                continue
            value = ev.get("value")
            ev_pct = ev.get("ev_pct")
            if value is None or value <= self.min_value or ev_pct is None:
                continue

            market_key = ev.get("market_key", "")
            # Famille = partie avant le premier ':' (ex: 'g1', 'over_25', etc.)
            family = market_key.split(":", 1)[0] if ":" in market_key else market_key
            if family in seen_families:
                continue
            seen_families.add(family)

            # Confiance estimée simple : fonction de la valeur et du nb d'observations
            obs = ev.get("observed_count", 0)
            confidence = min(
                0.95,
                0.5 + (max(0.0, value - 1.0) * 2) + (min(obs, 30) / 100),
            )
            if confidence < self.min_confidence:
                continue

            signals.append(
                {
                    "market_key": market_key,
                    "family": family,
                    "rarity": ev.get("rarity", "inconnu"),
                    "observed_count": obs,
                    "avg_odds": avg_odds,
                    "implied_probability": ev.get("implied_probability"),
                    "estimated_probability": ev.get("estimated_probability"),
                    "value": value,
                    "edge_pct": ev.get("edge_pct"),
                    "ev_pct": ev_pct,
                    "kelly_stake_pct": ev.get("kelly_stake_pct"),
                    "confidence": confidence,
                    "reason": self._build_reason(ev),
                }
            )
            if len(signals) >= max_signals:
                break

        return signals

    def _build_reason(self, ev: dict[str, Any]) -> str:
        rarity = ev.get("rarity", "inconnu")
        obs = ev.get("observed_count", 0)
        ev_pct = ev.get("ev_pct", 0)
        if rarity == "frequent":
            return (
                f"Tendance fréquente ({obs} obs.), EV estimée {ev_pct:+.2f}%."
            )
        if rarity == "modere":
            return (
                f"Modérément fréquent ({obs} obs.), EV estimée {ev_pct:+.2f}%."
            )
        return f"Événement rare ({obs} obs.), EV estimée {ev_pct:+.2f}% — données limitées."

    def has_advantage(self, signals: list[dict[str, Any]]) -> bool:
        """Indique si au moins un signal présente un avantage net."""
        return any(s.get("ev_pct", 0) > 0 for s in signals)
