"""Modèle de prédiction : découverte dynamique des marchés, espérances et probabilités.

Le moteur ne s'appuie sur AUCUNE liste statique de marchés. Il découvre
dynamiquement tous les marchés/conditions exposés par les données (eventGroups,
MarketQuote, regulation_markets_history, livescore_events, etc.) et évalue
chaque condition à partir des statistiques réelles des équipes et du
championnat (fréquent vs rare, probabilité estimée vs cote implicite).
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from src.features import TeamFeatures, LeagueFeatures
from src.quant_engine import evaluate_market as evaluate_quant_market
from src.quant_engine import poisson_probability as quant_poisson_probability


def poisson_probability(lam: float, k: int) -> float:
    """Probabilité de Poisson P(X = k) pour une espérance lam."""
    return quant_poisson_probability(lam, k)


def implied_probability(odds: float) -> float | None:
    """Probabilité implicite d'une cote (avec marge bookmaker brute)."""
    if not odds or odds <= 1:
        return None
    return 1.0 / odds


def fair_odds(probability: float) -> float | None:
    """Cote équitable d'une probabilité (sans marge)."""
    if not probability or probability <= 0 or probability >= 1:
        return None
    return 1.0 / probability

class DynamicMarketModel:
    """Découvre et évalue les marchés disponibles pour un match donné."""

    def __init__(self) -> None:
        self.market_frequencies: dict[str, dict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )
        self.market_odds: dict[str, list[float]] = defaultdict(list)
        self.discovered_markets: set[str] = set()
        self._league_avg_goals_ft: float | None = None
        self._league_avg_goals_ht: float | None = None

    def set_league_reference(
        self, avg_goals_ft: float | None, avg_goals_ht: float | None
    ) -> None:
        """Définit les moyennes de référence du championnat pour l'estimation."""
        self._league_avg_goals_ft = avg_goals_ft
        self._league_avg_goals_ht = avg_goals_ht

    @classmethod
    def _canonical_market_key(cls, key: Any, threshold: Any = None) -> str:
        market_key = str(key)
        parts = market_key.split(":")
        if (
            len(parts) >= 2
            and parts[0].casefold() == "g17"
            and parts[1].casefold() in {"t9", "t10"}
        ):
            raw_threshold = parts[2] if len(parts) > 2 else threshold
            line = cls._safe_float(raw_threshold)
            if line is not None:
                return f"g17:{parts[1].casefold()}:{line:g}"
        return market_key

    def discover_from_match(self, match: dict[str, Any]) -> None:
        """Extrait tous les marchés présents dans un match (découverte dynamique).

        Parcourt eventGroups, markets, regulation_markets_history, etc. sans
        présupposer de liste fermée.
        """
        if not isinstance(match, dict):
            return

        # 1. Via eventGroups (flux 1xBet brut)
        event_groups = match.get("eventGroups")
        if isinstance(event_groups, list):
            for group in event_groups:
                if not isinstance(group, dict):
                    continue
                group_id = group.get("groupId")
                events = group.get("events", [])
                if isinstance(events, list):
                    for event in events:
                        if not isinstance(event, dict):
                            continue
                        market_key = self._canonical_market_key(
                            f"g{group_id}:t{event.get('type')}",
                            event.get("parameter", event.get("threshold")),
                        )
                        self.discovered_markets.add(market_key)
                        odds = self._safe_float(event.get("cf"))
                        if odds:
                            self.market_odds[market_key].append(odds)
                        self.market_frequencies[market_key]["observed"] += 1

        # 2. Via regulation_markets_history (déjà stockées en base)
        markets_history = match.get("regulation_markets") or match.get(
            "markets_history"
        )
        if isinstance(markets_history, list):
            for mq in markets_history:
                if not isinstance(mq, dict):
                    continue
                key = mq.get("key") or mq.get("market_key")
                if key:
                    market_key = self._canonical_market_key(
                        key, mq.get("threshold")
                    )
                    self.discovered_markets.add(market_key)
                    odds = self._safe_float(mq.get("odds"))
                    if odds:
                        self.market_odds[market_key].append(odds)
                    self.market_frequencies[market_key]["observed"] += 1

        # 3. Via MarketQuote directement (dataclass convertie)
        market_quotes = match.get("market_quotes") or match.get("quotes")
        if isinstance(market_quotes, list):
            for mq in market_quotes:
                if isinstance(mq, dict):
                    key = mq.get("key")
                    odds = mq.get("odds")
                    threshold = mq.get("threshold")
                else:
                    key = getattr(mq, "key", None)
                    odds = getattr(mq, "odds", None)
                    threshold = getattr(mq, "threshold", None)
                if key:
                    market_key = self._canonical_market_key(key, threshold)
                    self.discovered_markets.add(market_key)
                    o = self._safe_float(odds)
                    if o:
                        self.market_odds[market_key].append(o)
                    self.market_frequencies[market_key]["observed"] += 1

    @staticmethod
    def _safe_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _estimate_goals_for_team(
        self,
        team_features: TeamFeatures | None,
        is_home: bool,
        phase: str = "FT",
    ) -> float | None:
        if team_features is None:
            return None
        if phase == "FT":
            team_gf = team_features.avg_goals_for("FT") or 0.0
            team_ga = team_features.avg_goals_against("FT") or 0.0
            league_avg = self._league_avg_goals_ft or 2.5
        else:
            team_gf = team_features.avg_goals_for("HT") or 0.0
            team_ga = team_features.avg_goals_against("HT") or 0.0
            league_avg = self._league_avg_goals_ht or 1.2

        if team_features.matches_with_ft_score == 0 and phase == "FT":
            return league_avg / 2.0
        if team_features.matches_with_ht_score == 0 and phase == "HT":
            return league_avg / 2.0

        home_factor = 1.1 if is_home else 0.9
        attack_strength = team_gf / league_avg if league_avg > 0 else 1.0
        defense_weakness = team_ga / league_avg if league_avg > 0 else 1.0
        lam = league_avg * attack_strength * defense_weakness * home_factor / 2.0
        return max(0.05, lam)

    def _estimate_match_goals(
        self,
        team1_features: TeamFeatures | None,
        team2_features: TeamFeatures | None,
        phase: str = "FT",
    ) -> tuple[float, float] | None:
        if team1_features is None or team2_features is None:
            return None
        lam1 = self._estimate_goals_for_team(team1_features, True, phase)
        lam2 = self._estimate_goals_for_team(team2_features, False, phase)
        if lam1 is None or lam2 is None:
            return None
        return lam1, lam2

    def _prob_over_from_lambdas(
        self, lam1: float, lam2: float, line: float, max_goals: int = 10
    ) -> float | None:
        if lam1 is None or lam2 is None:
            return None
        total_lam = lam1 + lam2
        prob_under = 0.0
        for k in range(int(line) + 1):
            for i in range(k + 1):
                j = k - i
                prob_under += poisson_probability(lam1, i) * poisson_probability(
                    lam2, j
                )
        return 1.0 - prob_under

    def evaluate_market(
        self,
        market_key: str,
        team1_features: TeamFeatures | None = None,
        team2_features: TeamFeatures | None = None,
        league_features: LeagueFeatures | None = None,
    ) -> dict[str, Any]:
        odds_list = self.market_odds.get(market_key, [])
        freq = self.market_frequencies.get(market_key, {})
        observed_count = freq.get("observed", 0)

        avg_odds = sum(odds_list) / len(odds_list) if odds_list else None
        estimated = None
        coverage = "insuffisant"
        if team1_features and team2_features and league_features:
            t1_matches = team1_features.matches_with_ft_score
            t2_matches = team2_features.matches_with_ft_score
            lg_matches = league_features.matches_with_score

            if t1_matches >= 5 and t2_matches >= 5 and lg_matches >= 5:
                coverage = "bon"
            elif t1_matches >= 3 and t2_matches >= 3 and lg_matches >= 3:
                coverage = "partiel"
            else:
                coverage = "faible"

            estimated = self._estimate_market_probability(
                market_key, team1_features, team2_features, league_features
            )

        reliable_data = estimated is not None and coverage in {"bon", "partiel"}
        estimated_probability_pct = (
            estimated * 100
            if estimated is not None and coverage in {"bon", "partiel"}
            else None
        )
        quant_evaluation = evaluate_quant_market(
            avg_odds,
            estimated_probability_pct,
            reliable_data,
        )
        implied_pct = quant_evaluation["implied_probability_pct"]
        implied = (
            implied_pct / 100
            if isinstance(implied_pct, (int, float))
            else None
        )
        raw_ev_pct = quant_evaluation["ev_pct"]
        ev_pct = raw_ev_pct if isinstance(raw_ev_pct, (int, float)) else None
        value = 1 + ev_pct / 100 if ev_pct is not None else None

        rarity = "inconnu"
        if observed_count >= 30:
            rarity = "frequent"
        elif observed_count >= 10:
            rarity = "modere"
        else:
            rarity = "rare"

        has_data = observed_count > 0 or reliable_data

        return {
            "market_key": market_key,
            "observed_count": observed_count,
            "avg_odds": avg_odds,
            "implied_probability": implied,
            "implied_probability_pct": implied_pct,
            "estimated_probability": estimated if reliable_data else None,
            "edge_pct": quant_evaluation["edge_pct"],
            "ev_pct": ev_pct,
            "kelly_stake_pct": quant_evaluation["kelly_stake_pct"],
            "status": quant_evaluation["status"],
            "has_reliable_data": reliable_data,
            "value": value,
            "rarity": rarity,
            "has_data": has_data,
            "coverage": coverage,
        }

    def _estimate_market_probability(
        self,
        market_key: str,
        t1: TeamFeatures,
        t2: TeamFeatures,
        league: LeagueFeatures,
    ) -> float | None:
        mk = market_key.lower()

        total_market = mk.split(":")
        if (
            len(total_market) >= 2
            and total_market[0] == "g17"
            and total_market[1] in {"t9", "t10"}
        ):
            line = (
                self._safe_float(total_market[2])
                if len(total_market) > 2
                else 2.5
            )
            lambdas = self._estimate_match_goals(t1, t2, "FT")
            if line is None or lambdas is None:
                return None
            probability_over = self._prob_over_from_lambdas(
                lambdas[0], lambdas[1], line
            )
            if probability_over is None:
                return None
            return (
                probability_over
                if total_market[1] == "t9"
                else 1.0 - probability_over
            )

        if "total" in mk or "over" in mk or "under" in mk:
            parts = mk.split(":")
            line = 2.5
            for p in parts:
                try:
                    line = float(p)
                    break
                except ValueError:
                    continue
            lambdas = self._estimate_match_goals(t1, t2, "FT")
            if lambdas:
                return self._prob_over_from_lambdas(lambdas[0], lambdas[1], line)
            return None

        if "btts" in mk or "les deux equipes" in mk:
            lambdas = self._estimate_match_goals(t1, t2, "FT")
            if lambdas:
                lam1, lam2 = lambdas
                p1_zero = poisson_probability(lam1, 0)
                p2_zero = poisson_probability(lam2, 0)
                return 1.0 - p1_zero - p2_zero + (p1_zero * p2_zero)
            return None

        if ":t1" in mk or mk.endswith(":1"):
            lambdas = self._estimate_match_goals(t1, t2, "FT")
            if lambdas:
                lam1, lam2 = lambdas
                p = 0.0
                for i in range(0, 8):
                    for j in range(0, i):
                        p += poisson_probability(lam1, i) * poisson_probability(
                            lam2, j
                        )
                return p
            return None
        if ":t2" in mk or mk.endswith(":2"):
            lambdas = self._estimate_match_goals(t1, t2, "FT")
            if lambdas:
                lam1, lam2 = lambdas
                p = 0.0
                for i in range(0, 8):
                    p += poisson_probability(lam1, i) * poisson_probability(lam2, i)
                return p
            return None
        if ":t3" in mk or mk.endswith(":3"):
            lambdas = self._estimate_match_goals(t1, t2, "FT")
            if lambdas:
                lam1, lam2 = lambdas
                p = 0.0
                for i in range(0, 8):
                    for j in range(i + 1, 8):
                        p += poisson_probability(lam1, i) * poisson_probability(
                            lam2, j
                        )
                return p
            return None

        return None

    def all_evaluations(
        self,
        team1_features: TeamFeatures | None = None,
        team2_features: TeamFeatures | None = None,
        league_features: LeagueFeatures | None = None,
    ) -> list[dict[str, Any]]:
        results = [
            self.evaluate_market(mk, team1_features, team2_features, league_features)
            for mk in self.discovered_markets
        ]
        results.sort(
            key=lambda r: (
                r["has_data"],
                r["coverage"] == "bon",
                r["coverage"] == "partiel",
                r["ev_pct"] if r["ev_pct"] is not None else -999,
            ),
            reverse=True,
        )
        return results
