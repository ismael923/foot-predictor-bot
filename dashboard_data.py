"""Requêtes et préparation des données du dashboard Terminat-AI (multi-sports)."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

from domain_models import SUPPORTED_MATCH_TOTAL_LINES
from team_logo_registry import get_cached_team_logo_urls, get_locked_team_logos
from team_logo_service import build_team_logo_api_path, build_xbet_logo_url

try:
    from src.config import (
        HISTORY_DB_PATH as _CFG_HISTORY_DB_PATH,
        OLLAMA_BASE_URL as _CFG_OLLAMA_BASE_URL,
        OLLAMA_MODEL as _CFG_OLLAMA_MODEL,
        OLLAMA_SECOND_MODEL as _CFG_OLLAMA_SECOND_MODEL,
        TELEGRAM_BOT_TOKEN as _CFG_TELEGRAM_BOT_TOKEN,
        TELEGRAM_CHAT_ID as _CFG_TELEGRAM_CHAT_ID,
    )
except ImportError:
    _CFG_HISTORY_DB_PATH = str(Path(__file__).with_name("football_history.db"))
    _CFG_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
    _CFG_OLLAMA_MODEL = "qwen3:0.6b"
    _CFG_OLLAMA_SECOND_MODEL = "qwen3:1.7b"
    _CFG_TELEGRAM_BOT_TOKEN = ""
    _CFG_TELEGRAM_CHAT_ID = ""

DB_PATH = Path(_CFG_HISTORY_DB_PATH)
_API_HEALTH_CACHE: dict[str, Any] | None = None
_API_HEALTH_CACHE_AT: float = 0.0
API_HEALTH_CACHE_SECONDS = 60.0


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[1]) for row in rows}


def _sport_meta(
    game_id: Any,
    sport_id: Any = None,
    sport_name: Any = None,
) -> tuple[int, str, str]:
    """Retourne (sport_id_canonique, nom, icone) pour Football/Basket/Tennis."""
    gid = str(game_id or "")
    sname = str(sport_name or "").strip().casefold()
    try:
        sid = int(sport_id) if sport_id is not None and not isinstance(sport_id, bool) else None
    except (TypeError, ValueError):
        sid = None

    if sid in (3, 4) and "tennis" not in sname:
        if sid == 4 or "basket" in sname:
            return 4, "Basketball", "🏀"
        if sid == 3:
            return 4, "Basketball", "🏀"
    if sid == 5 or gid.startswith("espn_5_") or "tennis" in sname:
        return 5, "Tennis", "🎾"
    if gid.startswith("espn_4_") or "basket" in sname:
        return 4, "Basketball", "🏀"
    return 1, "Football", "⚽"


def _source_label(game_id: Any, raw_source: Any = None) -> str:
    if isinstance(raw_source, str) and raw_source.strip():
        return raw_source.strip().upper()
    gid = str(game_id or "")
    return "ESPN" if gid.startswith("espn_") else "1XBET"


def get_db_connection(db_path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _apply_locked_team_logos(
    conn: sqlite3.Connection, predictions: list[dict[str, Any]]
) -> None:
    if not predictions:
        return
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    team_names = {
        str(prediction[team_field]).strip()
        for prediction in predictions
        for team_field in ("team1", "team2")
        if prediction.get(team_field)
    }
    locked_logos = (
        get_locked_team_logos(conn, team_names)
        if "team_logo_registry" in tables
        else {}
    )
    cached_urls_by_sport: dict[str, dict[str, str]] = {}
    if "team_logo_url_cache" in tables and team_names:
        for sport_slug in ("football", "basketball", "tennis"):
            cached_urls_by_sport[sport_slug] = get_cached_team_logo_urls(
                conn, team_names, sport=sport_slug
            )

    for prediction in predictions:
        _, sport_name, _ = _sport_meta(
            prediction.get("game_id"),
            prediction.get("sport_id"),
            prediction.get("sport_name"),
        )
        sport_slug = sport_name.casefold()
        cached_urls = cached_urls_by_sport.get(sport_slug, {})
        for team_field, logo_field, url_field, api_field in (
            ("team1", "team1_logo_id", "team1_logo_url", "team1_logo_api"),
            ("team2", "team2_logo_id", "team2_logo_url", "team2_logo_api"),
        ):
            team_name = str(prediction.get(team_field) or "").strip()
            if team_name in locked_logos:
                prediction[logo_field] = locked_logos[team_name]
            if not prediction.get(url_field):
                if team_name in cached_urls:
                    prediction[url_field] = cached_urls[team_name]
                elif prediction.get(logo_field):
                    prediction[url_field] = build_xbet_logo_url(
                        prediction.get(logo_field)
                    )
            if team_name:
                prediction[api_field] = build_team_logo_api_path(
                    team_name,
                    sport=sport_slug,
                    logo_id=prediction.get(logo_field),
                    logo_url=prediction.get(url_field),
                )


def _enrich_prediction_meta(
    row: dict[str, Any],
    *,
    has_sport_id: bool,
    has_sport_name: bool,
    has_source: bool,
) -> dict[str, Any]:
    sid, sname, sicon = _sport_meta(
        row.get("game_id"),
        row.get("sport_id") if has_sport_id else None,
        row.get("sport_name") if has_sport_name else None,
    )
    row["sport_id"] = sid
    row["sport_name"] = sname
    row["sport_icon"] = sicon
    row["source"] = _source_label(
        row.get("game_id"),
        row.get("source") if has_source else None,
    )
    row["confidence_pct"] = round(row.get("confidence_pct") or 0, 1)
    row["odds"] = round(row.get("odds") or 0, 3)
    return row


def calculate_metrics(db_path: Path | None = None) -> dict[str, Any]:
    with closing(get_db_connection(db_path)) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN sp.prediction_status = 'WON' THEN 1 ELSE 0 END) AS won,
                SUM(CASE WHEN sp.prediction_status = 'LOST' THEN 1 ELSE 0 END) AS lost,
                SUM(CASE WHEN sp.prediction_status = 'PENDING' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN sp.prediction_status = 'WON' THEN (sp.odds - 1.0)
                    WHEN sp.prediction_status = 'LOST' THEN -1.0 ELSE 0 END) AS net_profit,
                AVG(CASE WHEN sp.odds IS NOT NULL THEN sp.odds ELSE NULL END) AS avg_odds
            FROM sent_predictions sp
            WHERE sp.delivery_status = 'SENT'
              AND COALESCE(sp.market_key, '') NOT LIKE 'total:11273:%'
              AND COALESCE(sp.market_key, '') NOT LIKE 'total:11274:%'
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
        mh_cols = _table_columns(conn, "matches_history")
        has_sport_id = "sport_id" in mh_cols
        has_sport_name = "sport_name" in mh_cols
        has_source = "source" in mh_cols
        has_league_name = "league_name" in mh_cols
        has_start_ts = "start_ts" in mh_cols
        has_logo_urls = "team1_logo_url" in mh_cols and "team2_logo_url" in mh_cols
        extra_cols = []
        if has_start_ts:
            extra_cols.append("mh.start_ts")
        if has_sport_id:
            extra_cols.append("mh.sport_id")
        if has_sport_name:
            extra_cols.append("mh.sport_name")
        if has_source:
            extra_cols.append("mh.source")
        if has_league_name:
            extra_cols.append("mh.league_name")
        if has_logo_urls:
            extra_cols.extend(["mh.team1_logo_url", "mh.team2_logo_url"])
        extra_sql = (", " + ", ".join(extra_cols)) if extra_cols else ""

        row = conn.execute(
            f"""
            SELECT
                sp.id, sp.game_id, sp.phase, sp.market_label, sp.odds, sp.confidence_pct,
                sp.prediction_status, sp.final_score1, sp.final_score2, sp.sent_at,
                mh.match_number, mh.team1, mh.team2, mh.team1_logo_id,
                mh.team2_logo_id, mh.status AS match_status,
                mh.final_score1 AS m_score1, mh.final_score2 AS m_score2{extra_sql}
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
        return _enrich_prediction_meta(
            prediction,
            has_sport_id=has_sport_id,
            has_sport_name=has_sport_name,
            has_source=has_source,
        )


def get_predictions_history(
    limit: int = 100, db_path: Path | None = None
) -> list[dict[str, Any]]:
    with closing(get_db_connection(db_path)) as conn:
        mh_cols = _table_columns(conn, "matches_history")
        has_sport_id = "sport_id" in mh_cols
        has_sport_name = "sport_name" in mh_cols
        has_source = "source" in mh_cols
        has_league_name = "league_name" in mh_cols
        has_start_ts = "start_ts" in mh_cols
        has_live_scores = {"current_score1", "current_score2"}.issubset(mh_cols)
        has_live_clock = "current_time_sec" in mh_cols
        has_live_status_line = "current_status_line" in mh_cols
        has_logo_urls = "team1_logo_url" in mh_cols and "team2_logo_url" in mh_cols
        extra_cols = []
        if has_start_ts:
            extra_cols.append("mh.start_ts")
        if has_live_scores:
            extra_cols.extend(["mh.current_score1", "mh.current_score2"])
        if has_live_clock:
            extra_cols.append("mh.current_time_sec")
        if has_live_status_line:
            extra_cols.append("mh.current_status_line")
        if has_sport_id:
            extra_cols.append("mh.sport_id")
        if has_sport_name:
            extra_cols.append("mh.sport_name")
        if has_source:
            extra_cols.append("mh.source")
        if has_league_name:
            extra_cols.append("mh.league_name")
        if has_logo_urls:
            extra_cols.extend(["mh.team1_logo_url", "mh.team2_logo_url"])
        extra_sql = (", " + ", ".join(extra_cols)) if extra_cols else ""

        rows = conn.execute(
            f"""
            SELECT
                sp.id, sp.game_id, sp.phase, sp.market_label, sp.odds, sp.confidence_pct,
                sp.prediction_status, sp.final_score1, sp.final_score2, sp.sent_at,
                mh.match_number, mh.team1, mh.team2, mh.team1_logo_id,
                mh.team2_logo_id, mh.status AS match_status,
                mh.final_score1 AS m_score1, mh.final_score2 AS m_score2{extra_sql}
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
        enriched: list[dict[str, Any]] = []
        for prediction in predictions:
            match_status = str(prediction.get("match_status") or "").upper()
            if match_status not in ("LIVE", "PRE-MATCH", "FINISHED"):
                match_status = str(prediction.get("phase") or "PRE-MATCH").upper()
            if (
                match_status == "LIVE"
                and prediction.get("prediction_status") == "PENDING"
            ):
                start_ts = prediction.get("start_ts")
                has_current_score = any(
                    prediction.get(score_field) is not None
                    for score_field in (
                        "current_score1",
                        "current_score2",
                        "m_score1",
                        "m_score2",
                    )
                )
                if (
                    isinstance(start_ts, (int, float))
                    and not isinstance(start_ts, bool)
                    and float(start_ts) < time.time() - 6 * 60 * 60
                    and not has_current_score
                ):
                    match_status = "UNCONFIRMED"
            prediction["effective_status"] = match_status
            enriched.append(
                _enrich_prediction_meta(
                    prediction,
                    has_sport_id=has_sport_id,
                    has_sport_name=has_sport_name,
                    has_source=has_source,
                )
            )
        return enriched


def get_live_feed(
    limit: int = 40, db_path: Path | None = None
) -> dict[str, Any]:
    limit = min(max(int(limit), 1), 100)
    with closing(get_db_connection(db_path)) as conn:
        mh_cols = _table_columns(conn, "matches_history")
        has_sport_id = "sport_id" in mh_cols
        has_sport_name = "sport_name" in mh_cols
        has_source = "source" in mh_cols
        has_league_name = "league_name" in mh_cols
        has_start_ts = "start_ts" in mh_cols
        has_final_scores = {"final_score1", "final_score2"}.issubset(mh_cols)
        has_live_clock = "current_time_sec" in mh_cols
        has_live_status_line = "current_status_line" in mh_cols
        has_logo_urls = "team1_logo_url" in mh_cols and "team2_logo_url" in mh_cols
        extra_cols = []
        if has_start_ts:
            extra_cols.append("start_ts")
        if has_live_clock:
            extra_cols.append("current_time_sec")
        if has_live_status_line:
            extra_cols.append("current_status_line")
        if has_final_scores:
            extra_cols.extend(["final_score1", "final_score2"])
        if has_sport_id:
            extra_cols.append("sport_id")
        if has_sport_name:
            extra_cols.append("sport_name")
        if has_source:
            extra_cols.append("source")
        if has_league_name:
            extra_cols.append("league_name")
        if has_logo_urls:
            extra_cols.extend(["team1_logo_url", "team2_logo_url"])
        extra_sql = (", " + ", ".join(extra_cols)) if extra_cols else ""
        active_filter = """
            (status = 'LIVE' AND updated_at >= datetime('now', '-5 minutes'))
            OR (status = 'PRE-MATCH' AND updated_at >= datetime('now', '-10 minutes'))
        """
        finished_filter = (
            """
            status = 'FINISHED'
            AND final_score1 IS NOT NULL
            AND final_score2 IS NOT NULL
            AND updated_at >= datetime('now', '-24 hours')
            """
            if has_final_scores
            else "0"
        )

        latest = conn.execute(
            f"""
            SELECT MAX(updated_at) AS updated_at,
                   MAX(updated_at) >= datetime('now', '-5 minutes') AS connected
            FROM matches_history
            WHERE ({active_filter}) OR ({finished_filter})
            """
        ).fetchone()
        rows = conn.execute(
            f"""
            SELECT
                game_id, match_number, team1, team2, team1_logo_id,
                team2_logo_id, status, current_score1, current_score2,
                updated_at{extra_sql}
            FROM matches_history
            WHERE ({active_filter})
            ORDER BY CASE status WHEN 'LIVE' THEN 0 ELSE 1 END,
                     CASE WHEN game_id LIKE 'espn_%' THEN 1 ELSE 0 END,
                     updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        matches = [dict(row) for row in rows]
        if matches:
            match_ids = [match["game_id"] for match in matches]
            placeholders = ",".join("?" for _ in match_ids)
            market_rows = conn.execute(
                f"""
                SELECT game_id, market_key, group_label, label, outcome_label,
                       group_id, event_type, threshold, odds
                FROM regulation_markets_history
                WHERE game_id IN ({placeholders})
                  AND status IN ('LIVE', 'PRE-MATCH')
                  AND updated_at >= datetime('now', '-30 minutes')
                  AND COALESCE(market_key, '') NOT LIKE 'total:11273:%'
                  AND COALESCE(market_key, '') NOT LIKE 'total:11274:%'
                ORDER BY game_id, group_id, threshold, event_type
                """,
                tuple(match_ids),
            ).fetchall()
            match_by_id = {match["game_id"]: match for match in matches}
            for match in matches:
                sid, sname, sicon = _sport_meta(
                    match.get("game_id"),
                    match.get("sport_id") if has_sport_id else None,
                    match.get("sport_name") if has_sport_name else None,
                )
                match["sport_id"] = sid
                match["sport_name"] = sname
                match["sport_icon"] = sicon
                match["source"] = _source_label(
                    match.get("game_id"),
                    match.get("source") if has_source else None,
                )
                raw_start_ts = match.get("start_ts")
                if not isinstance(raw_start_ts, bool):
                    try:
                        start_ts = float(raw_start_ts)
                        if math.isfinite(start_ts) and start_ts > 0:
                            if start_ts > 100_000_000_000:
                                start_ts /= 1000
                            match["start_time"] = datetime.fromtimestamp(
                                start_ts,
                                tz=timezone.utc,
                            ).isoformat().replace("+00:00", "Z")
                    except (TypeError, ValueError, OverflowError, OSError):
                        pass

            supported_foot_lines = set(SUPPORTED_MATCH_TOTAL_LINES)
            for row in market_rows:
                match = match_by_id[row["game_id"]]
                if (
                    match["sport_id"] == 1
                    and row["group_id"] == 17
                    and row["threshold"] not in supported_foot_lines
                ):
                    continue
                markets_list = match.setdefault("markets", [])
                if len(markets_list) >= 18 and row["group_id"] not in (1, 8, 19):
                    continue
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
                markets_list.append(
                    {
                        "key": row["market_key"],
                        "group": group_label,
                        "label": label,
                        "outcome": row["outcome_label"],
                        "threshold": row["threshold"],
                        "odds": round(row["odds"], 3),
                    }
                )
                if len(markets_list) > 24:
                    del markets_list[24:]
            _apply_locked_team_logos(conn, matches)

        return {
            "connected": bool(latest["connected"]),
            "updated_at": latest["updated_at"],
            "matches": matches,
        }


def get_finished_matches(
    *,
    page: int = 1,
    page_size: int = 25,
    sport_id: int | None = None,
    search: str = "",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Retourne les résultats archivés, filtrés et paginés depuis SQLite."""
    page = max(int(page), 1)
    page_size = min(max(int(page_size), 1), 100)
    if sport_id not in (None, 1, 4, 5):
        raise ValueError("sport_id doit valoir 1, 4, 5 ou None")

    with closing(get_db_connection(db_path)) as conn:
        columns = _table_columns(conn, "matches_history")
        if not {"game_id", "status", "final_score1", "final_score2"}.issubset(columns):
            raise sqlite3.OperationalError(
                "La table matches_history ne contient pas les colonnes de résultats"
            )

        sport_id_column = "sport_id" if "sport_id" in columns else "NULL"
        sport_name_column = "sport_name" if "sport_name" in columns else "''"
        sport_expression = f"""
            CASE
                WHEN {sport_id_column} = 5
                  OR LOWER(COALESCE({sport_name_column}, '')) LIKE '%tennis%'
                  OR game_id LIKE 'espn_5_%' THEN 5
                WHEN {sport_id_column} IN (3, 4)
                  OR LOWER(COALESCE({sport_name_column}, '')) LIKE '%basket%'
                  OR game_id LIKE 'espn_4_%' THEN 4
                ELSE 1
            END
        """
        base_conditions = [
            "UPPER(status) = 'FINISHED'",
            "final_score1 IS NOT NULL",
            "final_score2 IS NOT NULL",
        ]
        base_parameters: list[Any] = []
        if sport_id is not None:
            base_conditions.append(f"({sport_expression}) = ?")
            base_parameters.append(sport_id)

        search = str(search or "").strip()[:100]
        conditions = list(base_conditions)
        parameters = list(base_parameters)
        if search:
            searchable_columns = [
                column
                for column in ("team1", "team2", "game_id", "match_number")
                if column in columns
            ]
            if searchable_columns:
                conditions.append(
                    "("
                    + " OR ".join(
                        f"COALESCE({column}, '') LIKE ?" for column in searchable_columns
                    )
                    + ")"
                )
                parameters.extend([f"%{search}%"] * len(searchable_columns))

        where_sql = " AND ".join(conditions)
        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM matches_history WHERE {where_sql}",
                parameters,
            ).fetchone()[0]
        )
        summary_rows = conn.execute(
            f"""
            SELECT ({sport_expression}) AS sport_id, COUNT(*) AS matches
            FROM matches_history
            WHERE UPPER(status) = 'FINISHED'
              AND final_score1 IS NOT NULL
              AND final_score2 IS NOT NULL
            GROUP BY ({sport_expression})
            """,
        ).fetchall()
        summary = {1: 0, 4: 0, 5: 0}
        for row in summary_rows:
            summary[int(row["sport_id"])] = int(row["matches"])

        result_columns = (
            "game_id",
            "match_number",
            "team1",
            "team2",
            "team1_logo_id",
            "team2_logo_id",
            "team1_logo_url",
            "team2_logo_url",
            "start_ts",
            "final_score1",
            "final_score2",
            "sport_id",
            "sport_name",
            "source",
            "league_name",
            "updated_at",
        )
        select_columns = ", ".join(
            column if column in columns else f"NULL AS {column}"
            for column in result_columns
        )
        order_start = "COALESCE(start_ts, 0)" if "start_ts" in columns else "0"
        order_updated = "updated_at" if "updated_at" in columns else "''"
        rows = conn.execute(
            f"""
            SELECT {select_columns}
            FROM matches_history
            WHERE {where_sql}
            ORDER BY {order_start} DESC, {order_updated} DESC, game_id DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, page_size, (page - 1) * page_size),
        ).fetchall()

        matches = [dict(row) for row in rows]
        for match in matches:
            sid, name, icon = _sport_meta(
                match["game_id"],
                match.get("sport_id"),
                match.get("sport_name"),
            )
            match["sport_id"] = sid
            match["sport_name"] = name
            match["sport_icon"] = icon
            match["source"] = _source_label(
                match["game_id"],
                match.get("source"),
            )
        _apply_locked_team_logos(conn, matches)

        return {
            "matches": matches,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": (total + page_size - 1) // page_size,
            "summary": {
                "total": sum(summary.values()),
                "football": summary[1],
                "basketball": summary[4],
                "tennis": summary[5],
            },
        }


def get_ai_analyses_history(
    limit: int = 25, db_path: Path | None = None
) -> list[dict[str, Any]]:
    """Retourne les dernières analyses et décisions du moteur Terminat-AI + Ollama."""
    limit = min(max(int(limit), 1), 100)
    with closing(get_db_connection(db_path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "ai_analysis_history" not in tables:
            return []
        mh_cols = _table_columns(conn, "matches_history")
        has_sport_id = "sport_id" in mh_cols
        has_sport_name = "sport_name" in mh_cols
        has_source = "source" in mh_cols
        has_logo_ids = {"team1_logo_id", "team2_logo_id"}.issubset(mh_cols)
        has_logo_urls = {"team1_logo_url", "team2_logo_url"}.issubset(mh_cols)
        extra_cols = []
        if has_sport_id:
            extra_cols.append("mh.sport_id")
        if has_sport_name:
            extra_cols.append("mh.sport_name")
        if has_source:
            extra_cols.append("mh.source")
        if has_logo_ids:
            extra_cols.extend(["mh.team1_logo_id", "mh.team2_logo_id"])
        if has_logo_urls:
            extra_cols.extend(["mh.team1_logo_url", "mh.team2_logo_url"])
        extra_sql = (", " + ", ".join(extra_cols)) if extra_cols else ""

        rows = conn.execute(
            f"""
            SELECT
                ah.game_id, ah.phase, ah.approved, ah.market_key, ah.reason,
                ah.review_json, ah.updated_at,
                mh.team1, mh.team2, mh.match_number, mh.status AS match_status{extra_sql}
            FROM ai_analysis_history ah
            LEFT JOIN matches_history mh ON ah.game_id = mh.game_id
            ORDER BY ah.updated_at DESC, ah.rowid DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            sid, sname, sicon = _sport_meta(
                item.get("game_id"),
                item.get("sport_id") if has_sport_id else None,
                item.get("sport_name") if has_sport_name else None,
            )
            selection_source = "Ollama"
            decision_label = item.get("market_key") or "Aucun pari"
            decision_odds = None
            decision_conf = None
            ai_diagnostics: list[dict[str, Any]] = []
            context_lines: list[str] = []
            abstention_motif = None
            odds_source = None
            raw_json = item.pop("review_json", None)
            if isinstance(raw_json, str) and raw_json.strip():
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        source_value = parsed.get("odds_source")
                        if isinstance(source_value, str) and source_value.strip():
                            odds_source = source_value.strip()
                        saved_context_lines = parsed.get("dashboard_context_lines")
                        if isinstance(saved_context_lines, list):
                            context_lines = [
                                line[:500]
                                for line in saved_context_lines[:12]
                                if isinstance(line, str) and line.strip()
                            ]
                        motif = parsed.get("motif_abstention")
                        if motif in {
                            "seuils_non_atteints",
                            "ia_indisponible",
                            "marche_non_rentable",
                            "donnees_insuffisantes",
                        }:
                            abstention_motif = motif
                        selection_source = str(
                            parsed.get("selection_source") or selection_source
                        )
                        dec = parsed.get("decision")
                        if isinstance(dec, dict):
                            decision_label = str(
                                dec.get("label") or dec.get("market_key") or decision_label
                            )
                            decision_odds = dec.get("odds")
                            decision_conf = dec.get("confidence_pct")
                        elif isinstance(parsed.get("top_markets"), list) and parsed["top_markets"]:
                            top0 = parsed["top_markets"][0]
                            if isinstance(top0, dict):
                                decision_label = str(
                                    top0.get("label") or top0.get("market_key") or decision_label
                                )
                                decision_odds = top0.get("odds")
                                decision_conf = top0.get("confidence_pct")
                        diags = parsed.get("ai_diagnostics")
                        if isinstance(diags, list):
                            ai_diagnostics = [d for d in diags if isinstance(d, dict)]
                except json.JSONDecodeError:
                    pass

            results.append(
                {
                    "game_id": item.get("game_id"),
                    "team1": item.get("team1") or "Équipe 1",
                    "team2": item.get("team2") or "Équipe 2",
                    "team1_logo_id": item.get("team1_logo_id"),
                    "team2_logo_id": item.get("team2_logo_id"),
                    "team1_logo_url": item.get("team1_logo_url"),
                    "team2_logo_url": item.get("team2_logo_url"),
                    "match_number": item.get("match_number"),
                    "phase": item.get("phase") or "PRE-MATCH",
                    "approved": bool(item.get("approved")),
                    "market_key": item.get("market_key"),
                    "market_label": decision_label,
                    "odds": round(float(decision_odds), 3) if isinstance(decision_odds, (int, float)) else None,
                    "confidence_pct": round(float(decision_conf), 1) if isinstance(decision_conf, (int, float)) else None,
                    "reason": item.get("reason") or "",
                    "motif_abstention": abstention_motif,
                    "context_lines": context_lines,
                    "selection_source": selection_source,
                    "odds_source": odds_source,
                    "ai_diagnostics": ai_diagnostics,
                    "sport_id": sid,
                    "sport_name": sname,
                    "sport_icon": sicon,
                    "source": _source_label(
                        item.get("game_id"),
                        item.get("source") if has_source else None,
                    ),
                    "updated_at": item.get("updated_at"),
                }
            )
        _apply_locked_team_logos(conn, results)
        return results


def get_api_health_status(db_path: Path | None = None) -> dict[str, Any]:
    """Retourne l'état réel de connexion des APIs du bot (sans exposer les clés)."""
    global _API_HEALTH_CACHE, _API_HEALTH_CACHE_AT
    now = time.monotonic()
    if (
        _API_HEALTH_CACHE is not None
        and now - _API_HEALTH_CACHE_AT < API_HEALTH_CACHE_SECONDS
    ):
        return dict(_API_HEALTH_CACHE)

    ollama_models: set[str] = set()
    ollama_reachable = False
    try:
        request = Request(
            f"{_CFG_OLLAMA_BASE_URL.rstrip('/')}/api/tags",
        )
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=5) as response:
            tags = json.loads(response.read().decode("utf-8"))
        ollama_reachable = isinstance(tags, dict) and isinstance(
            tags.get("models"), list
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, URLError):
        ollama_reachable = False

    if ollama_reachable:
        try:
            opener = build_opener(ProxyHandler({}))
            ps_request = Request(
                f"{_CFG_OLLAMA_BASE_URL.rstrip('/')}/api/ps",
            )
            with opener.open(ps_request, timeout=5) as ps_response:
                ps_payload = json.loads(ps_response.read().decode("utf-8"))
            raw_models = ps_payload.get("models") if isinstance(ps_payload, dict) else None
            if isinstance(raw_models, list):
                ollama_models = {
                    str(model_name)
                    for item in raw_models
                    if isinstance(item, dict)
                    and isinstance(
                        model_name := item.get("name", item.get("model")),
                        str,
                    )
                }
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, URLError):
            ollama_models = set()

    def ollama_status(model: str) -> str:
        if not ollama_reachable:
            return "standby"
        if not ollama_models:
            return "missing"
        return "configured" if model in ollama_models else "missing"

    ai_providers = {
        "ollama": {
            "id": "ollama",
            "name": "Ollama principal",
            "status": ollama_status(_CFG_OLLAMA_MODEL),
            "detail": _CFG_OLLAMA_MODEL,
        }
    }
    espn_status = "standby"
    try:
        espn_url = (
            "https://site.web.api.espn.com/apis/site/v2/sports/"
            "soccer/eng.1/scoreboard"
        )
        if curl_requests is not None:
            espn_response = curl_requests.get(
                espn_url,
                params={
                    "dates": time.strftime("%Y%m%d", time.gmtime()),
                    "region": "us",
                    "lang": "en",
                    "limit": 1000,
                },
                timeout=15,
                proxy=None,
                impersonate="chrome131",
            )
        else:
            import requests

            with requests.Session() as session:
                session.trust_env = False
                espn_response = session.get(
                    espn_url,
                    params={
                        "dates": time.strftime("%Y%m%d", time.gmtime()),
                        "region": "us",
                        "lang": "en",
                        "limit": 1000,
                    },
                    timeout=15,
                )
        espn_status = "connected" if espn_response.status_code == 200 else "error"
    except Exception:
        espn_status = "standby"
    with closing(get_db_connection(db_path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        xbet_info = {"updated_at": None, "fresh": False, "recent_count": 0}
        espn_info = {"updated_at": None, "fresh": False, "recent_count": 0}
        if "matches_history" in tables:
            row_x = conn.execute(
                """
                SELECT MAX(updated_at) AS updated_at,
                       MAX(updated_at) >= datetime('now', '-5 minutes') AS fresh,
                       SUM(CASE WHEN updated_at >= datetime('now', '-5 minutes') THEN 1 ELSE 0 END) AS cnt
                FROM matches_history
                WHERE game_id NOT LIKE 'espn_%'
                """
            ).fetchone()
            if row_x:
                xbet_info = {
                    "updated_at": row_x["updated_at"],
                    "fresh": bool(row_x["fresh"]),
                    "recent_count": int(row_x["cnt"] or 0),
                }
            row_e = conn.execute(
                """
                SELECT MAX(updated_at) AS updated_at,
                       MAX(updated_at) >= datetime('now', '-5 minutes') AS fresh,
                       SUM(CASE WHEN updated_at >= datetime('now', '-5 minutes') THEN 1 ELSE 0 END) AS cnt
                FROM matches_history
                WHERE game_id LIKE 'espn_%'
                """
            ).fetchone()
            if row_e:
                espn_info = {
                    "updated_at": row_e["updated_at"],
                    "fresh": bool(row_e["fresh"]),
                    "recent_count": int(row_e["cnt"] or 0),
                }

        configured_providers = {
            provider_id
            for provider_id, provider in ai_providers.items()
            if provider["status"] in {"configured", "connected"}
        }
        if "ai_analysis_history" in tables and configured_providers:
            recent_analyses = conn.execute(
                """
                SELECT review_json
                FROM ai_analysis_history
                WHERE updated_at >= datetime('now', '-30 minutes')
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 100
                """
            ).fetchall()
            provider_ids = {provider_id.casefold(): provider_id for provider_id in ai_providers}
            resolved_providers: set[str] = set()
            for row in recent_analyses:
                try:
                    review = json.loads(row["review_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(review, dict):
                    continue
                diagnostics = review.get("ai_diagnostics")
                if not isinstance(diagnostics, list):
                    continue
                for diagnostic in diagnostics:
                    if not isinstance(diagnostic, dict):
                        continue
                    provider_id = provider_ids.get(
                        str(diagnostic.get("provider") or "").casefold()
                    )
                    if (
                        provider_id is None
                        or provider_id not in configured_providers
                        or provider_id in resolved_providers
                    ):
                        continue
                    status = diagnostic.get("status")
                    if status in ("sélection", "sélection non validée", "abstention"):
                        ai_providers[provider_id]["status"] = "connected"
                    elif status == "rate_limited" or diagnostic.get("status_code") == 429:
                        ai_providers[provider_id]["status"] = "rate_limited"
                    elif status in ("erreur", "error"):
                        ai_providers[provider_id]["status"] = "error"
                    elif status in ("non consultée", "non_consulté", "différée"):
                        continue
                    else:
                        continue
                    resolved_providers.add(provider_id)

    telegram_token = (
        _CFG_TELEGRAM_BOT_TOKEN
        or os.getenv("TELEGRAM_BOT_TOKEN", "")
    ).strip()
    telegram_chat_id = (
        _CFG_TELEGRAM_CHAT_ID
        or os.getenv("TELEGRAM_CHAT_ID", "")
    ).strip()
    telegram_ok = bool(telegram_token and telegram_chat_id)
    if telegram_ok:
        try:
            telegram_request = Request(
                f"https://api.telegram.org/bot{telegram_token}/getMe",
            )
            telegram_opener = build_opener(ProxyHandler({}))
            with telegram_opener.open(telegram_request, timeout=8) as telegram_response:
                telegram_payload = json.loads(
                    telegram_response.read().decode("utf-8")
                )
            telegram_ok = (
                isinstance(telegram_payload, dict)
                and telegram_payload.get("ok") is True
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, URLError):
            telegram_ok = False
    result = {
        "apis": [
            {
                "id": "xbet",
                "name": "1xBet Live/Line",
                "status": "connected" if xbet_info["fresh"] else ("configured" if os.getenv("FEED_API_URL") else "missing"),
                "detail": f"{xbet_info['recent_count']} match(s) récents",
                "updated_at": xbet_info["updated_at"],
            },
            {
                "id": "espn",
                "name": "ESPN Multi-Sports",
                "status": espn_status,
                "detail": (
                    f"API accessible · {espn_info['recent_count']} match(s) récents"
                    if espn_status == "connected"
                    else "Connexion ESPN indisponible"
                ),
                "updated_at": espn_info["updated_at"],
            },
            *ai_providers.values(),
            {
                "id": "team_logos",
                "name": "API Logos Équipes",
                "status": "connected",
                "detail": "1xBet CDN · ESPN · TheSportsDB + Cache SQLite",
            },
            {
                "id": "telegram",
                "name": "Telegram Bot",
                "status": "connected" if telegram_ok else "missing",
                "detail": "Signaux & commandes actifs" if telegram_ok else "Token manquant",
            }
        ]
    }
    _API_HEALTH_CACHE = result
    _API_HEALTH_CACHE_AT = now
    return dict(result)
