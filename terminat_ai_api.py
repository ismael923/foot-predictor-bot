"""API spéciale dédiée à l'application autonome Terminat-AI v1.

Fournit :
- Gestion persistante des conversations (`ai_conversations`, `ai_messages` dans SQLite)
- Chat conversationnel croisant mémoire interne + recherche Web temps réel
- Endpoint de prédiction directe d'un match (Poisson + forme H2H + dévigorisation)
- Pilotage et diagnostic de l'auto-apprentissage (`TerminatAI`)
"""

from __future__ import annotations

import json
import logging
import math
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from my_ai_brain import TerminatAI
from oryx_assistance_service import OryxAssistanceEngine
from oryx_compute_engine import evaluate_compute_query
from oryx_native_bridge import get_native_engine_status, monte_carlo_match
try:
    from oryx_cpp_bridge import get_cpp_engine_status
except ImportError:
    get_cpp_engine_status = None  # type: ignore[assignment], poisson_1x2_btts
from src.config import HISTORY_DB_PATH

logger = logging.getLogger(__name__)


def _poisson_pmf(lam: float, k: int) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


class TerminatAIAPIService:
    """Façade unifiée de l'API REST spéciale Terminat-AI v1."""

    API_VERSION = "2.0-pro"

    def __init__(
        self,
        db_path: str | Path | None = None,
        brain: TerminatAI | None = None,
    ) -> None:
        self.db_path = str(HISTORY_DB_PATH if db_path is None else db_path)
        self._brain = brain
        self._ensure_tables()

    def _get_brain(self) -> TerminatAI:
        if self._brain is None:
            return TerminatAI(db_path=self.db_path)
        return self._brain

    def _ensure_tables(self) -> None:
        try:
            with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_conversations (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'auto',
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        conversation_id TEXT NOT NULL,
                        role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                        content TEXT NOT NULL,
                        speech_text TEXT,
                        sources_json TEXT,
                        metadata_json TEXT,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (conversation_id) REFERENCES ai_conversations(id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_ai_messages_conv
                    ON ai_messages(conversation_id, id)
                    """
                )
        except sqlite3.Error as exc:
            logger.warning("Tables conversations Terminat-AI non initialisées : %s", exc)

    def get_status(self) -> dict[str, Any]:
        brain = self._get_brain()
        engine = OryxAssistanceEngine(db_path=self.db_path, brain=brain)
        return {
            "api": "ORYX Assistance API v1",
            "status": "online",
            "version": self.API_VERSION,
            "logo": "/assets/oryx_assistance_logo.svg",
            "app_url": "/oryx-assistance",
            "engine": engine.get_engine_info(),
            "native_engine": get_native_engine_status(),
            "cpp_engine": get_cpp_engine_status() if get_cpp_engine_status is not None else {},
            "endpoints": [
                "GET /api/v1/oryx-assistance/status",
                "GET /api/v1/oryx-assistance/conversations",
                "POST /api/v1/oryx-assistance/conversations",
                "GET /api/v1/oryx-assistance/conversations/{id}",
                "DELETE /api/v1/oryx-assistance/conversations/{id}",
                "POST /api/v1/oryx-assistance/chat",
                "POST /api/v1/oryx-assistance/compute",
                "POST /api/v1/oryx-assistance/predict",
                "POST /api/v1/oryx-assistance/train",
            ],
            "brain": brain.get_brain_diagnostics(),
        }

    def list_conversations(self, limit: int = 30) -> list[dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.mode, c.created_at, c.updated_at,
                       COUNT(m.id) AS message_count
                FROM ai_conversations c
                LEFT JOIN ai_messages m ON m.conversation_id = c.id
                GROUP BY c.id
                ORDER BY c.updated_at DESC, c.rowid DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [
            {
                "id": row[0],
                "title": row[1],
                "mode": row[2],
                "created_at": row[3],
                "updated_at": row[4],
                "message_count": int(row[5] or 0),
            }
            for row in rows
        ]

    def create_conversation(
        self, title: str = "Nouvelle discussion", mode: str = "general"
    ) -> dict[str, Any]:
        conv_id = secrets.token_hex(6)
        clean_title = " ".join(str(title or "Nouvelle discussion").split())[:80] or "Nouvelle discussion"
        clean_mode = (
            mode
            if mode in {"general", "auto", "compute", "code", "sport", "web", "bot", "brain"}
            else "general"
        )
        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
            conn.execute(
                """
                INSERT INTO ai_conversations (id, title, mode)
                VALUES (?, ?, ?)
                """,
                (conv_id, clean_title, clean_mode),
            )
            row = conn.execute(
                "SELECT id, title, mode, created_at, updated_at FROM ai_conversations WHERE id = ?",
                (conv_id,),
            ).fetchone()
        return {
            "id": row[0],
            "title": row[1],
            "mode": row[2],
            "created_at": row[3],
            "updated_at": row[4],
            "message_count": 0,
        }

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        clean_id = str(conv_id or "").strip()
        if not clean_id:
            return None
        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn:
            conv_row = conn.execute(
                "SELECT id, title, mode, created_at, updated_at FROM ai_conversations WHERE id = ?",
                (clean_id,),
            ).fetchone()
            if conv_row is None:
                return None
            msg_rows = conn.execute(
                """
                SELECT id, role, content, speech_text, sources_json, metadata_json, created_at
                FROM ai_messages
                WHERE conversation_id = ?
                ORDER BY id ASC
                """,
                (clean_id,),
            ).fetchall()

        messages: list[dict[str, Any]] = []
        for row in msg_rows:
            try:
                sources = json.loads(row[4]) if row[4] else []
            except json.JSONDecodeError:
                sources = []
            try:
                metadata = json.loads(row[5]) if row[5] else {}
            except json.JSONDecodeError:
                metadata = {}
            messages.append(
                {
                    "id": row[0],
                    "role": row[1],
                    "content": row[2],
                    "speech_text": row[3] or "",
                    "sources": sources,
                    "metadata": metadata,
                    "created_at": row[6],
                }
            )
        return {
            "conversation": {
                "id": conv_row[0],
                "title": conv_row[1],
                "mode": conv_row[2],
                "created_at": conv_row[3],
                "updated_at": conv_row[4],
            },
            "messages": messages,
        }

    def delete_conversation(self, conv_id: str) -> bool:
        clean_id = str(conv_id or "").strip()
        if not clean_id:
            return False
        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
            conn.execute("DELETE FROM ai_messages WHERE conversation_id = ?", (clean_id,))
            cur = conn.execute("DELETE FROM ai_conversations WHERE id = ?", (clean_id,))
        return cur.rowcount > 0

    def chat(
        self,
        message: str,
        *,
        conversation_id: str | None = None,
        web_search: bool = True,
        mode: str = "general",
        allow_local_cyber: bool = False,
    ) -> dict[str, Any]:
        clean_msg = str(message or "").replace("\r\n", "\n").strip()[:6000]
        if not clean_msg:
            raise ValueError("Le message ne peut pas être vide.")
        clean_mode = (
            mode
            if mode in {"general", "auto", "compute", "code", "cyber", "sport", "web", "bot", "brain"}
            else "general"
        )

        conv_id = str(conversation_id or "").strip()
        existing = self.get_conversation(conv_id) if conv_id else None
        history_messages = (
            list(existing.get("messages") or [])[-6:]
            if isinstance(existing, dict)
            else []
        )
        title_flat = " ".join(clean_msg.split())
        if existing is None:
            auto_title = title_flat[:54] + ("…" if len(title_flat) > 54 else "")
            created = self.create_conversation(title=auto_title, mode=clean_mode)
            conv_id = created["id"]
            conv_title = created["title"]
        else:
            conv_title = existing["conversation"]["title"]
            if existing["conversation"]["title"] == "Nouvelle discussion" and not existing["messages"]:
                conv_title = title_flat[:54] + ("…" if len(title_flat) > 54 else "")
                with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
                    conn.execute(
                        "UPDATE ai_conversations SET title = ?, mode = ? WHERE id = ?",
                        (conv_title, clean_mode, conv_id),
                    )

        effective_web = bool(web_search) or clean_mode == "web"
        if clean_mode in {"compute", "code", "cyber", "bot", "brain"}:
            effective_web = False

        brain = self._get_brain()
        engine = OryxAssistanceEngine(db_path=self.db_path, brain=brain)
        result = engine.answer(
            clean_msg,
            use_web=effective_web,
            mode=clean_mode,
            history=history_messages,
            allow_local_cyber=allow_local_cyber,
        )

        answer_text = str(result.get("answer") or "")
        speech_text = str(result.get("speech_text") or answer_text)[:360]
        sources = list(result.get("sources") or [])
        metadata = {
            "mode": clean_mode,
            "intent": result.get("intent", "general_web"),
            "verification_level": result.get("verification_level", "ai_generated"),
            "suggestions": list(result.get("suggestions") or []),
            "engine_provider": result.get("engine_provider", "ORYX Assistance"),
            "used_web": bool(result.get("used_web")),
            "latency_ms": result.get("latency_ms"),
            "internal_matches": result.get("internal_matches", []),
        }

        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
            cur_u = conn.execute(
                """
                INSERT INTO ai_messages (conversation_id, role, content)
                VALUES (?, 'user', ?)
                """,
                (conv_id, clean_msg),
            )
            cur_a = conn.execute(
                """
                INSERT INTO ai_messages (
                    conversation_id, role, content, speech_text, sources_json, metadata_json
                )
                VALUES (?, 'assistant', ?, ?, ?, ?)
                """,
                (
                    conv_id,
                    answer_text,
                    speech_text,
                    json.dumps(sources, ensure_ascii=False),
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                UPDATE ai_conversations
                SET updated_at = CURRENT_TIMESTAMP, mode = ?
                WHERE id = ?
                """,
                (clean_mode, conv_id),
            )

        return {
            "conversation_id": conv_id,
            "title": conv_title,
            "mode": clean_mode,
            "user_message": {
                "id": cur_u.lastrowid,
                "role": "user",
                "content": clean_msg,
            },
            "assistant_message": {
                "id": cur_a.lastrowid,
                "role": "assistant",
                "content": answer_text,
                "speech_text": speech_text,
                "sources": sources,
                "metadata": metadata,
            },
            "brain_summary": result.get("brain_summary", {}),
        }

    def predict_match(
        self,
        team1: str,
        team2: str,
        *,
        odds_home: float | None = None,
        odds_draw: float | None = None,
        odds_away: float | None = None,
        sport: str = "football",
    ) -> dict[str, Any]:
        """Prédiction directe Terminat-AI (Poisson + forme historique + cotes dévigorisées)."""
        t1_name = " ".join(str(team1 or "").split())[:80]
        t2_name = " ".join(str(team2 or "").split())[:80]
        if not t1_name or not t2_name:
            raise ValueError("Les deux noms d'équipes sont obligatoires.")

        brain = self._get_brain()
        matchup = brain.analyze_matchup(t1_name, t2_name)
        overall = brain.memory.get("overall", {})
        base_home = float(overall.get("average_score_team1") or 1.48)
        base_away = float(overall.get("average_score_team2") or 1.24)

        p1 = matchup.get("team1", {})
        p2 = matchup.get("team2", {})
        t1_scored = p1.get("average_goals_scored")
        t1_conc = p1.get("average_goals_conceded")
        t2_scored = p2.get("average_goals_scored")
        t2_conc = p2.get("average_goals_conceded")

        lam1 = (
            (0.6 * float(t1_scored) + 0.4 * float(t2_conc))
            if (t1_scored is not None and t2_conc is not None)
            else (float(t1_scored) if t1_scored is not None else base_home)
        )
        lam2 = (
            (0.6 * float(t2_scored) + 0.4 * float(t1_conc))
            if (t2_scored is not None and t1_conc is not None)
            else (float(t2_scored) if t2_scored is not None else base_away)
        )
        lam1 = min(max(lam1, 0.25), 4.2)
        lam2 = min(max(lam2, 0.25), 4.2)

        poisson_probs = poisson_1x2_btts(lam1, lam2)
        p_home = poisson_probs["p_home"]
        p_draw = poisson_probs["p_draw"]
        p_away = poisson_probs["p_away"]
        p_over25 = poisson_probs["p_over25"]
        p_btts_yes = poisson_probs["p_btts"]
        p_under25 = max(0.0, min(1.0, 1.0 - p_over25))
        p_btts_no = max(0.0, min(1.0, 1.0 - p_btts_yes))
        mc_sim = monte_carlo_match(lam1, lam2, iterations=5000)

        valid_odds = all(
            isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 1.01
            for x in (odds_home, odds_draw, odds_away)
        )
        if valid_odds:
            inv_sum = (1.0 / float(odds_home)) + (1.0 / float(odds_draw)) + (1.0 / float(odds_away))
            fair_h = (1.0 / float(odds_home)) / inv_sum
            fair_d = (1.0 / float(odds_draw)) / inv_sum
            fair_a = (1.0 / float(odds_away)) / inv_sum
            p_home = 0.55 * fair_h + 0.45 * p_home
            p_draw = 0.55 * fair_d + 0.45 * p_draw
            p_away = 0.55 * fair_a + 0.45 * p_away

        options = [
            {
                "market": f"1X2 : Victoire {t1_name}",
                "probability_pct": round(p_home * 100.0, 1),
                "odds": float(odds_home) if valid_odds else None,
                "expected_value": round(p_home * float(odds_home), 3) if valid_odds else None,
            },
            {
                "market": "1X2 : Match nul",
                "probability_pct": round(p_draw * 100.0, 1),
                "odds": float(odds_draw) if valid_odds else None,
                "expected_value": round(p_draw * float(odds_draw), 3) if valid_odds else None,
            },
            {
                "market": f"1X2 : Victoire {t2_name}",
                "probability_pct": round(p_away * 100.0, 1),
                "odds": float(odds_away) if valid_odds else None,
                "expected_value": round(p_away * float(odds_away), 3) if valid_odds else None,
            },
            {
                "market": f"Double chance : {t1_name} ou Nul (1X)",
                "probability_pct": round((p_home + p_draw) * 100.0, 1),
                "odds": None,
                "expected_value": None,
            },
            {
                "market": f"Double chance : Nul ou {t2_name} (X2)",
                "probability_pct": round((p_away + p_draw) * 100.0, 1),
                "odds": None,
                "expected_value": None,
            },
            {
                "market": "Total : Plus de 2.5 buts",
                "probability_pct": round(p_over25 * 100.0, 1),
                "odds": None,
                "expected_value": None,
            },
            {
                "market": "Total : Moins de 2.5 buts",
                "probability_pct": round(p_under25 * 100.0, 1),
                "odds": None,
                "expected_value": None,
            },
            {
                "market": "Les deux équipes marquent : Oui",
                "probability_pct": round(p_btts_yes * 100.0, 1),
                "odds": None,
                "expected_value": None,
            },
        ]
        options.sort(
            key=lambda item: (
                item["expected_value"] if item["expected_value"] is not None else 1.0,
                item["probability_pct"],
            ),
            reverse=True,
        )
        best = options[0]
        h2h_count = int((matchup.get("h2h") or {}).get("matches_played", 0) or 0)
        summary = (
            f"Prédiction Terminat-AI Pro pour {t1_name} vs {t2_name} ({sport}) : "
            f"buts attendus (Poisson) {lam1:.2f} - {lam2:.2f}. "
            f"1X2 : {t1_name} {p_home*100:.1f}% · Nul {p_draw*100:.1f}% · {t2_name} {p_away*100:.1f}%. "
            f"Recommandation principale : {best['market']} ({best['probability_pct']}%)."
        )
        if best["expected_value"] is not None:
            summary += f" Value calculée : {best['expected_value']:.3f}."

        return {
            "match": f"{t1_name} vs {t2_name}",
            "sport": sport,
            "expected_goals": {"team1": round(lam1, 2), "team2": round(lam2, 2)},
            "probabilities_1x2": {
                "home_pct": round(p_home * 100.0, 1),
                "draw_pct": round(p_draw * 100.0, 1),
                "away_pct": round(p_away * 100.0, 1),
            },
            "totals_2_5": {
                "over_pct": round(p_over25 * 100.0, 1),
                "under_pct": round(p_under25 * 100.0, 1),
            },
            "btts": {
                "yes_pct": round(p_btts_yes * 100.0, 1),
                "no_pct": round(p_btts_no * 100.0, 1),
            },
            "historical_sample": {
                "team1_matches": int(p1.get("matches", 0) or 0),
                "team2_matches": int(p2.get("matches", 0) or 0),
                "h2h_matches": h2h_count,
            },
            "monte_carlo": {
                "top_score": mc_sim["top_score"],
                "top_score_prob_pct": round(mc_sim["top_score_prob"] * 100.0, 1),
                "iterations": mc_sim["iterations"],
                "latency_ms": mc_sim["latency_ms"],
                "backend": mc_sim["backend"],
            },
            "best_pick": best,
            "all_options": options[:5],
            "summary": summary,
            "speech_text": summary,
        }

    def compute(self, expression: str) -> dict[str, Any]:
        """Évalue une expression dans le langage de calcul ORYX Compute v2."""
        clean_expr = str(expression or "").replace("\r\n", "\n").strip()[:6000]
        if not clean_expr:
            raise ValueError("L'expression à calculer ne peut pas être vide.")
        result = evaluate_compute_query(clean_expr, force=True)
        return {
            "expression": clean_expr,
            "engine": "ORYX Compute v2",
            **(result or {}),
        }

    def trigger_training(self, force: bool = True) -> dict[str, Any]:
        brain = self._get_brain()
        trained = brain.maybe_train(force=force)
        return {"trained": trained, "diagnostics": brain.get_brain_diagnostics()}
