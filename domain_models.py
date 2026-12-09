"""Typed data structures shared by the match parser, predictor, and bot."""

from __future__ import annotations

from dataclasses import dataclass


# Les matchs virtuels à score élevé utilisent généralement ces lignes.
SUPPORTED_MATCH_TOTAL_LINES = frozenset((4.5, 5.5, 6.5, 7.5))


def is_settleable_total_line(threshold: float | None, sport_id: int | None = None) -> bool:
    """Renvoie True si `threshold` est une ligne de total parable.

    - Football (sport_id 1 ou None) : uniquement les lignes dans SUPPORTED_MATCH_TOTAL_LINES.
    - Basketball (4) / Tennis (5) : toute valeur se terminant par .5 est valide.
    """
    if threshold is None:
        return False
    try:
        t = float(threshold)
    except (TypeError, ValueError):
        return False
    # Lignes football classiques
    if t in SUPPORTED_MATCH_TOTAL_LINES:
        return True
    # Toute ligne half-point valide pour basket/tennis
    if sport_id in (4, 5):
        return abs(t - round(t)) >= 0.4  # accepte X.5 (0.5 ± tolérance float)
    return False


@dataclass(frozen=True)
class OddsSample:
    timestamp: float
    odds: float


@dataclass(frozen=True)
class OddsSignal:
    game_id: str
    market: str
    old_odds: float
    current_odds: float
    drop_pct: float
    market_key: str = ""


@dataclass(frozen=True)
class SignalReport:
    signals: tuple[OddsSignal, ...]

    @property
    def STRONG_SIGNAL(self) -> bool:
        return bool(self.signals)


@dataclass(frozen=True)
class MarketQuote:
    key: str
    label: str
    group_id: int
    event_type: int
    odds: float
    threshold: float | None = None
    score: tuple[int, int] | None = None
    is_center: bool = False
    group_label: str = ""
    outcome_label: str = ""
    sport_id: int | None = None  # 1=Football, 4=Basketball, 5=Tennis
    is_extra_penalties: bool = False
    is_model_ou: bool = False


@dataclass(frozen=True)
class ExactScorePrediction:
    score: tuple[int, int]
    odds: float | None
    probability_pct: float


@dataclass(frozen=True)
class TotalBalance:
    threshold: float
    over_odds: float
    under_odds: float
    over_probability_pct: float
    under_probability_pct: float
    selected_side: str
    selected_odds: float
    selected_probability_pct: float


@dataclass(frozen=True)
class MarketProbability:
    group_id: int
    event_type: int
    label: str
    odds: float
    probability_pct: float


@dataclass(frozen=True)
class TeamTotalPrediction:
    team_number: int
    threshold: float
    selected_side: str
    selected_odds: float


@dataclass(frozen=True)
class ExtraPenaltiesPrediction:
    yes_odds: float
    no_odds: float
    likely_outcome: str
    likely_odds: float


@dataclass(frozen=True)
class GameAnalysis:
    exact_scores: tuple[ExactScorePrediction, ...]
    balanced_total: TotalBalance | None
    market_probabilities: tuple[MarketProbability, ...] = ()
    team_totals: tuple[TeamTotalPrediction, ...] = ()
    regulation_markets: tuple[MarketQuote, ...] = ()
    extra_penalties: ExtraPenaltiesPrediction | None = None


@dataclass(frozen=True)
class CycleStatistics:
    recent_count: int = 0
    recent_average_goals: float | None = None
    current_hour: int = 0
    hour_match_count: int = 0
    regime: str = "CYCLE MIXTE"
    recent_sudden_death_pct: float = 0.0
    hour_sudden_death_pct: float = 0.0


@dataclass
class MatchDeliveryState:
    prematch_alert_sent: bool = False
    live_alert_sent: bool = False
    prematch_analysis_sent: bool = False
    live_analysis_sent: bool = False
