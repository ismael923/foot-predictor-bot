"""Calculs quantitatifs du moteur QuotaQuant, adaptés au pipeline Python."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any


def round_to(value: float, decimals: int = 2) -> float:
    quantum = Decimal(1).scaleb(-decimals)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def calculate_implied_probability(odds: float) -> float:
    if isinstance(odds, bool) or not math.isfinite(odds) or odds <= 1:
        raise ValueError("La cote décimale doit être strictement supérieure à 1.00.")
    return round_to((1 / odds) * 100)


def calculate_edge(real_probability_pct: float, odds: float) -> float:
    if (
        isinstance(real_probability_pct, bool)
        or not math.isfinite(real_probability_pct)
        or not 0 <= real_probability_pct <= 100
    ):
        raise ValueError("La probabilité réelle doit être comprise entre 0 et 100%.")
    return round_to(real_probability_pct - calculate_implied_probability(odds))


def calculate_expected_value(real_probability_pct: float, odds: float) -> float:
    if isinstance(odds, bool) or not math.isfinite(odds) or odds <= 1:
        raise ValueError("La cote décimale doit être strictement supérieure à 1.00.")
    if (
        isinstance(real_probability_pct, bool)
        or not math.isfinite(real_probability_pct)
        or not 0 <= real_probability_pct <= 100
    ):
        raise ValueError("La probabilité réelle doit être comprise entre 0 et 100%.")
    return round_to(((real_probability_pct / 100) * odds - 1) * 100)


def calculate_kelly_stake_pct(
    real_probability_pct: float,
    odds: float,
    mode: str = "quarter",
) -> float:
    if mode not in {"quarter", "half", "full", "flat"}:
        raise ValueError("Mode Kelly inconnu.")
    if (
        isinstance(real_probability_pct, bool)
        or not math.isfinite(real_probability_pct)
        or not 0 <= real_probability_pct <= 100
        or isinstance(odds, bool)
        or not math.isfinite(odds)
        or odds <= 1
    ):
        return 0.0
    if mode == "flat":
        return 1.0 if real_probability_pct > (1 / odds) * 100 else 0.0

    probability = real_probability_pct / 100
    full_kelly = (probability * (odds - 1) - (1 - probability)) / (odds - 1)
    if full_kelly <= 0:
        return 0.0
    fraction = {"quarter": 0.25, "half": 0.5, "full": 1.0}[mode]
    return round_to(min(full_kelly * fraction * 100, 25))


def poisson_probability(mean: float, goals: int) -> float:
    if goals < 0:
        return 0.0
    if mean <= 0:
        return 1.0 if goals == 0 else 0.0
    return math.exp(-mean) * mean**goals / math.factorial(goals)


def calculate_poisson_exact_scores(
    home_expected_goals: float,
    away_expected_goals: float,
    limit: int = 4,
) -> list[dict[str, Any]]:
    if (
        not math.isfinite(home_expected_goals)
        or not math.isfinite(away_expected_goals)
        or home_expected_goals <= 0
        or away_expected_goals <= 0
        or isinstance(limit, bool)
        or limit <= 0
    ):
        return []

    scores = [
        {
            "score": f"{home}-{away}",
            "probability_pct": round_to(
                poisson_probability(home_expected_goals, home)
                * poisson_probability(away_expected_goals, away)
                * 100
            ),
        }
        for home in range(6)
        for away in range(6)
    ]
    return sorted(
        scores,
        key=lambda item: item["probability_pct"],
        reverse=True,
    )[:limit]


def evaluate_market(
    odds: float | None,
    estimated_probability_pct: float | None,
    has_reliable_data: bool,
    kelly_mode: str = "quarter",
) -> dict[str, float | str | None]:
    valid_odds = (
        odds
        if isinstance(odds, (int, float))
        and not isinstance(odds, bool)
        and math.isfinite(odds)
        and odds > 1
        else None
    )
    implied = (
        calculate_implied_probability(valid_odds)
        if valid_odds is not None
        else None
    )
    valid_probability = (
        estimated_probability_pct
        if isinstance(estimated_probability_pct, (int, float))
        and not isinstance(estimated_probability_pct, bool)
        and math.isfinite(estimated_probability_pct)
        and 0 < estimated_probability_pct < 100
        else None
    )
    if not has_reliable_data or valid_probability is None or valid_odds is None:
        return {
            "implied_probability_pct": implied,
            "edge_pct": None,
            "ev_pct": None,
            "kelly_stake_pct": None,
            "status": "non_evaluable_faute_de_data",
        }

    ev = calculate_expected_value(valid_probability, valid_odds)
    return {
        "implied_probability_pct": implied,
        "edge_pct": calculate_edge(valid_probability, valid_odds),
        "ev_pct": ev,
        "kelly_stake_pct": (
            calculate_kelly_stake_pct(valid_probability, valid_odds, kelly_mode)
            if ev > 0
            else 0.0
        ),
        "status": "value_bet" if ev > 0 else "no_value",
    }
