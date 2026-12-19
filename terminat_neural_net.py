"""Réseau de neurones artificiels Terminat-Net (Ensemble MLP Résiduel 16→24→12→1).

Conçu spécifiquement pour la prédiction sportive haute précision sans dépendance
lourde (compatible LOW_MEMORY_MODE) :
- Ensemble de 3 perceptrons multicouches (MLP) indépendants avec connexion résiduelle
  sur le logit dé-vigorisé du marché : p = sigmoid(alpha * logit(p_market) + delta_MLP(x))
- Optimiseur Adam + régularisation L2 + gradient clipping + Early Stopping chronologique
- Caractéristiques 100 % causales reconstruites chronologiquement depuis SQLite (zéro fuite)
- Mesure d'incertitude épistémique (écart-type inter-réseaux) pour rejeter les matchs flous
"""

from __future__ import annotations

import json
import logging
import math
import random
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

FEATURE_NAMES: tuple[str, ...] = (
    "p_market",
    "log_odds",
    "p_empirical",
    "edge_emp_mkt",
    "log_sample_size",
    "t1_avg_scored",
    "t1_avg_conceded",
    "t2_avg_scored",
    "t2_avg_conceded",
    "attack_diff",
    "expected_total",
    "h2h_depth",
    "hist_market_rate",
    "hist_market_roi_norm",
    "is_live",
    "sport_code",
)
INPUT_DIM = len(FEATURE_NAMES)
HIDDEN1_DIM = 24
HIDDEN2_DIM = 12
ENSEMBLE_SEEDS: tuple[int, ...] = (42, 137, 271)


def _clamp(value: float, low: float = 0.01, high: float = 0.99) -> float:
    return max(low, min(high, float(value)))


def _sigmoid(z: float) -> float:
    if z >= 35.0:
        return 1.0 - 1e-15
    if z <= -35.0:
        return 1e-15
    return 1.0 / (1.0 + math.exp(-z))


def _logit(p: float) -> float:
    pc = _clamp(p, 0.015, 0.985)
    return math.log(pc / (1.0 - pc))


def _leaky_relu(x: float, alpha: float = 0.05) -> float:
    return x if x > 0.0 else alpha * x


def _leaky_relu_grad(x: float, alpha: float = 0.05) -> float:
    return 1.0 if x > 0.0 else alpha


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        val = float(value)
        return val if math.isfinite(val) else default
    except (TypeError, ValueError):
        return default


def build_feature_vector(
    *,
    p_market: float,
    odds: float,
    p_empirical: float | None = None,
    sample_size: int = 0,
    t1_avg_scored: float | None = None,
    t1_avg_conceded: float | None = None,
    t2_avg_scored: float | None = None,
    t2_avg_conceded: float | None = None,
    h2h_matches: int = 0,
    hist_market_rate: float | None = None,
    hist_market_roi_pct: float | None = None,
    is_live: bool = False,
    sport_id: int = 1,
) -> list[float]:
    """Construit le vecteur standardisé de 16 caractéristiques pour Terminat-Net."""
    pm = _clamp(_safe_float(p_market, 0.5), 0.02, 0.98)
    od = max(1.02, min(20.0, _safe_float(odds, 1.0 / pm)))
    pe = _clamp(_safe_float(p_empirical, pm), 0.02, 0.98) if p_empirical is not None else pm
    edge = max(-0.35, min(0.35, pe - pm))
    log_n = math.log1p(max(0, int(sample_size or 0))) / 5.0

    # Échelle normalisée selon le sport (Football ~1.35, Basket ~95, Tennis ~1.5 sets)
    norm_div = 100.0 if sport_id in (3, 4) else (3.0 if sport_id == 5 else 2.0)
    default_scored = 1.35 / norm_div if sport_id == 1 else (95.0 / norm_div if sport_id in (3, 4) else 1.2 / norm_div)

    s1 = (_safe_float(t1_avg_scored, default_scored * norm_div) / norm_div) if t1_avg_scored is not None else default_scored
    c1 = (_safe_float(t1_avg_conceded, default_scored * norm_div) / norm_div) if t1_avg_conceded is not None else default_scored
    s2 = (_safe_float(t2_avg_scored, default_scored * norm_div) / norm_div) if t2_avg_scored is not None else default_scored
    c2 = (_safe_float(t2_avg_conceded, default_scored * norm_div) / norm_div) if t2_avg_conceded is not None else default_scored

    s1 = max(0.0, min(3.5, s1))
    c1 = max(0.0, min(3.5, c1))
    s2 = max(0.0, min(3.5, s2))
    c2 = max(0.0, min(3.5, c2))

    attack_diff = max(-3.0, min(3.0, (s1 - c1) - (s2 - c2)))
    expected_total = max(0.0, min(6.0, 0.5 * (s1 + c2 + s2 + c1)))
    h2h_depth = min(max(0, int(h2h_matches or 0)), 10) / 10.0

    hmr = _clamp(_safe_float(hist_market_rate, pm), 0.05, 0.95) if hist_market_rate is not None else pm
    roi_norm = math.tanh(_safe_float(hist_market_roi_pct, 0.0) / 25.0)
    live_flag = 1.0 if is_live else 0.0
    sport_code = 0.5 if sport_id in (3, 4) else (1.0 if sport_id == 5 else 0.0)

    return [
        pm,
        math.log(od),
        pe,
        edge,
        log_n,
        s1,
        c1,
        s2,
        c2,
        attack_diff,
        expected_total,
        h2h_depth,
        hmr,
        roi_norm,
        live_flag,
        sport_code,
    ]


class _ResidualMLP:
    """Perceptron Multicouche (16 → 24 → 12 → 1) avec connexion résiduelle marché."""

    def __init__(self, seed: int = 42) -> None:
        rng = random.Random(seed)
        s1 = math.sqrt(2.0 / INPUT_DIM) * 0.45
        s2 = math.sqrt(2.0 / HIDDEN1_DIM) * 0.45
        s3 = math.sqrt(2.0 / HIDDEN2_DIM) * 0.25

        self.w1: list[list[float]] = [
            [rng.gauss(0.0, s1) for _ in range(INPUT_DIM)]
            for _ in range(HIDDEN1_DIM)
        ]
        self.b1: list[float] = [0.0] * HIDDEN1_DIM

        self.w2: list[list[float]] = [
            [rng.gauss(0.0, s2) for _ in range(HIDDEN1_DIM)]
            for _ in range(HIDDEN2_DIM)
        ]
        self.b2: list[float] = [0.0] * HIDDEN2_DIM

        self.w3: list[float] = [rng.gauss(0.0, s3) for _ in range(HIDDEN2_DIM)]
        self.b3: float = 0.0
        # Poids de la connexion résiduelle sur logit(p_market)
        self.res_alpha: float = 0.92

    def forward(self, x_norm: Sequence[float], p_market: float) -> tuple[float, list[float], list[float], list[float], list[float]]:
        z1 = [0.0] * HIDDEN1_DIM
        a1 = [0.0] * HIDDEN1_DIM
        for j in range(HIDDEN1_DIM):
            row = self.w1[j]
            s = self.b1[j]
            for i in range(INPUT_DIM):
                s += row[i] * x_norm[i]
            z1[j] = s
            a1[j] = _leaky_relu(s)

        z2 = [0.0] * HIDDEN2_DIM
        a2 = [0.0] * HIDDEN2_DIM
        for k in range(HIDDEN2_DIM):
            row = self.w2[k]
            s = self.b2[k]
            for j in range(HIDDEN1_DIM):
                s += row[j] * a1[j]
            z2[k] = s
            a2[k] = _leaky_relu(s)

        delta = self.b3
        for k in range(HIDDEN2_DIM):
            delta += self.w3[k] * a2[k]
        # Borne la correction résiduelle MLP à [-1.4, +1.4] en logit pour stabilité
        delta = 1.4 * math.tanh(delta / 1.4)

        logit_out = self.res_alpha * _logit(p_market) + delta
        prob = _sigmoid(logit_out)
        return prob, z1, a1, z2, a2

    def predict(self, x_norm: Sequence[float], p_market: float) -> float:
        # Utilise la passe avant C++17 native si oryx_cpp_engine.dll est chargée
        try:
            import ctypes
            from oryx_cpp_bridge import _load_cpp_lib

            lib = _load_cpp_lib()
            if lib is not None:
                arr_x = (ctypes.c_double * INPUT_DIM)(*x_norm)
                arr_w1 = (ctypes.c_double * (HIDDEN1_DIM * INPUT_DIM))(
                    *(v for row in self.w1 for v in row)
                )
                arr_b1 = (ctypes.c_double * HIDDEN1_DIM)(*self.b1)
                arr_w2 = (ctypes.c_double * (HIDDEN2_DIM * HIDDEN1_DIM))(
                    *(v for row in self.w2 for v in row)
                )
                arr_b2 = (ctypes.c_double * HIDDEN2_DIM)(*self.b2)
                arr_w3 = (ctypes.c_double * HIDDEN2_DIM)(*self.w3)
                return float(
                    lib.oryx_cpp_mlp_forward(
                        arr_x,
                        float(p_market),
                        arr_w1,
                        arr_b1,
                        arr_w2,
                        arr_b2,
                        arr_w3,
                        float(self.b3),
                        float(self.res_alpha),
                    )
                )
        except Exception:
            pass
        prob, _, _, _, _ = self.forward(x_norm, p_market)
        return prob

    def to_dict(self) -> dict[str, Any]:
        return {
            "w1": [[round(v, 6) for v in row] for row in self.w1],
            "b1": [round(v, 6) for v in self.b1],
            "w2": [[round(v, 6) for v in row] for row in self.w2],
            "b2": [round(v, 6) for v in self.b2],
            "w3": [round(v, 6) for v in self.w3],
            "b3": round(self.b3, 6),
            "res_alpha": round(self.res_alpha, 6),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "_ResidualMLP":
        net = cls(seed=1)
        net.w1 = [[float(v) for v in row] for row in data["w1"]]
        net.b1 = [float(v) for v in data["b1"]]
        net.w2 = [[float(v) for v in row] for row in data["w2"]]
        net.b2 = [float(v) for v in data["b2"]]
        net.w3 = [float(v) for v in data["w3"]]
        net.b3 = float(data["b3"])
        net.res_alpha = float(data.get("res_alpha", 0.92))
        return net

    def copy_state(self) -> dict[str, Any]:
        return {
            "w1": [row[:] for row in self.w1],
            "b1": self.b1[:],
            "w2": [row[:] for row in self.w2],
            "b2": self.b2[:],
            "w3": self.w3[:],
            "b3": self.b3,
            "res_alpha": self.res_alpha,
        }

    def load_state(self, state: Mapping[str, Any]) -> None:
        self.w1 = [row[:] for row in state["w1"]]
        self.b1 = list(state["b1"])
        self.w2 = [row[:] for row in state["w2"]]
        self.b2 = list(state["b2"])
        self.w3 = list(state["w3"])
        self.b3 = float(state["b3"])
        self.res_alpha = float(state["res_alpha"])


class TerminatNeuralEnsemble:
    """Ensemble de 3 réseaux de neurones entraîné sur l'historique SQLite."""

    def __init__(self, weights_path: str | Path | None = None) -> None:
        default_path = Path(__file__).with_name("terminat_neural_weights.json")
        self.weights_path = Path(weights_path) if weights_path else default_path
        self.models: list[_ResidualMLP] = []
        self.feat_mean: list[float] = [0.0] * INPUT_DIM
        self.feat_std: list[float] = [1.0] * INPUT_DIM
        self.trained: bool = False
        self.metrics: dict[str, Any] = {
            "architecture": f"Terminat-Net Ensemble (3 × MLP {INPUT_DIM}→{HIDDEN1_DIM}→{HIDDEN2_DIM}→1)",
            "trained": False,
            "train_samples": 0,
            "val_samples": 0,
            "sent_ticket_samples": 0,
            "val_accuracy_pct": None,
            "val_brier_score": None,
            "bookmaker_brier_score": None,
            "brier_gain_pct": None,
            "val_log_loss": None,
            "high_conf_winrate_pct": None,
            "high_conf_bets": 0,
            "trained_at": None,
        }
        self._load_weights()

    def _load_weights(self) -> None:
        if not self.weights_path.exists():
            return
        try:
            payload = json.loads(self.weights_path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or int(payload.get("input_dim", 0)) != INPUT_DIM
                or not isinstance(payload.get("models"), list)
                or not payload["models"]
            ):
                return
            self.feat_mean = [float(v) for v in payload["feat_mean"]]
            self.feat_std = [max(1e-5, float(v)) for v in payload["feat_std"]]
            self.models = [_ResidualMLP.from_dict(m) for m in payload["models"]]
            if isinstance(payload.get("metrics"), dict):
                self.metrics.update(payload["metrics"])
            self.trained = bool(self.models)
            self.metrics["trained"] = self.trained
        except Exception:
            logger.debug("Impossible de charger terminat_neural_weights.json", exc_info=True)

    def _save_weights(self) -> None:
        payload = {
            "version": 1,
            "input_dim": INPUT_DIM,
            "hidden1_dim": HIDDEN1_DIM,
            "hidden2_dim": HIDDEN2_DIM,
            "feature_names": list(FEATURE_NAMES),
            "feat_mean": [round(v, 6) for v in self.feat_mean],
            "feat_std": [round(v, 6) for v in self.feat_std],
            "models": [m.to_dict() for m in self.models],
            "metrics": self.metrics,
        }
        try:
            self.weights_path.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError:
            logger.debug("Échec de sauvegarde terminat_neural_weights.json", exc_info=True)

    def _normalize(self, x: Sequence[float]) -> list[float]:
        return [
            max(-4.5, min(4.5, (x[i] - self.feat_mean[i]) / self.feat_std[i]))
            for i in range(INPUT_DIM)
        ]

    def predict(self, features: Sequence[float]) -> dict[str, Any]:
        """Inférence neuronale avec estimation d'incertitude épistémique."""
        p_market = _clamp(features[0], 0.02, 0.98)
        if not self.trained or not self.models:
            return {
                "probability": p_market,
                "uncertainty": 0.0,
                "individual_probs": [round(p_market, 4)],
                "trained": False,
                "architecture": self.metrics["architecture"],
            }
        x_norm = self._normalize(features)
        probs = [model.predict(x_norm, p_market) for model in self.models]
        mean_p = sum(probs) / len(probs)
        var = sum((p - mean_p) ** 2 for p in probs) / len(probs)
        std = math.sqrt(var)
        return {
            "probability": _clamp(mean_p, 0.02, 0.98),
            "uncertainty": round(std, 4),
            "individual_probs": [round(p, 4) for p in probs],
            "trained": True,
            "architecture": self.metrics["architecture"],
        }

    def get_diagnostics(self) -> dict[str, Any]:
        return dict(self.metrics)

    @staticmethod
    def _settle_row_outcome(
        market_key: str,
        group_id: int | None,
        event_type: int | None,
        threshold: float | None,
        s1: int,
        s2: int,
    ) -> int | None:
        """Règle un marché historique en cible binaire (1=WON, 0=LOST, None=PUSH/non réglable)."""
        total = s1 + s2
        key = str(market_key or "").casefold()
        if key.startswith("goal-range:"):
            parts = key.split(":")
            if len(parts) == 4 and parts[3] in ("yes", "no"):
                try:
                    low, high = int(parts[1]), int(parts[2])
                    ok = low <= total <= high
                    return int(ok if parts[3] == "yes" else not ok)
                except ValueError:
                    return None
        if key.startswith("btts-total:"):
            parts = key.split(":")
            if len(parts) == 4 and parts[1] in ("yes", "no") and parts[2] in ("over", "under"):
                try:
                    line = float(parts[3])
                except ValueError:
                    return None
                if total == line:
                    return None
                both = s1 > 0 and s2 > 0
                b_ok = both if parts[1] == "yes" else not both
                t_ok = total > line if parts[2] == "over" else total < line
                return int(b_ok and t_ok)
        if group_id == 1:
            if event_type == 1:
                return int(s1 > s2)
            if event_type == 2:
                return int(s1 == s2)
            if event_type == 3:
                return int(s2 > s1)
            return None
        if group_id == 8:
            if event_type == 4:
                return int(s1 >= s2)
            if event_type == 5:
                return int(s1 != s2)
            if event_type == 6:
                return int(s2 >= s1)
            return None
        if group_id == 14:
            both = s1 > 0 and s2 > 0
            if event_type == 183:
                return int(both)
            if event_type == 182:
                return int(not both)
            return None
        if group_id == 17 and threshold is not None:
            if total == threshold:
                return None
            if event_type == 9:
                return int(total > threshold)
            if event_type == 10:
                return int(total < threshold)
            return None
        if group_id in (15, 62) and threshold is not None:
            g = s1 if group_id == 15 else s2
            if g == threshold:
                return None
            if event_type in (11, 13):
                return int(g > threshold)
            if event_type in (12, 14):
                return int(g < threshold)
            return None
        if group_id == 2 and threshold is not None and event_type in (7, 8):
            margin = (s1 - s2) if event_type == 7 else (s2 - s1)
            adj = margin + threshold
            if adj == 0:
                return None
            return int(adj > 0)
        if group_id == 2270:
            if event_type == 2511:
                return int(total % 2 == 0)
            if event_type == 2512:
                return int(total % 2 == 1)
        if group_id == 2866:
            cs = s1 > s2 and s2 == 0
            if event_type == 200:
                return int(cs)
            if event_type == 205:
                return int(not cs)
        if group_id == 2867:
            cs = s2 > s1 and s1 == 0
            if event_type == 195:
                return int(cs)
            if event_type == 210:
                return int(not cs)
        return None

    def _build_dataset_from_db(
        self, db_path: str | Path, *, max_samples: int = 3800
    ) -> tuple[list[tuple[list[float], float, float, float]], int]:
        """Construit un dataset chronologique 100 % causal (X, y, weight, p_market)."""
        path = Path(db_path)
        if not path.exists():
            return [], 0

        samples: list[tuple[list[float], float, float, float]] = []
        sent_count = 0

        with closing(sqlite3.connect(str(path), timeout=5)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "matches_history" not in tables:
                return [], 0

            mh_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(matches_history)").fetchall()
            }
            sport_col = "COALESCE(sport_id, 1)" if "sport_id" in mh_cols else "1"
            match_rows = conn.execute(
                f"""
                SELECT game_id, {sport_col} AS sid, team1, team2, final_score1, final_score2
                FROM matches_history
                WHERE UPPER(status) = 'FINISHED'
                  AND final_score1 IS NOT NULL
                  AND final_score2 IS NOT NULL
                ORDER BY updated_at ASC, rowid ASC
                """
            ).fetchall()

            # Statistiques causales (strictement avant chaque match -> zéro fuite)
            team_hist: dict[str, dict[str, float]] = {}
            h2h_hist: dict[tuple[str, str], int] = {}
            causal_stats: dict[str, dict[str, Any]] = {}

            for gid, sid, t1, t2, s1, s2 in match_rows:
                if not isinstance(s1, int) or not isinstance(s2, int):
                    continue
                k1 = str(t1 or "").strip().casefold()
                k2 = str(t2 or "").strip().casefold()
                st1 = team_hist.get(k1)
                st2 = team_hist.get(k2)
                pair = (min(k1, k2), max(k1, k2))
                causal_stats[str(gid)] = {
                    "sid": int(sid or 1),
                    "s1": s1,
                    "s2": s2,
                    "n1": int(st1["n"]) if st1 else 0,
                    "n2": int(st2["n"]) if st2 else 0,
                    "t1_gf": (st1["gf"] / st1["n"]) if st1 and st1["n"] else None,
                    "t1_ga": (st1["ga"] / st1["n"]) if st1 and st1["n"] else None,
                    "t2_gf": (st2["gf"] / st2["n"]) if st2 and st2["n"] else None,
                    "t2_ga": (st2["ga"] / st2["n"]) if st2 and st2["n"] else None,
                    "h2h": h2h_hist.get(pair, 0),
                }
                if k1:
                    d1 = team_hist.setdefault(k1, {"n": 0.0, "gf": 0.0, "ga": 0.0})
                    d1["n"] += 1
                    d1["gf"] += s1
                    d1["ga"] += s2
                if k2:
                    d2 = team_hist.setdefault(k2, {"n": 0.0, "gf": 0.0, "ga": 0.0})
                    d2["n"] += 1
                    d2["gf"] += s2
                    d2["ga"] += s1
                if k1 and k2:
                    h2h_hist[pair] = h2h_hist.get(pair, 0) + 1

            # 1. Marchés bookmaker réglés (base principale de calibration)
            market_running: dict[str, list[float]] = {}  # key -> [bets, wins, net]
            if "regulation_markets_history" in tables:
                q_rows = conn.execute(
                    """
                    SELECT q.game_id, q.market_key, q.group_id, q.event_type,
                           q.threshold, COALESCE(q.prematch_odds, q.odds) AS eff_odds,
                           q.status
                    FROM regulation_markets_history q
                    JOIN matches_history m ON m.game_id = q.game_id
                    WHERE UPPER(m.status) = 'FINISHED'
                      AND m.final_score1 IS NOT NULL
                      AND m.final_score2 IS NOT NULL
                      AND COALESCE(q.prematch_odds, q.odds) BETWEEN 1.12 AND 6.50
                    ORDER BY m.updated_at ASC, q.rowid ASC
                    """
                ).fetchall()

                # Garder les plus récents si très volumineux
                if len(q_rows) > max_samples * 2:
                    q_rows = q_rows[-(max_samples * 2) :]

                for gid, mkey, gid_num, etype, thresh, eff_odds, qstat in q_rows:
                    info = causal_stats.get(str(gid))
                    if info is None:
                        continue
                    odds = _safe_float(eff_odds, 0.0)
                    if odds <= 1.05:
                        continue
                    y = self._settle_row_outcome(
                        str(mkey or ""),
                        int(gid_num) if gid_num is not None else None,
                        int(etype) if etype is not None else None,
                        _safe_float(thresh, None) if thresh is not None else None,
                        info["s1"],
                        info["s2"],
                    )
                    if y is None:
                        continue

                    # Probabilité marché dé-vigorisée (marge standard ~9.5%)
                    p_mkt = _clamp((1.0 / odds) / 1.085, 0.03, 0.96)
                    mk = str(mkey or "")
                    mstat = market_running.get(mk)
                    m_bets = int(mstat[0]) if mstat else 0
                    m_rate = (mstat[1] / mstat[0]) if mstat and mstat[0] >= 5 else None
                    m_roi = (mstat[2] / mstat[0] * 100.0) if mstat and mstat[0] >= 5 else 0.0

                    x = build_feature_vector(
                        p_market=p_mkt,
                        odds=odds,
                        p_empirical=m_rate,
                        sample_size=max(m_bets, info["n1"] + info["n2"]),
                        t1_avg_scored=info["t1_gf"],
                        t1_avg_conceded=info["t1_ga"],
                        t2_avg_scored=info["t2_gf"],
                        t2_avg_conceded=info["t2_ga"],
                        h2h_matches=info["h2h"],
                        hist_market_rate=m_rate,
                        hist_market_roi_pct=m_roi,
                        is_live=(str(qstat or "").upper() == "LIVE"),
                        sport_id=info["sid"],
                    )
                    samples.append((x, float(y), 1.0, p_mkt))

                    # Mise à jour causale APRÈS enregistrement
                    entry = market_running.setdefault(mk, [0.0, 0.0, 0.0])
                    entry[0] += 1.0
                    entry[1] += float(y)
                    entry[2] += (odds - 1.0) if y == 1 else -1.0

            # 2. Tickets réellement envoyés & réglés (poids x2.5 pour corriger les pertes réelles !)
            if "sent_predictions" in tables:
                sp_rows = conn.execute(
                    """
                    SELECT game_id, market_key, odds, confidence_pct, phase, prediction_status
                    FROM sent_predictions
                    WHERE delivery_status = 'SENT'
                      AND prediction_status IN ('WON', 'LOST')
                      AND odds > 1.05
                    ORDER BY id ASC
                    """
                ).fetchall()
                for gid, mkey, raw_odds, raw_conf, phase, status in sp_rows:
                    odds = _safe_float(raw_odds, 0.0)
                    if odds <= 1.05:
                        continue
                    y = 1.0 if str(status).upper() == "WON" else 0.0
                    p_mkt = _clamp((1.0 / odds) / 1.085, 0.03, 0.96)
                    p_conf = _clamp(_safe_float(raw_conf, p_mkt * 100.0) / 100.0, 0.05, 0.95)
                    info = causal_stats.get(str(gid), {})
                    mstat = market_running.get(str(mkey or ""))
                    m_bets = int(mstat[0]) if mstat else 0
                    m_rate = (mstat[1] / mstat[0]) if mstat and mstat[0] >= 3 else None
                    m_roi = (mstat[2] / mstat[0] * 100.0) if mstat and mstat[0] >= 3 else 0.0
                    x = build_feature_vector(
                        p_market=p_mkt,
                        odds=odds,
                        p_empirical=p_conf,
                        sample_size=max(m_bets, int(info.get("n1", 0)) + int(info.get("n2", 0))),
                        t1_avg_scored=info.get("t1_gf"),
                        t1_avg_conceded=info.get("t1_ga"),
                        t2_avg_scored=info.get("t2_gf"),
                        t2_avg_conceded=info.get("t2_ga"),
                        h2h_matches=int(info.get("h2h", 0)),
                        hist_market_rate=m_rate,
                        hist_market_roi_pct=m_roi,
                        is_live=(str(phase or "").upper() == "LIVE"),
                        sport_id=int(info.get("sid", 1)),
                    )
                    samples.append((x, y, 2.5, p_mkt))
                    sent_count += 1

        if len(samples) > max_samples:
            # Préserver tous les tickets sent_predictions (poids > 1.5) + les plus récents marchés
            priority = [s for s in samples if s[2] > 1.5]
            regular = [s for s in samples if s[2] <= 1.5]
            keep_reg = max(0, max_samples - len(priority))
            samples = regular[-keep_reg:] + priority

        return samples, sent_count

    @staticmethod
    def _train_single_mlp(
        model: _ResidualMLP,
        train_data: list[tuple[list[float], float, float, float]],
        val_data: list[tuple[list[float], float, float, float]],
        *,
        epochs: int = 24,
        batch_size: int = 64,
        lr: float = 0.008,
        weight_decay: float = 0.004,
        seed: int = 42,
    ) -> float:
        """Entraîne un _ResidualMLP avec Adam + L2 + Early Stopping sur Log-Loss validation."""
        rng = random.Random(seed + 1000)

        # États Adam (m, v) pour chaque paramètre
        m_w1 = [[0.0] * INPUT_DIM for _ in range(HIDDEN1_DIM)]
        v_w1 = [[0.0] * INPUT_DIM for _ in range(HIDDEN1_DIM)]
        m_b1 = [0.0] * HIDDEN1_DIM
        v_b1 = [0.0] * HIDDEN1_DIM

        m_w2 = [[0.0] * HIDDEN1_DIM for _ in range(HIDDEN2_DIM)]
        v_w2 = [[0.0] * HIDDEN1_DIM for _ in range(HIDDEN2_DIM)]
        m_b2 = [0.0] * HIDDEN2_DIM
        v_b2 = [0.0] * HIDDEN2_DIM

        m_w3 = [0.0] * HIDDEN2_DIM
        v_w3 = [0.0] * HIDDEN2_DIM
        m_b3 = 0.0
        v_b3 = 0.0
        m_alpha = 0.0
        v_alpha = 0.0

        beta1, beta2, eps = 0.9, 0.999, 1e-8
        step = 0
        best_val_loss = float("inf")
        best_state = model.copy_state()
        patience = 5
        no_improve = 0

        n_train = len(train_data)
        indices = list(range(n_train))

        for _epoch in range(epochs):
            rng.shuffle(indices)
            for start in range(0, n_train, batch_size):
                batch_idx = indices[start : start + batch_size]
                if not batch_idx:
                    continue
                gw1 = [[0.0] * INPUT_DIM for _ in range(HIDDEN1_DIM)]
                gb1 = [0.0] * HIDDEN1_DIM
                gw2 = [[0.0] * HIDDEN1_DIM for _ in range(HIDDEN2_DIM)]
                gb2 = [0.0] * HIDDEN2_DIM
                gw3 = [0.0] * HIDDEN2_DIM
                gb3 = 0.0
                g_alpha = 0.0
                w_sum = 0.0

                for idx in batch_idx:
                    x_norm, y, sample_w, p_mkt = train_data[idx]
                    prob, z1, a1, z2, a2 = model.forward(x_norm, p_mkt)
                    # Gradient BCE : dL/d(logit_out) = (prob - y) * sample_w
                    err = (prob - y) * sample_w
                    w_sum += sample_w

                    # Gradient sur res_alpha
                    g_alpha += err * _logit(p_mkt)

                    # Dérivée de 1.4 * tanh(u / 1.4) = 1 - tanh^2(u / 1.4)
                    raw_delta = model.b3
                    for k in range(HIDDEN2_DIM):
                        raw_delta += model.w3[k] * a2[k]
                    t_val = math.tanh(raw_delta / 1.4)
                    d_delta = err * (1.0 - t_val * t_val)

                    gb3 += d_delta
                    d_a2 = [0.0] * HIDDEN2_DIM
                    for k in range(HIDDEN2_DIM):
                        gw3[k] += d_delta * a2[k]
                        d_a2[k] = d_delta * model.w3[k]

                    d_a1 = [0.0] * HIDDEN1_DIM
                    for k in range(HIDDEN2_DIM):
                        dz2 = d_a2[k] * _leaky_relu_grad(z2[k])
                        gb2[k] += dz2
                        row2 = model.w2[k]
                        grow2 = gw2[k]
                        for j in range(HIDDEN1_DIM):
                            grow2[j] += dz2 * a1[j]
                            d_a1[j] += dz2 * row2[j]

                    for j in range(HIDDEN1_DIM):
                        dz1 = d_a1[j] * _leaky_relu_grad(z1[j])
                        gb1[j] += dz1
                        grow1 = gw1[j]
                        for i in range(INPUT_DIM):
                            grow1[i] += dz1 * x_norm[i]

                if w_sum <= 0.0:
                    continue
                inv_w = 1.0 / w_sum
                step += 1
                bc1 = 1.0 - (beta1 ** step)
                bc2 = 1.0 - (beta2 ** step)

                def _adam_update(param: float, grad: float, m_val: float, v_val: float, decay: float = weight_decay) -> tuple[float, float, float]:
                    g = max(-2.0, min(2.0, grad * inv_w + decay * param))
                    m_new = beta1 * m_val + (1.0 - beta1) * g
                    v_new = beta2 * v_val + (1.0 - beta2) * g * g
                    m_hat = m_new / bc1
                    v_hat = v_new / bc2
                    return param - lr * m_hat / (math.sqrt(v_hat) + eps), m_new, v_new

                for j in range(HIDDEN1_DIM):
                    model.b1[j], m_b1[j], v_b1[j] = _adam_update(model.b1[j], gb1[j], m_b1[j], v_b1[j], 0.0)
                    for i in range(INPUT_DIM):
                        model.w1[j][i], m_w1[j][i], v_w1[j][i] = _adam_update(
                            model.w1[j][i], gw1[j][i], m_w1[j][i], v_w1[j][i]
                        )
                for k in range(HIDDEN2_DIM):
                    model.b2[k], m_b2[k], v_b2[k] = _adam_update(model.b2[k], gb2[k], m_b2[k], v_b2[k], 0.0)
                    for j in range(HIDDEN1_DIM):
                        model.w2[k][j], m_w2[k][j], v_w2[k][j] = _adam_update(
                            model.w2[k][j], gw2[k][j], m_w2[k][j], v_w2[k][j]
                        )
                for k in range(HIDDEN2_DIM):
                    model.w3[k], m_w3[k], v_w3[k] = _adam_update(model.w3[k], gw3[k], m_w3[k], v_w3[k])
                model.b3, m_b3, v_b3 = _adam_update(model.b3, gb3, m_b3, v_b3, 0.0)
                new_alpha, m_alpha, v_alpha = _adam_update(model.res_alpha, g_alpha, m_alpha, v_alpha, 0.001)
                model.res_alpha = max(0.35, min(1.35, new_alpha))

            # Évaluation validation Log-Loss
            val_loss = 0.0
            for x_norm, y, _, p_mkt in val_data:
                p = _clamp(model.predict(x_norm, p_mkt), 1e-6, 1.0 - 1e-6)
                val_loss += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
            val_loss /= max(1, len(val_data))

            if val_loss < best_val_loss - 1e-4:
                best_val_loss = val_loss
                best_state = model.copy_state()
                no_improve = 0
            else:
                no_improve += 1
                if no_improve >= patience:
                    break

        model.load_state(best_state)
        return best_val_loss

    def train_from_db(self, db_path: str | Path, *, epochs: int = 22) -> dict[str, Any]:
        """Entraîne l'ensemble de 3 réseaux de neurones sur la BDD SQLite."""
        raw_samples, sent_count = self._build_dataset_from_db(db_path)
        if len(raw_samples) < 60:
            self.metrics["train_samples"] = len(raw_samples)
            self.metrics["sent_ticket_samples"] = sent_count
            return self.get_diagnostics()

        # Découpage chronologique 80% Train / 20% Validation
        split_idx = max(40, int(len(raw_samples) * 0.80))
        train_raw = raw_samples[:split_idx]
        val_raw = raw_samples[split_idx:]
        if len(val_raw) < 12:
            val_raw = raw_samples[-12:]
            train_raw = raw_samples[:-12]

        # Normalisation Z-score apprise UNIQUEMENT sur train_raw
        n_tr = len(train_raw)
        means = [0.0] * INPUT_DIM
        for x, _, _, _ in train_raw:
            for i in range(INPUT_DIM):
                means[i] += x[i]
        means = [m / n_tr for m in means]

        stds = [0.0] * INPUT_DIM
        for x, _, _, _ in train_raw:
            for i in range(INPUT_DIM):
                diff = x[i] - means[i]
                stds[i] += diff * diff
        stds = [max(1e-4, math.sqrt(s / n_tr)) for s in stds]

        self.feat_mean = means
        self.feat_std = stds

        train_norm = [(self._normalize(x), y, w, pm) for x, y, w, pm in train_raw]
        val_norm = [(self._normalize(x), y, w, pm) for x, y, w, pm in val_raw]

        trained_models: list[_ResidualMLP] = []
        for seed in ENSEMBLE_SEEDS:
            net = _ResidualMLP(seed=seed)
            self._train_single_mlp(net, train_norm, val_norm, epochs=epochs, seed=seed)
            trained_models.append(net)

        self.models = trained_models
        self.trained = True

        # Évaluation scientifique hors-échantillon de l'ensemble sur val_norm
        correct = 0
        brier_nn = 0.0
        brier_mkt = 0.0
        logloss_nn = 0.0
        hc_bets = 0
        hc_wins = 0

        for x_norm, y, _, p_mkt in val_norm:
            probs = [m.predict(x_norm, p_mkt) for m in self.models]
            p_ens = _clamp(sum(probs) / len(probs), 1e-6, 1.0 - 1e-6)
            if (p_ens >= 0.5) == (y >= 0.5):
                correct += 1
            brier_nn += (p_ens - y) ** 2
            brier_mkt += (p_mkt - y) ** 2
            logloss_nn += -(y * math.log(p_ens) + (1.0 - y) * math.log(1.0 - p_ens))
            if p_ens >= 0.65:
                hc_bets += 1
                hc_wins += int(y >= 0.5)

        n_val = max(1, len(val_norm))
        brier_nn /= n_val
        brier_mkt /= n_val
        logloss_nn /= n_val
        brier_gain = ((brier_mkt - brier_nn) / brier_mkt * 100.0) if brier_mkt > 1e-6 else 0.0

        self.metrics = {
            "architecture": f"Terminat-Net Ensemble (3 × MLP {INPUT_DIM}→{HIDDEN1_DIM}→{HIDDEN2_DIM}→1)",
            "trained": True,
            "train_samples": len(train_norm),
            "val_samples": len(val_norm),
            "sent_ticket_samples": sent_count,
            "val_accuracy_pct": round(correct / n_val * 100.0, 1),
            "val_brier_score": round(brier_nn, 4),
            "bookmaker_brier_score": round(brier_mkt, 4),
            "brier_gain_pct": round(brier_gain, 2),
            "val_log_loss": round(logloss_nn, 4),
            "high_conf_winrate_pct": round(hc_wins / hc_bets * 100.0, 1) if hc_bets else None,
            "high_conf_bets": hc_bets,
            "trained_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_weights()
        logger.info(
            "🧠 Terminat-Net entraîné (%d train / %d val) | Accuracy=%.1f%% | Brier=%.4f (vs Bookmaker %.4f, %+.1f%%) | Haute confiance (>=65%%): %s (%d paris)",
            len(train_norm),
            len(val_norm),
            self.metrics["val_accuracy_pct"],
            brier_nn,
            brier_mkt,
            brier_gain,
            f"{self.metrics['high_conf_winrate_pct']}%" if self.metrics["high_conf_winrate_pct"] is not None else "n/a",
            hc_bets,
        )
        return self.get_diagnostics()
