#!/usr/bin/env python3
"""
Serveur Web Dashboard en Direct pour ORYX SPORT
Fournit une interface web moderne, responsive et temps réel pour suivre les pronostics en direct.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from aiohttp import web

import dashboard_data as _dashboard_data
import coupons as _coupons
import team_logo_service as _team_logo_service
from collector import MatchHistoryRepository
from colab_ollama_bridge import (
    COLAB_NOTEBOOK_PATH,
    ask_colab_ollama_analysis,
    probe_colab_ollama,
    save_colab_bridge_config,
)
from external_training_hub import (
    KAGGLE_NOTEBOOK_PATH,
    get_training_hub_status,
    ingest_huggingface_dataset,
    ingest_local_kaggle_csvs,
    ingest_public_kaggle_football_data,
)
from oryx_cpp_bridge import get_cpp_engine_status
from oryx_native_bridge import get_native_engine_status
from pc_security_guardian import (
    get_pc_live_status,
    run_security_audit,
    scan_local_file_security,
    trigger_defender_quick_scan,
)
from my_ai_brain import TerminatAI
from overnight_trainer import get_overnight_status, run_overnight_cycle
from oryx_assistance_service import OryxAssistanceEngine
from team_web_intel import fetch_match_web_intelligence
from terminat_ai_api import TerminatAIAPIService

DB_PATH = _dashboard_data.DB_PATH
FONT_ASSETS = {
    "NotoFlags.woff2": Path(__file__).with_name("assets") / "fonts" / "NotoFlags.woff2",
    "RobotoVariable.woff2": Path(__file__).with_name("assets") / "fonts" / "RobotoVariable.woff2",
}
FONT_ASSET_PATHS = {f"/assets/fonts/{name}" for name in FONT_ASSETS}
PWA_ICON_PATH = "/assets/terminattrader.svg"
PWA_ICON_ASSET = Path(__file__).with_name("assets") / "terminattrader.svg"
TERMINAT_APP_HTML_PATH = Path(__file__).with_name("terminat_ai_app.html")
TERMINAT_LOGO_PATH = "/assets/terminat_ai_logo.svg"
TERMINAT_LOGO_ASSET = Path(__file__).with_name("assets") / "terminat_ai_logo.svg"
ORYX_ASSISTANCE_HTML_PATH = Path(__file__).with_name("oryx_assistance_app.html")
ORYX_ASSISTANCE_LOGO_PATH = "/assets/oryx_assistance_logo.svg"
ORYX_ASSISTANCE_LOGO_ASSET = Path(__file__).with_name("assets") / "oryx_assistance_logo.svg"
PORT = int(os.environ.get("PORT", 8080))
DASHBOARD_USERNAME_KEY = "DASHBOARD_USERNAME"
DASHBOARD_PASSWORD_KEY = "DASHBOARD_PASSWORD"
SESSION_COOKIE_NAME = "terminat_ai_session"
SESSION_DURATION_SECONDS = 12 * 60 * 60
DASHBOARD_USERNAME_APP_KEY = web.AppKey[str]("dashboard_username", str)
DASHBOARD_PASSWORD_APP_KEY = web.AppKey[str]("dashboard_password", str)
DASHBOARD_SESSIONS_APP_KEY = web.AppKey[dict[str, float]]("dashboard_sessions", dict)


def _dashboard_credentials(env_path: Path | None = None) -> tuple[str | None, str | None]:
    if env_path is None:
        env_path = Path(__file__).with_name(".env")
    file_values: dict[str, str] = {}
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.partition("=")
            name = name.strip()
            if separator and name in (DASHBOARD_USERNAME_KEY, DASHBOARD_PASSWORD_KEY):
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                file_values[name] = value

    def get_value(name: str) -> str | None:
        value = os.environ.get(name, file_values.get(name))
        return value if value else None

    return get_value(DASHBOARD_USERNAME_KEY), get_value(DASHBOARD_PASSWORD_KEY)


def _is_oryx_assistance_public_path(path: str) -> bool:
    """Autorise l'accès libre à ORYX Assistance et aux endpoints d'auth JSON."""
    if path in {
        "/oryx-assistance",
        "/oryx-assistance/",
        "/terminat-ai",
        "/terminat-ai/",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/logout",
    }:
        return True
    if path in {"/api/v1/oryx-assistance/train", "/api/v1/terminat/train"}:
        return False
    return path.startswith(("/api/v1/oryx-assistance/", "/api/v1/terminat/"))


def _is_localhost_request(request: web.Request) -> bool:
    remote = str(request.remote or "").strip().lower()
    return remote in {"127.0.0.1", "::1", "localhost"}


def _is_authenticated_session(request: web.Request) -> bool:
    sessions = request.app[DASHBOARD_SESSIONS_APP_KEY]
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    expires_at = sessions.get(session_token) if session_token else None
    if expires_at is not None and expires_at > time.time():
        return True
    if session_token:
        sessions.pop(session_token, None)
    return False


def _create_session_token(request: web.Request) -> str:
    now = time.time()
    sessions = request.app[DASHBOARD_SESSIONS_APP_KEY]
    for token, expires_at in tuple(sessions.items()):
        if expires_at <= now:
            del sessions[token]
    token = secrets.token_urlsafe(32)
    sessions[token] = now + SESSION_DURATION_SECONDS
    return token


def _dashboard_auth_middleware():
    @web.middleware
    async def middleware(request: web.Request, handler):
        username = request.app[DASHBOARD_USERNAME_APP_KEY]
        password = request.app[DASHBOARD_PASSWORD_APP_KEY]

        if request.path in FONT_ASSET_PATHS or request.path in {
            PWA_ICON_PATH,
            TERMINAT_LOGO_PATH,
            ORYX_ASSISTANCE_LOGO_PATH,
            "/healthz",
        }:
            return await handler(request)

        if request.path == "/login":
            if not username or not password:
                return _login_response(
                    "Authentification du tableau de bord non configurée.",
                    status=503,
                )
            return await handler(request)
        if request.path in {
            "/manifest.webmanifest",
            "/terminat-ai/manifest.webmanifest",
            "/oryx-assistance/manifest.webmanifest",
            "/sw.js",
        }:
            return await handler(request)
        if _is_oryx_assistance_public_path(request.path):
            return await handler(request)
        if request.path.startswith(("/api/v1/terminat/", "/api/v1/oryx-assistance/")):
            api_token = os.environ.get("API_BEARER_TOKEN", "").strip()
            auth_header = request.headers.get("Authorization", "").strip()
            if (
                api_token
                and auth_header.startswith("Bearer ")
                and hmac.compare_digest(
                    auth_header[7:].strip().encode("utf-8"),
                    api_token.encode("utf-8"),
                )
            ):
                return await handler(request)
        if not username or not password:
            if request.path.startswith("/api/"):
                return web.json_response(
                    {"error": "Authentification du tableau de bord non configurée"},
                    status=503,
                    headers={"Cache-Control": "no-store"},
                )
            return web.Response(
                status=503,
                text="Dashboard authentication is not configured.",
            )

        if _is_authenticated_session(request):
            return await handler(request)

        if request.path.startswith("/api/"):
            return web.json_response(
                {"error": "Authentification requise"},
                status=401,
                headers={"Cache-Control": "no-store"},
            )
        return web.Response(status=303, headers={"Location": "/login"})

    return middleware


def get_db_connection():
    return _dashboard_data.get_db_connection(DB_PATH)


def calculate_metrics() -> dict[str, Any]:
    return _dashboard_data.calculate_metrics(DB_PATH)


def get_latest_prediction() -> dict[str, Any] | None:
    return _dashboard_data.get_latest_prediction(DB_PATH)


def get_predictions_history(limit: int = 100) -> list[dict[str, Any]]:
    return _dashboard_data.get_predictions_history(limit, DB_PATH)


def get_finished_matches(
    *,
    page: int = 1,
    page_size: int = 25,
    sport_id: int | None = None,
    search: str = "",
    day_window: str = "yesterday_today",
) -> dict[str, Any]:
    return _dashboard_data.get_finished_matches(
        page=page,
        page_size=page_size,
        sport_id=sport_id,
        search=search,
        day_window=day_window,
        db_path=DB_PATH,
    )


def get_live_feed(*, approved_only: bool = True) -> dict[str, Any]:
    return _dashboard_data.get_live_feed(db_path=DB_PATH, approved_only=approved_only)


def get_ai_analyses_history(
    limit: int = 25, *, approved_only: bool = True
) -> list[dict[str, Any]]:
    return _dashboard_data.get_ai_analyses_history(
        limit, DB_PATH, approved_only=approved_only
    )


def get_api_health_status() -> dict[str, Any]:
    return _dashboard_data.get_api_health_status(DB_PATH)


async def oryx_dashboard(request: web.Request) -> web.Response:
    dashboard_path = Path(__file__).with_name("oryx_dashboard.html")
    return web.FileResponse(
        dashboard_path,
        headers={"Content-Type": "text/html; charset=utf-8"},
    )


async def api_charts(request: web.Request) -> web.Response:
    """Retourne les séries temporelles et diagrammes matchs/pronostics pour le dashboard."""
    payload = await asyncio.to_thread(_dashboard_data.get_dashboard_charts_data, DB_PATH)
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def api_stats(request: web.Request) -> web.Response:
    metrics, latest = await asyncio.gather(
        asyncio.to_thread(calculate_metrics),
        asyncio.to_thread(get_latest_prediction),
    )
    return web.json_response({
        "metrics": metrics,
        "latest": latest,
    }, headers={"Cache-Control": "no-store"})


def _parse_strict_json_int(
    value: Any,
    *,
    field_name: str,
    min_value: int = 0,
) -> tuple[int | None, str | None]:
    """Valide qu'une valeur JSON est un vrai entier (rejette bool, float, chaîne, négatif)."""
    if type(value) is not int:
        return None, f"{field_name} doit être un entier JSON valide (bool, décimal et chaîne refusés)."
    if value < min_value:
        return None, f"{field_name} doit être supérieur ou égal à {min_value}."
    return value, None


def _parse_bounded_query_int(
    request: web.Request,
    name: str,
    *,
    default: int,
    min_value: int = 1,
    max_value: int = 500,
) -> tuple[int | None, str | None]:
    """Valide et borne un paramètre entier de query string."""
    raw = request.query.get(name)
    if raw is None or raw.strip() == "":
        return default, None
    raw_clean = raw.strip()
    try:
        parsed = int(raw_clean)
    except ValueError:
        return None, f"Le paramètre '{name}' doit être un entier entre {min_value} et {max_value}."
    if parsed < min_value or parsed > max_value:
        return None, f"Le paramètre '{name}' doit être compris entre {min_value} et {max_value}."
    return parsed, None


async def api_history(request: web.Request) -> web.Response:
    limit, err = _parse_bounded_query_int(request, "limit", default=100, min_value=1, max_value=500)
    if err is not None:
        return web.json_response({"error": err}, status=400, headers={"Cache-Control": "no-store"})
    history = await asyncio.to_thread(get_predictions_history, limit)
    return web.json_response(history, headers={"Cache-Control": "no-store"})


async def api_prediction_results(request: web.Request) -> web.Response:
    """Retourne les pronostics Validés / Perdus (Hier & Aujourd'hui par défaut, renouvelés après minuit)."""
    status = request.query.get("status", "all").strip()
    sport = request.query.get("sport", "all").strip()
    day_window = request.query.get("window", "yesterday_today").strip() or "yesterday_today"
    limit, err = _parse_bounded_query_int(request, "limit", default=200, min_value=1, max_value=500)
    if err is not None:
        return web.json_response({"error": err}, status=400, headers={"Cache-Control": "no-store"})
    payload = await asyncio.to_thread(
        _dashboard_data.get_prediction_results_db,
        status=status,
        sport=sport,
        day_window=day_window,
        limit=limit,
        db_path=DB_PATH,
    )
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def api_prediction_results_sync(request: web.Request) -> web.Response:
    """Règle automatiquement les pronostics terminés multi-sources et synchronise `prediction_results_db`."""
    def _sync() -> dict[str, Any]:
        auto_report: dict[str, Any] = {}
        try:
            from auto_result_settler import auto_reconcile_pending_results

            raw_report = auto_reconcile_pending_results(DB_PATH, force=True)
            auto_report = {
                k: v
                for k, v in raw_report.items()
                if k != "newly_settled_predictions"
            }
        except Exception as exc:
            auto_report = {"error": str(exc)}

        repo = MatchHistoryRepository(DB_PATH)
        try:
            archive = repo.archive_finished_matches()
            summary = repo.sync_settled_predictions_db()
        finally:
            repo.close()
        return {
            "ok": True,
            "auto_reconcile": auto_report,
            "archive": archive,
            "summary": summary,
        }

    res = await asyncio.to_thread(_sync)
    return web.json_response(res, headers={"Cache-Control": "no-store"})


async def api_prediction_results_settle(request: web.Request) -> web.Response:
    """Permet de marquer un pronostic en VALIDÉ (WON) ou PERDU (LOST) et de le sauvegarder en BDD."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "JSON invalide"}, status=400, headers={"Cache-Control": "no-store"})
    if not isinstance(body, dict):
        return web.json_response({"error": "Objet JSON attendu"}, status=400, headers={"Cache-Control": "no-store"})
    pred_id_int, pred_err = _parse_strict_json_int(
        body.get("prediction_id"), field_name="prediction_id", min_value=1
    )
    if pred_err is not None:
        return web.json_response({"error": pred_err}, status=400, headers={"Cache-Control": "no-store"})

    raw_outcome = body.get("outcome")
    outcome = raw_outcome.strip().upper() if isinstance(raw_outcome, str) else ""
    if outcome not in ("WON", "LOST", "VOID"):
        return web.json_response(
            {"error": "outcome doit valoir WON, LOST ou VOID."},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    score1_val = body.get("score1")
    score2_val = body.get("score2")
    if score1_val is not None:
        score1_val, s1_err = _parse_strict_json_int(score1_val, field_name="score1", min_value=0)
        if s1_err is not None:
            return web.json_response({"error": s1_err}, status=400, headers={"Cache-Control": "no-store"})
    if score2_val is not None:
        score2_val, s2_err = _parse_strict_json_int(score2_val, field_name="score2", min_value=0)
        if s2_err is not None:
            return web.json_response({"error": s2_err}, status=400, headers={"Cache-Control": "no-store"})

    def _settle() -> dict[str, Any]:
        repo = MatchHistoryRepository(DB_PATH)
        try:
            return repo.manual_settle_prediction(
                pred_id_int,
                outcome,
                score1=score1_val,
                score2=score2_val,
            )
        finally:
            repo.close()

    try:
        res = await asyncio.to_thread(_settle)
    except (ValueError, LookupError) as exc:
        return web.json_response({"error": str(exc)}, status=400, headers={"Cache-Control": "no-store"})
    return web.json_response(res, headers={"Cache-Control": "no-store"})


async def api_coupons(request: web.Request) -> web.Response:
    history = await asyncio.to_thread(get_predictions_history, 150)
    coupon_list = await asyncio.to_thread(_coupons.construire_avec_suivi, history, DB_PATH)
    return web.json_response(coupon_list, headers={"Cache-Control": "no-store"})


async def api_coupons_rotate(request: web.Request) -> web.Response:
    """Archive les coupons en cours (avec leur bilan Validé/Perdu) et génère de nouveaux coupons."""
    history = await asyncio.to_thread(get_predictions_history, 150)
    coupon_list = await asyncio.to_thread(_coupons.rotate_coupons, history, DB_PATH)
    return web.json_response(coupon_list, headers={"Cache-Control": "no-store"})


async def api_coupons_settle_leg(request: web.Request) -> web.Response:
    """Marque un match d'un coupon comme VALIDÉ (WON) ou PERDU (LOST) et remplace le coupon s'il est terminé."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "JSON invalide"}, status=400, headers={"Cache-Control": "no-store"})
    if not isinstance(body, dict):
        return web.json_response({"error": "Objet JSON attendu"}, status=400, headers={"Cache-Control": "no-store"})
    raw_key = body.get("coupon_key")
    coupon_key = raw_key.strip() if isinstance(raw_key, str) else ""
    if not coupon_key or len(coupon_key) > 128:
        return web.json_response(
            {"error": "coupon_key requis (chaîne non vide de 128 caractères maximum)."},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    raw_outcome = body.get("outcome")
    outcome = raw_outcome.strip().upper() if isinstance(raw_outcome, str) else ""
    if outcome not in ("WON", "LOST", "VOID"):
        return web.json_response(
            {"error": "outcome doit valoir WON, LOST ou VOID."},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    leg_index, leg_err = _parse_strict_json_int(
        body.get("leg_index"), field_name="leg_index", min_value=0
    )
    if leg_err is not None:
        return web.json_response({"error": leg_err}, status=400, headers={"Cache-Control": "no-store"})

    try:
        result = await asyncio.to_thread(
            _coupons.settle_coupon_leg, coupon_key, leg_index, outcome, DB_PATH
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400, headers={"Cache-Control": "no-store"})
    history = await asyncio.to_thread(get_predictions_history, 150)
    updated_coupons = await asyncio.to_thread(_coupons.construire_avec_suivi, history, DB_PATH)
    return web.json_response(
        {"result": result, "coupons": updated_coupons},
        headers={"Cache-Control": "no-store"},
    )


async def coupons_page(request: web.Request) -> web.Response:
    history = await asyncio.to_thread(get_predictions_history, 150)
    coupon_list = await asyncio.to_thread(_coupons.construire_avec_suivi, history, DB_PATH)
    return web.Response(
        text=_coupons.page(coupon_list),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def api_matches(request: web.Request) -> web.Response:
    approved_only = request.query.get("all", "").strip() != "1"
    feed = await asyncio.to_thread(get_live_feed, approved_only=approved_only)
    return web.json_response(feed, headers={"Cache-Control": "no-store"})


async def api_finished_matches(request: web.Request) -> web.Response:
    page, page_err = _parse_bounded_query_int(request, "page", default=1, min_value=1, max_value=10000)
    if page_err is not None:
        return web.json_response({"error": page_err}, status=400, headers={"Cache-Control": "no-store"})
    page_size, ps_err = _parse_bounded_query_int(request, "page_size", default=25, min_value=1, max_value=200)
    if ps_err is not None:
        return web.json_response({"error": ps_err}, status=400, headers={"Cache-Control": "no-store"})

    sport_value = request.query.get("sport", "").strip()
    if sport_value in ("", "all"):
        sport_id = None
    else:
        try:
            sport_id = int(sport_value)
        except ValueError:
            return web.json_response(
                {"error": "sport doit valoir 1, 2, 4 ou all."},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        if sport_id not in (1, 2, 4, 5):
            return web.json_response(
                {"error": "sport doit valoir 1, 2, 4 ou all."},
                status=400,
                headers={"Cache-Control": "no-store"},
            )

    day_window = request.query.get("window", "yesterday_today").strip() or "yesterday_today"
    matches = await asyncio.to_thread(
        get_finished_matches,
        page=page,
        page_size=page_size,
        sport_id=sport_id,
        search=request.query.get("q", ""),
        day_window=day_window,
    )
    return web.json_response(
        matches,
        headers={"Cache-Control": "no-store"},
    )


async def api_analyses(request: web.Request) -> web.Response:
    limit, err = _parse_bounded_query_int(request, "limit", default=25, min_value=1, max_value=500)
    if err is not None:
        return web.json_response({"error": err}, status=400, headers={"Cache-Control": "no-store"})
    approved_only = request.query.get("all", "").strip() != "1"
    analyses = await asyncio.to_thread(
        get_ai_analyses_history, limit, approved_only=approved_only
    )
    return web.json_response(
        analyses,
        headers={"Cache-Control": "no-store"},
    )


async def api_health(request: web.Request) -> web.Response:
    health = await asyncio.to_thread(get_api_health_status)
    return web.json_response(
        health,
        headers={"Cache-Control": "no-store"},
    )


async def api_terminat_brain(request: web.Request) -> web.Response:
    """Retourne les métriques scientifiques d'auto-apprentissage de Terminat-AI."""
    def _load_diag() -> dict[str, Any]:
        brain = TerminatAI(db_path=DB_PATH)
        return brain.get_brain_diagnostics()

    diagnostics = await asyncio.to_thread(_load_diag)
    return web.json_response(diagnostics, headers={"Cache-Control": "no-store"})


async def api_terminat_train(request: web.Request) -> web.Response:
    """Archive les matchs terminés en BDD puis entraîne Terminat-AI (Scores Exacts + Marchés)."""
    def _run_train() -> dict[str, Any]:
        repo = MatchHistoryRepository(DB_PATH)
        try:
            archive = repo.archive_finished_matches()
        finally:
            repo.close()
        brain = TerminatAI(db_path=DB_PATH)
        trained = brain.maybe_train(force=True)
        return {
            "trained": trained,
            "archive": archive,
            "diagnostics": brain.get_brain_diagnostics(),
        }

    result = await asyncio.to_thread(_run_train)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_overnight_status(request: web.Request) -> web.Response:
    """Retourne l'état du mode entraînement autonome 1xBet et des sauvegardes BDD."""
    status = await asyncio.to_thread(get_overnight_status, DB_PATH)
    return web.json_response(status, headers={"Cache-Control": "no-store"})


async def api_overnight_run(request: web.Request) -> web.Response:
    """Déclenche immédiatement un cycle complet 1xBet (archive + paper-trading + entraînement + backup BDD)."""
    result = await asyncio.to_thread(run_overnight_cycle, DB_PATH, do_backup=True)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_terminat_deep_check(request: web.Request) -> web.Response:
    """Lance une recherche Google News + analyse approfondie BDD/Neurones sur une affiche."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    team1 = str(payload.get("team1") or "").strip()
    team2 = str(payload.get("team2") or "").strip()
    sport = str(payload.get("sport") or "football").strip()
    league = str(payload.get("league") or "").strip()
    if not team1 or not team2:
        return web.json_response(
            {"error": "Précisez team1 et team2."},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    def _run_deep() -> dict[str, Any]:
        web_data = fetch_match_web_intelligence(
            team1, team2, sport=sport, league=league, db_path=DB_PATH
        )
        brain = TerminatAI(db_path=DB_PATH)
        matchup = brain.analyze_matchup(team1, team2)
        ollama_analysis = None
        try:
            prompt = (
                f"Analyse approfondie du match {team1} vs {team2} ({sport}, {league or 'compétition'}). "
                f"Matchs en base : {team1} ({matchup['team1'].get('matches', 0)} m.), "
                f"{team2} ({matchup['team2'].get('matches', 0)} m.), H2H : {matchup['h2h'].get('matches_played', 0)}. "
                f"Actualités Google : {' | '.join((web_data.get('summary_lines') or [])[:3]) or 'aucune alerte'}. "
                "Fais une synthèse en 3 points concis (forces, risques, type de marché cohérent) sans inventer de faits."
            )
            ollama_analysis = ask_colab_ollama_analysis(
                prompt,
                system_prompt="Analyste sportif quantitatif rigoureux en français.",
                timeout=18.0,
            )
        except Exception:
            ollama_analysis = None
        return {
            "team1": team1,
            "team2": team2,
            "sport": sport,
            "web_intel": web_data,
            "matchup": matchup,
            "neural_network": brain.neural_net.get_diagnostics() if brain.neural_net else {},
            "ollama_analysis": ollama_analysis,
        }

    result = await asyncio.to_thread(_run_deep)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_colab_status(request: web.Request) -> web.Response:
    """Retourne l'état en direct du pont Google Colab GPU + Ollama."""
    status = await asyncio.to_thread(probe_colab_ollama, use_cache=False)
    return web.json_response(status, headers={"Cache-Control": "no-store"})


async def api_colab_config(request: web.Request) -> web.Response:
    """Configure à chaud l'URL Google Colab + modèle Ollama et teste la connexion."""
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "JSON invalide"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Objet JSON attendu"}, status=400)
    url = str(payload.get("colab_ollama_url") or "").strip()
    model = str(payload.get("preferred_model") or "qwen2.5:7b").strip()
    enabled = payload.get("enabled", True) is not False

    def _save_and_probe() -> dict[str, Any]:
        save_colab_bridge_config(
            colab_ollama_url=url,
            preferred_model=model,
            enabled=enabled,
        )
        return probe_colab_ollama(use_cache=False)

    status = await asyncio.to_thread(_save_and_probe)
    return web.json_response(status, headers={"Cache-Control": "no-store"})


async def api_colab_notebook(request: web.Request) -> web.StreamResponse:
    """Télécharge le notebook Google Colab GPU + Ollama prêt à l'emploi."""
    if not COLAB_NOTEBOOK_PATH.is_file():
        raise web.HTTPNotFound(text="Notebook Colab introuvable.")
    return web.FileResponse(
        COLAB_NOTEBOOK_PATH,
        headers={
            "Content-Type": "application/x-ipynb+json",
            "Content-Disposition": 'attachment; filename="colab_terminat_lab.ipynb"',
            "Cache-Control": "no-store",
        },
    )


async def api_training_hub_status(request: web.Request) -> web.Response:
    """Retourne l'état du Hub Kaggle / Hugging Face + moteurs natifs C++17 & Rust."""
    def _build() -> dict[str, Any]:
        hub = get_training_hub_status(DB_PATH)
        hub["cpp_engine"] = get_cpp_engine_status()
        hub["rust_engine"] = get_native_engine_status()
        return hub

    data = await asyncio.to_thread(_build)
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def api_training_hub_ingest(request: web.Request) -> web.Response:
    """Ingère des matchs Kaggle / Football-Data / Hugging Face puis ré-entraîne Terminat-Net."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    source_mode = str(payload.get("mode") or "public_kaggle").strip().lower()
    hf_dataset = str(payload.get("hf_dataset") or "").strip()

    def _run_ingest() -> dict[str, Any]:
        if source_mode == "local_csv":
            ing = ingest_local_kaggle_csvs(DB_PATH)
        elif source_mode == "huggingface":
            ing = ingest_huggingface_dataset(hf_dataset, db_path=DB_PATH)
        else:
            ing = ingest_public_kaggle_football_data(DB_PATH, max_leagues=6)

        repo = MatchHistoryRepository(DB_PATH)
        try:
            archive = repo.archive_finished_matches()
        finally:
            repo.close()
        brain = TerminatAI(db_path=DB_PATH)
        brain.maybe_train(force=True)
        return {
            "ingestion": ing,
            "archive": archive,
            "neural_network": brain.neural_net.get_diagnostics() if brain.neural_net else {},
            "hub": get_training_hub_status(DB_PATH),
        }

    result = await asyncio.to_thread(_run_ingest)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_training_hub_kaggle_notebook(request: web.Request) -> web.StreamResponse:
    """Télécharge le notebook Kaggle GPU + Hugging Face prêt à l'emploi."""
    if not KAGGLE_NOTEBOOK_PATH.is_file():
        raise web.HTTPNotFound(text="Notebook Kaggle introuvable.")
    return web.FileResponse(
        KAGGLE_NOTEBOOK_PATH,
        headers={
            "Content-Type": "application/x-ipynb+json",
            "Content-Disposition": 'attachment; filename="kaggle_terminat_training.ipynb"',
            "Cache-Control": "no-store",
        },
    )


async def api_terminat_ask(request: web.Request) -> web.Response:
    """Interroge Terminat-AI Pro (base interne + recherche Web multi-sources)."""
    try:
        payload = await request.json()
    except Exception:
        return web.json_response(
            {"error": "Corps JSON invalide"},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    if not isinstance(payload, dict):
        return web.json_response(
            {"error": "Objet JSON attendu"},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    question = str(payload.get("question") or "").strip()
    if not question:
        return web.json_response(
            {"error": "Veuillez saisir une question."},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    if len(question) > 6000:
        question = question[:6000]
    use_web = payload.get("web_search", True) is not False

    def _ask() -> dict[str, Any]:
        brain = TerminatAI(db_path=DB_PATH)
        engine = OryxAssistanceEngine(db_path=DB_PATH, brain=brain)
        return engine.answer(question, use_web=use_web, mode="general")

    result = await asyncio.to_thread(_ask)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_team_logo(request: web.Request) -> web.Response:
    """Résout l'URL de logo d'une équipe (1xBet, cache, ESPN, TheSportsDB)."""
    name = request.query.get("name", "").strip()
    if not name:
        raise web.HTTPBadRequest(text="Paramètre 'name' requis")
    sport = request.query.get("sport", "football").strip() or "football"
    logo_id = request.query.get("logo_id", "").strip() or None
    existing_url = request.query.get("url", "").strip() or None
    payload = await asyncio.to_thread(
        _team_logo_service.resolve_team_logo,
        name,
        sport=sport,
        logo_id=logo_id,
        existing_url=existing_url,
        db_path=DB_PATH,
    )
    return web.json_response(
        payload,
        headers={"Cache-Control": "private, max-age=3600"},
    )


async def api_team_logo_image(request: web.Request) -> web.Response:
    """Sert directement l'image du logo d'équipe avec cache et blason SVG de secours."""
    name = request.query.get("name", "").strip() or "Équipe"
    sport = request.query.get("sport", "football").strip() or "football"
    logo_id = request.query.get("logo_id", "").strip() or None
    existing_url = request.query.get("url", "").strip() or None
    body, content_type, source = await asyncio.to_thread(
        _team_logo_service.get_team_logo_image,
        name,
        sport=sport,
        logo_id=logo_id,
        existing_url=existing_url,
        db_path=DB_PATH,
    )
    return web.Response(
        body=body,
        content_type=content_type,
        headers={
            "Cache-Control": "private, max-age=86400",
            "X-Logo-Source": source,
        },
    )


async def font_asset(request: web.Request) -> web.FileResponse:
    asset_path = FONT_ASSETS.get(request.match_info["filename"])
    if asset_path is None:
        raise web.HTTPNotFound()
    return web.FileResponse(
        asset_path,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


LOGIN_HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="theme-color" content="#07111f">
    <title>Connexion · ORYX SPORT</title>
    <link rel="preload" href="/assets/fonts/RobotoVariable.woff2" as="font" type="font/woff2" crossorigin>
    <style>
        @font-face {
            font-family: 'Roboto';
            src: url('/assets/fonts/RobotoVariable.woff2') format('woff2');
            font-style: normal;
            font-weight: 100 900;
            font-display: swap;
        }

        @font-face {
            font-family: 'Noto Flags';
            src: url('/assets/fonts/NotoFlags.woff2') format('woff2');
            font-display: swap;
        }

        :root {
            color-scheme: dark;
            font-family: Roboto, "Noto Flags", "Segoe UI", Arial, sans-serif;
            background: #070e14;
            color: #eef4ff;
        }
        * { box-sizing: border-box; }
        body {
            min-height: 100vh;
            min-height: 100svh;
            margin: 0;
            display: grid;
            place-items: center;
            padding: 24px;
            overflow-x: hidden;
            overflow-y: auto;
            background:
                radial-gradient(ellipse at 18% 14%, rgba(78, 242, 184, .18), transparent 42%),
                radial-gradient(ellipse at 85% 84%, rgba(94, 184, 255, .15), transparent 40%),
                #070e14;
        }
        body::before, body::after {
            content: "";
            position: fixed;
            width: 340px;
            height: 340px;
            border: 1px solid rgba(148, 184, 210, .09);
            border-radius: 50%;
            pointer-events: none;
        }
        body::before { top: -190px; right: -120px; }
        body::after { bottom: -220px; left: -130px; width: 430px; height: 430px; }
        .login-card {
            width: min(100%, 430px);
            position: relative;
            padding: 38px;
            border: 1px solid rgba(148, 184, 210, .18);
            border-radius: 22px;
            background: linear-gradient(155deg, rgba(16, 28, 39, .96), rgba(9, 17, 25, .98));
            box-shadow: 0 28px 80px rgba(0, 0, 0, .55), inset 0 1px rgba(255,255,255,.05);
            backdrop-filter: blur(18px);
        }
        .brand { display: flex; align-items: center; gap: 13px; margin-bottom: 30px; }
        .brand-mark {
            width: 48px; height: 48px; display: grid; place-items: center;
            border-radius: 14px; overflow: hidden;
            border: 1px solid rgba(78, 242, 184, .32);
            background: #0b1620;
            box-shadow: 0 8px 26px rgba(78, 242, 184, .18);
        }
        .brand-mark img { width: 100%; height: 100%; object-fit: cover; display: block; }
        .brand-name { margin: 0; font-size: 1.12rem; letter-spacing: .01em; }
        .brand-caption { margin: 5px 0 0; color: #93a6bf; font-size: .78rem; }
        .eyebrow {
            margin: 0 0 10px; color: #67dfb2; font-size: .72rem;
            font-weight: 700; letter-spacing: .14em; text-transform: uppercase;
        }
        h2 { margin: 0; font-size: 1.8rem; letter-spacing: -.035em; }
        .intro { margin: 10px 0 27px; color: #9cadc3; line-height: 1.55; font-size: .92rem; }
        .field { margin: 0 0 18px; }
        label { display: block; margin-bottom: 8px; color: #d7e1ef; font-size: .84rem; font-weight: 600; }
        .password-field { position: relative; }
        input {
            width: 100%; height: 48px; padding: 0 14px; border-radius: 10px;
            border: 1px solid rgba(154, 177, 207, .2); outline: none;
            background: rgba(5, 14, 26, .72); color: #f2f7ff; font: inherit;
            transition: border-color .2s, box-shadow .2s;
        }
        input[type="password"] { padding-right: 54px; }
        input::placeholder { color: #657990; }
        input:focus { border-color: #42d4a7; box-shadow: 0 0 0 3px rgba(66, 212, 167, .13); }
        .password-toggle {
            position: absolute; top: 50%; right: 6px; width: 38px; height: 38px;
            display: grid; place-items: center; transform: translateY(-50%);
            border: 0; border-radius: 8px; color: #93a6bf; background: transparent;
            cursor: pointer;
        }
        .password-toggle:hover { color: #72f2c3; background: rgba(114, 242, 195, .08); }
        .password-toggle:focus-visible { outline: 2px solid #42d4a7; outline-offset: 1px; }
        .password-toggle svg { width: 20px; height: 20px; }
        .password-toggle .icon-eye-off { display: none; }
        .password-toggle[aria-pressed="true"] .icon-eye { display: none; }
        .password-toggle[aria-pressed="true"] .icon-eye-off { display: block; }
        .submit {
            width: 100%; height: 49px; margin-top: 6px; border: 0; border-radius: 10px;
            color: #061a17; background: linear-gradient(100deg, #62e5b5, #39c99e);
            font: inherit; font-weight: 750; cursor: pointer;
            box-shadow: 0 9px 24px rgba(30, 190, 143, .18);
            transition: filter .2s, transform .2s;
        }
        .submit:hover { filter: brightness(1.07); transform: translateY(-1px); }
        .error {
            margin: 0 0 18px; padding: 11px 12px; border-radius: 9px;
            border: 1px solid rgba(248, 113, 113, .32);
            color: #fecaca; background: rgba(127, 29, 29, .2); font-size: .85rem;
        }
        .security-note {
            display: flex; justify-content: center; align-items: center; gap: 8px;
            margin-top: 24px; color: #7f93aa; font-size: .76rem;
        }
        .security-dot { width: 7px; height: 7px; border-radius: 50%; background: #45d6a5; }
        @media (max-width: 480px) {
            body { padding: 16px; }
            .login-card { padding: 30px 24px; border-radius: 18px; }
            h2 { font-size: 1.62rem; }
        }
        @media (max-height: 520px) {
            body { place-items: start center; }
        }
    </style>
</head>
<body>
    <main class="login-card">
        <div class="brand">
            <div class="brand-mark" aria-hidden="true"><img src="/assets/terminattrader.svg" alt=""></div>
            <div>
                <p class="brand-name">ORYX SPORT</p>
                <p class="brand-caption">Pronostics multi-sports</p>
            </div>
        </div>
        <p class="eyebrow">Espace privé</p>
        <h2>Bon retour.</h2>
        <p class="intro">Connectez-vous pour accéder à votre tableau de bord en direct.</p>
        {{LOGIN_ERROR}}
        <form method="post" action="/login">
            <div class="field">
                <label for="username">Identifiant</label>
                <input id="username" name="username" type="text" autocomplete="username"
                       placeholder="Votre identifiant" required autofocus>
            </div>
            <div class="field">
                <label for="password">Mot de passe</label>
                <div class="password-field">
                    <input id="password" name="password" type="password" autocomplete="current-password"
                           placeholder="Votre mot de passe" required>
                    <button class="password-toggle" id="togglePassword" type="button"
                            aria-label="Afficher le mot de passe" aria-controls="password" aria-pressed="false">
                        <svg class="icon-eye" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                             stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                            <path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"></path>
                            <circle cx="12" cy="12" r="3"></circle>
                        </svg>
                        <svg class="icon-eye-off" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                             stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                            <path d="m3 3 18 18"></path>
                            <path d="M10.6 10.6a2 2 0 0 0 2.8 2.8"></path>
                            <path d="M9.9 5.2A10.7 10.7 0 0 1 12 5c6.4 0 10 7 10 7a15.7 15.7 0 0 1-3.1 3.8"></path>
                            <path d="M6.2 6.2C3.5 8 2 12 2 12s3.6 7 10 7a10.7 10.7 0 0 0 4-.8"></path>
                        </svg>
                    </button>
                </div>
            </div>
            <button class="submit" type="submit">Se connecter</button>
        </form>
        <div class="security-note"><span class="security-dot"></span> Connexion sécurisée</div>
        <div style="text-align:center;margin-top:14px">
            <a href="/oryx-assistance" style="color:#93c5fd;font-size:.82rem;text-decoration:none">Accéder librement à ORYX Assistance →</a>
        </div>
    </main>
    <script>
        const passwordInput = document.getElementById("password");
        const passwordToggle = document.getElementById("togglePassword");
        passwordToggle.addEventListener("click", () => {
            const isVisible = passwordInput.type === "text";
            passwordInput.type = isVisible ? "password" : "text";
            passwordToggle.setAttribute("aria-pressed", String(!isVisible));
            passwordToggle.setAttribute(
                "aria-label",
                isVisible ? "Afficher le mot de passe" : "Masquer le mot de passe"
            );
        });
    </script>
</body>
</html>
"""


def _login_response(error: str | None = None, status: int = 200) -> web.Response:
    error_html = f'<p class="error" role="alert">{error}</p>' if error else ""
    return web.Response(
        text=LOGIN_HTML.replace("{{LOGIN_ERROR}}", error_html),
        status=status,
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


def _redirect(location: str) -> web.Response:
    return web.Response(status=303, headers={"Location": location, "Cache-Control": "no-store"})


async def login(request: web.Request) -> web.Response:
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if session_token and request.app[DASHBOARD_SESSIONS_APP_KEY].get(session_token, 0) > time.time():
        return _redirect("/")

    if request.method == "GET":
        return _login_response()

    form = await request.post()
    supplied_username = form.get("username", "")
    supplied_password = form.get("password", "")
    if not isinstance(supplied_username, str):
        supplied_username = ""
    if not isinstance(supplied_password, str):
        supplied_password = ""

    username = request.app[DASHBOARD_USERNAME_APP_KEY]
    password = request.app[DASHBOARD_PASSWORD_APP_KEY]
    if not username or not password:
        return _login_response(
            "Authentification du tableau de bord non configurée.",
            status=503,
        )
    username_matches = hmac.compare_digest(supplied_username.encode("utf-8"), username.encode("utf-8"))
    password_matches = hmac.compare_digest(supplied_password.encode("utf-8"), password.encode("utf-8"))
    if username_matches and password_matches:
        token = _create_session_token(request)
        response = _redirect("/")
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=SESSION_DURATION_SECONDS,
            httponly=True,
            secure=request.secure,
            samesite="Lax",
            path="/",
        )
        return response

    return _login_response("Identifiant ou mot de passe incorrect.", status=401)


async def api_auth_status(request: web.Request) -> web.Response:
    """Retourne l'état d'authentification courant de la session."""
    username = request.app[DASHBOARD_USERNAME_APP_KEY]
    password = request.app[DASHBOARD_PASSWORD_APP_KEY]
    configured = bool(username and password)
    authenticated = configured and _is_authenticated_session(request)
    return web.json_response(
        {
            "authenticated": authenticated,
            "username": username if authenticated else None,
            "auth_configured": configured,
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_auth_login(request: web.Request) -> web.Response:
    """Authentifie l'utilisateur en JSON depuis les Paramètres d'ORYX Assistance."""
    username = request.app[DASHBOARD_USERNAME_APP_KEY]
    password = request.app[DASHBOARD_PASSWORD_APP_KEY]
    if not username or not password:
        return web.json_response(
            {"error": "Authentification du tableau de bord non configurée (.env)."},
            status=503,
            headers={"Cache-Control": "no-store"},
        )
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Corps JSON invalide."}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "Objet JSON attendu."}, status=400)

    supplied_user = str(body.get("username") or "")
    supplied_pass = str(body.get("password") or "")
    ok_user = hmac.compare_digest(supplied_user.encode("utf-8"), username.encode("utf-8"))
    ok_pass = hmac.compare_digest(supplied_pass.encode("utf-8"), password.encode("utf-8"))
    if not (ok_user and ok_pass):
        return web.json_response(
            {"error": "Identifiant ou mot de passe incorrect."},
            status=401,
            headers={"Cache-Control": "no-store"},
        )

    token = _create_session_token(request)
    resp = web.json_response(
        {"authenticated": True, "username": username},
        headers={"Cache-Control": "no-store"},
    )
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=SESSION_DURATION_SECONDS,
        httponly=True,
        secure=request.secure,
        samesite="Lax",
        path="/",
    )
    return resp


async def api_auth_logout(request: web.Request) -> web.Response:
    """Déconnecte la session courante en JSON sans redirection HTML."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        request.app[DASHBOARD_SESSIONS_APP_KEY].pop(token, None)
    resp = web.json_response({"authenticated": False}, headers={"Cache-Control": "no-store"})
    resp.del_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


async def logout(request: web.Request) -> web.Response:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        request.app[DASHBOARD_SESSIONS_APP_KEY].pop(token, None)
    response = _redirect("/login")
    response.del_cookie(SESSION_COOKIE_NAME, path="/")
    return response


async def manifest(request: web.Request) -> web.Response:
    payload = {
        "name": "ORYX SPORT",
        "short_name": "ORYX",
        "description": "Application premium de suivi des pronostics multi-sports.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#080d16",
        "theme_color": "#080d16",
        "icons": [
            {
                "src": PWA_ICON_PATH,
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    }
    return web.json_response(
        payload,
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def pwa_icon(request: web.Request) -> web.Response:
    return web.FileResponse(
        PWA_ICON_ASSET,
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def healthz(request: web.Request) -> web.Response:
    return web.json_response(
        {"status": "ok", "service": "oryx-sport"},
        headers={"Cache-Control": "no-store"},
    )


async def terminat_ai_app(request: web.Request) -> web.FileResponse:
    """Sert le dashboard autonome dédié à ORYX Assistance (interface universelle)."""
    target = ORYX_ASSISTANCE_HTML_PATH if ORYX_ASSISTANCE_HTML_PATH.is_file() else TERMINAT_APP_HTML_PATH
    return web.FileResponse(
        target,
        headers={"Cache-Control": "no-store"},
    )


async def oryx_assistance_logo(request: web.Request) -> web.FileResponse:
    return web.FileResponse(
        ORYX_ASSISTANCE_LOGO_ASSET,
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def oryx_assistance_manifest(request: web.Request) -> web.Response:
    payload = {
        "name": "ORYX Assistance",
        "short_name": "ORYX IA",
        "description": "Assistant IA universel autonome (Web, Voix FR, Calculs & Sport).",
        "start_url": "/oryx-assistance",
        "scope": "/oryx-assistance",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#090d1a",
        "theme_color": "#090d1a",
        "icons": [
            {
                "src": ORYX_ASSISTANCE_LOGO_PATH,
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    }
    return web.json_response(
        payload,
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def terminat_logo(request: web.Request) -> web.FileResponse:
    return web.FileResponse(
        TERMINAT_LOGO_ASSET,
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def terminat_manifest(request: web.Request) -> web.Response:
    payload = {
        "name": "Terminat-AI Pro",
        "short_name": "Terminat-AI",
        "description": "Assistant IA autonome multi-sources Web et prédiction sportive.",
        "start_url": "/terminat-ai",
        "scope": "/terminat-ai",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#071019",
        "theme_color": "#071019",
        "icons": [
            {
                "src": TERMINAT_LOGO_PATH,
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    }
    return web.json_response(
        payload,
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def api_v1_terminat_status(request: web.Request) -> web.Response:
    payload = await asyncio.to_thread(lambda: TerminatAIAPIService(db_path=DB_PATH).get_status())
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def api_v1_terminat_conversations(request: web.Request) -> web.Response:
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        title = str(body.get("title") or "Nouvelle discussion") if isinstance(body, dict) else "Nouvelle discussion"
        mode = str(body.get("mode") or "auto") if isinstance(body, dict) else "auto"
        conv = await asyncio.to_thread(
            lambda: TerminatAIAPIService(db_path=DB_PATH).create_conversation(title=title, mode=mode)
        )
        return web.json_response(conv, status=201, headers={"Cache-Control": "no-store"})

    convs = await asyncio.to_thread(lambda: TerminatAIAPIService(db_path=DB_PATH).list_conversations())
    return web.json_response({"conversations": convs}, headers={"Cache-Control": "no-store"})


async def api_v1_terminat_conversation_detail(request: web.Request) -> web.Response:
    conv_id = request.match_info.get("conv_id", "").strip()
    if request.method == "DELETE":
        deleted = await asyncio.to_thread(
            lambda: TerminatAIAPIService(db_path=DB_PATH).delete_conversation(conv_id)
        )
        if not deleted:
            return web.json_response({"error": "Discussion introuvable"}, status=404)
        return web.json_response({"deleted": True}, headers={"Cache-Control": "no-store"})

    data = await asyncio.to_thread(
        lambda: TerminatAIAPIService(db_path=DB_PATH).get_conversation(conv_id)
    )
    if data is None:
        return web.json_response({"error": "Discussion introuvable"}, status=404)
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def api_v1_terminat_chat(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Corps JSON invalide"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "Objet JSON attendu"}, status=400)
    message = str(body.get("message") or body.get("question") or "").strip()
    if not message:
        return web.json_response({"error": "Le message ne peut pas être vide."}, status=400)
    conv_id = body.get("conversation_id")
    web_search = body.get("web_search", True) is not False
    mode = str(body.get("mode") or "auto").strip()
    allow_cyber = _is_localhost_request(request) and _is_authenticated_session(request)
    result = await asyncio.to_thread(
        lambda: TerminatAIAPIService(db_path=DB_PATH).chat(
            message,
            conversation_id=str(conv_id) if conv_id else None,
            web_search=web_search,
            mode=mode,
            allow_local_cyber=allow_cyber,
        )
    )
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_v1_cyber_pc_status(request: web.Request) -> web.Response:
    """État matériel en direct du PC Windows (CPU, RAM, disque, batterie) sur localhost authentifié."""
    if not _is_localhost_request(request):
        return web.json_response(
            {"error": "Accès PC autorisé uniquement depuis localhost (127.0.0.1)."},
            status=403,
        )
    status = await asyncio.to_thread(get_pc_live_status)
    return web.json_response(status, headers={"Cache-Control": "no-store"})


async def api_v1_cyber_audit(request: web.Request) -> web.Response:
    """Audit cybersécurité défensif du PC (strictement localhost + authentifié)."""
    if not _is_localhost_request(request):
        return web.json_response(
            {"error": "Accès cybersécurité autorisé uniquement depuis localhost (127.0.0.1)."},
            status=403,
        )
    audit = await asyncio.to_thread(run_security_audit)
    return web.json_response(audit, headers={"Cache-Control": "no-store"})


async def api_v1_cyber_defender_scan(request: web.Request) -> web.Response:
    """Lance une analyse rapide officielle Windows Defender (localhost + authentifié)."""
    if not _is_localhost_request(request):
        return web.json_response(
            {"error": "Action autorisée uniquement depuis localhost (127.0.0.1)."},
            status=403,
        )
    res = await asyncio.to_thread(trigger_defender_quick_scan)
    return web.json_response(res, headers={"Cache-Control": "no-store"})


async def api_v1_cyber_scan_file(request: web.Request) -> web.Response:
    """Vérifie le SHA-256 et la signature Windows d'un fichier local (localhost + authentifié)."""
    if not _is_localhost_request(request):
        return web.json_response(
            {"error": "Action autorisée uniquement depuis localhost (127.0.0.1)."},
            status=403,
        )
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "JSON invalide"}, status=400)
    path = str((body or {}).get("path") or "").strip()
    if not path:
        return web.json_response({"error": "Chemin du fichier requis."}, status=400)
    res = await asyncio.to_thread(scan_local_file_security, path)
    return web.json_response(res, headers={"Cache-Control": "no-store"})


async def api_v1_terminat_predict(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Corps JSON invalide"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "Objet JSON attendu"}, status=400)
    team1 = str(body.get("team1") or "").strip()
    team2 = str(body.get("team2") or "").strip()
    if not team1 or not team2:
        return web.json_response(
            {"error": "team1 et team2 sont obligatoires."},
            status=400,
        )

    def _opt_float(val: Any) -> float | None:
        if val in (None, "", False):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    result = await asyncio.to_thread(
        lambda: TerminatAIAPIService(db_path=DB_PATH).predict_match(
            team1,
            team2,
            odds_home=_opt_float(body.get("odds_home")),
            odds_draw=_opt_float(body.get("odds_draw")),
            odds_away=_opt_float(body.get("odds_away")),
            sport=str(body.get("sport") or "football"),
        )
    )
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_v1_terminat_compute(request: web.Request) -> web.Response:
    """Évalue directement une expression scientifique / financière ORYX Compute v2."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Corps JSON invalide"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "Objet JSON attendu"}, status=400)
    expr = str(body.get("expression") or body.get("query") or "").strip()
    if not expr:
        return web.json_response({"error": "L'expression à calculer est obligatoire."}, status=400)
    result = await asyncio.to_thread(
        lambda: TerminatAIAPIService(db_path=DB_PATH).compute(expr)
    )
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def api_v1_terminat_train(request: web.Request) -> web.Response:
    result = await asyncio.to_thread(
        lambda: TerminatAIAPIService(db_path=DB_PATH).trigger_training(force=True)
    )
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def service_worker(request: web.Request) -> web.Response:
    source = """
const CACHE_NAME = "terminattrader-shell-v3";
self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE_NAME));
  self.skipWaiting();
});
self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(key => key.startsWith("terminattrader-shell-") && key !== CACHE_NAME).map(key => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});
self.addEventListener("fetch", event => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.pathname.startsWith("/api/")) {
    event.respondWith(fetch(event.request, {cache: "no-store", credentials: "same-origin"}));
    return;
  }
  event.respondWith(
    fetch(event.request).catch(() => caches.match(event.request))
  );
});
"""
    return web.Response(
        text=source,
        content_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


def create_app() -> web.Application:
    username, password = _dashboard_credentials()
    app = web.Application(middlewares=[_dashboard_auth_middleware()])
    app[DASHBOARD_USERNAME_APP_KEY] = username or ""
    app[DASHBOARD_PASSWORD_APP_KEY] = password or ""
    app[DASHBOARD_SESSIONS_APP_KEY] = {}
    app.router.add_get("/", oryx_dashboard)
    app.router.add_get("/oryx-assistance", terminat_ai_app)
    app.router.add_get("/oryx-assistance/", terminat_ai_app)
    app.router.add_get("/oryx-assistance/manifest.webmanifest", oryx_assistance_manifest)
    app.router.add_get(ORYX_ASSISTANCE_LOGO_PATH, oryx_assistance_logo)
    app.router.add_get("/terminat-ai", terminat_ai_app)
    app.router.add_get("/terminat-ai/", terminat_ai_app)
    app.router.add_get("/terminat-ai/manifest.webmanifest", terminat_manifest)
    app.router.add_get(TERMINAT_LOGO_PATH, terminat_logo)
    app.router.add_get("/assets/fonts/{filename}", font_asset)
    app.router.add_get("/login", login)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/api/auth/status", api_auth_status)
    app.router.add_post("/api/auth/login", api_auth_login)
    app.router.add_post("/api/auth/logout", api_auth_logout)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/sw.js", service_worker)
    app.router.add_get(PWA_ICON_PATH, pwa_icon)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/charts", api_charts)
    app.router.add_get("/api/history", api_history)
    app.router.add_get("/api/prediction-results", api_prediction_results)
    app.router.add_post("/api/prediction-results/sync", api_prediction_results_sync)
    app.router.add_post("/api/prediction-results/settle", api_prediction_results_settle)
    app.router.add_get("/api/coupons", api_coupons)
    app.router.add_post("/api/coupons/rotate", api_coupons_rotate)
    app.router.add_post("/api/coupons/settle-leg", api_coupons_settle_leg)
    app.router.add_get("/coupons.html", coupons_page)
    app.router.add_get("/api/matches", api_matches)
    app.router.add_get("/api/finished-matches", api_finished_matches)
    app.router.add_get("/api/analyses", api_analyses)
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/terminat-brain", api_terminat_brain)
    app.router.add_post("/api/terminat-train", api_terminat_train)
    app.router.add_get("/api/overnight-status", api_overnight_status)
    app.router.add_post("/api/overnight-run", api_overnight_run)
    app.router.add_get("/api/colab/status", api_colab_status)
    app.router.add_post("/api/colab/config", api_colab_config)
    app.router.add_get("/api/colab/notebook", api_colab_notebook)
    app.router.add_get("/api/training-hub/status", api_training_hub_status)
    app.router.add_post("/api/training-hub/ingest", api_training_hub_ingest)
    app.router.add_get("/api/training-hub/kaggle-notebook", api_training_hub_kaggle_notebook)
    app.router.add_post("/api/terminat-deep-check", api_terminat_deep_check)
    app.router.add_post("/api/terminat-ask", api_terminat_ask)
    app.router.add_get("/api/v1/oryx-assistance/status", api_v1_terminat_status)
    app.router.add_get("/api/v1/oryx-assistance/conversations", api_v1_terminat_conversations)
    app.router.add_post("/api/v1/oryx-assistance/conversations", api_v1_terminat_conversations)
    app.router.add_get("/api/v1/oryx-assistance/conversations/{conv_id}", api_v1_terminat_conversation_detail)
    app.router.add_delete("/api/v1/oryx-assistance/conversations/{conv_id}", api_v1_terminat_conversation_detail)
    app.router.add_post("/api/v1/oryx-assistance/chat", api_v1_terminat_chat)
    app.router.add_post("/api/v1/oryx-assistance/compute", api_v1_terminat_compute)
    app.router.add_post("/api/v1/oryx-assistance/predict", api_v1_terminat_predict)
    app.router.add_post("/api/v1/oryx-assistance/train", api_v1_terminat_train)
    app.router.add_get("/api/v1/terminat/status", api_v1_terminat_status)
    app.router.add_get("/api/v1/terminat/conversations", api_v1_terminat_conversations)
    app.router.add_post("/api/v1/terminat/conversations", api_v1_terminat_conversations)
    app.router.add_get("/api/v1/terminat/conversations/{conv_id}", api_v1_terminat_conversation_detail)
    app.router.add_delete("/api/v1/terminat/conversations/{conv_id}", api_v1_terminat_conversation_detail)
    app.router.add_post("/api/v1/terminat/chat", api_v1_terminat_chat)
    app.router.add_post("/api/v1/terminat/compute", api_v1_terminat_compute)
    app.router.add_post("/api/v1/terminat/predict", api_v1_terminat_predict)
    app.router.add_post("/api/v1/terminat/train", api_v1_terminat_train)
    app.router.add_get("/api/v1/cyber/pc-status", api_v1_cyber_pc_status)
    app.router.add_get("/api/v1/cyber/audit", api_v1_cyber_audit)
    app.router.add_post("/api/v1/cyber/defender-scan", api_v1_cyber_defender_scan)
    app.router.add_post("/api/v1/cyber/scan-file", api_v1_cyber_scan_file)
    app.router.add_get("/api/team-logo", api_team_logo)
    app.router.add_get("/api/team-logo/image", api_team_logo_image)
    return app


def main() -> None:
    app = create_app()
    print(f"Serveur Web ORYX SPORT demarre sur http://localhost:{PORT}")
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
