"""Dashboard queries and data shaping, separate from HTTP routes and templates."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from domain_models import SUPPORTED_MATCH_TOTAL_LINES
from team_logo_registry import get_locked_team_logos

DB_PATH = Path(__file__).with_name("penalty_history.db")


def get_db_connection(db_path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _apply_locked_team_logos(
    conn: sqlite3.Connection, predictions: list[dict[str, Any]]
) -> None:
    team_names = {
        str(prediction[team_field]).strip()
        for prediction in predictions
        for team_field in ("team1", "team2")
        if prediction.get(team_field)
    }
    locked_logos = get_locked_team_logos(conn, team_names)
    for prediction in predictions:
        for team_field, logo_field in (
            ("team1", "team1_logo_id"),
            ("team2", "team2_logo_id"),
        ):
            team_name = str(prediction.get(team_field) or "").strip()
            if team_name in locked_logos:
                prediction[logo_field] = locked_logos[team_name]


def calculate_metrics(db_path: Path | None = None) -> dict[str, Any]:
    with closing(get_db_connection(db_path)) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN prediction_status = 'WON' THEN 1 ELSE 0 END) AS won,
                SUM(CASE WHEN prediction_status = 'LOST' THEN 1 ELSE 0 END) AS lost,
                SUM(CASE WHEN prediction_status = 'PENDING' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN prediction_status = 'WON' THEN (odds - 1.0)
                    WHEN prediction_status = 'LOST' THEN -1.0 ELSE 0 END) AS net_profit,
                AVG(CASE WHEN odds IS NOT NULL THEN odds ELSE NULL END) AS avg_odds
            FROM sent_predictions
            WHERE delivery_status = 'SENT'
              AND COALESCE(market_key, '') NOT LIKE 'total:11273:%'
              AND COALESCE(market_key, '') NOT LIKE 'total:11274:%'
            """
        )
        row = cursor.fetchone()
        total = row["total"] or 0
        won = row["won"] or 0
        lost = row["lost"] or 0
        pending = row["pending"] or 0
        net_profit = round(row["net_profit"] or 0.0, 2)
        avg_odds = round(row["avg_odds"] or 0.0, 2)
        decided = won + lost
        return {
            "total": total,
            "won": won,
            "lost": lost,
            "pending": pending,
            "winrate": round(won / decided * 100, 1) if decided else 0.0,
            "roi": round(net_profit / decided * 100, 1) if decided else 0.0,
            "net_profit": net_profit,
            "avg_odds": avg_odds,
        }


def get_latest_prediction(db_path: Path | None = None) -> dict[str, Any] | None:
    with closing(get_db_connection(db_path)) as conn:
        row = conn.execute(
            """
            SELECT
                sp.id, sp.game_id, sp.phase, sp.market_label, sp.odds, sp.confidence_pct,
                sp.prediction_status, sp.final_score1, sp.final_score2, sp.sent_at,
                mh.match_number, mh.team1, mh.team2, mh.team1_logo_id,
                mh.team2_logo_id, mh.status AS match_status,
                mh.final_score1 AS m_score1, mh.final_score2 AS m_score2
            FROM sent_predictions sp
            JOIN matches_history mh ON sp.game_id = mh.game_id
            WHERE sp.delivery_status = 'SENT'
              AND sp.prediction_status = 'PENDING'
              AND mh.status IN ('LIVE', 'PRE-MATCH')
              AND mh.updated_at >= datetime('now', '-90 seconds')
              AND COALESCE(sp.market_key, '') NOT LIKE 'total:11273:%'
              AND COALESCE(sp.market_key, '') NOT LIKE 'total:11274:%'
            ORDER BY sp.id DESC LIMIT 1
            """
        ).fetchone()
        if not row:
            return None

        prediction = dict(row)
        _apply_locked_team_logos(conn, [prediction])
        prediction["confidence_pct"] = round(prediction["confidence_pct"] or 0, 1)
        prediction["odds"] = round(prediction["odds"] or 0, 3)
        return prediction


def get_predictions_history(
    limit: int = 100, db_path: Path | None = None
) -> list[dict[str, Any]]:
    with closing(get_db_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                sp.id, sp.game_id, sp.phase, sp.market_label, sp.odds, sp.confidence_pct,
                sp.prediction_status, sp.final_score1, sp.final_score2, sp.sent_at,
                mh.match_number, mh.team1, mh.team2, mh.team1_logo_id,
                mh.team2_logo_id, mh.status AS match_status,
                mh.final_score1 AS m_score1, mh.final_score2 AS m_score2
            FROM sent_predictions sp
            LEFT JOIN matches_history mh ON sp.game_id = mh.game_id
            WHERE sp.delivery_status = 'SENT'
              AND COALESCE(sp.market_key, '') NOT LIKE 'total:11273:%'
              AND COALESCE(sp.market_key, '') NOT LIKE 'total:11274:%'
            ORDER BY sp.id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        predictions = [dict(row) for row in rows]
        _apply_locked_team_logos(conn, predictions)
        for prediction in predictions:
            prediction["confidence_pct"] = round(
                prediction["confidence_pct"] or 0, 1
            )
            prediction["odds"] = round(prediction["odds"] or 0, 3)
        return predictions


def get_live_feed(
    limit: int = 30, db_path: Path | None = None
) -> dict[str, Any]:
    limit = min(max(int(limit), 1), 100)
    with closing(get_db_connection(db_path)) as conn:
        latest = conn.execute(
            """
            SELECT MAX(updated_at) AS updated_at,
                   MAX(updated_at) >= datetime('now', '-90 seconds') AS connected
            FROM matches_history
            WHERE status IN ('LIVE', 'PRE-MATCH')
            """
        ).fetchone()
        rows = conn.execute(
            """
            SELECT
                game_id, match_number, team1, team2, team1_logo_id,
                team2_logo_id, status, current_score1, current_score2,
                updated_at
            FROM matches_history
            WHERE status IN ('LIVE', 'PRE-MATCH')
              AND updated_at >= datetime('now', '-90 seconds')
            ORDER BY CASE status WHEN 'LIVE' THEN 0 ELSE 1 END, updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        matches = [dict(row) for row in rows]
        if matches:
            match_ids = [match["game_id"] for match in matches]
            placeholders = ",".join("?" for _ in match_ids)
            total_line_placeholders = ",".join(
                "?" for _ in SUPPORTED_MATCH_TOTAL_LINES
            )
            market_rows = conn.execute(
                f"""
                SELECT game_id, market_key, group_label, label, outcome_label,
                       group_id, event_type, threshold, odds
                FROM regulation_markets_history
                WHERE game_id IN ({placeholders})
                  AND status IN ('LIVE', 'PRE-MATCH')
                  AND updated_at >= datetime('now', '-90 seconds')
                  AND (
                      group_id != 17
                      OR threshold IN ({total_line_placeholders})
                  )
                  AND COALESCE(market_key, '') NOT LIKE 'total:11273:%'
                  AND COALESCE(market_key, '') NOT LIKE 'total:11274:%'
                ORDER BY game_id, group_id, threshold, event_type
                """,
                (*match_ids, *sorted(SUPPORTED_MATCH_TOTAL_LINES)),
            ).fetchall()
            match_by_id = {match["game_id"]: match for match in matches}
            for row in market_rows:
                match = match_by_id[row["game_id"]]
                group_label = row["group_label"]
                label = row["label"]
                if row["group_id"] in (15, 62) and row["threshold"] is not None:
                    team = (
                        match["team1"] or "Équipe 1"
                        if row["group_id"] == 15
                        else match["team2"] or "Équipe 2"
                    )
                    side = "Plus de" if row["event_type"] in (11, 13) else "Moins de"
                    group_label = "Total équipe"
                    label = f"{side} {row['threshold']:g} buts — {team}"
                match.setdefault("markets", []).append(
                    {
                        "key": row["market_key"],
                        "group": group_label,
                        "label": label,
                        "outcome": row["outcome_label"],
                        "threshold": row["threshold"],
                        "odds": round(row["odds"], 3),
                    }
                )
            _apply_locked_team_logos(conn, matches)

        return {
            "connected": bool(latest["connected"]),
            "updated_at": latest["updated_at"],
            "matches": matches,
        }
