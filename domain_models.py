"""Typed data structures shared by the match parser, predictor, and bot."""

from __future__ import annotations

from dataclasses import dataclass


SUPPORTED_MATCH_TOTAL_LINES = frozenset((4.5, 5.5, 6.5, 7.5))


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
    is_extra_penalties: bool = False


@dataclass(frozen=True)
class ExactScorePrediction:
    score: tuple[int, int]
    odds: float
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
    extra_penalties: ExtraPenaltiesPrediction | None = None
    regulation_markets: tuple[MarketQuote, ...] = ()


@dataclass(frozen=True)
class CycleStatistics:
    regime: str = "CYCLE MIXTE"
    recent_count: int = 0
    recent_sudden_death_pct: float = 0.0
    recent_average_goals: float | None = None
    current_hour: int = 0
    hour_match_count: int = 0
    hour_sudden_death_pct: float = 0.0


@dataclass
class MatchDeliveryState:
    prematch_alert_sent: bool = False
    live_alert_sent: bool = False
    prematch_analysis_sent: bool = False
    live_analysis_sent: bool = False
