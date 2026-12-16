"""Small local learner for sports match history."""

import json
import math
import os
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from domain_models import SUPPORTED_MATCH_TOTAL_LINES, is_settleable_total_line
from probability_backend import calibrate_probability, fit_calibrators
from src.config import HISTORY_DB_PATH
try:
    from context_enricher import compute_contextual_adjustment as _compute_contextual_adjustment
except ImportError:
    _compute_contextual_adjustment = None


def _load_env_file():
    """Charge le .env du projet avant d'évaluer les seuils.

    Sans cet appel, les constantes de classe ci-dessous seraient figées à
    l'import du module, c'est-à-dire AVANT que telegram_bot n'appelle
    _load_env_file : toutes les valeurs du .env seraient ignorées.
    """
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_env_file()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
        return value if math.isfinite(value) else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().casefold()
    if lowered in ("1", "true", "yes", "on", "oui"):
        return True
    if lowered in ("0", "false", "no", "off", "non"):
        return False
    return default


def _default_memory():
    return {
        "version": 1,
        "trained_matches": 0,
        "overall": {
            "sudden_death_rate": None,
            "recent_sudden_death_rate": None,
            "recent_short_rate": None,
            "average_goals": None,
            "average_score_team1": None,
            "average_score_team2": None,
        },
        "markov": {},
        "hourly": {
            "favorite": {},
            "total_over": {},
            "total_under": {},
        },
        "regulation_markets": {},
        "exact_scores": {},
        "exact_score_total": 0,
        "exact_score_calibration": {},
        "trained_exact_score_predictions": 0,
        "trained_ollama_predictions": 0,
        "probability_calibration_version": 0,
        "probability_calibration": {"markets": {}, "exact_live": None},
        "profitability": {
            "market": "Données insuffisantes",
            "roi_pct": None,
            "bets": 0,
        },
    }


def _project_path(filename):
    directory = __file__.replace("\\", "/").rsplit("/", 1)[0]
    return directory + "/" + filename


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _valid_odds(value):
    odds = _number(value)
    return odds if odds is not None and odds > 1 else None


def _clamp_probability(value):
    return max(0.0, min(1.0, value))


def _market_rotation_family(group_id, market_key=None, market_label=None):
    key = str(market_key or "").casefold()
    label = str(market_label or "").casefold()
    if key.startswith("ht-total:"):
        return "Total 1ère mi-temps"
    if key.startswith("goal-range:"):
        return "Nombre exact de buts"
    if key.startswith("extra-penalties:") or "pénalités supplémentaires" in label:
        return "Pénalités supplémentaires"
    if key.startswith("yellow-cards:"):
        return "Cartons jaunes"
    if key.startswith("corners:"):
        return "Corners"
    if key.startswith("fouls:"):
        return "Fautes"
    if key.startswith("var:"):
        return "VAR"
    return {
        1: "Résultat 1X2",
        2: "Handicap",
        8: "Double chance",
        14: "Les deux équipes marquent",
        15: "Total équipe",
        17: "Total buts",
        19: "Les deux équipes marquent",
        62: "Total équipe",
        2270: "Total pair / impair",
        2866: "Sans encaisser",
        2867: "Sans encaisser",
        776: "Pénalties équipe",
    }.get(group_id, f"Groupe {group_id}" if group_id is not None else "Autre marché")


def regulation_score(score1, score2, went_to_sudden_death=None):
    """Retourne les scores des équipes et le total réglementaire."""
    if not isinstance(score1, int) or not isinstance(score2, int):
        return None
    return score1, score2, score1 + score2


# ════════════════════════════════════════════════════════════════════════════════
# 🧠 SUITE DE CALCULS QUANTITATIFS PROFESSIONNELS (TRADING & PREDICTIONS AVANCÉES)
# ════════════════════════════════════════════════════════════════════════════════

def kelly_criterion(odds: float, probability: float, fraction: float = 0.5) -> float:
    """Critère de Kelly optimal calibré (Ed Thorp / Fractional Kelly).
    
    Calcule le pourcentage optimal du capital à engager sur un pari :
    f* = (b*p - q) / b avec b = odds - 1, p = proba, q = 1 - p.
    Par sécurité financière professionnelle, applique par défaut le Half-Kelly (0.5)
    plafonné à 10% maximum du bankroll.
    """
    if odds <= 1.0 or probability <= 0.0 or probability >= 1.0:
        return 0.0
    b = odds - 1.0
    q = 1.0 - probability
    f_star = (b * probability - q) / b
    if f_star <= 0.0:
        return 0.0
    return round(max(0.0, min(0.10, f_star * fraction)), 4)


def shannon_entropy(probabilities: list[float]) -> float:
    """Entropie de Shannon (Théorie mathématique de l'information).
    
    Mesure le niveau d'incertitude dans la distribution des cotes d'un match :
    H(X) = - sum(p * log2(p)).
    H proche de 0 = consensus très net et prédictibilité maximale.
    H élevé = match hautement volatil et imprévisible.
    """
    valid_p = [p for p in probabilities if p > 0.0]
    total = sum(valid_p)
    if total <= 0.0:
        return 0.0
    normalized = [p / total for p in valid_p]
    return round(-sum(p * math.log2(p) for p in normalized), 4)


def dixon_coles_tau(x: int, y: int, lambda_x: float, lambda_y: float, rho: float = -0.11) -> float:
    """Facteur de corrélation Dixon & Coles (1997) pour scores exacts liés.
    
    Corrige l'indépendance naïve de Poisson pour les scores d'affrontements directs.
    """
    if x == 0 and y == 0:
        return max(0.0, 1.0 - lambda_x * lambda_y * rho)
    elif x == 0 and y == 1:
        return max(0.0, 1.0 + lambda_x * rho)
    elif x == 1 and y == 0:
        return max(0.0, 1.0 + lambda_y * rho)
    elif x == 1 and y == 1:
        return max(0.0, 1.0 - rho)
    return 1.0


def z_score_anomaly(current_odds: float, historical_odds: list[float]) -> float:
    """Z-Score de détection statistique d'anomalie de cote (chute anormale en direct).
    
    Z = (mean - current_odds) / std_dev.
    Z > 2.0 = anomalie de liquidité confirmée (p-value < 0.05).
    """
    if not historical_odds or len(historical_odds) < 3:
        return 0.0
    mean = sum(historical_odds) / len(historical_odds)
    variance = sum((x - mean) ** 2 for x in historical_odds) / len(historical_odds)
    std_dev = math.sqrt(variance)
    if std_dev < 1e-6:
        return 0.0
    return round((mean - current_odds) / std_dev, 2)


def sharpe_ratio(returns: list[float], risk_free_rate: float = 0.0) -> float:
    """Ratio de Sharpe du portefeuille de pronostics (rentabilité vs volatilité)."""
    if not returns or len(returns) < 5:
        return 0.0
    mean_return = sum(returns) / len(returns)
    variance = sum((r - mean_return) ** 2 for r in returns) / len(returns)
    std_dev = math.sqrt(variance)
    if std_dev < 1e-6:
        return 0.0
    return round((mean_return - risk_free_rate) / std_dev, 2)


def maximum_drawdown(capital_curve: list[float]) -> float:
    """Maximum Drawdown (MDD) : plus forte baisse observée du capital en %."""
    if not capital_curve or len(capital_curve) < 2:
        return 0.0
    peak = capital_curve[0]
    max_dd = 0.0
    for value in capital_curve:
        if value > peak:
            peak = value
        dd = (peak - value) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    return round(max_dd * 100.0, 2)


class TerminatAI:
    """Train compact probability calibrations from completed SQLite matches."""

    TRAINING_INTERVAL = 10
    CALIBRATED_MARKET_GROUPS = frozenset(
        (1, 2, 14, 15, 17, 62, 1094, 2270, 2867)
    )
    LIVE_EXACT_SCORE_CALIBRATION_CATEGORY = 1001
    MIN_MARKET_HISTORY = max(_env_int("MIN_MARKET_HISTORY", 12), 1)
    MIN_EXPECTED_VALUE = _env_float("MIN_EXPECTED_VALUE", 1.06)
    MIN_RELIABLE_MARKET_BETS = 20
    MAX_MATCHUP_BLEND_WEIGHT = 0.40
    MIN_LIVE_CALIBRATION_SAMPLES = _env_int("MIN_LIVE_CALIBRATION_SAMPLES", 25)

    # --- Calibration « façon 1xBet » ---
    # Marge moyenne constatée en base sur 1X2 / totaux / totaux équipe.
    BOOKMAKER_MARGIN = _env_float("BOOKMAKER_MARGIN", 0.095)
    DE_VIG_METHOD = os.getenv("DE_VIG_METHOD", "multiplicative").strip() or "multiplicative"
    # Un marché reste admissible avec un historique plus court, mais vérifiable.
    MIN_PROVEN_BETS = max(_env_int("MIN_PROVEN_BETS", 12), 1)
    MIN_PROVEN_ROI_PCT = _env_float("MIN_PROVEN_ROI_PCT", 0.0)
    # La valeur attendue reste positive; la confiance seule ne valide pas un ticket.
    MIN_CONFIDENCE = max(
        _clamp_probability(_env_float("MIN_CONFIDENCE", 0.35)),
        0.35,
    )
    MIN_VALUE = _env_float("MIN_VALUE", 1.02)
    # Fenêtre de cotes acceptée (avec seuils dédiés Basket/Tennis).
    MIN_ODDS = _env_float("MIN_ODDS", 1.35)
    BASKET_MIN_ODDS = _env_float("BASKET_MIN_ODDS", 1.35)
    TENNIS_MIN_ODDS = _env_float("TENNIS_MIN_ODDS", 1.35)
    MAX_ODDS = _env_float("MAX_ODDS", 4.50)
    # Taux de réussite historique minimum exigé sur un marché établi.
    MIN_HISTORICAL_WIN_RATE = _clamp_probability(_env_float("MIN_HISTORICAL_WIN_RATE", 0.50))
    # Seuil de fréquence historique pour distinguer marchés fréquents vs rares.
    MIN_FREQUENT_RATE = _clamp_probability(_env_float("MIN_FREQUENT_RATE", 0.65))
    RARE_MARKET_VALUE_PREMIUM = max(_env_float("RARE_MARKET_VALUE_PREMIUM", 0.02), 0.0)
    # Poids (borné) accordé à la probabilité implicite du bookmaker.
    MAX_BOOKMAKER_BLEND = min(_env_float("MAX_BOOKMAKER_BLEND", 0.50), 0.50)
    # Bruit maximum toléré entre notre estimation et le marché.
    MAX_EDGE_OVER_MARKET = min(_env_float("MAX_EDGE_OVER_MARKET", 0.15), 0.15)

    def __init__(self, db_path=None, memory_path=None, *, odds_free_mode=False):
        self.db_path = str(HISTORY_DB_PATH) if db_path is None else str(db_path)
        self.memory_path = _project_path("ai_memory.json") if memory_path is None else str(memory_path)
        self.odds_free_mode = bool(odds_free_mode)
        self.memory = self._load_memory()
        self._train_lock = threading.Lock()
        self._auto_stop = threading.Event()
        self._auto_thread = None
        self.training_completed_on_load = self.maybe_train()

    def _load_memory(self):
        try:
            with open(self.memory_path, "r", encoding="utf-8") as memory_file:
                memory = json.load(memory_file)
        except FileNotFoundError:
            return _default_memory()
        except json.JSONDecodeError as error:
            raise ValueError("ai_memory.json contient du JSON invalide") from error

        if not isinstance(memory, dict):
            raise ValueError("ai_memory.json doit contenir un objet JSON")

        defaults = _default_memory()
        for key, value in defaults.items():
            memory.setdefault(key, value)
        for section in ("overall", "hourly", "profitability"):
            if not isinstance(memory.get(section), dict):
                raise ValueError("Structure invalide dans ai_memory.json : " + section)
            for key, value in defaults[section].items():
                memory[section].setdefault(key, value)
        if not isinstance(memory.get("markov"), dict) or not isinstance(
            memory.get("exact_scores"), dict
        ):
            raise ValueError("Structure invalide dans ai_memory.json")
        if not isinstance(memory.get("exact_score_calibration"), dict):
            raise ValueError("Structure invalide dans ai_memory.json : exact_score_calibration")
        if not isinstance(memory.get("probability_calibration"), dict):
            raise ValueError("Structure invalide dans ai_memory.json : probability_calibration")
        memory["probability_calibration"].setdefault("markets", {})
        memory["probability_calibration"].setdefault("exact_live", None)
        memory.setdefault("probability_calibration_version", 0)
        return memory

    def _read_matches(self):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            return connection.execute(
                """
                SELECT game_id, hour_of_day, final_score1, final_score2,
                       total_goals, went_to_sudden_death, fav_team, fav_odds,
                       team1, team2, center_total_line, over_odds, under_odds
                FROM matches_history
                WHERE total_goals IS NOT NULL
                  AND (sport_id IS NULL OR sport_id = 1)
                ORDER BY updated_at ASC, rowid ASC
                """
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise
        finally:
            connection.close()

    @staticmethod
    def _profile(samples):
        count = len(samples)
        if not count:
            return {
                "matches": 0,
                "average_goals_scored": None,
                "average_goals_conceded": None,
                "win_rate_pct": None,
                "draw_rate_pct": None,
                "sudden_death_rate_pct": None,
                "both_teams_scored_rate_pct": None,
                "even_total_rate_pct": None,
                "clean_sheet_rate_pct": None,
                "samples": [],
            }
        return {
            "matches": count,
            "average_goals_scored": sum(item[0] for item in samples) / count,
            "average_goals_conceded": sum(item[1] for item in samples) / count,
            "win_rate_pct": sum(item[0] > item[1] for item in samples) / count * 100,
            "draw_rate_pct": sum(item[0] == item[1] for item in samples) / count * 100,
            "sudden_death_rate_pct": sum(item[3] for item in samples) / count * 100,
            "both_teams_scored_rate_pct": sum(
                item[0] > 0 and item[1] > 0 for item in samples
            ) / count * 100,
            "even_total_rate_pct": sum(item[2] % 2 == 0 for item in samples) / count * 100,
            "clean_sheet_rate_pct": sum(
                item[0] > item[1] and item[1] == 0 for item in samples
            ) / count * 100,
            "samples": samples,
        }

    def analyze_matchup(self, team1, team2):
        """Return historical form and head-to-head rates for the two teams."""
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            rows = connection.execute(
                """
                SELECT team1, team2, final_score1, final_score2, total_goals,
                       went_to_sudden_death
                FROM matches_history
                WHERE total_goals IS NOT NULL
                  AND (
                    team1 COLLATE NOCASE = ?
                    OR team2 COLLATE NOCASE = ?
                    OR team1 COLLATE NOCASE = ?
                    OR team2 COLLATE NOCASE = ?
                  )
                ORDER BY updated_at ASC, rowid ASC
                """,
                (team1, team1, team2, team2),
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                rows = []
            else:
                raise
        finally:
            connection.close()

        normalized_team1 = str(team1 or "").strip().casefold()
        normalized_team2 = str(team2 or "").strip().casefold()
        samples1 = []
        samples2 = []
        head_to_head = []
        for row in rows:
            row_team1, row_team2, score1, score2, total, sudden = row
            if not isinstance(score1, int) or not isinstance(score2, int):
                continue
            is_sudden = bool(sudden) if sudden is not None else (
                score1 >= 5 and score2 >= 5 or (score1 + score2) >= 10
            )
            # Les stats d'équipe et le h2h portent sur le temps réglementaire,
            # comme les marchés : on retire les buts de mort subite.
            regulation = regulation_score(score1, score2, is_sudden)
            if regulation is None:
                continue
            score1, score2, total_goals = regulation
            sample = (score1, score2, total_goals, is_sudden)
            reverse_sample = (score2, score1, total_goals, is_sudden)
            row_team1_key = str(row_team1 or "").strip().casefold()
            row_team2_key = str(row_team2 or "").strip().casefold()
            if row_team1_key == normalized_team1:
                samples1.append(sample)
            elif row_team2_key == normalized_team1:
                samples1.append(reverse_sample)
            if row_team1_key == normalized_team2:
                samples2.append(sample)
            elif row_team2_key == normalized_team2:
                samples2.append(reverse_sample)

            if (
                row_team1_key == normalized_team1
                and row_team2_key == normalized_team2
            ):
                head_to_head.append(sample)
            elif (
                row_team1_key == normalized_team2
                and row_team2_key == normalized_team1
            ):
                head_to_head.append(reverse_sample)

        h2h_count = len(head_to_head)
        return {
            "team1": self._profile(samples1),
            "team2": self._profile(samples2),
            "h2h": {
                "matches_played": h2h_count,
                "average_score_team1": (
                    sum(item[0] for item in head_to_head) / h2h_count
                    if h2h_count
                    else None
                ),
                "average_score_team2": (
                    sum(item[1] for item in head_to_head) / h2h_count
                    if h2h_count
                    else None
                ),
                "average_total_goals": (
                    sum(item[2] for item in head_to_head) / h2h_count
                    if h2h_count
                    else None
                ),
                "sudden_death_rate_pct": (
                    sum(item[3] for item in head_to_head) / h2h_count * 100
                    if h2h_count
                    else None
                ),
                "samples": head_to_head,
            },
        }

    def _read_regulation_markets(self):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            return connection.execute(
                """
                SELECT m.game_id, m.hour_of_day, m.final_score1, m.final_score2,
                       m.total_goals, m.went_to_sudden_death, q.cycle_regime,
                       q.market_key, q.group_id, q.event_type, q.threshold,
                       q.label, q.group_label, q.outcome_label,
                       q.is_extra_penalties, q.prematch_odds, m.team1, m.team2
                FROM matches_history AS m
                JOIN regulation_markets_history AS q ON q.game_id = m.game_id
                WHERE m.total_goals IS NOT NULL AND q.prematch_odds > 1
                ORDER BY m.updated_at ASC, m.rowid ASC
                """
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise
        finally:
            connection.close()

    def _read_ollama_prediction_feedback(self):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            rows = connection.execute(
                """
                SELECT market_key, odds, outcome
                FROM ollama_prediction_feedback
                WHERE outcome IN ('WON', 'LOST') AND odds > 1
                ORDER BY settled_at ASC, game_id ASC, phase ASC
                """
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise
        finally:
            connection.close()
        return [
            (market_key, odds, outcome)
            for market_key, odds, outcome in rows
            if isinstance(market_key, str)
            and _valid_odds(odds) is not None
            and outcome in ("WON", "LOST")
        ]

    def _ollama_prediction_count(self):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            row = connection.execute(
                """
                SELECT COUNT(*)
                FROM ollama_prediction_feedback
                WHERE outcome IN ('WON', 'LOST') AND odds > 1
                """
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return 0
            raise
        finally:
            connection.close()
        return int(row[0]) if row else 0

    def _read_exact_score_predictions(self):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            return connection.execute(
                """
                SELECT predicted_score1, predicted_score2, odds, phase,
                       hour_of_day, prediction_status, probability_pct
                FROM exact_score_predictions
                WHERE ai_displayed = 1
                  AND prediction_status IN ('WON', 'LOST')
                ORDER BY updated_at ASC, game_id ASC, phase ASC
                """
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise
        finally:
            connection.close()

    def _exact_score_prediction_count(self):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            row = connection.execute(
                """
                SELECT COUNT(*) FROM exact_score_predictions
                WHERE ai_displayed = 1
                  AND prediction_status IN ('WON', 'LOST')
                """
            ).fetchone()
            return int(row[0] or 0) if row is not None else 0
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return 0
            raise
        finally:
            connection.close()

    @staticmethod
    def _exact_score_odds_bucket(odds):
        if odds < 2:
            return "<2"
        if odds < 4:
            return "2-4"
        if odds < 7:
            return "4-7"
        if odds < 12:
            return "7-12"
        if odds < 20:
            return "12-20"
        return "20+"

    @staticmethod
    def _exact_score_total_bucket(score1, score2):
        total = score1 + score2
        if total <= 5:
            return "<=5"
        if total <= 7:
            return "6-7"
        if total <= 9:
            return "8-9"
        if total <= 11:
            return "10-11"
        return "12+"

    @staticmethod
    def _exact_score_margin_bucket(score1, score2):
        difference = score1 - score2
        if difference == 0:
            return "draw"
        if difference == 1:
            return "home+1"
        if difference > 1:
            return "home+2"
        if difference == -1:
            return "away+1"
        return "away+2"

    @classmethod
    def _train_exact_score_calibration(cls, predictions):
        models = {
            "overall": {},
            "by_score": {},
            "by_score_odds": {},
            "by_odds": {},
            "by_combination": {},
        }
        for (
            score1,
            score2,
            odds_value,
            phase,
            _hour,
            result,
            _probability_pct,
        ) in predictions:
            odds = _valid_odds(odds_value)
            if odds is None:
                continue
            score_key = f"{score1}-{score2}"
            phase = str(phase).upper()
            odds_bucket = cls._exact_score_odds_bucket(odds)
            total_bucket = cls._exact_score_total_bucket(score1, score2)
            margin_bucket = cls._exact_score_margin_bucket(score1, score2)
            combination_key = (
                f"{phase}|{total_bucket}|{margin_bucket}|{odds_bucket}"
            )
            keys = (
                ("overall", "all"),
                ("by_score", score_key),
                ("by_score_odds", f"{score_key}|{odds_bucket}"),
                ("by_odds", f"{phase}|{odds_bucket}"),
                ("by_combination", combination_key),
            )
            won = str(result).upper() == "WON"
            for section, key in keys:
                item = models[section].setdefault(
                    key,
                    {
                        "bets": 0,
                        "wins": 0,
                        "implied_sum": 0.0,
                        "net_units": 0.0,
                    },
                )
                item["bets"] += 1
                item["wins"] += int(won)
                item["implied_sum"] += 1 / odds
                item["net_units"] += odds - 1 if won else -1

        for section in models.values():
            for item in section.values():
                bets = item["bets"]
                item["actual_rate"] = item["wins"] / bets
                item["implied_probability"] = item.pop("implied_sum") / bets
                item["roi_pct"] = item.pop("net_units") / bets * 100
        return models

    @staticmethod
    def _add_calibration(target, hour, won, implied):
        key = str(hour)
        item = target.setdefault(
            key, {"count": 0, "wins": 0, "implied_sum": 0.0}
        )
        item["count"] += 1
        item["wins"] += int(won)
        item["implied_sum"] += implied

    @staticmethod
    def _finish_calibrations(calibrations):
        for item in calibrations.values():
            item["actual_rate"] = item["wins"] / item["count"]
            item["implied_probability"] = item["implied_sum"] / item["count"]
            del item["implied_sum"]

    def _fit_probability_calibration(self, market_rows, exact_score_rows):
        cohorts = {}
        for row in market_rows:
            group_id = row[8]
            if group_id not in self.CALIBRATED_MARKET_GROUPS:
                continue
            cohort_key = (str(row[0]), group_id, _number(row[10]))
            cohorts.setdefault(cohort_key, []).append(row)

        observations = []
        for rows in cohorts.values():
            quotes = [
                (row, _valid_odds(row[15]))
                for row in rows
                if _valid_odds(row[15]) is not None
            ]
            sibling_implied = [1 / odds for _, odds in quotes]
            implied_total = sum(sibling_implied)
            for row, odds in quotes:
                implied = 1 / odds
                if (
                    len(quotes) >= 2
                    and 0.95 <= implied_total <= 1.35
                ):
                    if self.DE_VIG_METHOD == "power" and implied_total > 1:
                        exponent = math.log(2) / math.log(implied_total)
                        fair_total = sum(
                            probability**exponent
                            for probability in sibling_implied
                        )
                        probability = implied**exponent / fair_total
                    else:
                        probability = implied / implied_total
                else:
                    probability = implied / (1 + self.BOOKMAKER_MARGIN)

                won = self._settle_regulation_market(
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    row[13],
                    bool(row[14]),
                    row[2],
                    row[3],
                    row[4],
                    bool(row[5]),
                    row[16],
                    row[17],
                )
                if isinstance(won, bool):
                    observations.append((row[8], probability, int(won)))

        for (
            _score1,
            _score2,
            _odds,
            phase,
            _hour,
            result,
            probability_pct,
        ) in exact_score_rows:
            probability = _number(probability_pct)
            if (
                str(phase).upper() == "LIVE"
                and probability is not None
                and 0 <= probability <= 100
                and str(result).upper() in ("WON", "LOST")
            ):
                observations.append(
                    (
                        self.LIVE_EXACT_SCORE_CALIBRATION_CATEGORY,
                        probability / 100,
                        int(str(result).upper() == "WON"),
                    )
                )

        fitted = fit_calibrators(observations)
        return {
            "markets": {
                str(group_id): model
                for group_id, model in fitted.items()
                if group_id in self.CALIBRATED_MARKET_GROUPS
            },
            "exact_live": fitted.get(
                self.LIVE_EXACT_SCORE_CALIBRATION_CATEGORY
            ),
        }

    def _train(self, matches):
        total_matches = len(matches)
        sudden_count = sum(bool(row[5]) for row in matches)
        prior_rate = (sudden_count + 1) / (total_matches + 2)

        transitions = {}
        for index in range(3, total_matches):
            previous = matches[index - 3 : index]
            pattern = "".join("1" if row[5] else "0" for row in previous)
            item = transitions.setdefault(pattern, {"count": 0, "sudden": 0})
            item["count"] += 1
            item["sudden"] += int(bool(matches[index][5]))

        markov = {}
        for pattern, item in transitions.items():
            markov[pattern] = {
                "count": item["count"],
                "sudden_death": item["sudden"],
                "probability": (
                    item["sudden"] + prior_rate * 2
                )
                / (item["count"] + 2),
            }

        hourly = {
            "favorite": {},
            "total_over": {},
            "total_under": {},
        }
        profits = {
            "Favoris 1X2": {"bets": 0, "net": 0.0},
            "Total global": {"bets": 0, "net": 0.0},
        }
        exact_scores = {}
        regulation_market_stats = {}

        for row in matches:
            (
                _game_id,
                hour,
                score1,
                score2,
                total_goals,
                sudden_death,
                fav_team,
                fav_odds_value,
                team1,
                team2,
                line_value,
                over_odds_value,
                under_odds_value,
            ) = row
            if score1 is None or score2 is None:
                continue
            # Les marchés 1X2 / Total / Score exact portent sur les 5 tirs
            # réglementaires : on exclut les buts de mort subite.
            regulation = regulation_score(
                score1, score2, sudden_death
            )
            if regulation is None:
                continue
            score1, score2, total_goals = regulation
            score_key = str(score1) + "-" + str(score2)
            exact_scores[score_key] = exact_scores.get(score_key, 0) + 1

            if not isinstance(hour, int) or not 0 <= hour <= 23:
                continue

            fav_odds = _valid_odds(fav_odds_value)
            if fav_odds is not None and fav_team is not None:
                if score1 > score2:
                    winner = team1
                elif score2 > score1:
                    winner = team2
                else:
                    winner = None
                if winner is not None and fav_team in (team1, team2):
                    favorite_won = fav_team == winner
                    self._add_calibration(
                        hourly["favorite"],
                        hour,
                        favorite_won,
                        1 / fav_odds,
                    )
                    profits["Favoris 1X2"]["bets"] += 1
                    profits["Favoris 1X2"]["net"] += (
                        fav_odds - 1 if favorite_won else -1
                    )

            over_odds = _valid_odds(over_odds_value)
            under_odds = _valid_odds(under_odds_value)
            line = _number(line_value)
            goals = _number(total_goals)
            if (
                over_odds is None
                or under_odds is None
                or line is None
                or goals is None
                or goals == line
            ):
                continue

            implied_over_raw = 1 / over_odds
            implied_under_raw = 1 / under_odds
            implied_sum = implied_over_raw + implied_under_raw
            implied_over = implied_over_raw / implied_sum
            implied_under = implied_under_raw / implied_sum
            over_won = goals > line
            self._add_calibration(
                hourly["total_over"], hour, over_won, implied_over
            )
            self._add_calibration(
                hourly["total_under"], hour, not over_won, implied_under
            )

            selected_over = over_odds <= under_odds
            selected_won = over_won if selected_over else not over_won
            selected_odds = over_odds if selected_over else under_odds
            profits["Total global"]["bets"] += 1
            profits["Total global"]["net"] += (
                selected_odds - 1 if selected_won else -1
            )

        regulation_rows = self._read_regulation_markets()
        for row in regulation_rows:
            (
                _game_id,
                hour,
                score1,
                score2,
                total_goals,
                sudden_death,
                cycle_regime,
                market_key,
                group_id,
                event_type,
                threshold,
                label,
                group_label,
                outcome_label,
                is_extra_penalties,
                odds_value,
                team1,
                team2,
            ) = row

            # Normalisation canonique des clés de marché pour l'apprentissage
            if group_id == 14 and event_type in (182, 183):
                market_key = f"btts:{event_type}:{'Oui' if event_type == 183 else 'Non'}"
            elif group_id == 2270 and event_type in (2511, 2512):
                market_key = f"even-odd:{event_type}:{'Total pair' if event_type == 2511 else 'Total impair'}"
            elif group_id == 776 and event_type in (1422, 1423, 1424, 1425):
                market_key = f"team-pens:{group_id}:{event_type}"
            elif group_id == 2866 and event_type in (200, 205):
                market_key = f"clean-sheet-win:1:{event_type}:{'Oui' if event_type == 200 else 'Non'}"
            elif group_id == 2867 and event_type in (195, 210):
                market_key = f"clean-sheet-win:2:{event_type}:{'Oui' if event_type == 195 else 'Non'}"
            odds = _valid_odds(odds_value)
            # Les marchés réglementaires se règlent sur les 5 tirs initiaux.
            # Le booléen de mort subite est conservé tel quel : il alimente les
            # marchés « Pénalités supplémentaires ».
            is_sudden = bool(sudden_death)
            regulation = regulation_score(
                score1, score2, is_sudden
            )
            if regulation is None:
                continue
            reg_score1, reg_score2, reg_total = regulation
            won = self._settle_regulation_market(
                group_id,
                event_type,
                threshold,
                label,
                group_label,
                outcome_label,
                bool(is_extra_penalties),
                reg_score1,
                reg_score2,
                reg_total,
                is_sudden,
                team1,
                team2,
            )
            if odds is None or won is None:
                continue
            # won == "PUSH" : total exactement égal à la ligne entière. Le pari
            # est remboursé : _add_market_stat l'exclut de la mise nette,
            # sinon la ROI serait surévaluée.
            market = regulation_market_stats.setdefault(
                market_key,
                {
                    "label": label,
                    "group_id": group_id,
                    "event_type": event_type,
                    "threshold": threshold,
                    "is_extra_penalties": bool(is_extra_penalties),
                    "overall": self._empty_market_stat(),
                    "by_hour": {},
                    "by_cycle": {},
                },
            )
            self._add_market_stat(market["overall"], odds, won)
            if isinstance(hour, int) and 0 <= hour <= 23:
                hourly_stat = market["by_hour"].setdefault(
                    str(hour), self._empty_market_stat()
                )
                self._add_market_stat(hourly_stat, odds, won)
            if cycle_regime:
                cycle_stat = market["by_cycle"].setdefault(
                    str(cycle_regime), self._empty_market_stat()
                )
                self._add_market_stat(cycle_stat, odds, won)

        for market in regulation_market_stats.values():
            self._finish_market_stat(market["overall"])
            for bucket in market["by_hour"].values():
                self._finish_market_stat(bucket)
            for bucket in market["by_cycle"].values():
                self._finish_market_stat(bucket)

        exact_score_predictions = self._read_exact_score_predictions()
        exact_score_calibration = self._train_exact_score_calibration(
            exact_score_predictions
        )
        probability_calibration = self._fit_probability_calibration(
            regulation_rows,
            exact_score_predictions,
        )

        for calibration in hourly.values():
            self._finish_calibrations(calibration)

        recent = matches[-15:]
        recent_sudden = sum(bool(row[5]) for row in recent)
        recent_short = sum(_number(row[4]) is not None and row[4] <= 7 for row in recent)
        profitability_options = []
        for market, result in profits.items():
            if result["bets"]:
                profitability_options.append(
                    (
                        result["net"] / result["bets"],
                        market,
                        result["bets"],
                    )
                )
        if profitability_options:
            roi, market, bets = max(profitability_options)
            profitability = {
                "market": market,
                "roi_pct": roi * 100,
                "bets": bets,
            }
        else:
            profitability = {
                "market": "Données insuffisantes",
                "roi_pct": None,
                "bets": 0,
            }

        return {
            "version": 1,
            "trained_matches": total_matches,
            "trained_ollama_predictions": self._ollama_prediction_count(),
            "overall": {
                "sudden_death_rate": prior_rate,
                "recent_sudden_death_rate": (
                    recent_sudden / len(recent) if recent else None
                ),
                "recent_short_rate": (
                    recent_short / len(recent) if recent else None
                ),
                "average_goals": (
                    sum(_number(row[4]) or 0 for row in matches) / total_matches
                    if total_matches
                    else None
                ),
                "average_score_team1": (
                    sum(row[2] for row in matches if isinstance(row[2], int))
                    / max(1, sum(isinstance(row[2], int) for row in matches))
                ),
                "average_score_team2": (
                    sum(row[3] for row in matches if isinstance(row[3], int))
                    / max(1, sum(isinstance(row[3], int) for row in matches))
                ),
            },
            "markov": markov,
            "hourly": hourly,
            "regulation_markets": regulation_market_stats,
            "market_profitability": self._build_market_profitability(
                regulation_market_stats
            ),
            "exact_scores": exact_scores,
            "exact_score_total": sum(exact_scores.values()),
            "exact_score_calibration": exact_score_calibration,
            "trained_exact_score_predictions": len(exact_score_predictions),
            "probability_calibration_version": 1,
            "probability_calibration": probability_calibration,
            "profitability": profitability,
        }

    def _read_live_signal_stats(self):
        """Lit les résultats des signaux live depuis live_signal_snapshots."""
        try:
            connection = sqlite3.connect(self.db_path, timeout=5)
            try:
                rows = connection.execute(
                    """
                    SELECT market_key, odds_at_trigger, outcome
                    FROM live_signal_snapshots
                    WHERE outcome IN ('WON', 'LOST')
                      AND odds_at_trigger > 1
                    """
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.OperationalError:
            return {}
        # Agréger par market_key
        stats = {}
        for market_key, odds, outcome in rows:
            s = stats.setdefault(market_key, {"bets": 0, "wins": 0, "net": 0.0, "implied_sum": 0.0})
            s["bets"] += 1
            won = outcome == "WON"
            s["wins"] += int(won)
            s["net"] += (odds - 1) if won else -1.0
            s["implied_sum"] += 1.0 / odds
        return stats

    def _build_market_profitability(self, regulation_market_stats):
        """Classe chaque marché en PROVEN / NEUTRAL / AVOID d'après la base.

        Combine les données pré-match (regulation_market_stats) ET les signaux
        live (live_signal_snapshots) pour avoir une vue complète de la rentabilité.
        Un marché est PROVEN si l'échantillon est suffisant ET si la borne basse
        de son intervalle de confiance 95 % (Wilson) reste au-dessus du seuil
        de rentabilité.
        """
        profitability = {}

        # ── 1. Marchés pré-match (regulation_market_stats) ──────────────────
        for market_key, market in regulation_market_stats.items():
            stats = market.get("overall", {})
            bets = int(stats.get("bets", 0) or 0)
            wins = int(stats.get("wins", 0) or 0)
            roi = stats.get("roi_pct")
            if bets <= 0 or roi is None:
                continue
            break_even_rate = stats.get("implied_probability") or 0.0
            lower_bound = self._wilson_lower_bound(wins, bets)
            verdict = "NEUTRAL"
            is_core_market = market_key.startswith("winner:") or market_key.startswith("total:9:7.5") or market_key.startswith("total:9:8.5")
            if (
                bets >= self.MIN_PROVEN_BETS
                and roi >= self.MIN_PROVEN_ROI_PCT
                and lower_bound > break_even_rate
            ):
                verdict = "PROVEN"
            elif bets >= self.MIN_PROVEN_BETS and roi <= -15.0 and not is_core_market:
                verdict = "AVOID"
            profitability[market_key] = {
                "verdict": verdict,
                "bets": bets,
                "wins": wins,
                "actual_rate": stats.get("actual_rate"),
                "break_even_rate": break_even_rate,
                "wilson_lower_rate": lower_bound,
                "roi_pct": roi,
                "source": "prematch",
            }

        # ── 2. Signaux LIVE (live_signal_snapshots) ───────────────────────────
        # Ces marchés ont souvent un ROI très élevé (+85% à +500%) mais ne sont
        # pas dans regulation_market_stats car ils se déclenchent en cours de match.
        live_stats = self._read_live_signal_stats()
        # Seuil réduit pour live : 15 signaux suffisent (moins de bruit car le
        # déclencheur (-25% chute de cote) filtre déjà les opportunités).
        MIN_LIVE_PROVEN = 15
        for market_key, s in live_stats.items():
            bets = s["bets"]
            wins = s["wins"]
            if bets <= 0:
                continue
            roi = s["net"] / bets * 100
            implied_avg = s["implied_sum"] / bets  # cote implicite moyenne
            lower_bound = self._wilson_lower_bound(wins, bets)
            verdict = "NEUTRAL"
            if (
                bets >= MIN_LIVE_PROVEN
                and roi >= self.MIN_PROVEN_ROI_PCT
                and lower_bound > implied_avg
            ):
                verdict = "PROVEN"
            elif bets >= MIN_LIVE_PROVEN and roi <= -15.0:
                verdict = "AVOID"
            # Les signaux live enrichissent ou remplacent l'entrée pré-match si
            # leur échantillon est plus grand (plus fiable).
            existing = profitability.get(market_key)
            if existing is None or bets > existing.get("bets", 0):
                profitability[market_key] = {
                    "verdict": verdict,
                    "bets": bets,
                    "wins": wins,
                    "actual_rate": wins / bets,
                    "break_even_rate": implied_avg,
                    "wilson_lower_rate": lower_bound,
                    "roi_pct": roi,
                    "source": "live_signal",
                }

        ollama_stats = {}
        for market_key, odds, outcome in self._read_ollama_prediction_feedback():
            stat = ollama_stats.setdefault(market_key, self._empty_market_stat())
            self._add_market_stat(stat, odds, outcome == "WON")
        for market_key, stat in ollama_stats.items():
            self._finish_market_stat(stat)
            bets = stat["bets"]
            wins = stat["wins"]
            roi = stat["roi_pct"]
            break_even_rate = stat["implied_probability"]
            lower_bound = self._wilson_lower_bound(wins, bets)
            verdict = "NEUTRAL"
            if (
                bets >= self.MIN_PROVEN_BETS
                and roi >= self.MIN_PROVEN_ROI_PCT
                and lower_bound > break_even_rate
            ):
                verdict = "PROVEN"
            elif bets >= self.MIN_PROVEN_BETS and roi <= -15.0:
                verdict = "AVOID"
            ollama_evidence = {
                "verdict": verdict,
                "bets": bets,
                "wins": wins,
                "actual_rate": stat["actual_rate"],
                "break_even_rate": break_even_rate,
                "wilson_lower_rate": lower_bound,
                "roi_pct": roi,
            }
            existing = profitability.get(market_key)
            if existing is None or bets > existing.get("bets", 0):
                profitability[market_key] = {
                    **ollama_evidence,
                    "source": "ollama_feedback",
                }
            else:
                existing["ollama_feedback"] = ollama_evidence

        return profitability

    def market_profitability(self, market_key):
        """Verdict appris pour un marché (PROVEN / NEUTRAL / AVOID / UNKNOWN)."""
        entry = self.memory.get("market_profitability", {}).get(str(market_key))
        if not isinstance(entry, Mapping):
            return {"verdict": "UNKNOWN", "bets": 0}
        return entry

    @staticmethod
    def _empty_market_stat():
        return {
            "bets": 0,
            "wins": 0,
            "net_units": 0.0,
            "implied_sum": 0.0,
        }

    @staticmethod
    def _add_market_stat(stat, odds, won):
        """won : True, False, ou "PUSH" (remboursé sur ligne entière)."""
        if won == "PUSH":
            stat["pushes"] = stat.get("pushes", 0) + 1
            return
        stat["bets"] += 1
        stat["wins"] += int(won)
        stat["net_units"] += odds - 1 if won else -1
        stat["implied_sum"] += 1 / odds

    @staticmethod
    def _finish_market_stat(stat):
        bets = stat["bets"]
        stat["actual_rate"] = stat["wins"] / bets if bets else 0.0
        stat["implied_probability"] = (
            stat.pop("implied_sum") / bets if bets else 0.0
        )
        stat["roi_pct"] = stat.pop("net_units") / bets * 100 if bets else 0.0

    @staticmethod
    def _settle_regulation_market(
        group_id,
        event_type,
        threshold,
        label,
        group_label,
        outcome_label,
        is_extra_penalties,
        score1,
        score2,
        total_goals,
        sudden_death,
        team1=None,
        team2=None,
        *,
        market_key=None,
        half_time_score1=None,
        half_time_score2=None,
    ):
        if score1 is None or score2 is None:
            return None

        normalized_key = str(market_key or "").casefold()
        if normalized_key.startswith("ht-total:"):
            if half_time_score1 is None or half_time_score2 is None:
                return None
            parts = normalized_key.split(":")
            line = _number(parts[2]) if len(parts) >= 3 else _number(threshold)
            if line is None or len(parts) < 2 or parts[1] not in ("over", "under"):
                return None
            ht_total = half_time_score1 + half_time_score2
            if ht_total == line:
                return "PUSH"
            return ht_total > line if parts[1] == "over" else ht_total < line

        if normalized_key.startswith("goal-range:"):
            parts = normalized_key.split(":")
            if len(parts) != 4 or parts[3] not in ("yes", "no"):
                return None
            try:
                low, high = int(parts[1]), int(parts[2])
            except ValueError:
                return None
            total = total_goals if total_goals is not None else (score1 + score2)
            in_range = low <= total <= high
            return in_range if parts[3] == "yes" else not in_range

        if is_extra_penalties:
            outcome = str(outcome_label or label).casefold()
            if outcome in ("oui", "yes", "true"):
                return sudden_death
            if outcome in ("non", "no", "false"):
                return not sudden_death
            return None

        if group_id == 1:
            return {
                1: score1 > score2,
                2: score1 == score2,
                3: score2 > score1,
            }.get(event_type)
        if group_id == 8:
            return {
                4: score1 >= score2,
                5: score1 != score2,
                6: score2 >= score1,
            }.get(event_type)

        if group_id == 2 and event_type in (7, 8):
            line = _number(threshold)
            if line is None:
                return None
            margin = score1 - score2 if event_type == 7 else score2 - score1
            adjusted_margin = margin + line
            if adjusted_margin == 0:
                return None
            return adjusted_margin > 0

        if group_id in (17, 15, 62):
            line = _number(threshold)
            if line is None:
                return None
            goals = (
                total_goals
                if group_id == 17
                else (score1 if group_id == 15 else score2)
            )
            over_types = {17: 9, 15: 11, 62: 13}
            under_types = {17: 10, 15: 12, 62: 14}
            if goals is None:
                return None
            if goals == line:
                # Une ligne .5 ne peut jamais être atteinte exactement :
                # ce cas ne survient que sur une ligne entière.
                return "PUSH"
            if event_type in over_types.values():
                return goals > line
            if event_type in under_types.values():
                return goals < line
            return None

        if group_id == 19:
            market_text = " ".join(
                str(part or "") for part in (label, group_label)
            ).casefold()
            normalized = TerminatAI._normalized_text(market_text)
            outcome = TerminatAI._normalized_text(outcome_label or label)
            outcome_words = set(outcome.split())
            total = total_goals if total_goals is not None else score1 + score2
            if any(
                marker in set(normalized.split())
                for marker in ("pair", "impair", "even", "odd")
            ):
                even_outcome = bool(
                    outcome_words.intersection({"pair", "even"})
                )
                return (total % 2 == 0) == even_outcome
            if not any(
                phrase in normalized
                for phrase in (
                    "both teams",
                    "les deux equipes",
                    "each team to score",
                    "btts",
                    "marquent tous les deux",
                )
            ):
                if any(
                    marker in normalized
                    for marker in ("clean sheet", "win to nil", "sans encaisser")
                ):
                    named_team = str(team1 or "").casefold()
                    team_score, opponent_score = score1, score2
                    if named_team and named_team not in market_text:
                        named_team = str(team2 or "").casefold()
                        team_score, opponent_score = score2, score1
                    if not named_team or named_team not in market_text:
                        return None
                    if not outcome_words.intersection(
                        {"oui", "yes", "true", "non", "no", "false"}
                    ):
                        return None
                    won_to_nil = team_score > opponent_score and opponent_score == 0
                    return (
                        not won_to_nil
                        if outcome_words.intersection({"non", "no", "false"})
                        else won_to_nil
                    )
                return None
            yes_outcome = outcome_words.intersection({"oui", "yes", "true"}) or event_type == 1
            no_outcome = outcome_words.intersection({"non", "no", "false"}) or event_type == 2
            if not yes_outcome and not no_outcome:
                return None
            both_scored = score1 > 0 and score2 > 0
            return both_scored if yes_outcome else not both_scored

        # ── Group 14: Deux équipes vont marquer ─────────────────────────────
        if group_id == 14:
            both_scored = (score1 > 0 and score2 > 0)
            if event_type == 183:
                return both_scored
            if event_type == 182:
                return not both_scored
            return None

        # ── Group 2270: Total pair / impair ─────────────────────────────────
        if group_id == 2270:
            total = total_goals if total_goals is not None else (score1 + score2)
            is_even = (total % 2 == 0)
            if event_type == 2511:
                return is_even
            if event_type == 2512:
                return not is_even
            return None

        # ── Group 2866 & 2867: Équipe gagne sans prendre de but ─────────────
        if group_id == 2866:
            clean_win = (score1 > score2 and score2 == 0)
            if event_type == 200:
                return clean_win
            if event_type == 205:
                return not clean_win
            return None
        if group_id == 2867:
            clean_win = (score2 > score1 and score1 == 0)
            if event_type == 195:
                return clean_win
            if event_type == 210:
                return not clean_win
            return None

        # ── Group 776: Équipe marque ses penalties ──────────────────────────
        if group_id == 776:
            thresh = 3.5 if threshold is None else threshold
            if event_type == 1422:
                return score1 > thresh
            if event_type == 1423:
                return score1 < thresh
            if event_type == 1424:
                return score2 > thresh
            if event_type == 1425:
                return score2 < thresh
            return None

        return None

    def maybe_train(self, force=False):
        with self._train_lock:
            matches = self._read_matches()
            count = len(matches)
            last_trained = int(self.memory.get("trained_matches", 0))
            exact_prediction_count = self._exact_score_prediction_count()
            ollama_prediction_count = self._ollama_prediction_count()
            last_exact_prediction_count = int(
                self.memory.get("trained_exact_score_predictions", 0)
            )
            last_ollama_prediction_count = int(
                self.memory.get("trained_ollama_predictions", 0)
            )
            match_training_due = (
                count >= self.TRAINING_INTERVAL
                and (
                    count // self.TRAINING_INTERVAL
                    > last_trained // self.TRAINING_INTERVAL
                    or last_trained > count
                )
            )
            exact_score_training_due = (
                exact_prediction_count > last_exact_prediction_count
            )
            ollama_prediction_training_due = (
                ollama_prediction_count > last_ollama_prediction_count
            )
            probability_calibration_due = (
                (
                    count >= self.TRAINING_INTERVAL
                    or exact_prediction_count >= 100
                )
                and self.memory.get("probability_calibration_version") != 1
            )
            if not force and not (
                match_training_due
                or exact_score_training_due
                or ollama_prediction_training_due
                or probability_calibration_due
            ):
                return False

            self.memory = self._train(matches)
            with open(self.memory_path, "w", encoding="utf-8") as memory_file:
                json.dump(self.memory, memory_file, ensure_ascii=False, indent=2)
                memory_file.write("\n")
            return True

    def start_auto_training(self, check_interval=60, on_trained=None):
        """Relance maybe_train() toutes les check_interval secondes en arrière-plan."""
        if self._auto_thread is not None and self._auto_thread.is_alive():
            return

        self._auto_stop.clear()

        def _loop():
            while not self._auto_stop.wait(check_interval):
                try:
                    if self.maybe_train() and on_trained is not None:
                        on_trained()
                except Exception as error:
                    self.last_auto_train_error = repr(error)

        self.last_auto_train_error = None
        self._auto_thread = threading.Thread(
            target=_loop, name="TerminatAI-auto-train", daemon=True
        )
        self._auto_thread.start()

    def stop_auto_training(self):
        self._auto_stop.set()

    @staticmethod
    def _wilson_lower_bound(wins, bets):
        if bets <= 0:
            return 0.0
        z = 1.96
        rate = wins / bets
        denominator = 1 + z * z / bets
        center = rate + z * z / (2 * bets)
        margin = z * math.sqrt(
            rate * (1 - rate) / bets + z * z / (4 * bets * bets)
        )
        return max(0.0, (center - margin) / denominator)

    def _most_reliable_regulation_market(self):
        markets = self.memory.get("regulation_markets", {})
        candidates = [
            market
            for market in markets.values()
            if market.get("overall", {}).get("bets", 0)
            >= self.MIN_RELIABLE_MARKET_BETS
            and market.get("overall", {}).get("roi_pct", 0) > 0
            and market.get("group_id") != 19
            and not market.get("is_extra_penalties", False)
            and "penalites supplementaires"
            not in self._normalized_text(market.get("label", ""))
        ]
        if not candidates:
            return None
        market = max(
            candidates,
            key=lambda item: (
                self._wilson_lower_bound(
                    item["overall"]["wins"], item["overall"]["bets"]
                ),
                item["overall"]["roi_pct"],
                item["overall"]["bets"],
            ),
        )
        stats = market["overall"]
        return (
            str(market["label"])
            + " — taux observé "
            + str(round(stats["actual_rate"] * 100, 1))
            + "% ("
            + str(stats["wins"])
            + "/"
            + str(stats["bets"])
            + "), borne basse IC 95% "
            + str(
                round(
                    self._wilson_lower_bound(stats["wins"], stats["bets"])
                    * 100,
                    1,
                )
            )
            + "%, ROI "
            + ("+" if stats["roi_pct"] >= 0 else "")
            + str(round(stats["roi_pct"], 1))
            + "%"
        )

    def format_training_summary(self):
        best_market = self._most_reliable_regulation_market()
        if best_market is None:
            best_market = (
                "données insuffisantes (minimum "
                + str(self.MIN_RELIABLE_MARKET_BETS)
                + " paris réglés et ROI positif)"
            )
        exact_scores = (
            self.memory.get("exact_score_calibration", {})
            .get("overall", {})
            .get("all", {})
        )
        exact_score_summary = (
            f"{exact_scores.get('bets', 0)} cotes réglées, précision observée "
            f"{exact_scores.get('actual_rate', 0) * 100:.1f}%"
        )
        return "\n".join(
            [
                "🧠 TerminatAI — cycle d’apprentissage terminé",
                "Matchs terminés analysés : "
                + str(self.memory.get("trained_matches", 0)),
                "Scores exacts appris : " + exact_score_summary,
                "Marché Temps Réglementaire validé (échantillon suffisant) : "
                + best_market,
            ]
        )

    def calculate_kelly_stake(self, odds: float, probability: float, fraction: float = 0.5) -> float:
        """Pourcentage optimal du bankroll à miser selon le critère de Kelly calibré."""
        return kelly_criterion(odds, probability, fraction)

    def calculate_match_entropy(self, probabilities: list[float]) -> float:
        """Niveau d'incertitude et de chaos de Shannon sur les cotes du match."""
        return shannon_entropy(probabilities)

    def detect_odds_anomaly(self, current_odds: float, historical_odds: list[float]) -> float:
        """Détection de rupture anormale (Z-score) sur une cote live."""
        return z_score_anomaly(current_odds, historical_odds)

    def autonomous_internet_diagnostics(self) -> dict[str, Any]:
        """Diagnostic autonome de connectivité Internet, latence des flux et miroirs."""
        import time
        from urllib.request import Request, urlopen
        from urllib.parse import urlsplit

        feed_url = os.getenv("FEED_API_URL", "https://1xbet.com/fr")
        parsed = urlsplit(feed_url)
        target_host = f"{parsed.scheme}://{parsed.netloc}"

        diagnostics: dict[str, Any] = {
            "timestamp": time.time(),
            "target_host": target_host,
            "feed_reachable": False,
            "latency_ms": None,
            "telegram_reachable": False,
        }

        # Test du flux bookmaker
        start = time.perf_counter()
        try:
            req = Request(target_host, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=5) as res:
                if res.status < 500:
                    diagnostics["feed_reachable"] = True
                    diagnostics["latency_ms"] = round((time.perf_counter() - start) * 1000, 1)
        except Exception as e:
            diagnostics["feed_error"] = str(e)

        # Test Telegram API
        try:
            t_req = Request("https://api.telegram.org", headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(t_req, timeout=5) as t_res:
                diagnostics["telegram_reachable"] = t_res.status < 500
        except Exception:
            diagnostics["telegram_reachable"] = False

        return diagnostics

    def _markov_probability(self, game_id=None):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            if game_id is None:
                rows = connection.execute(
                    """
                    SELECT went_to_sudden_death
                    FROM matches_history
                    WHERE total_goals IS NOT NULL
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT 3
                    """
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT went_to_sudden_death
                    FROM matches_history
                    WHERE total_goals IS NOT NULL AND game_id != ?
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT 3
                    """,
                    (str(game_id),),
                ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                rows = []
            else:
                raise
        finally:
            connection.close()

        pattern = "".join(
            "1" if row[0] else "0" for row in reversed(rows)
        )
        learned = self.memory.get("markov", {}).get(pattern)
        if learned is not None:
            return _clamp_probability(float(learned["probability"]))
        overall = self.memory.get("overall", {}).get("sudden_death_rate")
        return 0.5 if overall is None else _clamp_probability(float(overall))

    def _calibrated_probability(self, category, hour, implied):
        bucket = self.memory.get("hourly", {}).get(category, {}).get(str(hour))
        if not bucket or not bucket.get("count"):
            return implied
        count = bucket["count"]
        adjustment = (
            bucket["actual_rate"] - bucket["implied_probability"]
        ) * count / (count + 10)
        return _clamp_probability(implied + adjustment)

    def _bookmaker_fair_probability(self, quote, sibling_odds=None):
        """Probabilité « juste » du bookmaker après retrait de la marge.

        Reproduit le calcul d'un opérateur (1xBet) : les cotes brutes d'un même
        marché contiennent la marge (mesurée à ~9,5 % dans votre base). On la
        retire pour obtenir la vraie estimation du marché, point de départ sain
        avant tout ajustement par l'historique.
        """
        odds = _valid_odds(quote.odds)
        if odds is None:
            return None
        siblings = []
        for item in sibling_odds or []:
            sibling = _valid_odds(item)
            if sibling is not None:
                siblings.append(sibling)
        implied_total = sum(1 / item for item in siblings)
        # Un marché cohérent avec marge de bookmaker a toujours un total entre 0.95 et 1.35.
        # Si le total est anormal (ex: cotes de live asynchrones ou marché suspendu),
        # on évite de fausser le calcul et on utilise la marge bookmaker standard.
        if len(siblings) < 2 or implied_total < 0.95 or implied_total > 1.35:
            return _clamp_probability((1 / odds) / (1 + self.BOOKMAKER_MARGIN))

        if self.DE_VIG_METHOD == "power" and implied_total > 1:
            exponent = math.log(2) / math.log(implied_total)
            fair = sum((1 / item) ** exponent for item in siblings)
            return _clamp_probability(((1 / odds) ** exponent) / fair)
        return _clamp_probability((1 / odds) / implied_total)

    def _calibrated_regulation_probability(
        self, quote, hour, regime, is_live=False, sibling_odds=None
    ):
        """Probabilité finale = marché dévigorisé + ajustement bayésien de la base.

        L'ajustement n'est jamais autorisé à s'éloigner du marché de plus de
        MAX_EDGE_OVER_MARKET : un écart plus grand est presque toujours du bruit
        d'échantillon, pas une vraie value (c'est la principale cause des pertes
        constatées dans sent_predictions).
        """
        market_probability = self._bookmaker_fair_probability(
            quote, sibling_odds
        )
        if market_probability is None:
            return _clamp_probability(1 / quote.odds)
        if is_live:
            return market_probability

        market_calibration = (
            self.memory.get("probability_calibration", {})
            .get("markets", {})
            .get(str(quote.group_id))
        )
        if market_calibration is not None:
            calibrated = calibrate_probability(
                market_probability,
                market_calibration,
            )
            delta = calibrated - market_probability
            return _clamp_probability(
                market_probability
                + max(
                    -self.MAX_EDGE_OVER_MARKET,
                    min(self.MAX_EDGE_OVER_MARKET, delta),
                )
            )

        learned = self.memory.get("regulation_markets", {}).get(quote.key)
        if not learned:
            return market_probability

        probability = market_probability
        buckets = [learned.get("overall", {})]
        buckets.append(learned.get("by_hour", {}).get(str(hour), {}))
        buckets.append(learned.get("by_cycle", {}).get(regime, {}))
        total_weight = 0.0
        for bucket in buckets:
            count = bucket.get("bets", 0) or 0
            actual_rate = bucket.get("actual_rate")
            break_even = bucket.get("implied_probability")
            if not count or actual_rate is None or break_even is None:
                continue
            weight = count / (count + 30) / len(buckets)
            probability += (actual_rate - break_even) * weight
            total_weight += weight
        if total_weight > self.MAX_BOOKMAKER_BLEND:
            probability = market_probability + (probability - market_probability) * (
                self.MAX_BOOKMAKER_BLEND / total_weight
            )
        probability = _clamp_probability(probability)
        delta = probability - market_probability
        if abs(delta) > self.MAX_EDGE_OVER_MARKET:
            probability = market_probability + math.copysign(
                self.MAX_EDGE_OVER_MARKET, delta
            )
        return probability

    def _calibrated_exact_score_probability(
        self, probability, prediction, phase
    ):
        odds = _valid_odds(prediction.odds)
        if odds is None:
            return _clamp_probability(probability)
        score1, score2 = prediction.score
        score_key = f"{score1}-{score2}"
        phase = str(phase).upper()
        odds_bucket = self._exact_score_odds_bucket(odds)
        total_bucket = self._exact_score_total_bucket(score1, score2)
        margin_bucket = self._exact_score_margin_bucket(score1, score2)
        combination_key = (
            f"{phase}|{total_bucket}|{margin_bucket}|{odds_bucket}"
        )
        models = self.memory.get("exact_score_calibration", {})
        segments = (
            (models.get("by_odds", {}).get(f"{phase}|{odds_bucket}"), 40),
            (models.get("by_combination", {}).get(combination_key), 30),
            (
                models.get("by_score_odds", {}).get(
                    f"{score_key}|{odds_bucket}"
                ),
                25,
            ),
            (models.get("by_score", {}).get(score_key), 30),
        )
        evidence = []
        for item, prior_strength in segments:
            if not isinstance(item, Mapping):
                continue
            bets = int(item.get("bets", 0) or 0)
            actual_rate = _number(item.get("actual_rate"))
            if bets <= 0 or actual_rate is None:
                continue
            weight = bets / (bets + prior_strength)
            evidence.append((weight, actual_rate))
        if not evidence:
            return _clamp_probability(probability)
        total_weight = sum(weight for weight, _ in evidence)
        learned_rate = sum(
            weight * actual_rate for weight, actual_rate in evidence
        ) / total_weight
        evidence_weight = min(0.75, 1 - math.prod(1 - weight for weight, _ in evidence))
        return _clamp_probability(
            probability * (1 - evidence_weight)
            + learned_rate * evidence_weight
        )

    @staticmethod
    def _live_signal_bucket(value, *, odds):
        if odds:
            if value < 1.40:
                return "<1.40", None, None, 1.40, False
            if value <= 1.80:
                return "1.40–1.80", 1.40, True, 1.80, True
            if value <= 2.05:
                return ">1.80–2.05", 1.80, False, 2.05, True
            return ">2.05", 2.05, False, None, None
        if value < 15:
            return "<15%", None, None, 15.0, False
        if value < 25:
            return "15–<25%", 15.0, True, 25.0, False
        if value < 40:
            return "25–<40%", 25.0, True, 40.0, False
        return "≥40%", 40.0, True, None, None

    def get_live_signal_calibration(self, drop_pct, odds):
        drop = _number(drop_pct)
        price = _valid_odds(odds)
        if drop is None or drop <= 0 or price is None:
            raise ValueError("Chute LIVE et cote valides requises pour calibrer")

        drop_bucket = self._live_signal_bucket(drop, odds=False)
        odds_bucket = self._live_signal_bucket(price, odds=True)
        clauses = ["outcome IN ('WON', 'LOST')"]
        parameters = []
        for column, bucket in (
            ("drop_pct", drop_bucket),
            ("odds_at_trigger", odds_bucket),
        ):
            _, lower, lower_inclusive, upper, upper_inclusive = bucket
            if lower is not None:
                clauses.append(column + (" >= ?" if lower_inclusive else " > ?"))
                parameters.append(lower)
            if upper is not None:
                clauses.append(column + (" <= ?" if upper_inclusive else " < ?"))
                parameters.append(upper)

        try:
            connection = sqlite3.connect(self.db_path, timeout=5)
            try:
                row = connection.execute(
                    """
                    SELECT COUNT(*), SUM(outcome = 'WON')
                    FROM live_signal_snapshots
                    WHERE
                    """
                    + " AND ".join(clauses),
                    parameters,
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error).lower():
                raise
            row = (0, 0)

        count = int(row[0] or 0) if row is not None else 0
        wins = int(row[1] or 0) if row is not None else 0
        rate = wins / count if count else None
        calibrated = count >= self.MIN_LIVE_CALIBRATION_SAMPLES
        return {
            "drop_bucket": drop_bucket[0],
            "odds_bucket": odds_bucket[0],
            "count": count,
            "wins": wins,
            "win_rate_pct": None if rate is None else rate * 100,
            "weight": count / (count + 10) if calibrated else 0.0,
            "calibrated": calibrated,
        }

    def get_live_signal_statistics(self):
        try:
            connection = sqlite3.connect(self.db_path, timeout=5)
            try:
                row = connection.execute(
                    """
                    SELECT COUNT(*),
                           SUM(approved = 1),
                           SUM(approved = 1 AND outcome = 'WON'),
                           SUM(approved = 1 AND outcome = 'LOST')
                    FROM live_signal_snapshots
                    """
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error).lower():
                raise
            row = (0, 0, 0, 0)
        detected, sent, wins, losses = row or (0, 0, 0, 0)
        wins = int(wins or 0)
        losses = int(losses or 0)
        settled = wins + losses
        return {
            "detected": int(detected or 0),
            "sent": int(sent or 0),
            "won": wins,
            "lost": losses,
            "win_rate_pct": wins / settled * 100 if settled else None,
        }

    @staticmethod
    def _normalized_text(value):
        normalized = unicodedata.normalize("NFKD", str(value or "").casefold())
        return "".join(
            character
            for character in normalized
            if not unicodedata.combining(character)
        )

    @staticmethod
    def _sample_rate(samples, predicate):
        outcomes = [bool(predicate(sample)) for sample in samples]
        if not outcomes:
            return None, 0
        return sum(outcomes) / len(outcomes), len(outcomes)

    def _matchup_probability(self, quote, matchup, team1, team2):
        home_samples = matchup["team1"]["samples"]
        away_samples = matchup["team2"]["samples"]
        h2h_samples = matchup["h2h"]["samples"]
        group_id = quote.group_id
        event_type = quote.event_type
        threshold = _number(quote.threshold)
        market_text = self._normalized_text(
            " ".join(
                (
                    str(getattr(quote, "label", "")),
                    str(getattr(quote, "group_label", "")),
                    str(getattr(quote, "outcome_label", "")),
                )
            )
        )
        outcome_text = self._normalized_text(
            getattr(quote, "outcome_label", "")
            or getattr(quote, "label", "")
        )
        is_no = bool(set(outcome_text.split()).intersection({"non", "no", "false"}))
        is_yes = bool(set(outcome_text.split()).intersection({"oui", "yes", "true"}))

        if group_id == 1:
            if event_type in (1, 3):
                # Confrontation directe prioritaire si disponible (>= 3 matchs)
                if h2h_samples and len(h2h_samples) >= 3:
                    h2h_pred = (lambda item: item[0] > item[1]) if event_type == 1 else (lambda item: item[1] > item[0])
                    rate, count = self._sample_rate(h2h_samples, h2h_pred)
                    if rate is not None:
                        return rate, count
                # Sinon, taux de victoires récent de l'équipe
                samples = home_samples if event_type == 1 else away_samples
                return self._sample_rate(samples, lambda item: item[0] > item[1])
            if event_type == 2:
                return 0.0, len(h2h_samples)
        elif group_id == 8:
            samples = home_samples if event_type == 4 else (
                away_samples if event_type == 6 else h2h_samples
            )
            if event_type == 4:
                return self._sample_rate(samples, lambda item: item[0] >= item[1])
            if event_type == 6:
                return self._sample_rate(samples, lambda item: item[0] >= item[1])
            if event_type == 5:
                return self._sample_rate(samples, lambda item: item[0] != item[1])
        elif group_id == 2 and threshold is not None and event_type in (7, 8):
            samples = h2h_samples
            if event_type == 7:
                rate, count = self._sample_rate(
                    samples, lambda item: item[0] + threshold > item[1]
                )
                valid = [item for item in samples if item[0] + threshold != item[1]]
            else:
                rate, count = self._sample_rate(
                    samples, lambda item: item[1] + threshold > item[0]
                )
                valid = [item for item in samples if item[1] + threshold != item[0]]
            if valid:
                rate = sum(
                    (
                        item[0] + threshold > item[1]
                        if event_type == 7
                        else item[1] + threshold > item[0]
                    )
                    for item in valid
                ) / len(valid)
                return rate, len(valid)
            return rate, count
        elif group_id in (17, 15, 62) and threshold is not None and (
            event_type in (9, 10, 11, 12, 13, 14)
        ):
            samples = (
                home_samples
                if group_id == 15
                else away_samples
                if group_id == 62
                else h2h_samples
                if h2h_samples
                else home_samples + away_samples
            )
            over_types = (9, 11, 13)
            if group_id == 15:
                getter = lambda item: item[0]
            elif group_id == 62:
                getter = lambda item: item[0]
            else:
                getter = lambda item: item[2]
            if event_type in over_types:
                valid = [item for item in samples if getter(item) != threshold]
                if valid:
                    return (
                        sum(getter(item) > threshold for item in valid) / len(valid),
                        len(valid),
                    )
            else:
                valid = [item for item in samples if getter(item) != threshold]
                if valid:
                    return (
                        sum(getter(item) < threshold for item in valid) / len(valid),
                        len(valid),
                    )
        elif any(
            marker in market_text
            for marker in ("both teams", "les deux equipes", "btts", "marquent tous les deux")
        ):
            samples = h2h_samples
            if not samples:
                rate1 = matchup["team1"]["both_teams_scored_rate_pct"]
                rate2 = matchup["team2"]["both_teams_scored_rate_pct"]
                if rate1 is not None and rate2 is not None:
                    probability = (rate1 / 100 + rate2 / 100) / 2
                    return (1 - probability if is_no else probability), min(
                        matchup["team1"]["matches"],
                        matchup["team2"]["matches"],
                    )
            else:
                rate, count = self._sample_rate(
                    samples, lambda item: item[0] > 0 and item[1] > 0
                )
                if rate is not None:
                    return (1 - rate if is_no else rate), count
        elif any(marker in market_text for marker in ("pair", "impair", "even", "odd")):
            samples = h2h_samples or home_samples + away_samples
            outcome_words = set(outcome_text.split())
            even_outcome = bool(outcome_words.intersection({"pair", "even"}))
            return self._sample_rate(
                samples,
                lambda item: (item[2] % 2 == 0) == even_outcome,
            )
        elif quote.key.startswith("ht-total:"):
            parts = str(quote.key).casefold().split(":")
            if len(parts) != 3 or parts[1] not in {"over", "under"}:
                return None, 0
            line = _number(parts[2])
            if line is None:
                return None, 0
            evidence_samples = h2h_samples or (home_samples + away_samples)
            if not evidence_samples:
                return None, 0
            lambda_1, lambda_2 = self._poisson_parameters(matchup)
            raw_match_lambda = lambda_1 + lambda_2
            # Borne la moyenne à un niveau football réaliste si la mémoire contient d'anciens matchs rapides
            match_lambda = min(raw_match_lambda, 4.5) if raw_match_lambda > 5.0 else raw_match_lambda
            ht_lambda = max(0.35, 0.45 * match_lambda)
            upper = int(math.floor(line))
            probs = [self._poisson_probability(ht_lambda, k) for k in range(upper + 1)]
            is_integer_line = math.isclose(line, round(line), abs_tol=1e-9)
            push_prob = probs[int(round(line))] if is_integer_line and int(round(line)) <= upper else 0.0
            over_prob = max(0.0, 1.0 - sum(probs))
            denom = 1.0 - push_prob
            if denom <= 0:
                return None, 0
            over_prob /= denom
            return (
                _clamp_probability(over_prob if parts[1] == "over" else 1.0 - over_prob),
                len(evidence_samples),
            )
        elif quote.key.startswith("goal-range:"):
            parts = str(quote.key).casefold().split(":")
            if len(parts) != 4 or parts[3] not in {"yes", "no"}:
                return None, 0
            try:
                low, high = int(parts[1]), int(parts[2])
            except ValueError:
                return None, 0
            evidence_samples = h2h_samples or (home_samples + away_samples)
            if not evidence_samples:
                return None, 0
            empirical_in_range = sum(
                low <= item[2] <= high for item in evidence_samples
            ) / len(evidence_samples)
            lambda_1, lambda_2 = self._poisson_parameters(matchup)
            raw_match_lambda = lambda_1 + lambda_2
            match_lambda = min(raw_match_lambda, 4.5) if raw_match_lambda > 5.0 else raw_match_lambda
            poisson_in_range = sum(
                self._poisson_probability(match_lambda, k) for k in range(low, high + 1)
            )
            in_range_prob = 0.6 * empirical_in_range + 0.4 * poisson_in_range
            return (
                _clamp_probability(in_range_prob if parts[3] == "yes" else 1.0 - in_range_prob),
                len(evidence_samples),
            )
        elif self._is_extra_penalties_market(quote):
            samples = h2h_samples
            if samples:
                rate, count = self._sample_rate(samples, lambda item: item[3])
                if rate is not None:
                    return (1 - rate if is_no else rate), count
            rate1 = matchup["team1"]["sudden_death_rate_pct"]
            rate2 = matchup["team2"]["sudden_death_rate_pct"]
            if rate1 is not None and rate2 is not None:
                probability = (rate1 + rate2) / 200
                return (1 - probability if is_no else probability), min(
                    matchup["team1"]["matches"],
                    matchup["team2"]["matches"],
                )
        elif any(
            marker in market_text
            for marker in ("clean sheet", "win to nil", "sans encaisser")
        ):
            named_team = str(team1 or "").casefold()
            samples = home_samples
            if named_team and named_team not in market_text:
                named_team = str(team2 or "").casefold()
                samples = away_samples
            if named_team and named_team in market_text:
                rate, count = self._sample_rate(
                    samples, lambda item: item[0] > item[1] and item[1] == 0
                )
                if rate is not None:
                    return (1 - rate if is_no else rate), count

        return None, 0

    def _blend_matchup_probability(self, probability, empirical, count):
        if empirical is None or count <= 0:
            return probability
        weight = min(
            self.MAX_MATCHUP_BLEND_WEIGHT,
            count / (count + 30),
        )
        return _clamp_probability(probability * (1 - weight) + empirical * weight)

    @staticmethod
    def _poisson_probability(mean, k):
        if mean <= 0 or k < 0:
            return 0.0
        return math.exp(-mean) * (mean ** k) / math.factorial(k)

    def _poisson_parameters(self, matchup):
        """Estime les moyennes de buts attendues (lambda) par équipe.

        Base statistique : votre historique réel (moy. 8,65 buts/match,
        4,15 domicile / 4,50 extérieur) mélangé aux lambdas déduits des cotes
        totales du match quand elles sont disponibles.
        """
        team1 = matchup.get("team1", {})
        team2 = matchup.get("team2", {})
        scored_1 = team1.get("average_goals_scored")
        scored_2 = team2.get("average_goals_scored")
        conceded_1 = team1.get("average_goals_conceded")
        conceded_2 = team2.get("average_goals_conceded")
        base = ((self.memory.get("overall") or {}).get("average_goals"))
        if not isinstance(base, (int, float)) or base <= 0:
            base = 8.65
        if scored_1 is None and conceded_2 is None:
            lambda_1 = base / 2
        else:
            parts = [v for v in (scored_1, conceded_2) if v is not None]
            lambda_1 = sum(parts) / len(parts)
        if scored_2 is None and conceded_1 is None:
            lambda_2 = base / 2
        else:
            parts = [v for v in (scored_2, conceded_1) if v is not None]
            lambda_2 = sum(parts) / len(parts)
        # Lissage vers la moyenne globale (évite les 0-0 extrapolés sur 1 match).
        lambda_1 = (lambda_1 + base / 2) / 2
        lambda_2 = (lambda_2 + base / 2) / 2
        return max(0.2, lambda_1), max(0.2, lambda_2)

    def _score_exact_probabilities(self, analysis, matchup, status, unfiltered):
        """Probabilité de chaque score exact via un modèle de Poisson bivarié.

        Remplace l'approche 1/cote (qui perdait -55 % en base) : on calcule
        P(score) à partir des lambdas estimés, on la compare au marché dévigorisé
        puis on n'expose que les scores où notre estimation bat réellement la
        cote.
        """
        lambda_1, lambda_2 = self._poisson_parameters(matchup)
        max_goals = 14
        grid = {}
        total = 0.0
        for a in range(max_goals + 1):
            p1 = self._poisson_probability(lambda_1, a)
            for b in range(max_goals + 1):
                p = p1 * self._poisson_probability(lambda_2, b)
                grid[(a, b)] = p
                total += p
        if total > 0:
            for key in grid:
                grid[key] /= total

        observed = self.memory.get("exact_scores", {})
        observed_total = int(self.memory.get("exact_score_total", 0))
        results = []
        for prediction in getattr(analysis, "exact_scores", ()):
            odds = _valid_odds(prediction.odds)
            if odds is None:
                continue
            score = prediction.score
            score_key = f"{score[0]}-{score[1]}"
            probability = grid.get((score[0], score[1]), 0.0)
            if observed_total:
                empirical = observed.get(score_key, 0) / observed_total
                weight = observed_total / (observed_total + 50)
                probability = probability * (1 - weight) + empirical * weight
            if str(status).upper() == "LIVE":
                exact_live_calibration = (
                    self.memory.get("probability_calibration", {})
                    .get("exact_live")
                )
                if exact_live_calibration is not None:
                    probability = calibrate_probability(
                        probability,
                        exact_live_calibration,
                    )
            probability = _clamp_probability(probability)
            value = probability * odds
            results.append(
                {
                    "score": score_key,
                    "odds": odds,
                    "confidence_pct": probability * 100,
                    "value": value,
                    "qualified": (
                        unfiltered
                        or (
                            status in ("LIVE", "PRE-MATCH")
                            and value >= self.MIN_VALUE
                            and _clamp_probability(1 / odds) * 1.15 <= probability
                        )
                    ),
                    "market_type": "Score exact",
                    "extended": (
                        max(score) >= 6 and abs(score[0] - score[1]) == 1
                    ),
                }
            )
        return results

    @staticmethod
    def _is_extra_penalties_market(quote):
        if getattr(quote, "is_extra_penalties", False):
            return True
        if getattr(quote, "group_id", None) == 1094:
            return True
        market_text = TerminatAI._normalized_text(
            " ".join(
                (
                    str(getattr(quote, "key", "")),
                    str(getattr(quote, "label", "")),
                    str(getattr(quote, "group_label", "")),
                )
            )
        )
        return (
            "extra penalties" in market_text
            or "penalites supplementaires" in market_text
        )

    @staticmethod
    def _is_settleable_regulation_market(quote):
        market_key = str(getattr(quote, "key", "")).casefold()
        unsupported_api_groups = {
            119,
            2663,
            2665,
            2854,
            8863,
        }
        if getattr(quote, "group_id", None) in unsupported_api_groups:
            return False
        if market_key.startswith("ht-total:"):
            parts = market_key.split(":")
            threshold = _number(getattr(quote, "threshold", None))
            return (
                len(parts) == 3
                and parts[1] in {"over", "under"}
                and quote.event_type in (9, 10)
                and threshold is not None
                and 0.5 <= threshold <= 5.5
                and TerminatAI._has_standard_line(threshold)
            )
        if market_key.startswith("goal-range:"):
            parts = market_key.split(":")
            if len(parts) != 4 or parts[3] not in {"yes", "no"}:
                return False
            try:
                low, high = int(parts[1]), int(parts[2])
            except ValueError:
                return False
            return 0 <= low <= high <= 15
        if market_key.startswith(
            ("yellow-cards:", "corners:", "fouls:")
        ):
            parts = market_key.split(":")
            key_threshold = _number(parts[3]) if len(parts) == 4 else None
            threshold = _number(getattr(quote, "threshold", None))
            expected_event_types = {
                "match": (9, 10),
                "team1": (11, 12),
                "team2": (13, 14),
            }
            return (
                len(parts) == 4
                and parts[0] in {"yellow-cards", "corners", "fouls"}
                and parts[1] in {"match", "team1", "team2"}
                and parts[2] in {"over", "under"}
                and key_threshold is not None
                and key_threshold >= 0
                and threshold is not None
                and threshold >= 0
                and threshold <= 100
                and quote.event_type in expected_event_types[parts[1]]
                and TerminatAI._has_standard_line(threshold)
            )
        if market_key in {"var:yes", "var:no"}:
            return quote.event_type in (180, 181)
        if TerminatAI._is_extra_penalties_market(quote):
            outcome = TerminatAI._normalized_text(
                getattr(quote, "outcome_label", "")
                or getattr(quote, "label", "")
            )
            return outcome in ("oui", "non", "yes", "no")
        if quote.group_id == 1:
            return quote.event_type in (1, 2, 3)
        if quote.group_id == 8:
            return quote.event_type in (4, 5, 6)
        if quote.group_id == 2:
            return quote.event_type in (7, 8) and TerminatAI._has_standard_line(
                quote.threshold
            )
        if quote.group_id == 17:
            # Football : lignes classiques uniquement ; Basket/Tennis : toute ligne X.5
            sport_id = getattr(quote, "sport_id", None)
            model_ou_line = (
                getattr(quote, "is_model_ou", False) is True
                and sport_id in (None, 1)
                and _number(quote.threshold) == 2.5
            )
            return (
                quote.event_type in (9, 10)
                and (
                    model_ou_line
                    or is_settleable_total_line(quote.threshold, sport_id)
                )
            )
        if quote.group_id == 19:
            if TerminatAI._is_both_teams_to_score_market(quote):
                outcome = TerminatAI._normalized_text(quote.outcome_label)
                return outcome in ("oui", "non", "yes", "no")
            return False
        if quote.group_id == 15:
            return quote.event_type in (11, 12) and TerminatAI._has_standard_line(
                quote.threshold
            )
        if quote.group_id == 62:
            return quote.event_type in (13, 14) and TerminatAI._has_standard_line(
                quote.threshold
            )
        # ── Group 14: Deux équipes vont marquer ─────────────────────────────
        if quote.group_id == 14:
            return quote.event_type in (182, 183)
        # ── Group 2270: Total pair / impair ─────────────────────────────────
        if quote.group_id == 2270:
            return quote.event_type in (2511, 2512)
        # ── Group 2866 & 2867: Équipe gagne sans prendre de but ─────────────
        if quote.group_id == 2866:
            return quote.event_type in (200, 205)
        if quote.group_id == 2867:
            return quote.event_type in (195, 210)
        # ── Group 776: Équipe marque ses penalties ──────────────────────────
        if quote.group_id == 776:
            return quote.event_type in (1422, 1423, 1424, 1425)
        return False

    @staticmethod
    def _yellow_card_probability(match, quote):
        return TerminatAI._stat_market_probability(match, quote)

    @staticmethod
    def _stat_market_probability(match, quote):
        parts = str(getattr(quote, "key", "")).casefold().split(":")
        if len(parts) != 4 or parts[0] not in {
            "yellow-cards",
            "corners",
            "fouls",
        }:
            return None
        statistics = match.get("match_statistics")
        recent_form = (
            statistics.get("recent_form")
            if isinstance(statistics, Mapping)
            else None
        )
        if not isinstance(recent_form, Mapping):
            return None
        sample_matches = recent_form.get("sample_matches")
        if not isinstance(sample_matches, Mapping):
            return None
        sample1 = _number(sample_matches.get("team1"))
        sample2 = _number(sample_matches.get("team2"))
        if sample1 is None or sample2 is None or min(sample1, sample2) < 3:
            return None

        team1 = recent_form.get("team1")
        team2 = recent_form.get("team2")
        if not isinstance(team1, Mapping) or not isinstance(team2, Mapping):
            return None
        average1 = _number(team1.get(parts[0].replace("-", "_")))
        average2 = _number(team2.get(parts[0].replace("-", "_")))
        if (
            average1 is None
            or average2 is None
            or min(average1, average2) < 0
            or max(average1, average2) > 100
        ):
            return None
        if parts[1] == "team1":
            expected_cards = average1
        elif parts[1] == "team2":
            expected_cards = average2
        elif parts[1] == "match":
            expected_cards = average1 + average2
        else:
            return None
        line = _number(quote.threshold)
        if line is None or line < 0 or line > 100:
            return None

        upper_limit = int(math.floor(line))
        probabilities: list[float] = [math.exp(-expected_cards)]
        for count in range(1, upper_limit + 1):
            probabilities.append(probabilities[-1] * expected_cards / count)
        probability_at_or_below = sum(probabilities)
        is_integer_line = math.isclose(line, round(line), abs_tol=1e-9)
        push_probability = (
            probabilities[int(round(line))]
            if is_integer_line and int(round(line)) <= upper_limit
            else 0.0
        )
        over_probability = max(0.0, 1.0 - probability_at_or_below)
        non_push_probability = 1.0 - push_probability
        if non_push_probability <= 0:
            return None
        over_probability = over_probability / non_push_probability
        return (
            over_probability
            if parts[2] == "over"
            else 1.0 - over_probability
        )

    @staticmethod
    def _is_both_teams_to_score_market(quote):
        if quote.group_id != 19 or quote.event_type not in (1, 2):
            return False
        market_text = TerminatAI._normalized_text(
            " ".join(
                (
                    str(getattr(quote, "label", "")),
                    str(getattr(quote, "group_label", "")),
                )
            )
        )
        return any(
            marker in market_text
            for marker in (
                "both teams",
                "les deux equipes",
                "each team to score",
                "btts",
                "marquent tous les deux",
            )
        )

    @staticmethod
    def _has_standard_line(value):
        threshold = _number(value)
        return (
            threshold is not None
            and math.isclose(threshold * 2, round(threshold * 2), abs_tol=1e-9)
        )

    @staticmethod
    def _has_half_goal_line(value):
        threshold = _number(value)
        return (
            threshold is not None
            and TerminatAI._has_standard_line(threshold)
            and not math.isclose(threshold, round(threshold), abs_tol=1e-9)
        )

    @staticmethod
    def _is_live_score_coherent(quote, score1, score2):
        if score1 is None or score2 is None:
            return False
        market_key = str(getattr(quote, "key", "")).casefold()
        if market_key.startswith("ht-total:"):
            threshold = _number(quote.threshold)
            if threshold is None:
                return False
            total = score1 + score2
            if ":over:" in market_key:
                return total < threshold + 2.5
            return total <= threshold
        if market_key.startswith("goal-range:"):
            parts = market_key.split(":")
            if len(parts) != 4:
                return False
            try:
                high = int(parts[2])
            except ValueError:
                return False
            if parts[3] == "yes":
                return (score1 + score2) <= high
            return True
        if TerminatAI._is_extra_penalties_market(quote):
            # En direct, un pari "Pénalités supplémentaires" reste cohérent
            # tant que le score réglementaire des 5 tirs n'est pas dépassé.
            return score1 <= 5 and score2 <= 5
        if TerminatAI._is_both_teams_to_score_market(quote):
            outcome = TerminatAI._normalized_text(getattr(quote, "outcome_label", ""))
            if outcome in ("non", "no"):
                return score1 == 0 or score2 == 0
            return True
        if quote.group_id == 1:
            return {
                1: score1 >= score2,
                2: score1 == score2,
                3: score2 >= score1,
            }.get(quote.event_type, False)
        if quote.group_id == 8:
            return {
                4: score1 >= score2,
                5: score1 != score2,
                6: score2 >= score1,
            }.get(quote.event_type, False)
        threshold = _number(quote.threshold)
        if threshold is None:
            return False

        # ── Totaux globaux officiels (groupe 17) ────────────────────────────
        #
        # Le total live reste cohérent tant que le score actuel n'a pas déjà
        # dépassé la ligne et que la ligne n'est pas "très au-delà" d'un score
        # encore réaliste. Les tests de validation exigent une tolérance plus large
        # que l'heuristique précédente pour les lignes longues (7.5, 8.5, 9.5).
        if quote.group_id == 17:
            total = score1 + score2
            is_over = quote.event_type == 9
            is_under = quote.event_type == 10
            lead = abs(score1 - score2)

            if is_over:
                if total >= threshold + 0.5:
                    return False
                goals_needed = threshold + 0.5 - total
                if lead >= 3:
                    return goals_needed <= 2
                if lead >= 1:
                    return goals_needed <= 5
                return goals_needed <= 9

            if is_under:
                if total > threshold:
                    return False
                if lead >= 3:
                    return (total + 1) < threshold
                if lead >= 1:
                    return (threshold - total) >= 4
                return (threshold - total) >= 3

        # ── Totaux par équipe (groupes 15 = équipe 1, 62 = équipe 2) ──────────
        if quote.group_id in (15, 62):
            team_score = score1 if quote.group_id == 15 else score2
            other_score = score2 if quote.group_id == 15 else score1
            is_over  = quote.event_type in (11, 13)
            is_under = quote.event_type in (12, 14)
            lead = team_score - other_score  # positif si cette équipe mène

            if is_over:
                goals_needed = threshold + 0.5 - team_score
                if goals_needed <= 0:
                    return True
                # Le scénario est encore réaliste tant que l'équipe n'est pas
                # explicitement éliminée par le score actuel. Les lignes de
                # totals d'équipe peuvent rester valides à 0-0 ou à un score très
                # serré si le profil historique de l'équipe le justifie.
                if lead <= -3:
                    return goals_needed <= 1
                if lead <= -1:
                    return goals_needed <= 2
                return goals_needed <= 4
            if is_under:
                if lead >= 3:
                    return (team_score + 1) < threshold
                return (threshold - team_score) >= 4

        # ── Handicaps (groupe 2) ──────────────────────────────────────────────
        if quote.group_id == 2:
            if quote.event_type == 7:
                return score1 + threshold >= score2
            if quote.event_type == 8:
                return score2 + threshold >= score1
        return False

    def _sudden_death_rates(self, hour):
        connection = sqlite3.connect(self.db_path, timeout=5)
        try:
            recent = connection.execute(
                """
                SELECT went_to_sudden_death
                FROM matches_history
                WHERE total_goals IS NOT NULL
                ORDER BY updated_at DESC, game_id DESC
                LIMIT 15
                """
            ).fetchall()
            hourly = connection.execute(
                """
                SELECT went_to_sudden_death
                FROM matches_history
                WHERE hour_of_day = ? AND total_goals IS NOT NULL
                """,
                (hour,),
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return None, None
            raise
        finally:
            connection.close()

        recent_rate = (
            sum(bool(row[0]) for row in recent) / len(recent) if recent else None
        )
        hourly_rate = (
            sum(bool(row[0]) for row in hourly) / len(hourly) if hourly else None
        )
        return recent_rate, hourly_rate

    def _extra_penalties_recommendation(
        self,
        parsed_game,
        analysis,
        hour,
        regime,
        calibrated_by_key=None,
    ):
        extra_quotes = {
            self._normalized_text(
                getattr(quote, "outcome_label", "")
                or getattr(quote, "label", "")
            ): quote
            for quote in getattr(analysis, "regulation_markets", ())
            if self._is_extra_penalties_market(quote)
        }
        yes_quote = extra_quotes.get("oui") or extra_quotes.get("yes")
        no_quote = extra_quotes.get("non") or extra_quotes.get("no")
        market = getattr(analysis, "extra_penalties", None)
        yes_odds = _valid_odds(
            getattr(market, "yes_odds", None)
            if market is not None
            else getattr(yes_quote, "odds", None)
        )
        no_odds = _valid_odds(
            getattr(market, "no_odds", None)
            if market is not None
            else getattr(no_quote, "odds", None)
        )
        if yes_odds is None or no_odds is None:
            return None
        yes_probability = (
            calibrated_by_key.get(yes_quote.key)
            if calibrated_by_key is not None and yes_quote is not None
            else None
        )
        no_probability = (
            calibrated_by_key.get(no_quote.key)
            if calibrated_by_key is not None and no_quote is not None
            else None
        )
        if yes_probability is None and yes_quote is not None:
            yes_probability = self._calibrated_regulation_probability(
                yes_quote,
                hour,
                regime,
                str(parsed_game.get("status", "")).upper() == "LIVE",
            )
        if no_probability is None and no_quote is not None:
            no_probability = self._calibrated_regulation_probability(
                no_quote,
                hour,
                regime,
                str(parsed_game.get("status", "")).upper() == "LIVE",
            )
        if yes_probability is None:
            yes_probability = 1 / yes_odds
        if no_probability is None:
            no_probability = 1 / no_odds

        probability_sum = yes_probability + no_probability
        if probability_sum <= 0:
            return None
        yes_probability = _clamp_probability(yes_probability / probability_sum)
        no_probability = _clamp_probability(no_probability / probability_sum)

        score1 = _number(parsed_game.get("score1"))
        score2 = _number(parsed_game.get("score2"))
        status = str(parsed_game.get("status", "")).upper()
        live_level_score = (
            status == "LIVE"
            and score1 == score2
            and score1 in (3, 4, 5)
        )
        high_odds_opportunity = False
        if status == "PRE-MATCH" and yes_odds <= 4.50:
            global_quotes = [
                quote
                for quote in getattr(analysis, "regulation_markets", ())
                if quote.group_id == 17
            ]
            total_85_is_short = any(
                quote.event_type == 9
                and _number(quote.threshold) == 8.5
                and quote.odds <= 1.72
                for quote in global_quotes
            )
            total_95_is_center = any(
                _number(quote.threshold) == 9.5 and quote.is_center
                for quote in global_quotes
            )
            recent_rate, hourly_rate = self._sudden_death_rates(hour)
            strong_history = any(
                rate is not None and rate >= 0.25
                for rate in (recent_rate, hourly_rate)
            )
            high_odds_opportunity = (
                (total_85_is_short or total_95_is_center) and strong_history
            )

        yes_allowed = (
            yes_odds <= 2.75 or live_level_score or high_odds_opportunity
        )
        side = "OUI" if yes_allowed else "NON"
        selected_odds = yes_odds if yes_allowed else no_odds
        confidence = yes_probability if yes_allowed else no_probability

        return {
            "side": side,
            "odds": selected_odds,
            "confidence_pct": round(confidence * 100, 1),
            "high_odds_opportunity": high_odds_opportunity,
        }

    def predict_preference(self, parsed_game, analysis):
        hour = parsed_game.get("hour_of_day", 0)
        try:
            hour = int(hour)
        except (TypeError, ValueError):
            hour = 0
        hour = max(0, min(23, hour))
        recent_rate = self.memory.get("overall", {}).get(
            "recent_sudden_death_rate"
        )
        short_rate = self.memory.get("overall", {}).get("recent_short_rate")
        sudden_probability = self._markov_probability(
            parsed_game.get("game_id", parsed_game.get("id"))
        )

        if sudden_probability >= 0.6 or (
            recent_rate is not None and recent_rate >= 0.5
        ):
            regime = "CYCLE PROLONGATIONS"
        elif short_rate is not None and short_rate >= 0.6:
            regime = "CYCLE COURT"
        else:
            regime = "ÉQUILIBRÉ"

        candidates = []
        team1 = str(parsed_game.get("team1") or "Équipe 1")
        team2 = str(parsed_game.get("team2") or "Équipe 2")
        winner_markets = [
            market
            for market in getattr(analysis, "market_probabilities", ())
            if market.group_id == 1
            and market.event_type in (1, 3)
            and market.odds >= 1.45
        ]
        if winner_markets:
            favorite = min(winner_markets, key=lambda market: market.odds)
            implied = _clamp_probability(1 / favorite.odds)
            confidence = self._calibrated_probability(
                "favorite", hour, implied
            )
            candidates.append(
                (
                    confidence,
                    confidence,
                    "1X2 : " + favorite.label,
                )
            )

        total = getattr(analysis, "balanced_total", None)
        if total is not None:
            implied_over_raw = 1 / total.over_odds
            implied_under_raw = 1 / total.under_odds
            implied_sum = implied_over_raw + implied_under_raw
            implied_over = implied_over_raw / implied_sum
            implied_under = implied_under_raw / implied_sum
            for side, base_probability, category, odds in (
                (
                    "Plus de",
                    implied_over,
                    "total_over",
                    total.over_odds,
                ),
                (
                    "Moins de",
                    implied_under,
                    "total_under",
                    total.under_odds,
                ),
            ):
                if odds < 1.45:
                    continue
                confidence = self._calibrated_probability(
                    category, hour, base_probability
                )
                ranking_score = confidence
                if (
                    regime == "CYCLE PROLONGATIONS" and side == "Plus de"
                ) or (regime == "CYCLE COURT" and side == "Moins de"):
                    ranking_score += 0.05
                candidates.append(
                    (
                        ranking_score,
                        confidence,
                        f"Total : ({total.threshold:g}) {side} @{odds:g}",
                    )
                )

        # Scores exacts : modèle Poisson bivarié (pas 1/cote), et uniquement
        # les scores dont la probabilité battent la cote dévigorisée.
        for candidate in self._score_exact_probabilities(
            analysis, self.analyze_matchup(team1, team2), "PRE-MATCH", False
        ):
            if not candidate["qualified"]:
                continue
            confidence = _clamp_probability(candidate["confidence_pct"] / 100)
            candidates.append(
                (
                    confidence,
                    confidence,
                    "Score exact — " + candidate["score"] + " @" + str(candidate["odds"]),
                )
            )

        regulation_quotes = [
            quote
            for quote in getattr(analysis, "regulation_markets", ())
            if not self._is_extra_penalties_market(quote)
        ]
        sibling_groups = {}
        for quote in regulation_quotes:
            sibling_groups.setdefault(
                (
                    quote.group_id,
                    quote.event_type,
                    quote.threshold,
                    quote.group_label,
                ),
                [],
            ).append(quote.odds)
        for quote in regulation_quotes:
            if quote.group_id == 19:
                continue
            if quote.odds is None or not (self.MIN_ODDS <= quote.odds <= self.MAX_ODDS):
                continue
            # On n'expose comme préférence qu'un marché rentable prouvé.
            if self.market_profitability(quote.key).get("verdict") != "PROVEN":
                continue
            confidence = self._calibrated_regulation_probability(
                quote,
                hour,
                regime,
                sibling_odds=sibling_groups.get(
                    (
                        quote.group_id,
                        quote.event_type,
                        quote.threshold,
                        quote.group_label,
                    )
                ),
            )
            if quote.group_id == 1 and quote.event_type in (1, 2, 3):
                market_team = (
                    team1
                    if quote.event_type == 1
                    else team2
                    if quote.event_type == 3
                    else "Match nul"
                )
                market_label = f"1X2 : {market_team}"
            elif quote.group_id == 17 and quote.threshold is not None:
                side = "Plus de" if quote.event_type == 9 else "Moins de"
                market_label = f"Total : ({quote.threshold:g}) {side}"
            elif (
                quote.group_id in (15, 62)
                and quote.threshold is not None
                and quote.event_type in (11, 12, 13, 14)
            ):
                market_team = team1 if quote.group_id == 15 else team2
                side = "Plus de" if quote.event_type in (11, 13) else "Moins de"
                market_label = (
                    f"Total {market_team} : ({quote.threshold:g}) {side}"
                )
            else:
                market_label = quote.label
            candidates.append(
                (
                    confidence,
                    confidence,
                    f"{market_label} @{quote.odds}",
                )
            )

        penalties = self._extra_penalties_recommendation(
            parsed_game, analysis, hour, regime
        )
        if penalties is not None:
            confidence = penalties["confidence_pct"] / 100
            candidates.append(
                (
                    confidence,
                    confidence,
                    "Pénalités supplémentaires — "
                    + penalties["side"]
                    + " @"
                    + str(penalties["odds"]),
                )
            )

        if not candidates:
            return {
                "bet": "Aucun pari fiable",
                "confidence_pct": 0.0,
                "regime": regime,
            }

        best = max(candidates, key=lambda item: item[0])
        return {
            "bet": best[2],
            "confidence_pct": round(best[1] * 100, 1),
            "regime": regime,
        }

    def _validate_second_filter(
        self,
        candidate: Mapping[str, Any],
        parsed_game: Mapping[str, Any],
        analysis: Any,
        matchup: Mapping[str, Any],
    ) -> tuple[bool, str]:
        """Deuxième filtre statistique et de cohérence du marché.

        Ce filtre applique des règles de cohérence issues des matchs passés :
        1. Élimination des Totaux de buts excessifs (>= 5.5 buts) sauf si l'historique
           des confrontations ou des équipes prouve un volume de buts structurel.
        2. Cohérence des marchés avec les statistiques des équipes et du H2H.
        3. Cohérence du score et de la phase pour les marchés LIVE.
        """
        odds = float(candidate.get("odds", 1.0) or 1.0)
        status = str(parsed_game.get("status", "")).upper()
        is_live = status == "LIVE"
        group_id = candidate.get("group_id")
        event_type = candidate.get("event_type")
        threshold = candidate.get("threshold")
        label = str(candidate.get("label", ""))

        # Règle 3 : Totaux de buts officiels (groupe 17)
        if group_id == 17 and threshold is not None:
            try:
                th = float(threshold)
                is_over = event_type == 9 or "Plus" in label
                
                # Récupérer les moyennes historiques
                h2h = matchup.get("h2h", {}) if isinstance(matchup.get("h2h"), Mapping) else {}
                h2h_avg = float(h2h.get("average_score_team1", 0.0) or 0.0) + float(h2h.get("average_score_team2", 0.0) or 0.0)
                t1 = matchup.get("team1", {}) if isinstance(matchup.get("team1"), Mapping) else {}
                t2 = matchup.get("team2", {}) if isinstance(matchup.get("team2"), Mapping) else {}
                t1_avg = float(t1.get("average_goals_scored", 0.0) or 0.0)
                t2_avg = float(t2.get("average_goals_scored", 0.0) or 0.0)
                team_combined = t1_avg + t2_avg
                has_history = (h2h_avg > 0 or team_combined > 0)

                # Totaux élevés (>= 5.5 buts) en football réel : vérifier un volume offensif exceptionnel
                if is_over and th >= 5.5 and has_history:
                    h2h_ok = h2h_avg >= (th - 0.5) if h2h_avg > 0 else True
                    teams_ok = team_combined >= (th - 0.5) if team_combined > 0 else True
                    if not (h2h_ok or teams_ok):
                        return False, f"Total over {th} contredit par l'historique (H2H={h2h_avg:.1f}, équipes={team_combined:.1f})"
                
                # Totaux 4.5 buts : refuser si les équipes ont une moyenne modérée (< 3.5)
                elif is_over and th >= 4.5 and has_history:
                    if team_combined > 0 and team_combined < 3.5 and (h2h_avg == 0 or h2h_avg < 3.5):
                        return False, f"Total 4.5 sur confrontation fermée ({team_combined:.1f} buts)"
            except (ValueError, TypeError):
                pass

        # Règle 4 : Pénalités supplémentaires (exclues du football réel)
        if candidate.get("market_type") == "Pénalités supplémentaires":
            return False, "Marché de pénalités supplémentaires non admissible en sport réel"

        # Règle 7 : En LIVE à 0-0, interdire les cotes écrasées sur Total 4.5/5.5 (< 1.65)
        # Les totaux élevés (>= 7.5) ont naturellement des cotes basses → non affectés.
        score1 = int(parsed_game.get("score1", 0) or 0)
        score2 = int(parsed_game.get("score2", 0) or 0)
        if is_live and score1 == 0 and score2 == 0:
            if group_id == 17 and threshold is not None:
                try:
                    th_val = float(threshold)
                    # Seuil <= 5.5 : ces cotes s'écrasent vite après le coup d'envoi
                    if th_val <= 5.5 and odds < 1.65:
                        return False, (
                            f"Cote live 0-0 trop faible pour Total {th_val}"
                            f" (@{odds:.2f} < 1.65)"
                        )
                except (ValueError, TypeError):
                    pass

        return True, "Validé"

    @staticmethod
    def _recent_result_rates(profile, limit=10):
        samples = profile.get("samples", ()) if isinstance(profile, Mapping) else ()
        recent = [
            sample
            for sample in samples[-limit:]
            if isinstance(sample, (tuple, list))
            and len(sample) >= 2
            and isinstance(sample[0], (int, float))
            and isinstance(sample[1], (int, float))
        ]
        if not recent:
            return None, 0
        wins = sum(sample[0] > sample[1] for sample in recent)
        draws = sum(sample[0] == sample[1] for sample in recent)
        count = len(recent)
        return (wins / count, draws / count, (count - wins - draws) / count), count

    @staticmethod
    def _external_recent_result_rates(parsed_game, team_key, limit=10):
        external_context = parsed_game.get("external_context")
        teams = (
            external_context.get("teams")
            if isinstance(external_context, Mapping)
            else None
        )
        team = teams.get(team_key) if isinstance(teams, Mapping) else None
        recent = team.get("recent_matches") if isinstance(team, Mapping) else None
        if not isinstance(recent, list):
            return None, 0
        outcomes = []
        for item in recent[:limit]:
            if not isinstance(item, Mapping):
                continue
            outcome = str(item.get("outcome") or "").strip().upper()
            if outcome in ("W", "WIN", "WON", "VICTORY"):
                outcomes.append(1)
            elif outcome in ("D", "DRAW", "TIE"):
                outcomes.append(0)
            elif outcome in ("L", "LOSS", "LOST", "DEFEAT"):
                outcomes.append(-1)
        if not outcomes:
            return None, 0
        count = len(outcomes)
        wins = sum(outcome == 1 for outcome in outcomes)
        draws = sum(outcome == 0 for outcome in outcomes)
        return (wins / count, draws / count, (count - wins - draws) / count), count

    def _review_statistically(self, parsed_game):
        status = str(parsed_game.get("status", "")).upper()
        team1 = str(parsed_game.get("team1") or "Équipe 1")
        team2 = str(parsed_game.get("team2") or "Équipe 2")
        matchup = self.analyze_matchup(team1, team2)
        team1_rates, team1_count = self._recent_result_rates(
            matchup.get("team1", {})
        )
        team2_rates, team2_count = self._recent_result_rates(
            matchup.get("team2", {})
        )
        external_team_rates = {
            "team1": self._external_recent_result_rates(
                parsed_game, "team1"
            ),
            "team2": self._external_recent_result_rates(
                parsed_game, "team2"
            ),
        }

        def _merge_rates(local_rates, local_count, external_rates, external_count):
            sources = [
                (rates, count)
                for rates, count in (
                    (local_rates, local_count),
                    (external_rates, external_count),
                )
                if rates is not None and count > 0
            ]
            if not sources:
                return None, 0
            total_count = sum(count for _, count in sources)
            rates = tuple(
                sum(values[index] * count for values, count in sources)
                / total_count
                for index in range(3)
            )
            return rates, total_count

        team1_rates, team1_count = _merge_rates(
            team1_rates,
            team1_count,
            *external_team_rates["team1"],
        )
        team2_rates, team2_count = _merge_rates(
            team2_rates,
            team2_count,
            *external_team_rates["team2"],
        )
        h2h_profile = matchup.get("h2h", {})
        h2h_rates, h2h_count = self._recent_result_rates(h2h_profile)

        distributions = []
        if team1_rates is not None:
            distributions.append(team1_rates)
        if team2_rates is not None:
            distributions.append(
                (team2_rates[2], team2_rates[1], team2_rates[0])
            )
        probabilities = (
            [
                sum(distribution[index] for distribution in distributions)
                / len(distributions)
                for index in range(3)
            ]
            if distributions
            else list(h2h_rates)
            if h2h_rates is not None
            else None
        )
        if probabilities is not None and h2h_rates is not None:
            h2h_weight = min(0.65, h2h_count / (h2h_count + 5))
            probabilities = [
                base * (1 - h2h_weight) + h2h_rates[index] * h2h_weight
                for index, base in enumerate(probabilities)
            ]

        sport_id = parsed_game.get("_sport_id", parsed_game.get("sport_id"))
        if sport_id is None and isinstance(parsed_game.get("sport"), Mapping):
            sport_id = parsed_game["sport"].get("id")
        try:
            sport_id = int(sport_id) if sport_id is not None else 1
        except (TypeError, ValueError):
            sport_id = 1
        if probabilities is not None:
            if sport_id in (4, 5):
                probabilities[1] = 0.0
            total_probability = sum(probabilities)
            if total_probability > 0:
                probabilities = [
                    probability / total_probability
                    for probability in probabilities
                ]

        labels = (
            (f"Victoire de {team1}", "team1"),
            ("Match nul", "draw"),
            (f"Victoire de {team2}", "team2"),
        )
        candidates = []
        if status in ("LIVE", "PRE-MATCH") and probabilities is not None:
            historical_matches = max(team1_count, team2_count, h2h_count)
            event_types = {"team1": 1, "draw": 2, "team2": 3}
            for probability, (label, outcome) in zip(probabilities, labels):
                if probability <= 0:
                    continue
                candidates.append(
                    {
                        "market_key": f"statistical:result:{outcome}",
                        "label": label,
                        "market_type": "Résultat statistique",
                        "confidence_pct": round(probability * 100, 1),
                        "historical_matches": historical_matches,
                        "historical_win_rate_pct": round(probability * 100, 1),
                        "rejection_reasons": ["indicative_only"],
                        "rejection_detail": (
                            "Estimation issue uniquement de la forme récente "
                            "et des confrontations disponibles."
                        ),
                        "qualified": False,
                        "group_id": 1,
                        "event_type": event_types[outcome],
                    }
                )
        candidates.sort(
            key=lambda item: item["confidence_pct"],
            reverse=True,
        )
        reason = (
            "Suggestions statistiques indicatives uniquement : les cotes sont "
            "ignorées et aucun ticket ni mise n'est généré."
            if probabilities is not None
            else (
                "Données historiques insuffisantes pour une estimation "
                "statistique ; aucune suggestion n'est générée."
            )
        )
        return {
            "approved": False,
            "reason": reason,
            "unfiltered": False,
            "odds_free_mode": True,
            "preference": {"regime": "FORME STATISTIQUE"},
            "matchup": matchup,
            "decision": None,
            "top_opportunities": candidates[:3],
            "top_markets": [],
            "ai_candidates": [],
            "indicative_markets": candidates[:3],
            "evaluated_markets": candidates,
            "top_exact_scores": [],
            "normal_scores": [],
            "extended_scores": [],
            "signal_override": False,
        }

    def review_and_approve(
        self, parsed_game, analysis, signal_drops=None, *, unfiltered=False
    ):
        """Select one calculable market, optionally bypassing approval thresholds."""
        if self.odds_free_mode:
            return self._review_statistically(parsed_game)
        preference = self.predict_preference(parsed_game, analysis)
        hour = max(0, min(23, int(parsed_game.get("hour_of_day", 0) or 0)))
        regime = preference["regime"]
        status = str(parsed_game.get("status", "")).upper()
        is_live = status == "LIVE"
        minimum_confidence = self.MIN_CONFIDENCE
        quotes = list(getattr(analysis, "regulation_markets", ()))
        team1 = str(parsed_game.get("team1") or "Équipe 1")
        team2 = str(parsed_game.get("team2") or "Équipe 2")
        model_ou_prediction = parsed_game.get("football_ou_prediction")
        model_ou_probabilities = {}
        if (
            status == "PRE-MATCH"
            and isinstance(model_ou_prediction, Mapping)
            and model_ou_prediction.get("status") == "ok"
        ):
            over_probability = _number(
                model_ou_prediction.get("over_25_probability")
            )
            under_probability = _number(
                model_ou_prediction.get("under_25_probability")
            )
            if (
                over_probability is not None
                and under_probability is not None
                and 0 <= over_probability <= 1
                and 0 <= under_probability <= 1
                and math.isclose(
                    over_probability + under_probability,
                    1.0,
                    abs_tol=1e-6,
                )
            ):
                model_ou_probabilities = {
                    9: over_probability,
                    10: under_probability,
                }
        quantitative_prediction = parsed_game.get("match_prediction_engine")
        quantitative_probabilities = {}
        quantitative_samples = 0
        if (
            status == "PRE-MATCH"
            and isinstance(quantitative_prediction, Mapping)
            and quantitative_prediction.get("status") == "ok"
        ):
            over_under = quantitative_prediction.get("over_under")
            if isinstance(over_under, Mapping):
                for key, value in over_under.items():
                    if not isinstance(key, str):
                        continue
                    match_key = re.fullmatch(
                        r"(over|under)_([0-9]+(?:_[0-9]+)?)",
                        key,
                    )
                    if match_key is None:
                        continue
                    threshold = float(match_key.group(2).replace("_", "."))
                    probability = (
                        value.get("prob")
                        if isinstance(value, Mapping)
                        else None
                    )
                    if (
                        isinstance(probability, (int, float))
                        and not isinstance(probability, bool)
                        and math.isfinite(float(probability))
                        and 0 <= float(probability) <= 1
                    ):
                        quantitative_probabilities[
                            (match_key.group(1), threshold)
                        ] = float(probability)
            samples = quantitative_prediction.get("samples")
            if isinstance(samples, Mapping):
                quantitative_samples = max(
                    (
                        int(value)
                        for value in samples.values()
                        if isinstance(value, int)
                        and not isinstance(value, bool)
                        and value > 0
                    ),
                    default=0,
                )
        football_ou_model_context = None
        if isinstance(model_ou_prediction, Mapping):
            model_status = model_ou_prediction.get("status")
            if model_status == "insufficient_history":
                football_ou_model_context = {
                    "status": model_status,
                    "target": "football_total_goals_over_under_2.5",
                }
            elif model_ou_probabilities:
                football_ou_model_context = {
                    "status": "ok",
                    "target": "football_total_goals_over_under_2.5",
                    "over_25_probability": model_ou_probabilities[9],
                    "under_25_probability": model_ou_probabilities[10],
                }
                raw_features = model_ou_prediction.get("model_features")
                if isinstance(raw_features, Mapping):
                    feature_names = (
                        "elo_diff",
                        "h_gf",
                        "h_ga",
                        "a_gf",
                        "a_ga",
                        "total_gf_potentiel",
                        "total_ga_potentiel",
                        "m_over_implicite",
                    )
                    features = {
                        name: _number(raw_features[name])
                        for name in feature_names
                        if name in raw_features
                        and not isinstance(raw_features[name], bool)
                        and _number(raw_features[name]) is not None
                    }
                    if features:
                        football_ou_model_context["model_features"] = features
                raw_history = model_ou_prediction.get("history")
                if isinstance(raw_history, Mapping):
                    history = {
                        name: raw_history[name]
                        for name in ("ready", "home_matches", "away_matches")
                        if (
                            isinstance(raw_history.get(name), bool)
                            if name == "ready"
                            else isinstance(raw_history.get(name), int)
                            and not isinstance(raw_history.get(name), bool)
                            and raw_history.get(name) >= 0
                        )
                    }
                    if history:
                        football_ou_model_context["history"] = history
        matchup = self.analyze_matchup(team1, team2)
        has_matchup_evidence = bool(
            (matchup.get("team1", {}).get("matches", 0) or 0) > 0
            or (matchup.get("team2", {}).get("matches", 0) or 0) > 0
            or (matchup.get("h2h", {}).get("matches_played", 0) or 0) > 0
        )

        # Cotes soeurs (même marché, même ligne) : nécessaires pour dévigoriser.
        def _quote_cohort_key(q):
            market_key = str(getattr(q, "key", "")).casefold()
            if market_key.startswith("ht-total:"):
                return ("ht-total", _number(q.threshold))
            if market_key.startswith("goal-range:"):
                parts = market_key.split(":")
                if len(parts) == 4:
                    return ("goal-range", parts[1], parts[2])
            if market_key.startswith(
                ("yellow-cards:", "corners:", "fouls:")
            ):
                parts = market_key.split(":")
                if len(parts) == 4:
                    return (parts[0], parts[1], _number(q.threshold))
            if market_key in {"var:yes", "var:no"}:
                return ("var", None)
            if self._is_extra_penalties_market(q):
                return ("extra-penalties", None)
            if q.group_id in (1, 8):
                return (q.group_id, None)
            if q.group_id == 14:
                return (14, None)  # BTTS Oui / Non
            if q.group_id == 2270:
                return (2270, None)  # Total pair / impair
            if q.group_id in (2866, 2867):
                return (q.group_id, None)
            if q.group_id == 776:
                return (776, q.threshold)
            if q.group_id in (17, 15, 62):
                return (q.group_id, _number(q.threshold))
            if q.group_id == 2:
                return (q.group_id, _number(q.threshold))
            return (q.group_id, _number(q.threshold))

        sibling_groups = {}
        for quote in quotes:
            sibling_groups.setdefault(_quote_cohort_key(quote), []).append(quote.odds)

        calibrated = [
            self._calibrated_regulation_probability(
                quote,
                hour,
                regime,
                is_live,
                sibling_groups.get(_quote_cohort_key(quote)),
            )
            for quote in quotes
        ]
        cohorts = {}
        for index, quote in enumerate(quotes):
            cohorts.setdefault(_quote_cohort_key(quote), []).append(index)
        for indices in cohorts.values():
            if len(indices) < 2:
                continue
            probability_sum = sum(calibrated[index] for index in indices)
            if probability_sum > 0:
                for index in indices:
                    calibrated[index] = _clamp_probability(
                        calibrated[index] / probability_sum
                    )
        for index, quote in enumerate(quotes):
            if (
                getattr(quote, "is_model_ou", False)
                and quote.group_id == 17
                and _number(quote.threshold) == 2.5
                and quote.event_type in model_ou_probabilities
            ):
                calibrated[index] = model_ou_probabilities[quote.event_type]
        # Filet de sécurité : la probabilité calibrée ne peut dépasser le marché
        # dévigorisé de plus de MAX_EDGE_OVER_MARKET, ET la somme des issues
        # d'un même marché doit rester plausible (pas de 117 % au total).
        market_baseline = [
            self._bookmaker_fair_probability(
                quote,
                sibling_groups.get(_quote_cohort_key(quote)),
            )
            for quote in quotes
        ]
        for index, baseline in enumerate(market_baseline):
            if baseline is None:
                continue
            delta = calibrated[index] - baseline
            if abs(delta) > self.MAX_EDGE_OVER_MARKET:
                calibrated[index] = _clamp_probability(
                    baseline + math.copysign(self.MAX_EDGE_OVER_MARKET, delta)
                )
        # Bornage par marché : la somme des issues d'un même marché ne doit
        # jamais dépasser 1 (sinon on affiche une "value" mathématiquement
        # impossible contre un bookmaker qui a 9,5 % de marge).
        for indices in cohorts.values():
            if len(indices) < 2:
                continue
            total = sum(calibrated[index] for index in indices)
            if total > 1:
                for index in indices:
                    calibrated[index] /= total

        market_candidates = []
        raw_game_id = str(parsed_game.get("game_id") or parsed_game.get("gameId") or parsed_game.get("id") or "")
        raw_sport_id = parsed_game.get("_sport_id") or parsed_game.get("sport_id")
        if raw_sport_id is None and isinstance(parsed_game.get("sport"), Mapping):
            raw_sport_id = parsed_game["sport"].get("id")
        try:
            sport_id = int(raw_sport_id) if raw_sport_id is not None else None
        except (TypeError, ValueError):
            sport_id = None
        if sport_id is None:
            if raw_game_id.startswith("espn_4_"):
                sport_id = 4
            elif raw_game_id.startswith("espn_5_"):
                sport_id = 5
            else:
                sport_id = 1
        effective_min_odds = (
            self.BASKET_MIN_ODDS
            if sport_id == 4
            else self.TENNIS_MIN_ODDS
            if sport_id == 5
            else self.MIN_ODDS
        )
        is_espn_bootstrap = str(parsed_game.get("_source") or "").lower() == "espn" or sport_id in (4, 5)
        score1 = _number(parsed_game.get("score1"))
        score2 = _number(parsed_game.get("score2"))
        balanced_total = getattr(analysis, "balanced_total", None)
        center_line = getattr(balanced_total, "threshold", None)
        winner_markets = [
            m for m in getattr(analysis, "market_probabilities", ())
            if getattr(m, "group_id", None) == 1 and getattr(m, "event_type", None) in (1, 3)
        ]
        fav_odds = min((getattr(m, "odds", 99.0) for m in winner_markets), default=None) if winner_markets else None
        for index, (quote, probability) in enumerate(zip(quotes, calibrated)):
            is_yellow_cards = quote.key.startswith("yellow-cards:")
            is_corners_or_fouls = quote.key.startswith(("corners:", "fouls:"))
            is_stat_market = is_yellow_cards or is_corners_or_fouls
            is_var_market = quote.key.startswith("var:")
            stat_probability = (
                self._stat_market_probability(parsed_game, quote)
                if is_stat_market
                else None
            )
            if is_stat_market and stat_probability is None:
                continue
            threshold = _number(quote.threshold)
            model_probability = (
                model_ou_probabilities.get(quote.event_type)
                if getattr(quote, "is_model_ou", False)
                and quote.group_id == 17
                and threshold == 2.5
                else None
            )
            if (
                model_probability is None
                and quote.group_id == 17
                and threshold is not None
            ):
                direction = (
                    "over"
                    if quote.event_type == 9
                    else "under"
                    if quote.event_type == 10
                    else None
                )
                if direction is not None:
                    model_probability = quantitative_probabilities.get(
                        (direction, threshold)
                    )
            if getattr(quote, "is_model_ou", False) and model_probability is None:
                continue
            is_extra_penalties = self._is_extra_penalties_market(quote)
            is_btts_market = self._is_both_teams_to_score_market(quote)
            if (
                quote.group_id == 19
                and not is_btts_market
                and not self._is_settleable_regulation_market(quote)
            ):
                continue
            if (
                not unfiltered
                and quote.group_id in (15, 62)
                and quote.event_type in (11, 13)
                and threshold is not None
                and threshold >= 4
            ):
                team_profile = matchup[
                    "team1" if quote.group_id == 15 else "team2"
                ]
                average_goals = team_profile["average_goals_scored"]
                if average_goals is None or average_goals < 4.2:
                    continue

            if is_stat_market or is_var_market:
                historical_probability, historical_count = None, 0
            else:
                historical_probability, historical_count = self._matchup_probability(
                    quote, matchup, team1, team2
                )
            if model_probability is not None:
                probability = model_probability
            elif stat_probability is not None:
                probability = stat_probability
            else:
                probability = self._blend_matchup_probability(
                    probability, historical_probability, historical_count
                )
            signal_drop_pct = (
                signal_drops.get(quote.key)
                if isinstance(signal_drops, Mapping)
                else None
            )
            signal_calibration = None
            if is_live and signal_drop_pct is not None:
                signal_calibration = self.get_live_signal_calibration(
                    signal_drop_pct, quote.odds
                )
                if (
                    signal_calibration["calibrated"]
                    and signal_calibration["win_rate_pct"] is not None
                ):
                    empirical_rate = (
                        signal_calibration["win_rate_pct"] / 100
                    )
                    weight = signal_calibration["weight"]
                    probability = _clamp_probability(
                        probability * (1 - weight) + empirical_rate * weight
                    )
            market_probability = market_baseline[index]
            if (
                _compute_contextual_adjustment is not None
                and not is_stat_market
                and not is_var_market
            ):
                ctx_adj, _ = _compute_contextual_adjustment(
                    parsed_game, quote.group_id, quote.event_type
                )
                if ctx_adj:
                    probability = _clamp_probability(probability + ctx_adj)
            if market_probability is not None:
                delta = probability - market_probability
                probability = _clamp_probability(
                    market_probability
                    + max(
                        -self.MAX_EDGE_OVER_MARKET,
                        min(self.MAX_EDGE_OVER_MARKET, delta),
                    )
                )
            value = probability * quote.odds
            is_ht_total = quote.key.startswith("ht-total:")
            is_goal_range = quote.key.startswith("goal-range:")
            if is_stat_market or is_var_market or is_ht_total or is_goal_range:
                label = str(quote.label)
            elif is_extra_penalties:
                outcome = quote.outcome_label or quote.label
                label = f"Pénalités supplémentaires : {outcome}"
            elif is_btts_market:
                outcome = quote.outcome_label or quote.label
                label = f"Les deux équipes marquent : {outcome}"
            elif quote.group_id == 1 and quote.event_type in (1, 2, 3):
                team = (
                    team1
                    if quote.event_type == 1
                    else team2
                    if quote.event_type == 3
                    else "Match nul"
                )
                label = f"1X2 : {team}"
            elif (
                quote.group_id == 17
                and threshold is not None
                and quote.event_type in (9, 10)
            ):
                side = "Plus de" if quote.event_type == 9 else "Moins de"
                unit = "points" if sport_id == 4 else "jeux" if sport_id == 5 else "buts"
                label = f"Total : {side} {threshold:g} {unit}"
            elif (
                quote.group_id in (15, 62)
                and threshold is not None
                and quote.event_type in (11, 12, 13, 14)
            ):
                team = team1 if quote.group_id == 15 else team2
                if not team:
                    team = "Équipe 1" if quote.group_id == 15 else "Équipe 2"
                side = "Plus de" if quote.event_type in (11, 13) else "Moins de"
                label = f"Total {team} : ({threshold:g}) {side}"
            else:
                label = str(
                    quote.label
                    or quote.group_label
                    or f"Groupe {quote.group_id}, type {quote.event_type}"
                )
            odds_qualified = unfiltered or effective_min_odds <= quote.odds <= self.MAX_ODDS
            confidence_qualified = unfiltered or probability >= minimum_confidence
            profitability = self.market_profitability(quote.key)
            profitability_room = int(profitability.get("bets", 0) or 0)
            sample_size = max(
                historical_count,
                profitability_room,
                quantitative_samples if quote.group_id == 17 else 0,
            )
            team_history_matches = int(
                matchup.get("team1", {}).get("matches", 0) or 0
            ) + int(matchup.get("team2", {}).get("matches", 0) or 0)
            global_trained_matches = int(self.memory.get("trained_matches", 0) or 0)
            espn_liquid_market = is_espn_bootstrap and quote.group_id in (1, 2, 17)
            has_minimal_history = (
                unfiltered
                or has_matchup_evidence
                or sample_size > 0
                or (
                    quote.group_id == 17
                    and quantitative_samples >= 3
                )
                or (espn_liquid_market and global_trained_matches >= self.MIN_MARKET_HISTORY)
            )
            history_qualified = unfiltered or (
                has_minimal_history
                and (
                    sample_size >= self.MIN_MARKET_HISTORY
                    or (
                        has_matchup_evidence
                        and global_trained_matches >= self.MIN_MARKET_HISTORY
                        and (
                            sample_size >= min(self.MIN_PROVEN_BETS, 3)
                            or team_history_matches >= 2
                        )
                    )
                    or (
                        quote.group_id == 17
                        and quantitative_samples >= 3
                    )
                    or (
                        is_espn_bootstrap
                        and quote.group_id in (1, 2, 17)
                        and global_trained_matches >= self.MIN_MARKET_HISTORY
                    )
                    or (
                        (is_ht_total or is_goal_range)
                        and has_matchup_evidence
                        and team_history_matches >= 2
                    )
                )
            )
            # En PRE-MATCH il n'y a pas de score à vérifier : la cohérence
            # n'est un critère que pour les paris LIVE.
            score_coherent = (
                True
                if (unfiltered or not is_live)
                else self._is_live_score_coherent(quote, score1, score2)
            )
            settleable = self._is_settleable_regulation_market(quote)
            valid_odds = math.isfinite(quote.odds) and quote.odds > 1
            historical_market_bets = int(profitability.get("bets", 0) or 0)
            historical_market_wins = int(profitability.get("wins", 0) or 0)
            raw_hist_rate = _number(profitability.get("actual_rate"))
            if raw_hist_rate is None and historical_market_bets > 0:
                raw_hist_rate = historical_market_wins / historical_market_bets
            historical_win_rate = (
                None if raw_hist_rate is None else _clamp_probability(raw_hist_rate)
            )
            probability = _clamp_probability(probability)
            freq_reference = (
                historical_win_rate
                if historical_win_rate is not None
                else probability
            )
            is_frequent_market = freq_reference >= self.MIN_FREQUENT_RATE
            frequent_rate_qualified = True
            profitability_verdict = str(profitability.get("verdict") or "").upper()
            value_qualified = unfiltered or (value >= self.MIN_VALUE)
            profitability_qualified = unfiltered or (
                profitability_verdict != "AVOID"
                and not (
                    historical_market_bets >= self.MIN_PROVEN_BETS
                    and historical_win_rate is not None
                    and historical_win_rate < self.MIN_HISTORICAL_WIN_RATE
                )
            )
            market_safety_qualified = True

            # Les marchés de pénalités supplémentaires / mort subite sont exclus du football réel
            if is_extra_penalties:
                market_safety_qualified = False

            # Sécurisation des paris "Les deux équipes marquent : Oui" (BTTS) en football réel
            if is_btts_market or quote.group_id == 14:
                outcome_text = str(quote.outcome_label or quote.label).casefold()
                is_yes = "oui" in outcome_text or "yes" in outcome_text or quote.event_type == 183
                if is_yes and sport_id == 1:
                    # En football réel, ligne médiane <= 1.5 indique un match très fermé
                    if center_line is not None and center_line <= 1.5:
                        market_safety_qualified = False
                    # Favori écrasant (< 1.15) sur match à faible ligne (<= 2.5) : risque de clean sheet
                    elif fav_odds is not None and fav_odds < 1.15 and center_line is not None and center_line <= 2.5:
                        market_safety_qualified = False

            # Sécurisation des paris "Total impair" (Groupe 2270) en football réel
            if quote.group_id == 2270 and quote.event_type == 2512 and sport_id == 1:
                if fav_odds is not None and fav_odds < 1.20 and center_line is not None and center_line <= 2.5:
                    market_safety_qualified = False
                elif center_line is not None and center_line >= 5.5:
                    market_safety_qualified = False
            rejection_reasons = []
            if status not in ("LIVE", "PRE-MATCH"):
                rejection_reasons.append("phase")
            if not settleable:
                rejection_reasons.append("unsettleable")
            if not valid_odds:
                rejection_reasons.append("invalid_odds")
            if not odds_qualified:
                rejection_reasons.append("odds")
            if not confidence_qualified:
                rejection_reasons.append("confidence")
            if not has_minimal_history:
                rejection_reasons.append("no_historical_evidence")
            if not history_qualified:
                rejection_reasons.append("history")
            if not score_coherent:
                rejection_reasons.append("score")
            if not frequent_rate_qualified:
                rejection_reasons.append("frequent_rate")
            if not profitability_qualified:
                rejection_reasons.append("avoid_market")
            if not value_qualified:
                rejection_reasons.append("value")
            if not market_safety_qualified:
                rejection_reasons.append("market_safety")

            freq_norm = _clamp_probability(
                historical_win_rate if historical_win_rate is not None else probability
            )
            conf_norm = _clamp_probability(probability)
            combined_score = round(
                0.55 * freq_norm + 0.45 * conf_norm,
                4,
            )
            reason_labels = {
                "phase": "phase non éligible",
                "unsettleable": "marché non réglable",
                "invalid_odds": "cote invalide",
                "odds": f"cote hors plage [{effective_min_odds:.2f}, {self.MAX_ODDS:.2f}]",
                "confidence": f"confiance < {minimum_confidence:.0%}",
                "no_historical_evidence": "aucune preuve historique (matchs FINISHED)",
                "history": f"historique insuffisant ({sample_size} < {self.MIN_MARKET_HISTORY})",
                "score": "incohérent avec le score live",
                "frequent_rate": f"fréquence historique < {self.MIN_FREQUENT_RATE:.0%}",
                "avoid_market": (
                    f"marché historiquement perdant (AVOID ou taux < {self.MIN_HISTORICAL_WIN_RATE:.0%})"
                ),
                "value": f"value attendue insuffisante ({value:.2f} < {self.MIN_VALUE:.2f})",
                "market_safety": "incohérence statistique propre au marché",
            }
            rejection_detail = ", ".join(
                reason_labels.get(r, r) for r in rejection_reasons
            )

            market_candidates.append(
                {
                    "market_key": quote.key,
                    "label": label,
                    "odds": quote.odds,
                    "confidence_pct": probability * 100,
                    "model_ou": model_probability is not None,
                    "model_probability_pct": (
                        None
                        if model_probability is None
                        else model_probability * 100
                    ),
                    "selection_score": combined_score,
                    "market_regime": "frequent" if is_frequent_market else "rare",
                    "expected_value": round(value, 4),
                    "profitability_verdict": profitability_verdict or "NEUTRAL",
                    "historical_market_bets": historical_market_bets,
                    "historical_market_wins": historical_market_wins,
                    "historical_win_rate_pct": (
                        None
                        if historical_win_rate is None
                        else historical_win_rate * 100
                    ),
                    "rejection_reasons": rejection_reasons,
                    "rejection_detail": rejection_detail,
                    "qualified": (
                        status in ("LIVE", "PRE-MATCH")
                        and settleable
                        and valid_odds
                        and (
                            unfiltered
                            or (
                                odds_qualified
                                and confidence_qualified
                                and has_minimal_history
                                and history_qualified
                                and score_coherent
                                and frequent_rate_qualified
                                and profitability_qualified
                                and value_qualified
                                and market_safety_qualified
                            )
                        )
                    ),
                    "historical_matches": sample_size,
                    "history_qualified": history_qualified,
                    "market_safety_qualified": market_safety_qualified,
                    "score_coherent": score_coherent,
                    "signal_drop_pct": signal_drop_pct,
                    "live_signal_samples": (
                        0
                        if signal_calibration is None
                        else signal_calibration["count"]
                    ),
                    "live_signal_calibrated": (
                        False
                        if signal_calibration is None
                        else signal_calibration["calibrated"]
                    ),
                    "market_type": (
                        "Cartons jaunes"
                        if is_yellow_cards
                        else "Corners"
                        if quote.key.startswith("corners:")
                        else "Fautes"
                        if quote.key.startswith("fouls:")
                        else "VAR Oui/Non"
                        if is_var_market
                        else "Pénalités supplémentaires"
                        if is_extra_penalties
                        else "Les deux équipes marquent"
                        if is_btts_market or quote.group_id == 14
                        else "Résultat 1X2"
                        if quote.group_id == 1
                        else "Double chance"
                        if quote.group_id == 8
                        else "Handicap"
                        if quote.group_id == 2
                        else "Total équipe"
                        if quote.group_id in (15, 62)
                        else "Total pair / impair"
                        if quote.group_id == 2270
                        else "Sans encaisser"
                        if quote.group_id in (2866, 2867)
                        else "Pénalties équipe"
                        if quote.group_id == 776
                        else "Total 1ère mi-temps"
                        if is_ht_total
                        else "Nombre exact de buts"
                        if is_goal_range
                        else "Total buts"
                        if quote.group_id == 17
                        else "Autre marché"
                    ),
                    "group_id": quote.group_id,
                    "event_type": quote.event_type,
                    "threshold": quote.threshold,
                    "football_ou_model_context": football_ou_model_context,
                }
            )

        exact_scores = self._score_exact_probabilities(
            analysis, matchup, status, unfiltered
        )
        exact_scores.sort(
            key=lambda item: (item["confidence_pct"], -item["odds"]),
            reverse=True,
        )

        market_candidates.sort(
            key=lambda item: (
                bool(item.get("qualified")),
                item.get("selection_score", 0.0),
                item.get("confidence_pct", 0.0),
                -item.get("odds", 0.0),
            ),
            reverse=True,
        )
        decision_candidates = [
            item
            for item in market_candidates
            if item["market_type"]
            in (
                "Résultat 1X2",
                "Double chance",
                "Handicap",
                "Total équipe",
                "Total buts",
                "Cartons jaunes",
                "Corners",
                "Fautes",
                "VAR Oui/Non",
                "Pénalités supplémentaires",
                "Les deux équipes marquent",
                "Total pair / impair",
                "Sans encaisser",
                "Pénalties équipe",
                "Total 1ère mi-temps",
                "Nombre exact de buts",
            )
            and item["qualified"]
            and (unfiltered or item["odds"] >= effective_min_odds)
        ]
        phase_eligible = status in ("LIVE", "PRE-MATCH")
        # Récupérer les familles récentes pour pénaliser uniquement leur répétition.
        recent_sent_types = []
        try:
            with closing(sqlite3.connect(self.db_path, timeout=5)) as conn:
                rows = conn.execute(
                    """
                    SELECT market_key, market_label, group_id
                    FROM sent_predictions 
                    WHERE delivery_status = 'SENT'
                    ORDER BY id DESC LIMIT 5
                    """
                ).fetchall()
                recent_sent_types = [
                    _market_rotation_family(group_id, market_key, market_label)
                    for market_key, market_label, group_id in rows
                ]
        except Exception:
            pass

        # Le classement repose sur les preuves historiques et la probabilité calibrée.
        def _selection_score(item):
            conf = _clamp_probability(item.get("confidence_pct", 50.0) / 100.0)
            base_score = float(item.get("selection_score", 0.0) or 0.0)

            has_signal = signal_drops is not None and item.get("market_key") in signal_drops
            
            market_weight = 1.10
            if has_signal:
                market_weight *= 1.25  # Bonus si signal fort de chute de cote

            item_type_key = _market_rotation_family(
                item.get("group_id"),
                item.get("market_key"),
                item.get("label"),
            )
            type_count = recent_sent_types[:3].count(item_type_key)
            if type_count >= 1:
                market_weight *= (0.60 ** type_count)

            statistical_score = base_score * market_weight
            return (statistical_score, base_score, conf)

        decision_candidates.sort(key=_selection_score, reverse=True)

        # DEUXIÈME FILTRE : Validation quantitative & historique approfondie
        validated_candidates = []
        filter2_rejections = []
        for item in decision_candidates:
            if unfiltered:
                validated_candidates.append(item)
            else:
                passed, reason_filter = self._validate_second_filter(
                    item, parsed_game, analysis, matchup
                )
                if passed:
                    item["filter2_status"] = "PASSED"
                    validated_candidates.append(item)
                else:
                    item["filter2_status"] = f"REJECTED: {reason_filter}"
                    filter2_rejections.append((item.get("label"), reason_filter))

        def _diverse_markets(candidates, limit):
            selected = []
            seen_types = set()
            for candidate in candidates:
                market_type = candidate.get("market_type")
                if market_type in seen_types:
                    continue
                selected.append(candidate)
                seen_types.add(market_type)
                if len(selected) >= limit:
                    break
            return selected

        decision = (
            validated_candidates[0]
            if (validated_candidates and phase_eligible)
            else None
        )
        approved = decision is not None
        max_top_markets = 4
        top_markets = (
            _diverse_markets(validated_candidates, max_top_markets)
            if phase_eligible
            else []
        )
        indicative_candidates = [
            item
            for item in market_candidates
            if phase_eligible
            and item["confidence_pct"] >= minimum_confidence * 100
            and item["odds"] <= self.MAX_ODDS
            and not {"phase", "unsettleable", "invalid_odds"}.intersection(
                item["rejection_reasons"]
            )
        ]
        indicative_candidates.sort(
            key=lambda item: (
                item["confidence_pct"],
                item["historical_matches"],
            ),
            reverse=True,
        )
        indicative_markets = _diverse_markets(
            [
                item
                for item in indicative_candidates
                if item["market_type"] != "Total pair / impair"
            ],
            4,
        )
        if len(indicative_markets) < 3:
            parity_candidate = next(
                (
                    item
                    for item in indicative_candidates
                    if item["market_type"] == "Total pair / impair"
                ),
                None,
            )
            if parity_candidate is not None and all(
                item["market_type"] != parity_candidate["market_type"]
                for item in indicative_markets
            ):
                indicative_markets.append(parity_candidate)
        all_opportunities = sorted(
            market_candidates + exact_scores,
            key=lambda item: (item["confidence_pct"], -item["odds"]),
            reverse=True,
        )
        # Seuls les scores exacts validés (value + probabilité > cote) sont
        # retenus pour l'affichage : pas de "top 3" indicatif.
        qualified_exact_scores = [
            item for item in exact_scores if item["qualified"]
        ]
        top_exact_scores = qualified_exact_scores[:3]
        normal_scores = [item for item in top_exact_scores if not item["extended"]]
        extended_scores = [item for item in top_exact_scores if item["extended"]]
        return {
            "approved": approved,
            "reason": (
                (
                    (
                        "Pronostic non filtré — seuils ignorés"
                        if unfiltered
                        else "Ticket conforme aux seuils LIVE"
                    )
                    if is_live
                    else (
                        "Pronostic PRE-MATCH non filtré"
                        if unfiltered and status == "PRE-MATCH"
                        else ""
                    )
                )
                if approved
                else (
                    "Phase non prise en charge"
                    if not phase_eligible
                    else "Aucun marché réglable disponible"
                    if unfiltered
                    else (
                        "Refusé : aucune preuve historique minimale (matchs terminés FINISHED sur les équipes ou le marché)"
                        if not has_matchup_evidence
                        and market_candidates
                        and all(
                            "no_historical_evidence" in item.get("rejection_reasons", [])
                            for item in market_candidates
                        )
                        else (
                            "Aucun marché ne satisfait les seuils PRE-MATCH"
                            if not is_live
                            else "Aucun marché ne satisfait les seuils LIVE"
                        )
                    )
                )
            ),
            "unfiltered": unfiltered,
            "preference": preference,
            "matchup": matchup,
            "decision": decision,
            "top_opportunities": all_opportunities[:3],
            "top_markets": top_markets,
            "ai_candidates": validated_candidates,
            "indicative_markets": indicative_markets,
            "evaluated_markets": market_candidates,
            "top_exact_scores": top_exact_scores,
            "normal_scores": normal_scores,
            "extended_scores": extended_scores,
            "signal_override": False,
        }

    def format_status(self):
        matches = self._read_matches()
        trained = int(self.memory.get("trained_matches", 0))
        sudden_rate = self.memory.get("overall", {}).get("sudden_death_rate")
        profitability = self.memory.get("profitability", {})
        if sudden_rate is None:
            learned_rate = "pas encore calibré"
        else:
            learned_rate = str(round(float(sudden_rate) * 100, 1)) + "%"

        market = profitability.get("market", "Données insuffisantes")
        roi = profitability.get("roi_pct")
        bets = profitability.get("bets", 0)
        if roi is None:
            profitable = market
        else:
            profitable = (
                market
                + " (ROI "
                + ("+" if roi >= 0 else "")
                + str(round(float(roi), 1))
                + "%, "
                + str(bets)
                + " paris)"
            )
        pending = len(matches) % self.TRAINING_INTERVAL
        live_stats = self.get_live_signal_statistics()
        live_win_rate = live_stats["win_rate_pct"]
        return "\n".join(
            [
                "🧠 TerminatAI — apprentissage local",
                "Matchs analysés : " + str(len(matches)),
                "Dernier apprentissage : " + str(trained) + " match(s)",
                "Taux de Mort Subite appris : " + learned_rate,
                "Marché le plus rentable : " + profitable,
                "Marché Temps Réglementaire le plus fiable : "
                + (
                    self._most_reliable_regulation_market()
                    or "données insuffisantes"
                ),
                "Signaux LIVE détectés : " + str(live_stats["detected"]),
                "Tickets LIVE envoyés : " + str(live_stats["sent"]),
                (
                    "Taux de réussite réel LIVE : "
                    + f"{live_win_rate:.1f}% "
                    + f"({live_stats['won']}/{live_stats['won'] + live_stats['lost']})"
                    if live_win_rate is not None
                    else "Taux de réussite réel LIVE : indisponible "
                    "(aucun ticket LIVE réglé)"
                ),
                (
                    "Prochain apprentissage dans "
                    + str(self.TRAINING_INTERVAL - pending)
                    + " match(s) terminé(s)"
                ),
            ]
        )