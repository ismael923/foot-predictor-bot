"""Requêtes et préparation des données du dashboard Terminat-AI (multi-sports)."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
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
from oryx_native_bridge import get_native_engine_status, monte_carlo_match
try:
    from oryx_cpp_bridge import dixon_coles_match, get_cpp_engine_status
except ImportError:
    dixon_coles_match = None  # type: ignore[assignment]
    get_cpp_engine_status = None  # type: ignore[assignment]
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
_LAST_ARCHIVE_ROLLOVER_AT: float = 0.0
_LAST_ARCHIVE_ROLLOVER_DAY: str = ""


def _day_window_bounds() -> dict[str, Any]:
    """Calcule les bornes locales Hier 00:00 / Aujourd'hui 00:00 / Minuit suivant."""
    now_local = datetime.now().astimezone()
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)
    next_midnight = today_start + timedelta(days=1)
    yesterday_utc = yesterday_start.astimezone(timezone.utc)
    today_utc = today_start.astimezone(timezone.utc)
    return {
        "today_date": today_start.strftime("%Y-%m-%d"),
        "yesterday_date": yesterday_start.strftime("%Y-%m-%d"),
        "today_start_ts": int(today_start.timestamp()),
        "yesterday_start_ts": int(yesterday_start.timestamp()),
        "today_utc_str": today_utc.strftime("%Y-%m-%d %H:%M:%S"),
        "yesterday_utc_str": yesterday_utc.strftime("%Y-%m-%d %H:%M:%S"),
        "next_midnight_iso": next_midnight.isoformat(),
    }


def _maybe_archive_past_matches(db_path: Path) -> None:
    """Bascule automatiquement les matchs passés dans la BDD (et force après minuit)."""
    global _LAST_ARCHIVE_ROLLOVER_AT, _LAST_ARCHIVE_ROLLOVER_DAY
    today_key = datetime.now().strftime("%Y-%m-%d")
    now_mono = time.monotonic()
    if (
        _LAST_ARCHIVE_ROLLOVER_DAY == today_key
        and (now_mono - _LAST_ARCHIVE_ROLLOVER_AT) < 180.0
    ):
        return
    try:
        from collector import MatchHistoryRepository

        repo = MatchHistoryRepository(db_path)
        try:
            repo.archive_finished_matches()
        finally:
            repo.close()
        _LAST_ARCHIVE_ROLLOVER_AT = now_mono
        _LAST_ARCHIVE_ROLLOVER_DAY = today_key
    except Exception:
        pass


def _classify_day_bucket(raw_ts: Any, raw_iso: Any, bounds: dict[str, Any]) -> str:
    """Retourne 'Aujourd\'hui', 'Hier' ou 'Archive BDD' selon la date du match."""
    ts_val: float | None = None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 1_000_000_000:
        ts_val = float(raw_ts) / 1000.0 if raw_ts > 100_000_000_000 else float(raw_ts)
    if ts_val is None and isinstance(raw_iso, str) and raw_iso.strip():
        iso = raw_iso.strip()
        if " " in iso and "T" not in iso:
            iso = iso.replace(" ", "T", 1)
        if not iso.endswith("Z") and "+" not in iso[-6:]:
            iso += "+00:00"
        elif iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        try:
            ts_val = datetime.fromisoformat(iso).timestamp()
        except ValueError:
            ts_val = None
    if ts_val is None:
        return "Hier"
    if ts_val >= bounds["today_start_ts"]:
        return "Aujourd'hui"
    if ts_val >= bounds["yesterday_start_ts"]:
        return "Hier"
    return "Archive BDD"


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
    """Retourne (sport_id_canonique, nom, icone) pour Football / Basketball / Hockey sur glace."""
    gid = str(game_id or "")
    sname = str(sport_name or "").strip().casefold()
    try:
        sid = int(sport_id) if sport_id is not None and not isinstance(sport_id, bool) else None
    except (TypeError, ValueError):
        sid = None

    if sid == 2 or gid.startswith("espn_2_") or "hockey" in sname or "glace" in sname:
        return 2, "Hockey sur glace", "🏒"
    if sid in (3, 4) and "tennis" not in sname:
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
        for sport_slug in ("football", "basketball", "hockey"):
            cached_urls_by_sport[sport_slug] = get_cached_team_logo_urls(
                conn, team_names, sport=sport_slug
            )

    for prediction in predictions:
        sid, sport_name, _ = _sport_meta(
            prediction.get("game_id"),
            prediction.get("sport_id"),
            prediction.get("sport_name"),
        )
        sport_slug = "hockey" if sid == 2 else ("basketball" if sid == 4 else "football")
        cached_urls = cached_urls_by_sport.get(sport_slug, {})
        for team_field, logo_field, url_field, api_field in (
            ("team1", "team1_logo_id", "team1_logo_url", "team1_logo_api"),
            ("team2", "team2_logo_id", "team2_logo_url", "team2_logo_api"),
        ):
            team_name = str(prediction.get(team_field) or "").strip()
            if team_name in locked_logos:
                prediction[logo_field] = locked_logos[team_name]
            current_url = str(prediction.get(url_field) or "").strip()
            cached_real_url = cached_urls.get(team_name)
            # Privilégie toujours un vrai logo vérifié (ESPN / TheSportsDB / Wikimedia) devant v3.traincdn.com
            if cached_real_url and (not current_url or "v3.traincdn.com" in current_url.lower()):
                prediction[url_field] = cached_real_url
            elif not current_url and prediction.get(logo_field):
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


def _format_start_time_iso(raw_ts: Any) -> str | None:
    """Convertit un start_ts (secondes, ms ou ISO) en chaîne ISO-8601 UTC fiable."""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    if isinstance(raw_ts, str):
        cleaned = raw_ts.strip()
        if not cleaned:
            return None
        try:
            num = float(cleaned)
        except ValueError:
            iso = cleaned.replace(" ", "T", 1) if (" " in cleaned and "T" not in cleaned) else cleaned
            if not iso.endswith("Z") and "+" not in iso[-6:]:
                iso += "Z"
            return iso
        raw_ts = num
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    if ts > 100_000_000_000:
        ts /= 1000.0
    if ts < 1_000_000_000:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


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
    start_iso = _format_start_time_iso(row.get("start_ts"))
    if start_iso:
        row["start_time"] = start_iso
    elif row.get("sent_at") and not row.get("start_time"):
        fallback_iso = _format_start_time_iso(row.get("sent_at"))
        if fallback_iso:
            row["start_time"] = fallback_iso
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


def get_prediction_results_db(
    *,
    status: str = "all",
    sport: str = "all",
    day_window: str = "yesterday_today",
    limit: int = 200,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Synchronise puis lit les pronostics Validés / Perdus (fenêtre Hier + Aujourd'hui par défaut, auto-renouvelée après minuit)."""
    from collector import MatchHistoryRepository

    safe_limit = min(max(int(limit), 1), 500)
    target_db = Path(db_path) if db_path is not None else DB_PATH
    bounds = _day_window_bounds()
    _maybe_archive_past_matches(target_db)
    repo = MatchHistoryRepository(target_db)
    try:
        sync_summary = repo.sync_settled_predictions_db()
    finally:
        repo.close()

    norm_status = str(status or "all").strip().upper()
    norm_sport = str(sport or "all").strip().lower()
    norm_window = str(day_window or "yesterday_today").strip().lower()
    sport_id_map = {
        "football": 1, "1": 1,
        "hockey": 2, "hockey sur glace": 2, "2": 2,
        "basketball": 4, "4": 4,
    }
    sport_filter_id = sport_id_map.get(norm_sport)

    with closing(get_db_connection(target_db)) as conn:
        pending_count_row = conn.execute(
            """
            SELECT COUNT(*) FROM sent_predictions
            WHERE delivery_status = 'SENT' AND prediction_status = 'PENDING'
              AND COALESCE(market_key, '') NOT LIKE 'total:11273:%'
              AND COALESCE(market_key, '') NOT LIKE 'total:11274:%'
              AND sent_at >= ?
            """,
            (bounds["yesterday_utc_str"],),
        ).fetchone()
        pending_count = int(pending_count_row[0] or 0) if pending_count_row else 0

        mh_cols = _table_columns(conn, "matches_history")
        has_start_ts = "start_ts" in mh_cols
        has_logo_urls = "team1_logo_url" in mh_cols and "team2_logo_url" in mh_cols
        extra_mh = []
        if has_start_ts:
            extra_mh.append("mh.start_ts")
        if has_logo_urls:
            extra_mh.extend(["mh.team1_logo_url", "mh.team2_logo_url"])
        extra_sql = (", " + ", ".join(extra_mh)) if extra_mh else ""

        items: list[dict[str, Any]] = []
        if norm_status == "PENDING":
            rows = conn.execute(
                f"""
                SELECT
                    sp.id AS prediction_id, sp.game_id,
                    COALESCE(mh.sport_id, 1) AS sport_id,
                    COALESCE(mh.sport_name, 'Football') AS sport_name,
                    COALESCE(mh.league_name, '') AS league_name,
                    COALESCE(mh.team1, '') AS team1,
                    COALESCE(mh.team2, '') AS team2,
                    sp.phase, sp.market_key, sp.market_label, sp.odds,
                    sp.confidence_pct, 'PENDING' AS raw_status, 'EN ATTENTE' AS result_label,
                    mh.current_score1 AS final_score1, mh.current_score2 AS final_score2,
                    0.0 AS unit_profit, 'PENDING' AS settlement_source,
                    sp.sent_at, NULL AS settled_at,
                    mh.team1_logo_id, mh.team2_logo_id{extra_sql}
                FROM sent_predictions sp
                LEFT JOIN matches_history mh ON sp.game_id = mh.game_id
                WHERE sp.delivery_status = 'SENT'
                  AND sp.prediction_status = 'PENDING'
                  AND COALESCE(sp.market_key, '') NOT LIKE 'total:11273:%'
                  AND COALESCE(sp.market_key, '') NOT LIKE 'total:11274:%'
                  AND sp.sent_at >= ?
                ORDER BY COALESCE(mh.sport_id, 1) ASC, sp.id DESC LIMIT ?
                """,
                (bounds["yesterday_utc_str"], safe_limit),
            ).fetchall()
            items = [dict(r) for r in rows]
        else:
            where_clauses: list[str] = ["pr.sport_id IN (1, 2, 4)"]
            params: list[Any] = []
            if norm_status in ("WON", "LOST", "VOID"):
                where_clauses.append("pr.raw_status = ?")
                params.append(norm_status)
            elif norm_status == "DECIDED":
                where_clauses.append("pr.raw_status IN ('WON', 'LOST')")
            if sport_filter_id is not None:
                where_clauses.append("pr.sport_id = ?")
                params.append(sport_filter_id)
            if norm_window == "today":
                where_clauses.append("COALESCE(pr.settled_at, pr.sent_at) >= ?")
                params.append(bounds["today_utc_str"])
            elif norm_window == "yesterday_today":
                where_clauses.append("COALESCE(pr.settled_at, pr.sent_at) >= ?")
                params.append(bounds["yesterday_utc_str"])
            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
            params.append(safe_limit)
            rows = conn.execute(
                f"""
                SELECT
                    pr.prediction_id, pr.game_id, pr.sport_id, pr.sport_name,
                    pr.league_name, pr.team1, pr.team2, pr.phase,
                    pr.market_key, pr.market_label, pr.odds, pr.confidence_pct,
                    pr.raw_status, pr.result_label,
                    pr.final_score1, pr.final_score2, pr.unit_profit,
                    pr.settlement_source, pr.sent_at, pr.settled_at,
                    mh.team1_logo_id, mh.team2_logo_id{extra_sql}
                FROM prediction_results_db pr
                LEFT JOIN matches_history mh ON pr.game_id = mh.game_id
                {where_sql}
                ORDER BY pr.sport_id ASC, COALESCE(pr.settled_at, pr.sent_at) DESC, pr.prediction_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            items = [dict(r) for r in rows]

        if sport_filter_id is not None and norm_status == "PENDING":
            items = [it for it in items if int(it.get("sport_id") or 1) == sport_filter_id]

        _apply_locked_team_logos(conn, items)
        enriched = []
        for it in items:
            enr = _enrich_prediction_meta(
                it,
                has_sport_id=True,
                has_sport_name=True,
                has_source=False,
            )
            enr["day_bucket"] = _classify_day_bucket(
                None,
                enr.get("settled_at") or enr.get("sent_at"),
                bounds,
            )
            enriched.append(enr)

    # Compteurs sur la fenêtre active (Hier + Aujourd'hui) tout en gardant total_saved (toute la BDD)
    win_won = sum(1 for it in enriched if it.get("raw_status") == "WON")
    win_lost = sum(1 for it in enriched if it.get("raw_status") == "LOST")
    window_dates_obj = {
        "yesterday": bounds["yesterday_date"],
        "today": bounds["today_date"],
        "label": f"{bounds['yesterday_date']} → {bounds['today_date']}",
    }
    sync_summary["pending"] = pending_count
    sync_summary["window"] = norm_window
    sync_summary["window_dates"] = window_dates_obj
    sync_summary["next_midnight_iso"] = bounds["next_midnight_iso"]
    sync_summary["window_won"] = win_won
    sync_summary["window_lost"] = win_lost
    return {
        "window": norm_window,
        "window_dates": window_dates_obj,
        "next_midnight_iso": bounds["next_midnight_iso"],
        "summary": sync_summary,
        "items": enriched,
    }


def get_live_feed(
    limit: int = 40,
    db_path: Path | None = None,
    *,
    approved_only: bool = False,
) -> dict[str, Any]:
    limit = min(max(int(limit), 1), 100)
    with closing(get_db_connection(db_path)) as conn:
        mh_cols = _table_columns(conn, "matches_history")
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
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
        approved_clauses: list[str] = []
        if approved_only:
            if "sent_predictions" in tables:
                approved_clauses.append(
                    """
                    EXISTS (
                        SELECT 1 FROM sent_predictions sp
                        WHERE sp.game_id = matches_history.game_id
                          AND sp.delivery_status = 'SENT'
                          AND COALESCE(sp.prediction_status, 'PENDING') = 'PENDING'
                    )
                    """
                )
            if "ai_analysis_history" in tables:
                approved_clauses.append(
                    """
                    EXISTS (
                        SELECT 1 FROM ai_analysis_history ah
                        WHERE ah.game_id = matches_history.game_id
                          AND ah.approved = 1
                    )
                    """
                )
        approved_sql = (
            f" AND ({' OR '.join(approved_clauses)})"
            if approved_only and approved_clauses
            else (" AND 0" if approved_only else "")
        )
        rows = conn.execute(
            f"""
            SELECT
                game_id, match_number, team1, team2, team1_logo_id,
                team2_logo_id, status, current_score1, current_score2,
                updated_at{extra_sql}
            FROM matches_history
            WHERE ({active_filter}){approved_sql}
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
                start_iso = _format_start_time_iso(match.get("start_ts"))
                if start_iso:
                    match["start_time"] = start_iso
                elif match.get("updated_at"):
                    fallback_iso = _format_start_time_iso(match.get("updated_at"))
                    if fallback_iso:
                        match["start_time"] = fallback_iso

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
            _attach_ai_intel_to_matches(conn, matches)

        return {
            "connected": bool(latest["connected"]),
            "updated_at": latest["updated_at"],
            "matches": matches,
        }


def _attach_ai_intel_to_matches(
    conn: sqlite3.Connection, matches: list[dict[str, Any]]
) -> None:
    """Enrichit chaque match actif avec ses stats réelles BDD + prédiction Monte Carlo Rust FFI."""
    if not matches:
        return
    team_names = {
        str(m[f]).strip().casefold()
        for m in matches
        for f in ("team1", "team2")
        if m.get(f)
    }
    team_stats: dict[str, dict[str, float]] = {}
    h2h_counts: dict[tuple[str, str], int] = {}

    if team_names:
        try:
            rows = conn.execute(
                """
                SELECT LOWER(TRIM(team1)) AS t1, LOWER(TRIM(team2)) AS t2,
                       final_score1, final_score2
                FROM matches_history
                WHERE UPPER(status) = 'FINISHED'
                  AND final_score1 IS NOT NULL
                  AND final_score2 IS NOT NULL
                ORDER BY updated_at DESC
                LIMIT 3000
                """
            ).fetchall()
            for row in rows:
                t1, t2, s1, s2 = row["t1"], row["t2"], row["final_score1"], row["final_score2"]
                if not isinstance(s1, int) or not isinstance(s2, int):
                    continue
                if t1 in team_names:
                    st = team_stats.setdefault(t1, {"n": 0.0, "gf": 0.0, "ga": 0.0, "w": 0.0})
                    st["n"] += 1
                    st["gf"] += s1
                    st["ga"] += s2
                    if s1 > s2:
                        st["w"] += 1
                if t2 in team_names:
                    st = team_stats.setdefault(t2, {"n": 0.0, "gf": 0.0, "ga": 0.0, "w": 0.0})
                    st["n"] += 1
                    st["gf"] += s2
                    st["ga"] += s1
                    if s2 > s1:
                        st["w"] += 1
                if t1 in team_names and t2 in team_names:
                    pair = (min(t1, t2), max(t1, t2))
                    h2h_counts[pair] = h2h_counts.get(pair, 0) + 1
        except sqlite3.Error:
            pass

    for match in matches:
        t1_key = str(match.get("team1") or "").strip().casefold()
        t2_key = str(match.get("team2") or "").strip().casefold()
        st1 = team_stats.get(t1_key)
        st2 = team_stats.get(t2_key)
        n1 = int(st1["n"]) if st1 else 0
        n2 = int(st2["n"]) if st2 else 0
        h2h_n = h2h_counts.get((min(t1_key, t2_key), max(t1_key, t2_key)), 0) if t1_key and t2_key else 0

        avg1_for = round(st1["gf"] / st1["n"], 2) if st1 and st1["n"] else None
        avg1_ag = round(st1["ga"] / st1["n"], 2) if st1 and st1["n"] else None
        avg2_for = round(st2["gf"] / st2["n"], 2) if st2 and st2["n"] else None
        avg2_ag = round(st2["ga"] / st2["n"], 2) if st2 and st2["n"] else None

        # Extraire uniquement les cotes 1X2 en mémoire pour calibrer les probas IA (sans afficher un mini-bookmaker)
        p1_imp = px_imp = p2_imp = None
        odds_1x2: dict[str, float] = {}
        for q in match.get("markets") or []:
            key = str(q.get("key") or "")
            o = q.get("odds")
            if not isinstance(o, (int, float)) or o <= 1.0:
                continue
            if key.startswith("winner:1:") or key == "1:1":
                odds_1x2["1"] = float(o)
            elif key.startswith("winner:2:") or key == "1:2":
                odds_1x2["X"] = float(o)
            elif key.startswith("winner:3:") or key == "1:3":
                odds_1x2["2"] = float(o)
        if "1" in odds_1x2 and "2" in odds_1x2:
            inv_1 = 1.0 / odds_1x2["1"]
            inv_2 = 1.0 / odds_1x2["2"]
            inv_x = (1.0 / odds_1x2["X"]) if "X" in odds_1x2 else 0.0
            total_inv = inv_1 + inv_2 + inv_x
            if total_inv > 0:
                p1_imp = inv_1 / total_inv
                p2_imp = inv_2 / total_inv
                px_imp = (inv_x / total_inv) if "X" in odds_1x2 else 0.0

        intel: dict[str, Any] = {
            "team1_matches": n1,
            "team2_matches": n2,
            "h2h_matches": h2h_n,
            "team1_avg_scored": avg1_for,
            "team1_avg_conceded": avg1_ag,
            "team2_avg_scored": avg2_for,
            "team2_avg_conceded": avg2_ag,
            "team1_winrate_pct": round(st1["w"] / st1["n"] * 100.0, 1) if st1 and st1["n"] else None,
            "team2_winrate_pct": round(st2["w"] / st2["n"] * 100.0, 1) if st2 and st2["n"] else None,
        }

        if int(match.get("sport_id") or 1) == 1:
            lam1 = avg1_for if avg1_for is not None else 1.45
            lam2 = avg2_for if avg2_for is not None else 1.15
            if avg2_ag is not None:
                lam1 = 0.6 * lam1 + 0.4 * avg2_ag
            if avg1_ag is not None:
                lam2 = 0.6 * lam2 + 0.4 * avg1_ag
            if p1_imp is not None and p2_imp is not None:
                # Ajuster légèrement les intensités Poisson selon le rapport de force réel
                strength_diff = p1_imp - p2_imp
                lam1 = max(0.35, min(3.8, lam1 * (1.0 + 0.45 * strength_diff)))
                lam2 = max(0.25, min(3.5, lam2 * (1.0 - 0.45 * strength_diff)))
            mc = monte_carlo_match(lam1, lam2, iterations=3000)
            dc = dixon_coles_match(lam1, lam2) if dixon_coles_match is not None else None
            if dc is not None:
                p_home_blend = round(0.55 * dc["p_home_pct"] + 0.45 * (mc["p_home"] * 100.0), 1)
                p_draw_blend = round(0.55 * dc["p_draw_pct"] + 0.45 * (mc["p_draw"] * 100.0), 1)
                p_away_blend = round(max(0.0, 100.0 - p_home_blend - p_draw_blend), 1)
                p_o25_blend = round(0.55 * dc["p_over25_pct"] + 0.45 * (mc["p_over25"] * 100.0), 1)
                p_btts_blend = round(0.55 * dc["p_btts_pct"] + 0.45 * (mc["p_btts"] * 100.0), 1)
                top_sc = dc["top_scores"][0]["score"]
                top_sc_p = dc["top_scores"][0]["prob_pct"]
                backend_lbl = f"{dc['backend']} + {mc['backend']}"
            else:
                p_home_blend = round(mc["p_home"] * 100.0, 1)
                p_draw_blend = round(mc["p_draw"] * 100.0, 1)
                p_away_blend = round(mc["p_away"] * 100.0, 1)
                p_o25_blend = round(mc["p_over25"] * 100.0, 1)
                p_btts_blend = round(mc["p_btts"] * 100.0, 1)
                top_sc = mc["top_score"]
                top_sc_p = round(mc["top_score_prob"] * 100.0, 1)
                backend_lbl = mc["backend"]
            intel.update(
                {
                    "p_home_pct": p_home_blend,
                    "p_draw_pct": p_draw_blend,
                    "p_away_pct": p_away_blend,
                    "p_over25_pct": p_o25_blend,
                    "p_btts_pct": p_btts_blend,
                    "top_score": top_sc,
                    "top_score_prob_pct": top_sc_p,
                    "backend": backend_lbl,
                }
            )
        elif p1_imp is not None and p2_imp is not None:
            intel.update(
                {
                    "p_home_pct": round(p1_imp * 100.0, 1),
                    "p_draw_pct": None,
                    "p_away_pct": round(p2_imp * 100.0, 1),
                    "backend": "Calibration multi-sports",
                }
            )

        match["ai_intel"] = intel


def get_finished_matches(
    *,
    page: int = 1,
    page_size: int = 25,
    sport_id: int | None = None,
    search: str = "",
    day_window: str = "yesterday_today",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Retourne les matchs terminés avec résultats (fenêtre Hier + Aujourd'hui par défaut, auto-renouvelée après minuit)."""
    page = max(int(page), 1)
    page_size = min(max(int(page_size), 1), 100)
    if sport_id not in (None, 1, 2, 4, 5):
        raise ValueError("sport_id doit valoir 1, 2, 4 ou None")
    norm_window = str(day_window or "yesterday_today").strip().lower()
    bounds = _day_window_bounds()
    target_db = Path(db_path) if db_path is not None else DB_PATH
    _maybe_archive_past_matches(target_db)

    with closing(get_db_connection(target_db)) as conn:
        columns = _table_columns(conn, "matches_history")
        if not {"game_id", "status", "final_score1", "final_score2"}.issubset(columns):
            raise sqlite3.OperationalError(
                "La table matches_history ne contient pas les colonnes de résultats"
            )

        sport_id_column = "sport_id" if "sport_id" in columns else "NULL"
        sport_name_column = "sport_name" if "sport_name" in columns else "''"
        sport_expression = f"""
            CASE
                WHEN {sport_id_column} = 2
                  OR LOWER(COALESCE({sport_name_column}, '')) LIKE '%hockey%'
                  OR LOWER(COALESCE({sport_name_column}, '')) LIKE '%glace%'
                  OR game_id LIKE 'espn_2_%' THEN 2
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
        else:
            base_conditions.append(f"({sport_expression}) IN (1, 2, 4)")

        # Fenêtre glissante Hier + Aujourd'hui (auto-basculée après minuit) ; la BDD garde tout l'historique !
        has_start_ts = "start_ts" in columns
        has_updated_at = "updated_at" in columns
        date_filter_clauses: list[str] = []
        date_filter_params: list[Any] = []
        if norm_window in ("yesterday_today", "today"):
            cutoff_ts = bounds["today_start_ts"] if norm_window == "today" else bounds["yesterday_start_ts"]
            cutoff_utc = bounds["today_utc_str"] if norm_window == "today" else bounds["yesterday_utc_str"]
            if has_start_ts and has_updated_at:
                date_filter_clauses.append(
                    "((start_ts IS NOT NULL AND start_ts >= ?) OR (start_ts IS NULL AND updated_at >= ?))"
                )
                date_filter_params.extend([cutoff_ts, cutoff_utc])
            elif has_start_ts:
                date_filter_clauses.append("start_ts >= ?")
                date_filter_params.append(cutoff_ts)
            elif has_updated_at:
                date_filter_clauses.append("updated_at >= ?")
                date_filter_params.append(cutoff_utc)

        base_conditions.extend(date_filter_clauses)
        base_parameters.extend(date_filter_params)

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
        summary_conditions = [
            "UPPER(status) = 'FINISHED'",
            "final_score1 IS NOT NULL",
            "final_score2 IS NOT NULL",
            f"({sport_expression}) IN (1, 2, 4)",
            *date_filter_clauses,
        ]
        summary_rows = conn.execute(
            f"""
            SELECT ({sport_expression}) AS sport_id, COUNT(*) AS matches
            FROM matches_history
            WHERE {' AND '.join(summary_conditions)}
            GROUP BY ({sport_expression})
            """,
            date_filter_params,
        ).fetchall()
        total_db_all = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM matches_history
                WHERE UPPER(status) = 'FINISHED'
                  AND final_score1 IS NOT NULL AND final_score2 IS NOT NULL
                  AND ({sport_expression}) IN (1, 2, 4)
                """
            ).fetchone()[0]
        )
        summary = {1: 0, 2: 0, 4: 0, 5: 0}
        for row in summary_rows:
            sid_key = int(row["sport_id"])
            summary[sid_key] = int(row["matches"])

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
            "half_time_score1",
            "half_time_score2",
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
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        has_archive = "finished_matches_archive" in tables
        archive_cols = (
            ", COALESCE((SELECT a.trained_flag FROM finished_matches_archive a WHERE a.game_id = matches_history.game_id), 0) AS trained_flag"
            ", (SELECT a.archived_at FROM finished_matches_archive a WHERE a.game_id = matches_history.game_id) AS archived_at"
            if has_archive
            else ", 0 AS trained_flag, NULL AS archived_at"
        )
        order_start = "COALESCE(start_ts, 0)" if "start_ts" in columns else "0"
        order_updated = "updated_at" if "updated_at" in columns else "''"
        rows = conn.execute(
            f"""
            SELECT {select_columns}{archive_cols}
            FROM matches_history
            WHERE {where_sql}
            ORDER BY ({sport_expression}) ASC, {order_start} DESC, {order_updated} DESC, game_id DESC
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
            start_iso = _format_start_time_iso(match.get("start_ts")) or _format_start_time_iso(match.get("updated_at"))
            if start_iso:
                match["start_time"] = start_iso
            match["day_bucket"] = _classify_day_bucket(
                match.get("start_ts"),
                match.get("updated_at"),
                bounds,
            )
        _apply_locked_team_logos(conn, matches)

        window_dates_obj = {
            "yesterday": bounds["yesterday_date"],
            "today": bounds["today_date"],
            "label": f"{bounds['yesterday_date']} → {bounds['today_date']}",
        }
        return {
            "matches": matches,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": (total + page_size - 1) // page_size,
            "window": norm_window,
            "window_dates": window_dates_obj,
            "next_midnight_iso": bounds["next_midnight_iso"],
            "summary": {
                "total": summary[1] + summary[2] + summary[4],
                "total_db_archived": total_db_all,
                "football": summary[1],
                "basketball": summary[4],
                "hockey": summary[2],
                "tennis": summary[5],
            },
        }


def get_dashboard_charts_data(db_path: Path | None = None) -> dict[str, Any]:
    """Calcule les séries temporelles et diagrammes pour le dashboard Web ORYX Sport."""
    target_db = Path(db_path) if db_path is not None else DB_PATH
    with closing(get_db_connection(target_db)) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        mh_cols = _table_columns(conn, "matches_history") if "matches_history" in tables else set()

        # 1. Évolution journalière des pronostics (14 derniers jours)
        daily_map: dict[str, dict[str, Any]] = {}
        if "sent_predictions" in tables:
            rows = conn.execute(
                """
                SELECT
                    SUBSTR(COALESCE(settled_at, sent_at), 1, 10) AS day_key,
                    prediction_status,
                    odds
                FROM sent_predictions
                WHERE delivery_status = 'SENT'
                  AND COALESCE(market_key, '') NOT LIKE 'total:11273:%'
                  AND COALESCE(market_key, '') NOT LIKE 'total:11274:%'
                ORDER BY COALESCE(settled_at, sent_at) ASC
                """
            ).fetchall()
            for r in rows:
                dkey = str(r["day_key"] or "").strip()
                if len(dkey) != 10:
                    continue
                bucket = daily_map.setdefault(
                    dkey,
                    {"date": dkey, "won": 0, "lost": 0, "pending": 0, "void": 0, "daily_profit": 0.0},
                )
                st = str(r["prediction_status"] or "PENDING").upper()
                odds_v = float(r["odds"] or 0.0)
                if st == "WON":
                    bucket["won"] += 1
                    bucket["daily_profit"] += max(0.0, odds_v - 1.0)
                elif st == "LOST":
                    bucket["lost"] += 1
                    bucket["daily_profit"] -= 1.0
                elif st == "VOID":
                    bucket["void"] += 1
                else:
                    bucket["pending"] += 1

        sorted_days = sorted(daily_map.keys())[-14:]
        cum_profit = 0.0
        daily_series: list[dict[str, Any]] = []
        for dkey in sorted_days:
            b = daily_map[dkey]
            decided = b["won"] + b["lost"]
            cum_profit = round(cum_profit + b["daily_profit"], 2)
            daily_series.append(
                {
                    "date": dkey,
                    "label": f"{dkey[8:10]}/{dkey[5:7]}",
                    "won": b["won"],
                    "lost": b["lost"],
                    "pending": b["pending"],
                    "total": b["won"] + b["lost"] + b["pending"],
                    "winrate_pct": round((b["won"] / decided) * 100.0, 1) if decided else None,
                    "daily_profit": round(b["daily_profit"], 2),
                    "cum_profit": cum_profit,
                }
            )

        # 2. Répartition par sport (Football=1, Basketball=4, Hockey sur glace=2)
        sport_stats: dict[int, dict[str, Any]] = {
            1: {"sport_id": 1, "sport_name": "Football", "icon": "⚽", "live": 0, "prematch": 0, "archived": 0, "won": 0, "lost": 0, "pending": 0, "profit": 0.0},
            4: {"sport_id": 4, "sport_name": "Basketball", "icon": "🏀", "live": 0, "prematch": 0, "archived": 0, "won": 0, "lost": 0, "pending": 0, "profit": 0.0},
            2: {"sport_id": 2, "sport_name": "Hockey sur glace", "icon": "🏒", "live": 0, "prematch": 0, "archived": 0, "won": 0, "lost": 0, "pending": 0, "profit": 0.0},
        }
        if "matches_history" in tables:
            sid_col = "sport_id" if "sport_id" in mh_cols else "NULL"
            sname_col = "sport_name" if "sport_name" in mh_cols else "''"
            m_rows = conn.execute(
                f"SELECT game_id, {sid_col} AS sport_id, {sname_col} AS sport_name, UPPER(status) AS st, updated_at FROM matches_history"
            ).fetchall()
            for mr in m_rows:
                sid, _, _ = _sport_meta(mr["game_id"], mr["sport_id"], mr["sport_name"])
                if sid not in sport_stats:
                    continue
                st = str(mr["st"] or "")
                if st == "FINISHED":
                    sport_stats[sid]["archived"] += 1
                elif st == "LIVE":
                    sport_stats[sid]["live"] += 1
                elif st == "PRE-MATCH":
                    sport_stats[sid]["prematch"] += 1

        if "sent_predictions" in tables:
            sid_col = "mh.sport_id" if "sport_id" in mh_cols else "NULL"
            sname_col = "mh.sport_name" if "sport_name" in mh_cols else "''"
            p_rows = conn.execute(
                f"""
                SELECT sp.game_id, {sid_col} AS sport_id, {sname_col} AS sport_name,
                       sp.prediction_status, sp.odds
                FROM sent_predictions sp
                LEFT JOIN matches_history mh ON sp.game_id = mh.game_id
                WHERE sp.delivery_status = 'SENT'
                  AND COALESCE(sp.market_key, '') NOT LIKE 'total:11273:%'
                  AND COALESCE(sp.market_key, '') NOT LIKE 'total:11274:%'
                """
            ).fetchall()
            for pr in p_rows:
                sid, _, _ = _sport_meta(pr["game_id"], pr["sport_id"], pr["sport_name"])
                if sid not in sport_stats:
                    continue
                st = str(pr["prediction_status"] or "PENDING").upper()
                odds_v = float(pr["odds"] or 0.0)
                if st == "WON":
                    sport_stats[sid]["won"] += 1
                    sport_stats[sid]["profit"] += max(0.0, odds_v - 1.0)
                elif st == "LOST":
                    sport_stats[sid]["lost"] += 1
                    sport_stats[sid]["profit"] -= 1.0
                elif st == "PENDING":
                    sport_stats[sid]["pending"] += 1

        by_sport: list[dict[str, Any]] = []
        total_won = total_lost = total_pending = 0
        for sid in (1, 4, 2):
            s = sport_stats[sid]
            decided = s["won"] + s["lost"]
            s["winrate_pct"] = round((s["won"] / decided) * 100.0, 1) if decided else 0.0
            s["profit"] = round(s["profit"], 2)
            s["total_predictions"] = s["won"] + s["lost"] + s["pending"]
            total_won += s["won"]
            total_lost += s["lost"]
            total_pending += s["pending"]
            by_sport.append(s)

    return {
        "daily_predictions": daily_series,
        "by_sport": by_sport,
        "status_breakdown": {
            "won": total_won,
            "lost": total_lost,
            "pending": total_pending,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def get_ai_analyses_history(
    limit: int = 25,
    db_path: Path | None = None,
    *,
    approved_only: bool = False,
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
        has_start_ts = "start_ts" in mh_cols
        extra_cols = []
        if has_start_ts:
            extra_cols.append("mh.start_ts")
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

        where_clause = "WHERE ah.approved = 1" if approved_only else ""
        rows = conn.execute(
            f"""
            SELECT
                ah.game_id, ah.phase, ah.approved, ah.market_key, ah.reason,
                ah.review_json, ah.updated_at,
                mh.team1, mh.team2, mh.match_number, mh.status AS match_status{extra_sql}
            FROM ai_analysis_history ah
            LEFT JOIN matches_history mh ON ah.game_id = mh.game_id
            {where_clause}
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
            deep_analysis: dict[str, Any] | None = None
            web_intel: dict[str, Any] | None = None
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
                        raw_deep = parsed.get("deep_analysis")
                        if isinstance(raw_deep, dict):
                            deep_analysis = raw_deep
                        raw_web = parsed.get("web_intel")
                        if isinstance(raw_web, dict):
                            web_intel = raw_web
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
                    "start_ts": item.get("start_ts"),
                    "start_time": _format_start_time_iso(item.get("start_ts"))
                    or _format_start_time_iso(item.get("updated_at")),
                    "approved": bool(item.get("approved")),
                    "market_key": item.get("market_key"),
                    "market_label": decision_label,
                    "odds": round(float(decision_odds), 3) if isinstance(decision_odds, (int, float)) else None,
                    "confidence_pct": round(float(decision_conf), 1) if isinstance(decision_conf, (int, float)) else None,
                    "reason": item.get("reason") or "",
                    "motif_abstention": abstention_motif,
                    "context_lines": context_lines,
                    "deep_analysis": deep_analysis,
                    "web_intel": web_intel,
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
    native_status = get_native_engine_status()
    api_football_key = bool(os.getenv("API_FOOTBALL_KEY", "").strip())
    thesportsdb_custom = bool(os.getenv("THESPORTSDB_API_KEY", "").strip())
    cloud_llms = [
        name
        for env_key, name in (
            ("GEMINI_API_KEY", "Gemini"),
            ("GROQ_API_KEY", "Groq"),
            ("OPENAI_API_KEY", "OpenAI"),
            ("ANTHROPIC_API_KEY", "Anthropic"),
        )
        if os.getenv(env_key, "").strip()
    ]
    result = {
        "apis": [
            {
                "id": "xbet",
                "name": "1xBet Live/Line",
                "status": "connected" if xbet_info["fresh"] else ("configured" if os.getenv("FEED_API_URL") else "missing"),
                "detail": f"{xbet_info['recent_count']} match(s) récents (collecte multi-sports)",
                "updated_at": xbet_info["updated_at"],
            },
            {
                "id": "espn",
                "name": "ESPN Multi-Sports",
                "status": espn_status,
                "detail": (
                    f"Classements, blessures, forme & logos actifs · {espn_info['recent_count']} match(s)"
                    if espn_status == "connected"
                    else "Connexion ESPN indisponible"
                ),
                "updated_at": espn_info["updated_at"],
            },
            {
                "id": "api_football",
                "name": "API-Football v3",
                "status": "connected" if api_football_key else "standby",
                "detail": (
                    "Clé active : blessures, statistiques, cartons/VAR & blasons officiels"
                    if api_football_key
                    else "Clé API_FOOTBALL_KEY optionnelle non définie"
                ),
            },
            {
                "id": "livescore",
                "name": "LiveScore Résultats",
                "status": "connected",
                "detail": "Réconciliation automatique des scores finaux et mi-temps",
            },
            {
                "id": "open_meteo",
                "name": "Open-Meteo Météo",
                "status": "connected",
                "detail": "Météo des stades (vent, pluie, température) intégrée au contexte Foot",
            },
            {
                "id": "eventsstat",
                "name": "EventsStat & TheSportsDB",
                "status": "connected",
                "detail": (
                    "H2H pré-match + blasons officiels (clé TheSportsDB personnalisée active)"
                    if thesportsdb_custom
                    else "H2H pré-match + blasons officiels (TheSportsDB public actif)"
                ),
            },
            *ai_providers.values(),
            {
                "id": "cloud_llm",
                "name": "Modèles IA Cloud",
                "status": "connected" if cloud_llms else "standby",
                "detail": (
                    "Actif(s) : " + ", ".join(cloud_llms)
                    if cloud_llms
                    else "Mode 100 % autonome local (aucune clé Cloud requise)"
                ),
            },
            {
                "id": "native_rust_core",
                "name": "Noyau Natif Rust (FFI)",
                "status": "connected" if native_status.get("rust_active") else "standby",
                "detail": (
                    "Accélérateur natif Rust actif (Monte Carlo · Poisson · Cosinus)"
                    if native_status.get("rust_active")
                    else "Source native prête · repli Python actif (compilez avec cargo build --release)"
                ),
            },
            {
                "id": "team_logos",
                "name": "API Logos Équipes",
                "status": "connected",
                "detail": "ESPN · TheSportsDB · API-Football · 1xBet CDN (filtrage placeholders + FR→EN)",
            },
            {
                "id": "terminat_ai_api",
                "name": "API ORYX Assistance v1",
                "status": "connected",
                "detail": "App dédiée /oryx-assistance · REST /api/v1/oryx-assistance/*",
            },
            {
                "id": "telegram",
                "name": "Telegram Bot",
                "status": "connected" if telegram_ok else "missing",
                "detail": "Signaux & commandes actifs" if telegram_ok else "Token manquant",
            },
        ]
    }
    _API_HEALTH_CACHE = result
    _API_HEALTH_CACHE_AT = now
    return dict(result)
