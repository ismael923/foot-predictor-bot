#!/usr/bin/env python3
"""
Serveur Web Dashboard en Direct pour Terminat-AI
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

DB_PATH = _dashboard_data.DB_PATH
FONT_ASSETS = {
    "NotoFlags.woff2": Path(__file__).with_name("assets") / "fonts" / "NotoFlags.woff2",
    "RobotoVariable.woff2": Path(__file__).with_name("assets") / "fonts" / "RobotoVariable.woff2",
}
FONT_ASSET_PATHS = {f"/assets/fonts/{name}" for name in FONT_ASSETS}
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


def _dashboard_auth_middleware():
    @web.middleware
    async def middleware(request: web.Request, handler):
        username = request.app[DASHBOARD_USERNAME_APP_KEY]
        password = request.app[DASHBOARD_PASSWORD_APP_KEY]
        if not username or not password:
            return web.Response(
                status=503,
                text="Dashboard authentication is not configured.",
            )

        if request.path in FONT_ASSET_PATHS:
            return await handler(request)

        if request.path == "/login":
            return await handler(request)

        sessions = request.app[DASHBOARD_SESSIONS_APP_KEY]
        session_token = request.cookies.get(SESSION_COOKIE_NAME)
        expires_at = sessions.get(session_token) if session_token else None
        if expires_at is not None and expires_at > time.time():
            return await handler(request)

        if session_token:
            sessions.pop(session_token, None)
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
) -> dict[str, Any]:
    return _dashboard_data.get_finished_matches(
        page=page,
        page_size=page_size,
        sport_id=sport_id,
        search=search,
        db_path=DB_PATH,
    )


def get_live_feed() -> dict[str, Any]:
    return _dashboard_data.get_live_feed(db_path=DB_PATH)


def get_ai_analyses_history(limit: int = 25) -> list[dict[str, Any]]:
    return _dashboard_data.get_ai_analyses_history(limit, DB_PATH)


def get_api_health_status() -> dict[str, Any]:
    return _dashboard_data.get_api_health_status(DB_PATH)


async def api_stats(request: web.Request) -> web.Response:
    metrics = calculate_metrics()
    latest = get_latest_prediction()
    return web.json_response({
        "metrics": metrics,
        "latest": latest,
    }, headers={"Cache-Control": "no-store"})


async def api_history(request: web.Request) -> web.Response:
    limit = int(request.query.get("limit", 100))
    history = get_predictions_history(limit)
    return web.json_response(history, headers={"Cache-Control": "no-store"})


async def api_coupons(request: web.Request) -> web.Response:
    history = get_predictions_history(100)
    coupon_predictions = _coupons.depuis_historique(history)
    coupon_list = _coupons.construire(coupon_predictions)
    return web.json_response(coupon_list, headers={"Cache-Control": "no-store"})


async def coupons_page(request: web.Request) -> web.Response:
    history = get_predictions_history(100)
    coupon_predictions = _coupons.depuis_historique(history)
    coupon_list = _coupons.construire(coupon_predictions)
    return web.Response(
        text=_coupons.page(coupon_list),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def api_matches(request: web.Request) -> web.Response:
    return web.json_response(get_live_feed(), headers={"Cache-Control": "no-store"})


async def api_finished_matches(request: web.Request) -> web.Response:
    try:
        page = int(request.query.get("page", "1"))
        page_size = int(request.query.get("page_size", "25"))
    except ValueError as exc:
        raise web.HTTPBadRequest(text="page et page_size doivent être des entiers") from exc

    sport_value = request.query.get("sport", "").strip()
    if sport_value in ("", "all"):
        sport_id = None
    else:
        try:
            sport_id = int(sport_value)
        except ValueError as exc:
            raise web.HTTPBadRequest(text="sport doit valoir 1, 4, 5 ou all") from exc
        if sport_id not in (1, 4, 5):
            raise web.HTTPBadRequest(text="sport doit valoir 1, 4, 5 ou all")

    return web.json_response(
        get_finished_matches(
            page=page,
            page_size=page_size,
            sport_id=sport_id,
            search=request.query.get("q", ""),
        ),
        headers={"Cache-Control": "no-store"},
    )


async def api_analyses(request: web.Request) -> web.Response:
    limit = int(request.query.get("limit", 25))
    return web.json_response(
        get_ai_analyses_history(limit),
        headers={"Cache-Control": "no-store"},
    )


async def api_health(request: web.Request) -> web.Response:
    return web.json_response(
        get_api_health_status(),
        headers={"Cache-Control": "no-store"},
    )


INDEX_HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="theme-color" content="#080b11">
    <meta name="mobile-web-app-capable" content="yes">
    <link rel="manifest" href="data:application/json;base64,eyJuYW1lIjoiVGVybWluYXQtQUkiLCJzaG9ydF9uYW1lIjoiVC1BSSIsInN0YXJ0X3VybCI6Ii8iLCJkaXNwbGF5Ijoic3RhbmRhbG9uZSIsImJhY2tncm91bmRfY29sb3IiOiIjMDgwYjExIiwidGhlbWVfY29sb3IiOiIjMDgwYjExIn0=">
    <title>Terminat-AI · Bot de Pronostics Multi-Sports</title>
    <link rel="preload" href="/assets/fonts/RobotoVariable.woff2" as="font" type="font/woff2" crossorigin>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;700&display=swap" rel="stylesheet">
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
            --bg-base: #080b11;
            --bg-card: rgba(18, 24, 38, 0.75);
            --bg-card-hover: rgba(26, 35, 54, 0.85);
            --border: rgba(255, 255, 255, 0.08);
            --border-glow: rgba(99, 102, 241, 0.3);
            --text-main: #f3f4f6;
            --text-muted: #94a3b8;
            --primary: #6366f1;
            --primary-glow: rgba(99, 102, 241, 0.4);
            --accent-green: #10b981;
            --accent-green-glow: rgba(16, 185, 129, 0.35);
            --accent-red: #ef4444;
            --accent-yellow: #f59e0b;
            --neon-blue: #06b6d4;
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }

        body {
            font-family: 'Roboto', 'Noto Flags', -apple-system, sans-serif;
            background-color: var(--bg-base);
            background-image: 
                radial-gradient(at 0% 0%, rgba(99, 102, 241, 0.12) 0px, transparent 50%),
                radial-gradient(at 100% 100%, rgba(16, 185, 129, 0.08) 0px, transparent 50%),
                linear-gradient(rgba(255, 255, 255, 0.02) 1px, transparent 1px),
                linear-gradient(90deg, rgba(255, 255, 255, 0.02) 1px, transparent 1px);
            background-size: 100% 100%, 100% 100%, 30px 30px, 30px 30px;
            color: var(--text-main);
            min-height: 100vh;
            padding: 24px;
            display: flex;
            flex-direction: column;
            gap: 24px;
        }

        /* HEADER */
        header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 16px;
            padding-bottom: 20px;
            border-bottom: 1px solid var(--border);
        }

        .brand {
            display: flex;
            align-items: center;
            gap: 14px;
        }

        .brand-logo {
            width: 48px;
            height: 48px;
            background: linear-gradient(135deg, #6366f1, #06b6d4);
            border-radius: 12px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 24px;
            box-shadow: 0 0 20px var(--primary-glow);
        }

        .brand-info h1 {
            font-size: 1.5rem;
            font-weight: 700;
            letter-spacing: -0.5px;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .badge-live {
            background: rgba(16, 185, 129, 0.15);
            color: var(--accent-green);
            border: 1px solid var(--accent-green);
            padding: 2px 8px;
            border-radius: 20px;
            font-size: 0.72rem;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }

        .pulse-dot {
            width: 7px;
            height: 7px;
            background-color: var(--accent-green);
            border-radius: 50%;
            animation: pulse 1.5s infinite;
        }

        @keyframes pulse {
            0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }
            70% { transform: scale(1.1); box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
            100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
        }

        .header-actions {
            display: flex;
            align-items: center;
            gap: 12px;
        }

        .logout-form {
            margin: 0;
        }

        .btn-sound {
            background: var(--bg-card);
            border: 1px solid var(--border);
            color: var(--text-main);
            padding: 8px 14px;
            border-radius: 8px;
            font-size: 0.85rem;
            cursor: pointer;
            display: flex;
            align-items: center;
            gap: 6px;
            transition: all 0.2s;
        }
        .btn-sound:hover {
            border-color: var(--primary);
            background: var(--bg-card-hover);
        }

        /* METRICS GRID */
        .metrics-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 16px;
        }

        .metric-card {
            background: var(--bg-card);
            backdrop-filter: blur(12px);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 18px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            position: relative;
            overflow: hidden;
            transition: transform 0.2s, border-color 0.2s;
        }

        .metric-card:hover {
            transform: translateY(-2px);
            border-color: var(--border-glow);
        }

        .metric-title {
            font-size: 0.8rem;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            color: var(--text-muted);
        }

        .metric-value {
            font-size: 1.8rem;
            font-weight: 700;
            font-family: 'JetBrains Mono', monospace;
        }

        .val-green { color: var(--accent-green); text-shadow: 0 0 12px var(--accent-green-glow); }
        .val-purple { color: #a78bfa; }
        .val-blue { color: var(--neon-blue); }

        /* FEATURED LIVE CARD */
        .featured-section {
            display: flex;
            flex-direction: column;
            gap: 12px;
        }

        .badge-live.feed-disconnected {
            background: rgba(239, 68, 68, 0.15);
            color: var(--accent-red);
            border-color: var(--accent-red);
        }

        .feed-disconnected .pulse-dot {
            background-color: var(--accent-red);
            animation: none;
        }

        .live-feed-section {
            background: var(--bg-card);
            backdrop-filter: blur(12px);
            border: 1px solid var(--border);
            border-radius: 18px;
            padding: 20px;
            display: flex;
            flex-direction: column;
            gap: 14px;
        }

        .live-feed-meta {
            color: var(--text-muted);
            font-size: 0.8rem;
        }

        .live-match-list {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
            gap: 14px;
        }

        .live-match-card {
            min-width: 0;
            padding: 16px;
            border: 1px solid var(--border);
            border-radius: 12px;
            background: rgba(5, 10, 18, 0.55);
            display: flex;
            flex-direction: column;
            gap: 12px;
        }

        .live-match-topline {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
        }

        .live-match-status {
            color: var(--neon-blue);
            font-size: 0.7rem;
            font-weight: 700;
            letter-spacing: 0.05em;
        }

        .live-match-score {
            color: var(--text-main);
            font-family: 'JetBrains Mono', monospace;
            font-size: 1.15rem;
            font-weight: 700;
        }

        .live-match-teams {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            flex-wrap: wrap;
        }

        .live-feed-empty {
            color: var(--text-muted);
            padding: 14px 0;
            text-align: center;
        }

        .featured-card {
            background: linear-gradient(135deg, rgba(26, 35, 60, 0.9), rgba(15, 20, 32, 0.95));
            backdrop-filter: blur(16px);
            border: 1px solid rgba(99, 102, 241, 0.4);
            border-radius: 18px;
            padding: 24px;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.5), inset 0 0 20px rgba(99, 102, 241, 0.15);
            display: grid;
            grid-template-columns: 1fr auto;
            gap: 24px;
            align-items: center;
            position: relative;
        }

        @media (max-width: 768px) {
            .featured-card {
                grid-template-columns: 1fr;
            }
        }

        .match-header {
            display: flex;
            align-items: center;
            gap: 12px;
            margin-bottom: 12px;
        }

        .badge-phase {
            background: #4f46e5;
            color: #fff;
            padding: 4px 10px;
            border-radius: 6px;
            font-size: 0.75rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }

        .match-id {
            color: var(--text-muted);
            font-family: 'JetBrains Mono', monospace;
            font-size: 0.85rem;
        }

        .match-teams {
            font-size: 1.7rem;
            font-weight: 700;
            letter-spacing: -0.5px;
            margin-bottom: 16px;
            display: flex;
            align-items: center;
            gap: 12px;
            flex-wrap: wrap;
        }

        .vs-tag {
            font-size: 0.9rem;
            color: var(--text-muted);
            font-weight: 400;
        }

        /* CLUB LOGOS */
        .team-block {
            display: flex;
            align-items: center;
            gap: 10px;
        }

        .club-logo {
            width: 44px;
            height: 44px;
            border-radius: 50%;
            object-fit: contain;
            background: #fff;
            border: 1px solid rgba(255,255,255,0.2);
            padding: 3px;
            flex-shrink: 0;
        }

        .club-avatar {
            width: 44px;
            height: 44px;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1rem;
            font-weight: 800;
            border: 1px solid rgba(255,255,255,0.12);
            flex-shrink: 0;
            letter-spacing: -1px;
            color: var(--text-main);
            background: rgba(99, 102, 241, 0.18);
        }

        /* Mini logos dans les tableaux */
        .mini-logo {
            width: 24px;
            height: 24px;
            border-radius: 50%;
            object-fit: contain;
            background: #fff;
            border: 1px solid rgba(255,255,255,0.2);
            padding: 2px;
            vertical-align: middle;
            margin-right: 4px;
        }

        .mini-avatar {
            width: 22px;
            height: 22px;
            border-radius: 50%;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-size: 0.6rem;
            font-weight: 800;
            vertical-align: middle;
            margin-right: 4px;
            color: var(--text-main);
            background: rgba(99, 102, 241, 0.18);
        }

        .mini-team {
            display: inline-flex;
            align-items: center;
            white-space: nowrap;
        }

        .club-avatar[hidden],
        .mini-avatar[hidden] {
            display: none !important;
        }

        .prono-box {
            background: rgba(0, 0, 0, 0.4);
            border: 1px dashed rgba(255, 255, 255, 0.15);
            border-radius: 12px;
            padding: 16px;
            display: inline-flex;
            flex-direction: column;
            gap: 6px;
        }

        .prono-label-sub {
            font-size: 0.75rem;
            text-transform: uppercase;
            color: var(--text-muted);
            letter-spacing: 0.5px;
        }

        .prono-target {
            font-size: 1.35rem;
            font-weight: 700;
            color: #38bdf8;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .featured-odds-panel {
            display: flex;
            flex-direction: column;
            align-items: flex-end;
            gap: 12px;
            text-align: right;
        }

        @media (max-width: 768px) {
            .featured-odds-panel {
                align-items: flex-start;
                text-align: left;
            }
        }

        .odds-tag {
            background: linear-gradient(135deg, #10b981, #059669);
            color: white;
            font-size: 2rem;
            font-weight: 800;
            font-family: 'JetBrains Mono', monospace;
            padding: 8px 18px;
            border-radius: 12px;
            box-shadow: 0 4px 15px var(--accent-green-glow);
        }

        .confidence-meter {
            font-size: 0.95rem;
            color: var(--text-muted);
        }

        .confidence-meter strong {
            color: var(--text-main);
        }

        /* TABLE SECTION */
        .history-section {
            background: var(--bg-card);
            backdrop-filter: blur(12px);
            border: 1px solid var(--border);
            border-radius: 18px;
            padding: 20px;
            display: flex;
            flex-direction: column;
            gap: 16px;
        }

        .finished-results-toolbar {
            display: flex;
            align-items: center;
            gap: 12px;
            flex-wrap: wrap;
        }

        .finished-results-toolbar label {
            display: flex;
            flex-direction: column;
            gap: 6px;
            color: var(--text-muted);
            font-size: 0.78rem;
            font-weight: 600;
        }

        .finished-results-toolbar input,
        .finished-results-toolbar select {
            min-height: 42px;
            min-width: 190px;
            padding: 9px 12px;
            border: 1px solid var(--border);
            border-radius: 9px;
            background: rgba(8, 15, 24, 0.76);
            color: var(--text-main);
            font: inherit;
        }

        .finished-results-summary {
            margin-left: auto;
            color: var(--text-muted);
            font-size: 0.85rem;
        }

        .finished-score {
            color: var(--primary);
            font-family: 'JetBrains Mono', monospace;
            font-size: 1rem;
            font-weight: 800;
            white-space: nowrap;
        }

        .finished-results-pagination {
            display: flex;
            align-items: center;
            justify-content: flex-end;
            gap: 10px;
            color: var(--text-muted);
        }

        .finished-results-pagination button {
            min-height: 38px;
            padding: 8px 13px;
            border: 1px solid var(--border);
            border-radius: 8px;
            background: rgba(255, 255, 255, 0.05);
            color: var(--text-main);
            font: inherit;
            cursor: pointer;
        }

        .finished-results-pagination button:disabled {
            cursor: not-allowed;
            opacity: 0.45;
        }

        @media (max-width: 600px) {
            .finished-results-toolbar {
                align-items: stretch;
            }

            .finished-results-toolbar label,
            .finished-results-toolbar input,
            .finished-results-toolbar select {
                width: 100%;
            }

            .finished-results-summary {
                width: 100%;
                margin-left: 0;
            }
        }

        .section-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 12px;
        }

        .section-header h2 {
            font-size: 1.15rem;
            font-weight: 600;
        }

        /* CONTRÔLES D'ONGLETS POUR SÉPARATION GAGNÉS / PERDUS */
        .history-tabs {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
            align-items: center;
        }

        .tab-btn {
            background: rgba(255, 255, 255, 0.04);
            border: 1px solid var(--border);
            color: var(--text-muted);
            padding: 8px 14px;
            border-radius: 10px;
            font-size: 0.85rem;
            font-weight: 600;
            font-family: 'Roboto', 'Noto Flags', -apple-system, sans-serif;
            cursor: pointer;
            transition: all 0.2s ease;
            display: flex;
            align-items: center;
            gap: 6px;
        }

        .tab-btn:hover {
            background: rgba(255, 255, 255, 0.08);
            color: var(--text-main);
        }

        .tab-btn.active {
            background: var(--primary);
            color: white;
            border-color: var(--primary);
            box-shadow: 0 0 15px var(--primary-glow);
        }

        .tab-btn.tab-won.active {
            background: #059669;
            border-color: #10b981;
            box-shadow: 0 0 15px var(--accent-green-glow);
        }

        .tab-btn.tab-lost.active {
            background: #dc2626;
            border-color: #ef4444;
            box-shadow: 0 0 15px rgba(239, 68, 68, 0.35);
        }

        .dual-tables-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 20px;
        }

        @media (max-width: 1050px) {
            .dual-tables-grid {
                grid-template-columns: 1fr;
            }
        }

        .split-card {
            background: var(--bg-card);
            backdrop-filter: blur(12px);
            border: 1px solid var(--border);
            border-radius: 18px;
            padding: 20px;
            display: flex;
            flex-direction: column;
            gap: 16px;
        }

        .split-card-won {
            border-top: 3px solid var(--accent-green);
        }

        .split-card-lost {
            border-top: 3px solid var(--accent-red);
        }

        .split-card-pending {
            border-top: 3px solid var(--accent-yellow);
        }

        .split-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .split-header h3 {
            font-size: 1.1rem;
            font-weight: 700;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .badge-count {
            padding: 3px 10px;
            border-radius: 20px;
            font-size: 0.75rem;
            font-weight: 700;
            font-family: 'JetBrains Mono', monospace;
        }

        .badge-count-won {
            background: rgba(16, 185, 129, 0.15);
            color: var(--accent-green);
            border: 1px solid rgba(16, 185, 129, 0.4);
        }

        .badge-count-lost {
            background: rgba(239, 68, 68, 0.15);
            color: var(--accent-red);
            border: 1px solid rgba(239, 68, 68, 0.4);
        }

        .badge-count-pending {
            background: rgba(245, 158, 11, 0.15);
            color: var(--accent-yellow);
            border: 1px solid rgba(245, 158, 11, 0.4);
        }

        .gain-pos {
            color: var(--accent-green);
            font-family: 'JetBrains Mono', monospace;
            font-weight: 700;
        }

        .gain-neg {
            color: var(--accent-red);
            font-family: 'JetBrains Mono', monospace;
            font-weight: 700;
        }

        .table-responsive {
            overflow-x: auto;
        }

        table {
            width: 100%;
            border-collapse: collapse;
            text-align: left;
            font-size: 0.88rem;
        }

        th {
            padding: 10px 12px;
            color: var(--text-muted);
            font-weight: 500;
            border-bottom: 1px solid var(--border);
            text-transform: uppercase;
            font-size: 0.72rem;
            letter-spacing: 0.5px;
        }

        td {
            padding: 12px;
            border-bottom: 1px solid rgba(255, 255, 255, 0.04);
            vertical-align: middle;
        }

        tr:hover td {
            background: rgba(255, 255, 255, 0.02);
        }

        .badge-status {
            padding: 3px 8px;
            border-radius: 20px;
            font-size: 0.72rem;
            font-weight: 700;
            display: inline-flex;
            align-items: center;
            gap: 5px;
        }

        .status-won {
            background: rgba(16, 185, 129, 0.15);
            color: var(--accent-green);
            border: 1px solid rgba(16, 185, 129, 0.4);
        }

        .status-lost {
            background: rgba(239, 68, 68, 0.15);
            color: var(--accent-red);
            border: 1px solid rgba(239, 68, 68, 0.4);
        }

        .status-pending {
            background: rgba(245, 158, 11, 0.15);
            color: var(--accent-yellow);
            border: 1px solid rgba(245, 158, 11, 0.4);
        }

        .status-live {
            background: rgba(239, 68, 68, 0.18);
            color: #ff5f62;
            border: 1px solid rgba(239, 68, 68, 0.55);
            animation: livePulse 1.4s ease-in-out infinite;
        }

        @keyframes livePulse {
            0%, 100% { box-shadow: 0 0 0 rgba(239, 68, 68, 0); }
            50% { box-shadow: 0 0 12px rgba(239, 68, 68, 0.28); }
        }

        .time-tag {
            color: var(--text-muted);
            font-size: 0.78rem;
            font-family: 'JetBrains Mono', monospace;
        }

        .odds-cell {
            font-family: 'JetBrains Mono', monospace;
            font-weight: 700;
            color: #38bdf8;
        }

        footer {
            margin-top: auto;
            text-align: center;
            padding: 20px;
            color: var(--text-muted);
            font-size: 0.8rem;
            border-top: 1px solid var(--border);
        }

        .promo-banner {
            width: min(100%, 1024px);
            margin: 20px auto;
        }

        .promo-banner img {
            display: block;
            width: 100%;
            height: auto;
            border-radius: 12px;
        }

        @media (max-width: 600px) {
            .promo-banner {
                margin: 14px auto;
            }
        }

        /* ========== MOBILE RESPONSIVE (Android + iPhone) ========== */

        .history-controls {
            display: flex;
            flex-direction: column;
            gap: 14px;
        }

        .tab-short { display: none; }
        .tab-full { display: inline; }

        @media (max-width: 480px) {
            .tab-short { display: inline; }
            .tab-full { display: none; }
        }

        /* Safe area pour iPhone avec notch/Dynamic Island */
        @supports (padding: env(safe-area-inset-top)) {
            body {
                padding-top: calc(12px + env(safe-area-inset-top));
                padding-bottom: calc(12px + env(safe-area-inset-bottom));
                padding-left: calc(10px + env(safe-area-inset-left));
                padding-right: calc(10px + env(safe-area-inset-right));
            }
        }

        /* Tablettes */
        @media (max-width: 768px) {
            body {
                padding: 12px;
                gap: 16px;
            }

            .brand-logo {
                width: 40px;
                height: 40px;
                font-size: 20px;
                border-radius: 10px;
            }

            .brand-info h1 {
                font-size: 1.15rem;
                gap: 6px;
            }

            .brand-info p {
                font-size: 0.75rem !important;
            }

            .metrics-grid {
                grid-template-columns: repeat(2, 1fr);
                gap: 10px;
            }

            .metric-card {
                padding: 14px;
                border-radius: 12px;
            }

            .metric-value {
                font-size: 1.5rem;
            }

            .metric-title {
                font-size: 0.7rem;
            }

            .featured-card {
                padding: 16px;
                gap: 16px;
                border-radius: 14px;
            }

            .match-teams {
                font-size: 1.2rem;
                gap: 8px;
            }

            .club-logo, .club-avatar {
                width: 36px;
                height: 36px;
            }

            .club-avatar {
                font-size: 0.85rem;
            }

            .odds-tag {
                font-size: 1.5rem;
                padding: 6px 14px;
            }

            .live-match-list {
                grid-template-columns: 1fr;
                gap: 10px;
            }

            .live-match-card {
                padding: 12px;
            }

            .live-match-teams {
                flex-direction: column;
                align-items: flex-start;
                gap: 6px;
            }

            .history-tabs {
                gap: 6px;
                overflow-x: auto;
                -webkit-overflow-scrolling: touch;
                scrollbar-width: none;
                padding-bottom: 4px;
            }

            .history-tabs::-webkit-scrollbar {
                display: none;
            }

            .tab-btn {
                padding: 7px 11px;
                font-size: 0.75rem;
                white-space: nowrap;
                flex-shrink: 0;
            }

            .history-section, .live-feed-section {
                padding: 14px;
                border-radius: 14px;
            }

            .split-card {
                padding: 14px;
                border-radius: 14px;
            }

            /* Tableaux en mode carte sur mobile */
            table {
                font-size: 0.78rem;
            }

            th {
                padding: 8px 6px;
                font-size: 0.65rem;
            }

            td {
                padding: 8px 6px;
            }

            .mini-logo {
                width: 18px;
                height: 18px;
            }

            .mini-avatar {
                width: 18px;
                height: 18px;
                font-size: 0.5rem;
            }

            .mini-team {
                font-size: 0.78rem;
            }

            .prono-box {
                padding: 12px;
            }

            .prono-target {
                font-size: 1.1rem;
            }

            footer {
                font-size: 0.7rem;
                padding: 14px;
            }
        }

        /* Petits smartphones (iPhone SE, Galaxy S, etc.) */
        @media (max-width: 480px) {
            body {
                padding: 8px;
                gap: 12px;
            }

            header {
                flex-direction: column;
                align-items: flex-start;
                gap: 10px;
                padding-bottom: 14px;
            }

            .header-actions {
                width: 100%;
                justify-content: space-between;
            }

            .btn-sound {
                padding: 6px 10px;
                font-size: 0.78rem;
            }

            .brand-info h1 {
                font-size: 1.05rem;
            }

            .badge-live {
                font-size: 0.65rem;
                padding: 2px 6px;
            }

            .metrics-grid {
                grid-template-columns: repeat(2, 1fr);
                gap: 8px;
            }

            .metric-card {
                padding: 10px;
                gap: 4px;
                border-radius: 10px;
            }

            .metric-value {
                font-size: 1.25rem;
            }

            .metric-title {
                font-size: 0.65rem;
            }

            .metric-card:hover {
                transform: none;
            }

            .featured-card {
                padding: 14px;
                gap: 12px;
                border-radius: 12px;
            }

            .match-header {
                gap: 8px;
                margin-bottom: 8px;
            }

            .badge-phase {
                font-size: 0.65rem;
                padding: 3px 8px;
            }

            .match-id {
                font-size: 0.72rem;
            }

            .match-teams {
                font-size: 1rem;
                gap: 6px;
                flex-wrap: wrap;
            }

            .club-logo, .club-avatar {
                width: 30px;
                height: 30px;
            }

            .club-avatar {
                font-size: 0.75rem;
            }

            .team-block {
                gap: 6px;
            }

            .team-block strong {
                font-size: 0.9rem;
            }

            .vs-tag {
                font-size: 0.75rem;
            }

            .prono-box {
                padding: 10px;
            }

            .prono-label-sub {
                font-size: 0.65rem;
            }

            .prono-target {
                font-size: 0.95rem;
                gap: 6px;
            }

            .featured-odds-panel {
                flex-direction: row;
                align-items: center;
                gap: 10px;
            }

            .odds-tag {
                font-size: 1.3rem;
                padding: 5px 12px;
                border-radius: 10px;
            }

            .confidence-meter {
                font-size: 0.8rem;
            }

            .featured-section h2 {
                font-size: 0.9rem !important;
            }

            .live-feed-section {
                padding: 10px;
                gap: 10px;
                border-radius: 12px;
            }

            .live-match-card {
                padding: 10px;
                gap: 10px;
                border-radius: 10px;
            }

            .live-match-teams .team-block strong {
                font-size: 0.82rem;
            }

            /* Transformer les tableaux en cartes empilées sur petit écran */
            .table-responsive {
                overflow-x: visible;
            }

            .table-responsive table,
            .table-responsive thead,
            .table-responsive tbody,
            .table-responsive th,
            .table-responsive td,
            .table-responsive tr {
                display: block;
            }

            .table-responsive thead {
                position: absolute;
                top: -9999px;
                left: -9999px;
            }

            .table-responsive tr {
                border: 1px solid var(--border);
                border-radius: 10px;
                margin-bottom: 8px;
                padding: 10px;
                background: rgba(5, 10, 18, 0.5);
            }

            .table-responsive td {
                position: relative;
                padding: 4px 0;
                padding-left: 0;
                text-align: left;
                border-bottom: none;
                display: flex;
                align-items: center;
                gap: 8px;
                font-size: 0.8rem;
            }

            .table-responsive td::before {
                font-weight: 600;
                color: var(--text-muted);
                font-size: 0.65rem;
                text-transform: uppercase;
                min-width: 65px;
                flex-shrink: 0;
            }

            .table-responsive td:nth-child(1)::before { content: 'Heure'; }
            .table-responsive td:nth-child(2)::before { content: 'Match'; }
            .table-responsive td:nth-child(3)::before { content: 'Pari'; }
            .table-responsive td:nth-child(4)::before { content: 'Cote'; }
            .table-responsive td:nth-child(5)::before { content: 'Info'; }
            .table-responsive td:nth-child(6)::before { content: 'Score'; }
            .table-responsive td:nth-child(7)::before { content: 'Statut'; }

            .table-responsive td:nth-child(2) {
                flex-wrap: wrap;
            }

            .history-controls {
                gap: 10px !important;
            }

            .history-controls h2 {
                font-size: 1rem !important;
            }

            .history-tabs {
                flex-wrap: nowrap;
                overflow-x: auto;
            }

            .tab-btn {
                padding: 6px 10px;
                font-size: 0.7rem;
                border-radius: 8px;
            }

            .split-header {
                flex-direction: column;
                align-items: flex-start;
                gap: 6px;
            }

            .split-header h3 {
                font-size: 0.95rem;
            }

            .section-header {
                flex-direction: column;
                align-items: flex-start;
                gap: 6px;
            }

            .section-header h2 {
                font-size: 1rem;
            }

            .dual-tables-grid {
                gap: 12px;
            }

            /* Promo banner */
            .promo-banner {
                margin: 8px auto;
            }

            .promo-banner img {
                border-radius: 8px;
            }

            footer {
                font-size: 0.65rem;
                padding: 10px;
            }
        }

        /* Très petits écrans (iPhone SE 1ère gen, Galaxy A) */
        @media (max-width: 360px) {
            .metrics-grid {
                grid-template-columns: 1fr 1fr;
                gap: 6px;
            }

            .metric-value {
                font-size: 1.1rem;
            }

            .match-teams {
                font-size: 0.9rem;
            }

            .club-logo, .club-avatar {
                width: 26px;
                height: 26px;
            }

            .odds-tag {
                font-size: 1.1rem;
                padding: 4px 10px;
            }

            .tab-btn {
                padding: 5px 8px;
                font-size: 0.65rem;
            }

            .table-responsive td {
                font-size: 0.72rem;
            }

            .table-responsive td::before {
                font-size: 0.6rem;
                min-width: 55px;
            }
        }

        /* Mode paysage sur mobile */
        @media (max-height: 500px) and (orientation: landscape) {
            body {
                padding: 8px 16px;
                gap: 10px;
            }

            .metrics-grid {
                grid-template-columns: repeat(4, 1fr);
                gap: 8px;
            }

            .featured-card {
                grid-template-columns: 1fr auto;
            }

            .match-teams {
                font-size: 1.1rem;
            }
        }

        /* Désactiver les hover sur écrans tactiles */
        @media (hover: none) and (pointer: coarse) {
            .metric-card:hover {
                transform: none;
                border-color: var(--border);
            }

            .tab-btn:hover {
                background: rgba(255, 255, 255, 0.04);
                color: var(--text-muted);
            }

            .tab-btn.active:hover {
                background: var(--primary);
                color: white;
            }

            .tab-btn.tab-won.active:hover {
                background: #059669;
            }

            .tab-btn.tab-lost.active:hover {
                background: #dc2626;
            }

            .btn-sound:hover {
                border-color: var(--border);
                background: var(--bg-card);
            }

            tr:hover td {
                background: transparent;
            }
        }

        /* Smooth scrolling pour iOS */
        * {
            -webkit-tap-highlight-color: transparent;
        }

        .table-responsive {
            -webkit-overflow-scrolling: touch;
        }

        /* ========== TERMINAL BOT DE PRONOSTICS ========== */
        .api-strip {
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
            align-items: center;
            background: rgba(15, 22, 36, 0.72);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 10px 14px;
        }
        .api-strip-label {
            font-size: 0.72rem;
            text-transform: uppercase;
            letter-spacing: 0.08em;
            color: var(--text-muted);
            font-weight: 700;
            margin-right: 4px;
        }
        .api-pill {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 4px 10px;
            border-radius: 999px;
            font-size: 0.75rem;
            font-weight: 600;
            border: 1px solid var(--border);
            background: rgba(255, 255, 255, 0.03);
            color: var(--text-main);
        }
        .api-dot {
            width: 7px;
            height: 7px;
            border-radius: 50%;
            background: #64748b;
        }
        .api-pill.api-connected { border-color: rgba(16, 185, 129, 0.45); background: rgba(16, 185, 129, 0.1); }
        .api-pill.api-connected .api-dot { background: #10b981; box-shadow: 0 0 6px #10b981; }
        .api-pill.api-rate_limited, .api-pill.api-configured, .api-pill.api-standby {
            border-color: rgba(245, 158, 11, 0.45);
            background: rgba(245, 158, 11, 0.1);
        }
        .api-pill.api-rate_limited .api-dot, .api-pill.api-configured .api-dot, .api-pill.api-standby .api-dot {
            background: #f59e0b;
        }
        .api-pill.api-missing { border-color: rgba(239, 68, 68, 0.45); background: rgba(239, 68, 68, 0.1); }
        .api-pill.api-missing .api-dot { background: #ef4444; }
        .api-detail { color: var(--text-muted); font-size: 0.7rem; font-weight: 500; }

        .sport-bar {
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
            align-items: center;
        }
        .sport-btn {
            background: var(--bg-card);
            border: 1px solid var(--border);
            color: var(--text-muted);
            padding: 8px 14px;
            border-radius: 10px;
            font-size: 0.84rem;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.2s ease;
        }
        .sport-btn:hover { border-color: var(--primary); color: var(--text-main); }
        .sport-btn.active {
            background: linear-gradient(135deg, #4f46e5, #0891b2);
            border-color: transparent;
            color: #fff;
            box-shadow: 0 4px 14px rgba(99, 102, 241, 0.35);
        }
        .badge-sport {
            background: rgba(99, 102, 241, 0.16);
            color: #c7d2fe;
            border: 1px solid rgba(99, 102, 241, 0.35);
            padding: 2px 8px;
            border-radius: 6px;
            font-size: 0.7rem;
            font-weight: 700;
        }
        .badge-source {
            background: rgba(6, 182, 212, 0.14);
            color: #67e8f9;
            border: 1px solid rgba(6, 182, 212, 0.32);
            padding: 2px 7px;
            border-radius: 6px;
            font-size: 0.68rem;
            font-weight: 700;
            font-family: 'JetBrains Mono', monospace;
        }
        .analyses-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
            gap: 12px;
        }
        .analysis-card {
            padding: 14px;
            border-radius: 12px;
            border: 1px solid var(--border);
            background: rgba(8, 13, 24, 0.65);
            display: flex;
            flex-direction: column;
            gap: 8px;
        }
        .analysis-card.is-approved {
            border-color: rgba(16, 185, 129, 0.45);
            background: rgba(16, 185, 129, 0.06);
        }
        .analysis-head {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            flex-wrap: wrap;
        }
        .analysis-match {
            font-weight: 700;
            font-size: 0.92rem;
            color: var(--text-main);
        }
        .analysis-market {
            font-size: 0.82rem;
            color: #38bdf8;
            font-weight: 600;
        }
        .analysis-reason {
            font-size: 0.78rem;
            color: var(--text-muted);
            line-height: 1.45;
        }

        :root {
            --bg-base: #091216;
            --bg-card: rgba(15, 29, 32, 0.9);
            --bg-card-hover: rgba(21, 39, 42, 0.96);
            --border: rgba(225, 238, 220, 0.11);
            --border-glow: rgba(199, 230, 129, 0.32);
            --text-main: #edf2e8;
            --text-muted: #9aa9a2;
            --primary: #c7e681;
            --primary-glow: rgba(199, 230, 129, 0.2);
            --accent-green: #a7d978;
            --accent-green-glow: rgba(167, 217, 120, 0.2);
            --neon-blue: #83c9bd;
        }

        body {
            max-width: 1540px;
            margin: 0 auto;
            padding: 28px clamp(16px, 3.2vw, 48px) 48px;
            gap: 22px;
            background-image:
                radial-gradient(ellipse at 12% 0%, rgba(114, 157, 111, 0.13), transparent 34rem),
                radial-gradient(ellipse at 90% 20%, rgba(92, 151, 144, 0.08), transparent 30rem);
        }

        header {
            border-bottom-color: var(--border);
            padding-bottom: 18px;
        }

        .brand-logo {
            background: linear-gradient(145deg, #c7e681, #7daf8c);
            color: #12201a;
            border-radius: 15px;
            box-shadow: none;
        }

        .brand-info h1 {
            letter-spacing: -0.04em;
        }

        .metric-card,
        .live-feed-section,
        .featured-card,
        .split-card,
        .history-section {
            backdrop-filter: none;
            box-shadow: none;
        }

        .metric-card {
            border-radius: 16px;
            background: linear-gradient(145deg, rgba(20, 37, 39, 0.94), rgba(13, 25, 28, 0.96));
        }

        .metric-title {
            letter-spacing: 0.09em;
            font-size: 0.7rem;
        }

        .metric-value {
            font-family: 'Roboto', sans-serif;
            letter-spacing: -0.04em;
        }

        .live-feed-section {
            border-radius: 20px;
            background: rgba(13, 25, 28, 0.82);
        }

        .live-match-list {
            grid-template-columns: repeat(auto-fit, minmax(min(100%, 330px), 1fr));
        }

        .live-match-card {
            border-radius: 17px;
            padding: 18px;
            gap: 14px;
            background: rgba(19, 34, 36, 0.72);
            border-color: rgba(225, 238, 220, 0.09);
        }

        .live-match-status {
            color: var(--primary);
            letter-spacing: 0.11em;
        }

        .live-match-teams {
            align-items: stretch;
            flex-direction: column;
            gap: 9px;
        }

        .live-match-teams .team-block {
            width: 100%;
        }

        .live-match-teams .vs-tag {
            align-self: flex-start;
            padding-left: 52px;
            color: var(--primary);
            font: 700 1rem 'JetBrains Mono', monospace;
        }

        .live-card-meta {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 8px 14px;
            padding-top: 11px;
            border-top: 1px solid var(--border);
            color: var(--text-muted);
            font-size: 0.76rem;
        }

        .live-card-meta strong {
            color: var(--text-main);
            font-weight: 600;
        }

        .live-prediction {
            display: grid;
            gap: 5px;
            padding: 11px 12px;
            border-left: 3px solid var(--neon-blue);
            border-radius: 8px;
            background: rgba(56, 189, 248, 0.08);
        }

        .live-prediction-label {
            color: var(--text-muted);
            font-size: 0.68rem;
            font-weight: 700;
            letter-spacing: 0.06em;
            text-transform: uppercase;
        }

        .live-prediction strong {
            color: var(--text-main);
            font-size: 0.9rem;
            line-height: 1.4;
            overflow-wrap: anywhere;
        }

        .badge-sport {
            background: rgba(199, 230, 129, 0.1);
            color: #d7edaa;
            border-color: rgba(199, 230, 129, 0.22);
            border-radius: 999px;
        }

        .badge-source {
            color: #b7c8bc;
            background: rgba(225, 238, 220, 0.06);
            border-color: rgba(225, 238, 220, 0.12);
            border-radius: 999px;
        }

        .sport-btn.active {
            background: rgba(199, 230, 129, 0.14);
            border-color: rgba(199, 230, 129, 0.38);
            color: #e2f5b5;
            box-shadow: none;
        }

        .api-pill.api-rate_limited,
        .api-pill.api-error {
            border-color: rgba(248, 113, 113, 0.42);
            background: rgba(248, 113, 113, 0.09);
            color: #ffc2b8;
        }

        .api-pill.api-rate_limited .api-dot,
        .api-pill.api-error .api-dot {
            background: #f08776;
        }

        .studio-hero {
            display: grid;
            grid-template-columns: minmax(0, 1fr) auto;
            align-items: end;
            gap: 28px;
            padding: clamp(24px, 4vw, 48px);
            border: 1px solid rgba(199, 230, 129, 0.2);
            border-radius: 24px;
            background:
                radial-gradient(ellipse at 84% 20%, rgba(160, 197, 117, 0.14), transparent 30rem),
                linear-gradient(125deg, #162627, #102022 60%, #142425);
        }

        .studio-kicker {
            color: var(--primary);
            font-size: 0.72rem;
            font-weight: 800;
            letter-spacing: 0.16em;
            text-transform: uppercase;
        }

        .studio-hero h2 {
            max-width: 760px;
            margin-top: 12px;
            font-size: clamp(2rem, 5vw, 4.1rem);
            line-height: 0.98;
            letter-spacing: -0.055em;
        }

        .studio-hero p {
            max-width: 620px;
            margin-top: 16px;
            color: #b5c3ba;
            font-size: 0.98rem;
            line-height: 1.65;
        }

        .studio-hero-note {
            min-width: 190px;
            padding: 16px 18px;
            border-left: 2px solid var(--primary);
            color: #b5c3ba;
            font-size: 0.8rem;
            line-height: 1.6;
        }

        .studio-hero-note strong {
            display: block;
            margin-bottom: 4px;
            color: var(--text-main);
            font-size: 0.92rem;
        }

        .featured-section > h2 {
            color: var(--primary) !important;
            letter-spacing: 0.12em !important;
        }

        .featured-card {
            border-color: rgba(199, 230, 129, 0.2);
            border-radius: 20px;
            background: linear-gradient(120deg, rgba(21, 38, 39, 0.98), rgba(15, 29, 31, 0.98));
            box-shadow: inset 4px 0 0 rgba(199, 230, 129, 0.7);
        }

        .prono-label-sub {
            color: var(--primary);
        }

        .prono-target,
        .odds-tag {
            color: #e0efbd;
        }

        .analysis-card {
            border-radius: 16px;
            background: rgba(19, 34, 36, 0.72);
        }

        .trader-ai-banner {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 8px 14px;
            padding: 12px 16px;
            border: 1px solid rgba(245, 158, 11, 0.28);
            border-radius: 14px;
            background: rgba(245, 158, 11, 0.08);
            color: var(--text-muted);
            font-size: 0.84rem;
        }

        .trader-ai-banner strong {
            color: #f5c46b;
        }

        .trader-ai-banner.is-available {
            border-color: rgba(199, 230, 129, 0.22);
            background: rgba(199, 230, 129, 0.07);
        }

        .trader-ai-banner.is-available strong {
            color: var(--primary);
        }

        .trader-ai-statuses {
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
        }

        .trader-ai-status {
            padding: 2px 8px;
            border: 1px solid rgba(225, 238, 220, 0.14);
            border-radius: 999px;
            color: var(--text-main);
            font-size: 0.74rem;
        }

        .trader-toolbar {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 10px;
        }

        .trader-search {
            flex: 1 1 260px;
        }

        .trader-search input,
        .trader-sort select {
            width: 100%;
            min-height: 42px;
            padding: 9px 12px;
            border: 1px solid var(--border);
            border-radius: 11px;
            outline: none;
            background: rgba(19, 34, 36, 0.85);
            color: var(--text-main);
            font: inherit;
        }

        .trader-search input:focus,
        .trader-sort select:focus {
            border-color: var(--primary);
        }

        .trader-sort {
            display: flex;
            align-items: center;
            gap: 8px;
            color: var(--text-muted);
            font-size: 0.82rem;
        }

        .trader-sort select {
            width: auto;
            min-width: 175px;
        }

        .trader-summary {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
            gap: 10px;
        }

        .trader-tile {
            display: grid;
            gap: 3px;
            padding: 12px 14px;
            border: 1px solid var(--border);
            border-radius: 14px;
            background: rgba(19, 34, 36, 0.72);
        }

        .trader-tile strong {
            color: var(--text-main);
            font: 700 1.28rem 'Roboto', sans-serif;
        }

        .trader-tile span {
            color: var(--text-muted);
            font-size: 0.76rem;
        }

        .sport-btn span {
            margin-left: 4px;
            opacity: 0.75;
            font-size: 0.78em;
        }

        .live-match-card.is-approved {
            border-color: rgba(199, 230, 129, 0.24);
        }

        .live-prediction.is-abstention {
            border-left-color: var(--text-muted);
            background: rgba(225, 238, 220, 0.04);
        }

        .live-prediction-details {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 8px 12px;
            color: var(--text-muted);
            font-size: 0.78rem;
        }

        .live-prediction-odds {
            padding: 2px 9px;
            border-radius: 7px;
            background: rgba(199, 230, 129, 0.14);
            color: #e0efbd;
            font-weight: 700;
        }

        .live-prediction-reason {
            color: var(--text-muted);
            font-size: 0.78rem;
            line-height: 1.5;
        }
        .live-match-context {
            display: grid;
            gap: 5px;
            padding-top: 8px;
            border-top: 1px solid var(--border);
            color: var(--text-muted);
            font-size: 0.76rem;
            line-height: 1.45;
        }
        .live-match-context strong {
            color: var(--text-main);
        }

        .sr-only {
            position: absolute;
            width: 1px;
            height: 1px;
            padding: 0;
            margin: -1px;
            overflow: hidden;
            clip: rect(0, 0, 0, 0);
            white-space: nowrap;
            border: 0;
        }

        @media (max-width: 700px) {
            .studio-hero {
                grid-template-columns: 1fr;
                gap: 20px;
                border-radius: 19px;
            }

            .studio-hero-note {
                min-width: 0;
            }

            .trader-sort {
                width: 100%;
                justify-content: space-between;
            }

            .trader-sort select {
                flex: 1;
            }
        }

        body > *:not(script) {
            width: 100%;
            max-width: 1680px;
            min-width: 0;
            margin-inline: auto;
        }

        @media (max-width: 480px) {
            .brand-info {
                min-width: 0;
            }

            .brand-info h1 {
                flex-wrap: wrap;
            }

            .table-responsive {
                max-width: 100%;
            }
        }

        /* Interface bookmaker : navigation compacte, repères de marché et cotes lisibles. */
        :root {
            --bg-base: #07131d;
            --bg-card: #101f2b;
            --bg-card-hover: #162a37;
            --border: rgba(167, 190, 202, 0.13);
            --border-glow: rgba(176, 220, 79, 0.42);
            --text-main: #f3f7f8;
            --text-muted: #9aabb4;
            --primary: #b7dc4f;
            --primary-glow: rgba(183, 220, 79, 0.18);
            --accent-green: #a9d943;
            --accent-green-glow: rgba(169, 217, 67, 0.2);
            --neon-blue: #75c8d3;
        }

        body {
            max-width: none;
            padding: 0 0 36px;
            gap: 0;
            background:
                linear-gradient(180deg, #0d1d29 0, #07131d 250px, #07131d 100%);
        }

        body > *:not(script) {
            width: min(100% - 40px, 1440px);
            max-width: 1440px;
        }

        header {
            position: relative;
            width: 100% !important;
            max-width: none !important;
            min-height: 76px;
            padding: 12px max(20px, calc((100% - 1400px) / 2));
            border-bottom: 1px solid rgba(255, 255, 255, 0.08);
            background: #0b1924;
        }

        .brand-logo {
            width: 42px;
            height: 42px;
            border-radius: 12px;
            background: #b7dc4f;
            color: #14210c;
            font-size: 21px;
            box-shadow: none;
        }

        .brand-info h1 {
            font-size: 1.22rem;
            letter-spacing: -0.035em;
        }

        .brand-info p {
            margin-top: 3px;
            font-size: 0.75rem !important;
        }

        .app-nav {
            display: flex;
            align-items: center;
            gap: 6px;
            margin-inline: auto;
        }

        .app-nav a {
            padding: 10px 13px;
            border-radius: 8px;
            color: #afbec6;
            font-size: 0.84rem;
            font-weight: 650;
            text-decoration: none;
            transition: color 0.18s ease, background 0.18s ease;
        }

        .app-nav a:hover,
        .app-nav a:focus-visible {
            color: #f3f7f8;
            background: rgba(255, 255, 255, 0.07);
            outline: none;
        }

        .btn-sound {
            background: #142532;
            border-color: var(--border);
            border-radius: 9px;
        }

        .api-strip {
            margin-top: 18px;
            border-radius: 10px;
            background: rgba(14, 30, 42, 0.88);
        }

        .trader-ai-banner {
            margin-top: 10px;
            border-radius: 10px;
        }

        .studio-hero {
            margin-top: 22px;
            min-height: 230px;
            padding: clamp(24px, 4vw, 42px);
            border: 1px solid rgba(183, 220, 79, 0.16);
            border-radius: 16px;
            background:
                radial-gradient(ellipse at 82% 30%, rgba(183, 220, 79, 0.12), transparent 25rem),
                linear-gradient(115deg, #142a34, #10232e 58%, #152a2b);
        }

        .studio-kicker {
            display: inline-flex;
            align-items: center;
            gap: 8px;
            color: var(--primary);
            letter-spacing: 0.12em;
        }

        .studio-kicker::before {
            width: 7px;
            height: 7px;
            border-radius: 50%;
            background: currentColor;
            content: "";
        }

        .studio-hero h2 {
            max-width: 650px;
            margin-top: 14px;
            font-size: clamp(2rem, 4.2vw, 3.35rem);
            line-height: 1.03;
        }

        .studio-hero p {
            max-width: 700px;
            margin-top: 12px;
            font-size: 0.9rem;
        }

        .studio-hero-note {
            border-left-color: var(--primary);
        }

        #sportFilterBar {
            margin-top: 22px;
            gap: 8px;
            padding-bottom: 12px;
            border-bottom: 1px solid var(--border);
        }

        .sport-btn {
            min-height: 42px;
            padding: 9px 15px;
            border-radius: 9px;
            background: #10212d;
            color: #b6c4ca;
        }

        .sport-btn.active {
            border-color: rgba(183, 220, 79, 0.42);
            background: rgba(183, 220, 79, 0.12);
            color: #d7f293;
            box-shadow: inset 0 -2px 0 var(--primary);
        }

        .trader-toolbar {
            margin-top: 15px;
        }

        .trader-search input,
        .trader-sort select {
            min-height: 44px;
            border-radius: 9px;
            background: #0e1e29;
        }

        .trader-summary {
            margin-top: 14px;
            grid-template-columns: repeat(5, minmax(0, 1fr));
            gap: 8px;
        }

        .trader-tile {
            min-height: 76px;
            align-content: center;
            padding: 12px 15px;
            border-radius: 10px;
            background: #0e1d28;
        }

        .trader-tile strong {
            font-size: 1.35rem;
        }

        .live-feed-section {
            margin-top: 24px;
            padding: 20px;
            border: 1px solid var(--border);
            border-radius: 14px;
            background: #0c1a25;
        }

        .section-header h2,
        .history-controls h2 {
            font-size: 1.18rem;
            letter-spacing: -0.02em;
        }

        .live-feed-meta {
            font-size: 0.78rem;
        }

        .live-match-list {
            grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
            gap: 12px;
        }

        .live-match-card {
            gap: 13px;
            padding: 16px;
            border: 1px solid rgba(164, 188, 198, 0.14);
            border-radius: 12px;
            background: #11232f;
            transition: border-color 0.18s ease, transform 0.18s ease;
        }

        .live-match-card:hover {
            transform: translateY(-2px);
            border-color: rgba(183, 220, 79, 0.32);
        }

        .live-match-status {
            color: #b8c5ca;
            font-size: 0.68rem;
        }

        .live-match-teams {
            display: grid;
            grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
            align-items: center;
            gap: 10px;
        }

        .live-match-teams .team-block {
            min-width: 0;
            min-height: 42px;
            gap: 9px;
        }

        .live-match-teams .team-block:last-child {
            flex-direction: row-reverse;
            text-align: right;
        }

        .live-match-teams .team-block strong {
            font-size: 0.93rem;
            overflow-wrap: anywhere;
        }

        .live-match-teams .vs-tag {
            padding: 0;
            color: #8ca1ab;
            font-size: 0.78rem;
            text-align: center;
        }

        .live-card-meta {
            padding-top: 10px;
            font-size: 0.72rem;
        }

        .live-prediction {
            grid-template-columns: minmax(0, 1fr) auto;
            align-items: center;
            gap: 6px 12px;
            padding: 12px;
            border: 1px solid rgba(183, 220, 79, 0.18);
            border-left: 3px solid var(--primary);
            border-radius: 9px;
            background: rgba(183, 220, 79, 0.055);
        }

        .live-prediction-label {
            grid-column: 1 / -1;
            color: #a8b7bd;
            letter-spacing: 0.08em;
        }

        .live-prediction > strong {
            font-size: 0.92rem;
        }

        .live-prediction-details {
            grid-column: 1 / -1;
            gap: 7px 11px;
        }

        .live-prediction-odds {
            padding: 6px 11px;
            border: 1px solid rgba(183, 220, 79, 0.3);
            border-radius: 7px;
            background: #263a26;
            color: #d4ef91;
            font: 800 1rem 'JetBrains Mono', monospace;
        }

        .live-prediction-reason,
        .live-match-context {
            grid-column: 1 / -1;
        }

        .live-analysis-details {
            grid-column: 1 / -1;
            padding-top: 8px;
            border-top: 1px solid var(--border);
        }

        .live-analysis-details summary {
            color: #a9bac2;
            font-size: 0.75rem;
            font-weight: 650;
            cursor: pointer;
        }

        .live-analysis-details[open] summary {
            margin-bottom: 8px;
        }

        .live-analysis-details .live-match-context {
            margin-top: 8px;
            padding-top: 8px;
        }

        .live-prediction.is-abstention {
            border-color: var(--border);
            border-left-color: #83949d;
            background: rgba(255, 255, 255, 0.025);
        }

        .history-controls {
            margin-top: 26px;
            padding: 0 0 12px;
            border-bottom: 1px solid var(--border);
        }

        .history-tabs {
            gap: 5px;
        }

        .tab-btn {
            border-radius: 8px;
            background: transparent;
        }

        .tab-btn.active {
            background: rgba(183, 220, 79, 0.13);
            border-color: rgba(183, 220, 79, 0.32);
            color: #d7f293;
            box-shadow: none;
        }

        .dual-tables-grid,
        .history-section,
        .split-card {
            margin-top: 14px;
            border-radius: 12px;
            background: #0c1a25;
        }

        footer {
            width: min(100% - 40px, 1440px);
            max-width: 1440px;
            margin: 28px auto 0;
            border-top-color: var(--border);
        }

        @media (max-width: 900px) {
            .app-nav {
                display: none;
            }

            .trader-summary {
                grid-template-columns: repeat(3, minmax(0, 1fr));
            }
        }

        @media (max-width: 600px) {
            body > *:not(script),
            footer {
                width: min(100% - 24px, 1440px);
            }

            .app-nav {
                display: flex;
                width: 100%;
                justify-content: space-around;
                gap: 2px;
                margin: 0;
                overflow-x: auto;
                border-top: 1px solid var(--border);
            }

            .app-nav a {
                flex: 0 0 auto;
                padding: 10px 12px;
            }

            header {
                width: 100% !important;
                padding: 12px;
            }

            .studio-hero {
                margin-top: 14px;
                min-height: 0;
                padding: 22px 18px;
            }

            .studio-hero-note {
                padding-block: 10px;
            }

            #sportFilterBar {
                flex-wrap: nowrap;
                overflow-x: auto;
                padding-bottom: 12px;
                scrollbar-width: none;
            }

            #sportFilterBar::-webkit-scrollbar {
                display: none;
            }

            .sport-btn {
                flex: 0 0 auto;
            }

            .trader-summary {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }

            .trader-tile:last-child {
                grid-column: 1 / -1;
            }

            .live-feed-section {
                padding: 14px;
            }

            .live-match-card:hover {
                transform: none;
            }

            .history-controls {
                align-items: flex-start;
            }
        }

        @media (prefers-reduced-motion: reduce) {
            *,
            *::before,
            *::after {
                scroll-behavior: auto !important;
                animation-duration: 0.01ms !important;
                animation-iteration-count: 1 !important;
                transition-duration: 0.01ms !important;
            }
        }

        @supports (padding: env(safe-area-inset-top)) {
            body {
                padding-top: env(safe-area-inset-top);
                padding-right: env(safe-area-inset-right);
                padding-bottom: calc(36px + env(safe-area-inset-bottom));
                padding-left: env(safe-area-inset-left);
            }
        }
    </style>
</head>
<body>

    <!-- HEADER -->
    <header>
        <div class="brand">
            <div class="brand-logo">🤖</div>
            <div class="brand-info">
                <h1>TerminatTrader <span class="badge-live feed-disconnected" id="feedBadge" aria-live="polite"><span class="pulse-dot"></span><span id="feedStatusText">Vérification du flux</span></span></h1>
                <p style="color: var(--text-muted); font-size: 0.85rem;">Pré-match · Analyse indépendante · Football · Basket · Tennis</p>
            </div>
        </div>
        <nav class="app-nav" aria-label="Navigation principale">
            <a href="#sportFilterBar">Rencontres</a>
            <a href="#liveFeedTitle">Sélections</a>
            <a href="#historyTitle">Historique</a>
            <a href="#finishedResultsTitle">Résultats</a>
        </nav>
        <div class="header-actions">
            <button class="btn-sound" id="btnSound" onclick="toggleSound()">
                <span id="soundIcon">🔊</span> Son activé
            </button>
            <form class="logout-form" method="post" action="/logout">
                <button class="btn-sound" type="submit">Déconnexion</button>
            </form>
        </div>
    </header>

    <!-- API CONNECTORS STATUS -->
    <section class="api-strip" aria-label="État des connecteurs API" id="apiHealthBar">
        <span class="api-strip-label">Systèmes &amp; IA</span>
        <span class="api-pill"><span class="api-dot"></span> Chargement des connecteurs…</span>
    </section>

    <section class="trader-ai-banner" id="aiAvailability" aria-live="polite">
        <strong>Vérification des moteurs IA…</strong>
        <span>Les pronostics et leur disponibilité seront actualisés depuis les systèmes du bot.</span>
    </section>

    <section class="studio-hero" aria-labelledby="studioHeroTitle">
        <div>
            <div class="studio-kicker">TerminatTrader · Pré-match</div>
            <h2 id="studioHeroTitle">Vos rencontres.<br>Vos sélections.</h2>
            <p>Consultez les matchs collectés et les sélections réellement retenues par le modèle. Une abstention reste une décision; aucun résultat n’est garanti.</p>
        </div>
        <div class="studio-hero-note">
            <strong>Lecture responsable</strong>
            La cote affichée concerne uniquement la sélection du bot, jamais une grille de marché.
        </div>
    </section>

    <!-- SPORT FILTERS -->
    <div class="sport-bar" id="sportFilterBar">
        <button class="sport-btn active" id="sportBtnAll" onclick="setSportFilter(0)">🌐 Tous les sports</button>
        <button class="sport-btn" id="sportBtn1" onclick="setSportFilter(1)">⚽ Football <span id="countFootball">0</span></button>
        <button class="sport-btn" id="sportBtn4" onclick="setSportFilter(4)">🏀 Basketball <span id="countBasketball">0</span></button>
        <button class="sport-btn" id="sportBtn5" onclick="setSportFilter(5)">🎾 Tennis <span id="countTennis">0</span></button>
    </div>

    <div class="trader-toolbar">
        <label class="trader-search">
            <span class="sr-only">Rechercher une équipe ou un pronostic</span>
            <input id="matchSearch" type="search" placeholder="Rechercher une équipe ou un pronostic…" oninput="renderLiveMatches(latestMatches)">
        </label>
        <label class="trader-sort">
            <span>Trier</span>
            <select id="matchSort" onchange="renderLiveMatches(latestMatches)">
                <option value="time-asc">Heure · bientôt</option>
                <option value="time-desc">Heure · plus tard</option>
                <option value="confidence-desc">Confiance · élevée</option>
            </select>
        </label>
    </div>

    <div class="trader-summary" aria-label="Résumé des matchs affichés">
        <div class="trader-tile"><strong id="summaryMatches">0</strong><span>Matchs affichés</span></div>
        <div class="trader-tile"><strong id="summaryFootball">0</strong><span>Football</span></div>
        <div class="trader-tile"><strong id="summaryBasketball">0</strong><span>Basketball</span></div>
        <div class="trader-tile"><strong id="summaryTennis">0</strong><span>Tennis</span></div>
        <div class="trader-tile"><strong id="summaryOdds">—</strong><span>Cotes des sélections</span></div>
    </div>

    <section class="live-feed-section" aria-labelledby="liveFeedTitle">
        <div class="section-header">
            <h2 id="liveFeedTitle">Rencontres suivies</h2>
            <span class="live-feed-meta" id="feedUpdatedAt">Dernière réception : --</span>
        </div>
        <div class="live-feed-meta">Sélections confirmées uniquement · les cotes affichées sont celles de la sélection du bot.</div>
        <div class="live-match-list" id="liveMatchesList">
            <div class="live-feed-empty">Chargement des matchs du flux…</div>
        </div>
    </section>

    <!-- HISTORY CONTROLS & DUAL TABLES -->
    <div class="history-controls">
        <h2 id="historyTitle" style="font-size: 1.2rem; font-weight: 700;">Historique des signaux</h2>
        <div class="history-tabs">
            <button class="tab-btn active" id="btnTabDual" onclick="setTab('dual')">✨ <span class="tab-full">Vue Séparée</span><span class="tab-short">Séparée</span></button>
            <button class="tab-btn tab-won" id="btnTabWon" onclick="setTab('won')">🟢 <span class="tab-full">Gagnés</span><span class="tab-short">G</span> (<span id="countWon">0</span>)</button>
            <button class="tab-btn tab-lost" id="btnTabLost" onclick="setTab('lost')">🔴 <span class="tab-full">Perdus</span><span class="tab-short">P</span> (<span id="countLost">0</span>)</button>
            <button class="tab-btn" id="btnTabPending" onclick="setTab('pending')">⏳ <span class="tab-full">En Cours</span><span class="tab-short">EC</span> (<span id="countPending">0</span>)</button>
            <button class="tab-btn" id="btnTabAll" onclick="setTab('all')">📋 <span class="tab-full">Historique</span><span class="tab-short">Tout</span></button>
        </div>
    </div>

    <!-- PENDING SECTION (EN COURS) -->
    <div class="split-card split-card-pending" id="pendingSection" style="display: none;">
        <div class="split-header">
            <h3>⏳ Signaux en suivi <span class="badge-count badge-count-pending" id="pendingBadge">0 match(s)</span></h3>
        </div>
        <div class="table-responsive">
            <table>
                <thead>
                    <tr>
                        <th>Heure</th>
                        <th>Match</th>
                        <th>Type de pari</th>
                        <th>Cote</th>
                        <th>Confiance</th>
                        <th>Score actuel</th>
                        <th>Statut</th>
                    </tr>
                </thead>
                <tbody id="pendingTableBody">
                    <tr><td colspan="7" style="text-align: center; color: var(--text-muted); padding: 20px;">Aucun match en cours actuellement.</td></tr>
                </tbody>
            </table>
        </div>
    </div>

    <!-- VUE SÉPARÉE (2 COLONNES) -->
    <div class="dual-tables-grid" id="dualGrid">
        <!-- BLOC GAGNÉS -->
        <div class="split-card split-card-won" id="cardWon">
            <div class="split-header">
                <h3>🟢 Matchs Gagnés <span class="badge-count badge-count-won" id="wonBadge">0</span></h3>
                <span class="gain-pos" id="wonProfitTotal">+0.00u net</span>
            </div>
            <div class="table-responsive">
                <table>
                    <thead>
                        <tr>
                            <th>Heure</th>
                            <th>Match</th>
                            <th>Pari Gagnant</th>
                            <th>Cote</th>
                            <th>Score</th>
                            <th>Gain</th>
                        </tr>
                    </thead>
                    <tbody id="wonTableBody">
                        <tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 25px;">Chargement des victoires...</td></tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- BLOC PERDUS -->
        <div class="split-card split-card-lost" id="cardLost">
            <div class="split-header">
                <h3>🔴 Matchs Perdus <span class="badge-count badge-count-lost" id="lostBadge">0</span></h3>
                <span class="gain-neg" id="lostTotalCount">0 défaites</span>
            </div>
            <div class="table-responsive">
                <table>
                    <thead>
                        <tr>
                            <th>Heure</th>
                            <th>Match</th>
                            <th>Pari Tenté</th>
                            <th>Cote</th>
                            <th>Score</th>
                            <th>Résultat</th>
                        </tr>
                    </thead>
                    <tbody id="lostTableBody">
                        <tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 25px;">Chargement des pertes...</td></tr>
                    </tbody>
                </table>
            </div>
        </div>
    </div>

    <!-- TABLE HISTORIQUE UNIQUE (POUR ONGLETS "TOUT" ET "EN COURS") -->
    <div class="history-section" id="allSection" style="display: none;">
        <div class="section-header">
            <h2 id="allSectionTitle">Tous les Pronostics</h2>
            <span style="font-size: 0.8rem; color: var(--text-muted);">Actualisé automatiquement</span>
        </div>
        <div class="table-responsive">
            <table>
                <thead>
                    <tr>
                        <th>Heure</th>
                        <th>Match</th>
                        <th>Type de pari</th>
                        <th>Cote</th>
                        <th>Confiance</th>
                        <th>Score Final</th>
                        <th>Résultat</th>
                    </tr>
                </thead>
                <tbody id="allTableBody">
                    <tr><td colspan="7" style="text-align: center; color: var(--text-muted); padding: 30px;">Chargement de l'historique...</td></tr>
                </tbody>
            </table>
        </div>
    </div>

    <section class="history-section" id="finishedResults" aria-labelledby="finishedResultsTitle">
        <div class="section-header">
            <h2 id="finishedResultsTitle">Résultats terminés</h2>
            <span class="live-feed-meta">Tous les matchs archivés avec score final</span>
        </div>
        <div class="finished-results-toolbar">
            <label for="finishedSportFilter">Sport
                <select id="finishedSportFilter">
                    <option value="all">Tous les sports</option>
                    <option value="1">Football</option>
                    <option value="4">Basketball</option>
                    <option value="5">Tennis</option>
                </select>
            </label>
            <label for="finishedSearch">Rechercher une équipe
                <input id="finishedSearch" type="search" maxlength="100"
                       placeholder="Ex. Arsenal, Lakers, Nadal">
            </label>
            <div class="finished-results-summary" id="finishedResultsSummary" aria-live="polite">
                Chargement des résultats…
            </div>
        </div>
        <div class="table-responsive">
            <table>
                <thead>
                    <tr>
                        <th>Date</th>
                        <th>Sport</th>
                        <th>Rencontre</th>
                        <th>Score final</th>
                        <th>Source</th>
                    </tr>
                </thead>
                <tbody id="finishedResultsBody">
                    <tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:24px;">Chargement…</td></tr>
                </tbody>
            </table>
        </div>
        <div class="finished-results-pagination" aria-label="Pagination des résultats">
            <button type="button" id="finishedResultsPrevious" onclick="changeFinishedPage(-1)" disabled>← Précédent</button>
            <span id="finishedResultsPage">Page 1 sur 1</span>
            <button type="button" id="finishedResultsNext" onclick="changeFinishedPage(1)" disabled>Suivant →</button>
        </div>
    </section>

    <footer>
        Terminat-AI Bot Engine · Analyse quantitative, arbitrage Ollama local &amp; collecte multi-sports (1xBet · ESPN · Open-Meteo)
    </footer>

    <script>
        let soundEnabled = true;
        let lastPredictionId = null;
        let activeTab = 'dual';
        let activeSportFilter = 0;
        let latestRows = [];
        let latestMatches = [];
        let latestAnalyses = [];
        let finishedMatchesPage = 1;
        let finishedSearchTimer = null;

        function setTab(tab) {
            activeTab = tab;
            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active'));
            
            const btnMap = {
                'dual': 'btnTabDual',
                'won': 'btnTabWon',
                'lost': 'btnTabLost',
                'pending': 'btnTabPending',
                'all': 'btnTabAll'
            };
            const activeBtn = document.getElementById(btnMap[tab]);
            if (activeBtn) activeBtn.classList.add('active');

            const dualGrid = document.getElementById('dualGrid');
            const cardWon = document.getElementById('cardWon');
            const cardLost = document.getElementById('cardLost');
            const allSection = document.getElementById('allSection');
            const pendingSection = document.getElementById('pendingSection');
            const allSectionTitle = document.getElementById('allSectionTitle');

            if (tab === 'dual') {
                dualGrid.style.display = 'grid';
                dualGrid.style.gridTemplateColumns = window.innerWidth <= 1050 ? '1fr' : '1fr 1fr';
                cardWon.style.display = 'flex';
                cardLost.style.display = 'flex';
                allSection.style.display = 'none';
            } else if (tab === 'won') {
                dualGrid.style.display = 'grid';
                dualGrid.style.gridTemplateColumns = '1fr';
                cardWon.style.display = 'flex';
                cardLost.style.display = 'none';
                allSection.style.display = 'none';
            } else if (tab === 'lost') {
                dualGrid.style.display = 'grid';
                dualGrid.style.gridTemplateColumns = '1fr';
                cardWon.style.display = 'none';
                cardLost.style.display = 'flex';
                allSection.style.display = 'none';
            } else if (tab === 'pending') {
                dualGrid.style.display = 'none';
                allSection.style.display = 'flex';
                allSectionTitle.innerText = '⏳ Matchs en Attente / En Cours';
                renderAllTable(filterBySport(latestRows).filter(r => r.prediction_status !== 'WON' && r.prediction_status !== 'LOST'));
            } else if (tab === 'all') {
                dualGrid.style.display = 'none';
                allSection.style.display = 'flex';
                allSectionTitle.innerText = "📋 Tout l'Historique des Matchs";
                renderAllTable(filterBySport(latestRows));
            }
        }

        window.addEventListener('resize', () => {
            if (activeTab === 'dual') {
                document.getElementById('dualGrid').style.gridTemplateColumns = window.innerWidth <= 1050 ? '1fr' : '1fr 1fr';
            }
        });

        // Audio synthétisé pour éviter tout fichier audio externe
        function playAlertSound() {
            if (!soundEnabled) return;
            try {
                const ctx = new (window.AudioContext || window.webkitAudioContext)();
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = 'sine';
                osc.frequency.setValueAtTime(587.33, ctx.currentTime);
                osc.frequency.setValueAtTime(880, ctx.currentTime + 0.1);
                gain.gain.setValueAtTime(0.15, ctx.currentTime);
                gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start();
                osc.stop(ctx.currentTime + 0.35);
            } catch (e) {
                console.log("Audio non disponible", e);
            }
        }

        function toggleSound() {
            soundEnabled = !soundEnabled;
            document.getElementById('soundIcon').innerText = soundEnabled ? '🔊' : '🔇';
            document.getElementById('btnSound').innerHTML = `${soundEnabled ? '🔊' : '🔇'} Son ${soundEnabled ? 'activé' : 'coupé'}`;
        }

        function escapeHtml(value) {
            return String(value ?? '').replace(/[&<>"']/g, character => ({
                '&': '&amp;',
                '<': '&lt;',
                '>': '&gt;',
                '"': '&quot;',
                "'": '&#39;'
            })[character]);
        }

        function teamInitials(name) {
            return String(name || 'FC')
                .trim()
                .split(/\\s+/)
                .slice(0, 2)
                .map(part => part.charAt(0))
                .join('')
                .toUpperCase() || 'FC';
        }

        function isValidLogoId(value) {
            return /^[0-9]{1,12}$/.test(value) || /^[a-f0-9]{32}$/i.test(value);
        }

        function isValidLogoUrl(value) {
            return /^https?:\\/\\//i.test(String(value || ''));
        }

        function renderTeamBlock(name, logoId, logoUrl) {
            const label = String(name || 'Équipe');
            const safeName = escapeHtml(label);
            const initials = escapeHtml(teamInitials(label));
            const id = String(logoId || '');
            let logo = `<span class="club-avatar">${initials}</span>`;
            if (isValidLogoUrl(logoUrl)) {
                logo = `<img class="club-logo" src="${escapeHtml(logoUrl)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="club-avatar" hidden>${initials}</span>`;
            } else if (isValidLogoId(id)) {
                logo = `<img class="club-logo" src="https://v3.traincdn.com/resized/size40/sfiles/logo_teams/${id}.png" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="club-avatar" hidden>${initials}</span>`;
            }
            return `<span class="team-block">${logo}<strong>${safeName}</strong></span>`;
        }

        function renderMiniTeam(name, logoId, logoUrl) {
            const label = String(name || 'Équipe');
            const safeName = escapeHtml(label);
            const initials = escapeHtml(teamInitials(label));
            const id = String(logoId || '');
            let logo = `<span class="mini-avatar">${initials}</span>`;
            if (isValidLogoUrl(logoUrl)) {
                logo = `<img class="mini-logo" src="${escapeHtml(logoUrl)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="mini-avatar" hidden>${initials}</span>`;
            } else if (isValidLogoId(id)) {
                logo = `<img class="mini-logo" src="https://v3.traincdn.com/resized/size40/sfiles/logo_teams/${id}.png" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="mini-avatar" hidden>${initials}</span>`;
            }
            return `<span class="mini-team">${logo}${safeName}</span>`;
        }

        function setSportFilter(sportId) {
            activeSportFilter = Number(sportId) || 0;
            const map = { 0: 'sportBtnAll', 1: 'sportBtn1', 4: 'sportBtn4', 5: 'sportBtn5' };
            Object.values(map).forEach(id => {
                const el = document.getElementById(id);
                if (el) el.classList.remove('active');
            });
            const activeEl = document.getElementById(map[activeSportFilter]);
            if (activeEl) activeEl.classList.add('active');
            renderLiveMatches(latestMatches);
            renderFilteredHistory(latestRows);
        }

        function filterBySport(list) {
            if (!activeSportFilter) return list;
            return list.filter(item => Number(item.sport_id || 1) === activeSportFilter);
        }

        function formatFeedTimestamp(value) {
            return value ? `${String(value).replace('T', ' ')} UTC` : '--';
        }

        function getMatchTimestamp(startTs) {
            if (startTs === null || startTs === undefined || startTs === '') return null;
            let timestamp = Number(startTs);
            if (!Number.isFinite(timestamp)) {
                timestamp = Date.parse(String(startTs));
            } else if (Math.abs(timestamp) < 100000000000) {
                timestamp *= 1000;
            }
            return Number.isFinite(timestamp) ? timestamp : null;
        }

        function formatMatchDate(startTs) {
            const timestamp = getMatchTimestamp(startTs);
            if (timestamp === null) return '📅 Date à confirmer';
            const date = new Date(timestamp);
            if (Number.isNaN(date.getTime())) return '📅 Date à confirmer';
            const day = String(date.getUTCDate()).padStart(2, '0');
            const month = String(date.getUTCMonth() + 1).padStart(2, '0');
            const year = date.getUTCFullYear();
            const hour = String(date.getUTCHours()).padStart(2, '0');
            const minute = String(date.getUTCMinutes()).padStart(2, '0');
            return `📅 ${day}/${month}/${year} · ${hour}:${minute} UTC`;
        }

        function changeFinishedPage(delta) {
            finishedMatchesPage = Math.max(1, finishedMatchesPage + delta);
            fetchFinishedMatches();
        }

        function renderFinishedMatches(data) {
            const body = document.getElementById('finishedResultsBody');
            const matches = Array.isArray(data.matches) ? data.matches : [];
            const summary = data.summary || {};
            document.getElementById('finishedResultsSummary').innerText =
                `${Number(data.total || 0)} résultat(s) · ⚽ ${Number(summary.football || 0)} · 🏀 ${Number(summary.basketball || 0)} · 🎾 ${Number(summary.tennis || 0)}`;
            document.getElementById('finishedResultsPage').innerText =
                `Page ${Number(data.page || 1)} sur ${Math.max(1, Number(data.pages || 0))}`;
            document.getElementById('finishedResultsPrevious').disabled =
                Number(data.page || 1) <= 1;
            document.getElementById('finishedResultsNext').disabled =
                Number(data.page || 1) >= Number(data.pages || 0);

            if (!matches.length) {
                body.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:24px;">Aucun résultat ne correspond à ces filtres.</td></tr>';
                return;
            }

            body.innerHTML = matches.map(match => `
                <tr>
                    <td class="time-tag">${escapeHtml(formatMatchDate(match.start_ts))}</td>
                    <td>${escapeHtml(match.sport_icon || '⚽')} ${escapeHtml(match.sport_name || 'Football')}</td>
                    <td>${renderMiniTeam(match.team1 || 'Équipe 1', match.team1_logo_id, match.team1_logo_url)}
                        <span class="vs-tag">vs</span>
                        ${renderMiniTeam(match.team2 || 'Équipe 2', match.team2_logo_id, match.team2_logo_url)}</td>
                    <td><strong class="finished-score">${escapeHtml(match.final_score1)} - ${escapeHtml(match.final_score2)}</strong></td>
                    <td>${escapeHtml(match.source || '—')}</td>
                </tr>
            `).join('');
        }

        async function fetchFinishedMatches() {
            const params = new URLSearchParams({
                page: String(finishedMatchesPage),
                page_size: '25',
                sport: document.getElementById('finishedSportFilter').value,
                q: document.getElementById('finishedSearch').value.trim()
            });
            try {
                const res = await fetch(`/api/finished-matches?${params}`, { cache: 'no-store' });
                if (res.status === 401) {
                    window.location.replace('/login');
                    return;
                }
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                renderFinishedMatches(await res.json());
            } catch (err) {
                document.getElementById('finishedResultsSummary').innerText = 'Impossible de charger les résultats.';
                document.getElementById('finishedResultsBody').innerHTML =
                    '<tr><td colspan="5" style="text-align:center;color:var(--accent-red);padding:24px;">Erreur de chargement. Réessayez dans un instant.</td></tr>';
                console.error('Erreur résultats terminés:', err);
            }
        }

        function getPredictionForMatch(match) {
            const gameId = String(match.game_id);
            const analysis = latestAnalyses.find(item =>
                String(item.game_id) === gameId
                && item.approved === true
                && item.market_label
                && item.market_label !== 'Aucun pari'
            );
            if (analysis) return analysis;

            const sentPrediction = latestRows.find(item =>
                String(item.game_id) === gameId
                && item.prediction_status === 'PENDING'
                && item.market_label
                && item.market_label !== 'Aucun pari'
            );
            return sentPrediction
                ? { ...sentPrediction, selection_source: 'Signal envoyé' }
                : null;
        }

        function getAbstentionForMatch(match) {
            return latestAnalyses.find(item =>
                String(item.game_id) === String(match.game_id)
                && item.approved !== true
                && item.motif_abstention
            ) || null;
        }

        function updateTraderSummary(matches, visibleMatches) {
            const counts = {
                1: matches.filter(match => Number(match.sport_id || 1) === 1).length,
                4: matches.filter(match => Number(match.sport_id || 1) === 4).length,
                5: matches.filter(match => Number(match.sport_id || 1) === 5).length
            };
            const visibleCounts = {
                1: visibleMatches.filter(match => Number(match.sport_id || 1) === 1).length,
                4: visibleMatches.filter(match => Number(match.sport_id || 1) === 4).length,
                5: visibleMatches.filter(match => Number(match.sport_id || 1) === 5).length
            };
            document.getElementById('countFootball').innerText = counts[1];
            document.getElementById('countBasketball').innerText = counts[4];
            document.getElementById('countTennis').innerText = counts[5];
            document.getElementById('summaryMatches').innerText = visibleMatches.length;
            document.getElementById('summaryFootball').innerText = visibleCounts[1];
            document.getElementById('summaryBasketball').innerText = visibleCounts[4];
            document.getElementById('summaryTennis').innerText = visibleCounts[5];

            const odds = visibleMatches
                .map(getPredictionForMatch)
                .filter(prediction => prediction && prediction.odds !== null && prediction.odds !== undefined && prediction.odds !== '')
                .map(prediction => Number(prediction.odds))
                .filter(value => Number.isFinite(value) && value > 0);
            const oddsLabel = odds.length
                ? `${Math.min(...odds).toFixed(2)} – ${Math.max(...odds).toFixed(2)}`
                : '—';
            document.getElementById('summaryOdds').innerText = oddsLabel;
        }

        function renderLiveMatches(matches) {
            const container = document.getElementById('liveMatchesList');
            const allMatches = Array.isArray(matches) ? matches : [];
            const bySport = filterBySport(allMatches);
            const search = (document.getElementById('matchSearch')?.value || '').trim().toLocaleLowerCase();
            const filtered = bySport.filter(match => {
                if (!search) return true;
                const prediction = getPredictionForMatch(match);
                const searchable = [
                    match.team1,
                    match.team2,
                    match.sport_name,
                    match.source,
                    prediction?.market_label,
                    prediction?.reason
                ].join(' ').toLocaleLowerCase();
                return searchable.includes(search);
            });
            const sortMode = document.getElementById('matchSort')?.value || 'time-asc';
            filtered.sort((left, right) => {
                if (sortMode === 'confidence-desc') {
                    const leftConfidence = Number(getPredictionForMatch(left)?.confidence_pct);
                    const rightConfidence = Number(getPredictionForMatch(right)?.confidence_pct);
                    const leftValue = Number.isFinite(leftConfidence) ? leftConfidence : -1;
                    const rightValue = Number.isFinite(rightConfidence) ? rightConfidence : -1;
                    if (leftValue !== rightValue) return rightValue - leftValue;
                }
                const leftTime = getMatchTimestamp(left.start_ts) ?? Number.MAX_SAFE_INTEGER;
                const rightTime = getMatchTimestamp(right.start_ts) ?? Number.MAX_SAFE_INTEGER;
                return sortMode === 'time-desc' ? rightTime - leftTime : leftTime - rightTime;
            });
            updateTraderSummary(allMatches, filtered);

            if (!filtered.length) {
                container.innerHTML = '<div class="live-feed-empty">Aucun match ne correspond à ces filtres dans le flux actuel.</div>';
                return;
            }

            container.innerHTML = filtered.map(match => {
                const isFinished = match.status === 'FINISHED';
                const score1 = isFinished ? match.final_score1 : match.current_score1;
                const score2 = isFinished ? match.final_score2 : match.current_score2;
                const hasScore = (match.status === 'LIVE' || isFinished)
                    && score1 !== null
                    && score1 !== undefined
                    && score2 !== null
                    && score2 !== undefined;
                const score = hasScore
                    ? `${score1} - ${score2}`
                    : (match.status === 'LIVE' ? 'En cours' : 'Pré-match');
                const status = isFinished
                    ? '✅ TERMINÉ'
                    : (match.status === 'LIVE' ? '🔴 EN DIRECT' : '🕒 PRÉ-MATCH');
                const sportBadge = `${escapeHtml(match.sport_icon || '⚽')} ${escapeHtml(match.sport_name || 'Football')}`;
                const sourceBadge = escapeHtml(match.source || '1XBET');
                const prediction = getPredictionForMatch(match);
                const odds = prediction && prediction.odds !== null && prediction.odds !== undefined && prediction.odds !== ''
                    ? Number(prediction.odds)
                    : null;
                const confidence = prediction && prediction.confidence_pct !== null && prediction.confidence_pct !== undefined
                    ? Number(prediction.confidence_pct)
                    : null;
                const abstention = getAbstentionForMatch(match);
                const abstentionLabels = {
                    seuils_non_atteints: 'Analyse Ollama sans sélection',
                    ia_indisponible: 'Arbitres IA indisponibles — nouvelle évaluation au prochain cycle',
                    marche_non_rentable: 'Marché non rentable',
                    donnees_insuffisantes: 'Données insuffisantes'
                };
                const contextLines = prediction?.context_lines || abstention?.context_lines || [];
                const contextMarkup = Array.isArray(contextLines) && contextLines.length
                    ? `<div class="live-match-context">
                        <strong>📌 Contexte & facteurs clés</strong>
                        ${contextLines.map(line => `<span>${escapeHtml(line)}</span>`).join('')}
                    </div>`
                    : '';
                const predictionMarkup = prediction
                    ? `<div class="live-prediction">
                        <span class="live-prediction-label">Sélection du bot · confirmée</span>
                        <strong>${escapeHtml(prediction.market_label)}</strong>
                        <div class="live-prediction-details">
                            ${Number.isFinite(odds) && odds > 0 ? `<span class="live-prediction-odds">@${odds.toFixed(2)}</span>` : ''}
                            ${Number.isFinite(confidence) ? `<span>Estimation <strong>${confidence.toFixed(1)}%</strong></span>` : ''}
                            <span>${escapeHtml(prediction.selection_source || 'Ollama')}</span>
                        </div>
                        ${prediction.reason || contextMarkup
                            ? `<details class="live-analysis-details">
                                <summary>Détails de l'analyse</summary>
                                ${prediction.reason ? `<p class="live-prediction-reason">${escapeHtml(prediction.reason)}</p>` : ''}
                                ${contextMarkup}
                            </details>`
                            : ''}
                    </div>`
                    : `<div class="live-prediction is-abstention">
                        <span class="live-prediction-label">Décision Ollama</span>
                        <strong>Aucun ticket envoyé</strong>
                        <div class="live-prediction-details">${escapeHtml(abstentionLabels[abstention?.motif_abstention] || 'Aucune sélection approuvée ou envoyée pour ce match.')}</div>
                        ${abstention?.reason || contextMarkup
                            ? `<details class="live-analysis-details">
                                <summary>Détails de l'analyse</summary>
                                ${abstention?.reason ? `<p class="live-prediction-reason">${escapeHtml(abstention.reason)}</p>` : ''}
                                ${contextMarkup}
                            </details>`
                            : ''}
                    </div>`;

                return `<article class="live-match-card ${prediction ? 'is-approved' : ''}">
                    <div class="live-match-topline">
                        <span class="live-match-status">${status}</span>
                        <span class="badge-sport">${sportBadge}</span>
                    </div>
                    <div class="live-match-teams">
                        ${renderTeamBlock(match.team1, match.team1_logo_id, match.team1_logo_url)}
                        <span class="vs-tag">${escapeHtml(score)}</span>
                        ${renderTeamBlock(match.team2, match.team2_logo_id, match.team2_logo_url)}
                    </div>
                    <div class="live-card-meta">
                        <span>${escapeHtml(formatMatchDate(match.start_ts))}</span>
                        <span>Ref. <strong>#${escapeHtml(match.match_number || match.game_id || '--')}</strong></span>
                        <span>Source : <strong>${sourceBadge}</strong></span>
                    </div>
                    ${predictionMarkup}
                </article>`;
            }).join('');
        }

        async function fetchApiHealth() {
            const bar = document.getElementById('apiHealthBar');
            if (!bar) return;
            try {
                const res = await fetch('/api/health', { cache: 'no-store' });
                if (res.status === 401) { window.location.replace('/login'); return; }
                if (!res.ok) return;
                const data = await res.json();
                const apis = Array.isArray(data.apis) ? data.apis : [];
                bar.innerHTML = '<span class="api-strip-label">APIs Bot</span>' + apis.map(api => {
                    const cls = `api-${escapeHtml(api.status || 'standby')}`;
                    const detail = api.detail ? ` <span class="api-detail">(${escapeHtml(api.detail)})</span>` : '';
                    return `<span class="api-pill ${cls}"><span class="api-dot"></span>${escapeHtml(api.name)}${detail}</span>`;
                }).join('');

                const aiApis = apis.filter(api =>
                    ['ollama'].includes(api.id)
                );
                const aiStatuses = aiApis.map(api => {
                    const labels = {
                        connected: 'réponse récente',
                        configured: 'clé configurée',
                        standby: 'en attente',
                        missing: 'non configurée',
                        rate_limited: 'limite atteinte',
                        error: 'erreur'
                    };
                    return `<span class="trader-ai-status">${escapeHtml(api.name)} : ${escapeHtml(labels[api.status] || api.status || 'inconnu')}</span>`;
                }).join('');
                const hasRecentResponse = aiApis.some(api => api.status === 'connected');
                const hasConfiguredProvider = aiApis.some(api =>
                    api.status === 'connected' || api.status === 'configured'
                );
                const availability = document.getElementById('aiAvailability');
                if (availability) {
                    availability.classList.toggle('is-available', hasConfiguredProvider);
                    const title = hasRecentResponse
                        ? 'Au moins un moteur IA a répondu récemment.'
                        : hasConfiguredProvider
                            ? 'Moteur(s) IA configuré(s), sans réponse récente confirmée.'
                            : 'Aucun moteur IA externe n’est actuellement disponible.';
                    availability.innerHTML = `<strong>${title}</strong>
                        <span>Ollama analyse les données historiques, les cotes et les modèles en continu; seules ses sélections sont envoyées.</span>
                        <span class="trader-ai-statuses">${aiStatuses || '<span class="trader-ai-status">État IA indisponible</span>'}</span>`;
                }
            } catch (err) {
                console.error('Erreur santé APIs:', err);
            }
        }

        async function fetchAiAnalyses() {
            try {
                const res = await fetch('/api/analyses?limit=25', { cache: 'no-store' });
                if (res.status === 401) { window.location.replace('/login'); return; }
                if (!res.ok) return;
                const analyses = await res.json();
                latestAnalyses = Array.isArray(analyses) ? analyses : [];
                renderLiveMatches(latestMatches);
            } catch (err) {
                console.error('Erreur analyses IA:', err);
            }
        }

        async function fetchLiveMatches() {
            const badge = document.getElementById('feedBadge');
            try {
                const res = await fetch(`/api/matches?_=${Date.now()}`, { cache: 'no-store' });
                if (res.status === 401) {
                    window.location.replace('/login');
                    return;
                }
                if (!res.ok) throw new Error(`HTTP ${res.status}`);

                const data = await res.json();
                const connected = data.connected === true;
                badge.classList.toggle('feed-disconnected', !connected);
                document.getElementById('feedStatusText').innerText =
                    connected ? '1xBet connecté' : 'Flux 1xBet indisponible';
                document.getElementById('feedUpdatedAt').innerText =
                    `Dernière réception : ${formatFeedTimestamp(data.updated_at)}`;
                latestMatches = Array.isArray(data.matches) ? data.matches : [];
                renderLiveMatches(latestMatches);
            } catch (err) {
                badge.classList.add('feed-disconnected');
                document.getElementById('feedStatusText').innerText = 'Erreur du flux 1xBet';
                console.error('Erreur flux matchs 1xBet:', err);
            }
        }

        async function fetchDashboard() {
            try {
                const res = await fetch('/api/stats', { cache: 'no-store' });
                if (res.status === 401) {
                    window.location.replace('/login');
                    return;
                }
                if (!res.ok) return;
                const data = await res.json();
                const latest = data.latest;
                if (latest) {
                    if (lastPredictionId !== null && latest.id !== lastPredictionId) {
                        playAlertSound();
                    }
                    lastPredictionId = latest.id;
                }
            } catch (err) {
                console.error("Erreur stats:", err);
            }
        }

        function renderRowScore(r) {
            if (r.final_score1 !== null && r.final_score2 !== null) {
                return `<strong>${r.final_score1} - ${r.final_score2}</strong>`;
            }
            if (r.m_score1 !== null && r.m_score2 !== null) {
                return `${r.m_score1} - ${r.m_score2}`;
            }
            return '<span style="color:var(--text-muted)">--</span>';
        }

        function renderAllTable(rows) {
            const tbody = document.getElementById('allTableBody');
            if (!rows.length) {
                tbody.innerHTML = '<tr><td colspan="7" style="text-align: center; color: var(--text-muted); padding: 25px;">Aucun match trouvé pour ce filtre.</td></tr>';
                return;
            }
            tbody.innerHTML = rows.map(r => {
                let statusBadge = '<span class="badge-status status-pending">⏳ EN COURS</span>';
                if (r.prediction_status === 'WON') statusBadge = '<span class="badge-status status-won">🟢 GAGNÉ</span>';
                if (r.prediction_status === 'LOST') statusBadge = '<span class="badge-status status-lost">🔴 PERDU</span>';
                if (r.prediction_status === 'PENDING' && r.effective_status === 'LIVE') {
                    statusBadge = '<span class="badge-status status-live">🔴 LIVE</span>';
                }
                if (r.prediction_status === 'PENDING' && r.effective_status === 'PRE-MATCH') {
                    statusBadge = '<span class="badge-status status-pending">⏳ EN ATTENTE</span>';
                }
                if (r.prediction_status === 'PENDING' && r.effective_status === 'UNCONFIRMED') {
                    statusBadge = '<span class="badge-status status-pending">⏳ RÉSULTAT À CONFIRMER</span>';
                }
                const matchDate = formatMatchDate(r.start_ts);

                return `
                    <tr>
                        <td class="time-tag">${escapeHtml(r.sport_icon || '⚽')} ${escapeHtml(matchDate)}</td>
                        <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id, r.team1_logo_url)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id, r.team2_logo_url)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${escapeHtml(r.match_number || '')})</span></td>
                        <td>${escapeHtml(r.market_label)}</td>
                        <td class="odds-cell">@${r.odds}</td>
                        <td>${r.confidence_pct}%</td>
                        <td>${renderRowScore(r)}</td>
                        <td>${statusBadge}</td>
                    </tr>
                `;
            }).join('');
        }

        function renderFilteredHistory(allRows) {
            const rows = filterBySport(Array.isArray(allRows) ? allRows : []);
            const wonRows = rows.filter(r => r.prediction_status === 'WON');
            const lostRows = rows.filter(r => r.prediction_status === 'LOST');
            const pendingRows = rows.filter(r => {
                if (r.prediction_status === 'WON' || r.prediction_status === 'LOST') return false;
                if (!r.sent_at) return true;
                const sent = new Date(String(r.sent_at).replace(' ', 'T') + 'Z');
                if (Number.isNaN(sent.getTime())) return true;
                return Date.now() - sent.getTime() <= 24 * 60 * 60 * 1000;
            });

            document.getElementById('countWon').innerText = wonRows.length;
            document.getElementById('countLost').innerText = lostRows.length;
            document.getElementById('countPending').innerText = pendingRows.length;
            document.getElementById('wonBadge').innerText = wonRows.length + ' match(s)';
            document.getElementById('lostBadge').innerText = lostRows.length + ' match(s)';
            document.getElementById('lostTotalCount').innerText = `${lostRows.length} défaites`;

            let wonProfit = wonRows.reduce((acc, r) => acc + (parseFloat(r.odds) - 1.0), 0);
            document.getElementById('wonProfitTotal').innerText = '+' + wonProfit.toFixed(2) + 'u net';

            const pendingSection = document.getElementById('pendingSection');
            if (pendingRows.length > 0 && activeTab === 'dual') {
                pendingSection.style.display = 'flex';
                const liveCount = pendingRows.filter(r => r.effective_status === 'LIVE').length;
                document.getElementById('pendingBadge').innerText =
                    liveCount > 0
                        ? `${liveCount} LIVE · ${pendingRows.length - liveCount} attente`
                        : pendingRows.length + ' match(s)';
                document.getElementById('pendingTableBody').innerHTML = pendingRows.map(r => {
                    const matchDate = formatMatchDate(r.start_ts);
                    const pendingStatus = r.effective_status === 'LIVE'
                        ? '<span class="badge-status status-live">🔻 LIVE</span>'
                        : r.effective_status === 'UNCONFIRMED'
                            ? '<span class="badge-status status-pending">⏳ RÉSULTAT À CONFIRMER</span>'
                            : '<span class="badge-status status-pending">⏳ EN ATTENTE</span>';
                    return `
                        <tr>
                            <td class="time-tag">${escapeHtml(r.sport_icon || '⚽')} ${escapeHtml(matchDate)}</td>
                            <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id, r.team1_logo_url)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id, r.team2_logo_url)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${escapeHtml(r.match_number || '')})</span></td>
                            <td>${escapeHtml(r.market_label)}</td>
                            <td class="odds-cell">@${r.odds}</td>
                            <td>${r.confidence_pct}%</td>
                            <td>${renderRowScore(r)}</td>
                            <td>${pendingStatus}</td>
                        </tr>
                    `;
                }).join('');
            } else if (activeTab === 'dual') {
                pendingSection.style.display = 'none';
            }

            const wonTbody = document.getElementById('wonTableBody');
            if (!wonRows.length) {
                wonTbody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 25px;">Aucune victoire récente.</td></tr>';
            } else {
                wonTbody.innerHTML = wonRows.map(r => {
                    const matchDate = formatMatchDate(r.start_ts);
                    const profit = (parseFloat(r.odds) - 1.0).toFixed(2);
                    return `
                        <tr>
                            <td class="time-tag">${escapeHtml(r.sport_icon || '⚽')} ${escapeHtml(matchDate)}</td>
                            <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id, r.team1_logo_url)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id, r.team2_logo_url)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${escapeHtml(r.match_number || '')})</span></td>
                            <td>${escapeHtml(r.market_label)}</td>
                            <td class="odds-cell">@${r.odds}</td>
                            <td>${renderRowScore(r)}</td>
                            <td><span class="gain-pos">+${profit}u</span></td>
                        </tr>
                    `;
                }).join('');
            }

            const lostTbody = document.getElementById('lostTableBody');
            if (!lostRows.length) {
                lostTbody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 25px;">Aucune défaite récente.</td></tr>';
            } else {
                lostTbody.innerHTML = lostRows.map(r => {
                    const matchDate = formatMatchDate(r.start_ts);
                    return `
                        <tr>
                            <td class="time-tag">${escapeHtml(r.sport_icon || '⚽')} ${escapeHtml(matchDate)}</td>
                            <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id, r.team1_logo_url)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id, r.team2_logo_url)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${escapeHtml(r.match_number || '')})</span></td>
                            <td>${escapeHtml(r.market_label)}</td>
                            <td class="odds-cell">@${r.odds}</td>
                            <td>${renderRowScore(r)}</td>
                            <td><span class="gain-neg">-1.00u</span></td>
                        </tr>
                    `;
                }).join('');
            }

            if (activeTab === 'all' || activeTab === 'pending') {
                renderAllTable(activeTab === 'pending' ? pendingRows : rows);
            }
        }

        async function fetchHistory() {
            try {
                const res = await fetch('/api/history?limit=100', { cache: 'no-store' });
                if (res.status === 401) {
                    window.location.replace('/login');
                    return;
                }
                if (!res.ok) return;
                const rows = await res.json();
                latestRows = Array.isArray(rows) ? rows : [];
                renderFilteredHistory(latestRows);
                renderLiveMatches(latestMatches);
            } catch (err) {
                console.error("Erreur historique:", err);
            }
        }

        // Rafraîchissement léger pour éviter les requêtes concurrentes au serveur.
        fetchDashboard();
        fetchHistory();
        fetchLiveMatches();
        fetchFinishedMatches();
        fetchAiAnalyses();
        fetchApiHealth();
        setInterval(() => {
            if (document.hidden) return;
            fetchDashboard();
            fetchHistory();
            fetchLiveMatches();
            fetchAiAnalyses();
            fetchApiHealth();
        }, 15000);
        setInterval(fetchFinishedMatches, 60000);
        document.getElementById('finishedSportFilter').addEventListener('change', () => {
            finishedMatchesPage = 1;
            fetchFinishedMatches();
        });
        document.getElementById('finishedSearch').addEventListener('input', () => {
            window.clearTimeout(finishedSearchTimer);
            finishedSearchTimer = window.setTimeout(() => {
                finishedMatchesPage = 1;
                fetchFinishedMatches();
            }, 250);
        });
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) {
                fetchDashboard();
                fetchHistory();
                fetchLiveMatches();
                fetchFinishedMatches();
                fetchAiAnalyses();
                fetchApiHealth();
            }
        });
        window.addEventListener('pageshow', () => {
            fetchLiveMatches();
            fetchHistory();
            fetchFinishedMatches();
        });
    </script>
</body>
</html>
"""


async def index(request: web.Request) -> web.Response:
    return web.Response(
        text=INDEX_HTML,
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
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
    <title>Connexion · Terminat-AI</title>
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
            background: #07111f;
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
                radial-gradient(ellipse at 18% 16%, rgba(35, 101, 190, .22), transparent 38%),
                radial-gradient(ellipse at 85% 82%, rgba(13, 184, 133, .14), transparent 36%),
                #07111f;
        }
        body::before, body::after {
            content: "";
            position: fixed;
            width: 340px;
            height: 340px;
            border: 1px solid rgba(133, 170, 219, .08);
            border-radius: 50%;
            pointer-events: none;
        }
        body::before { top: -190px; right: -120px; }
        body::after { bottom: -220px; left: -130px; width: 430px; height: 430px; }
        .login-card {
            width: min(100%, 430px);
            position: relative;
            padding: 38px;
            border: 1px solid rgba(155, 181, 218, .16);
            border-radius: 22px;
            background: linear-gradient(150deg, rgba(20, 34, 55, .96), rgba(11, 22, 38, .98));
            box-shadow: 0 28px 80px rgba(0, 0, 0, .48), inset 0 1px rgba(255,255,255,.04);
        }
        .brand { display: flex; align-items: center; gap: 13px; margin-bottom: 32px; }
        .brand-mark {
            width: 48px; height: 48px; display: grid; place-items: center;
            border-radius: 15px; color: #06121a; font-size: 23px; font-weight: 900;
            background: linear-gradient(145deg, #72f2c3, #38c8a0);
            box-shadow: 0 8px 26px rgba(56, 200, 160, .22);
        }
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
            <div class="brand-mark" aria-hidden="true">T</div>
            <div>
                <p class="brand-name">Terminat-AI</p>
                <p class="brand-caption">Centre de suivi des pronostics</p>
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
    username_matches = hmac.compare_digest(supplied_username.encode("utf-8"), username.encode("utf-8"))
    password_matches = hmac.compare_digest(supplied_password.encode("utf-8"), password.encode("utf-8"))
    if username_matches and password_matches:
        now = time.time()
        sessions = request.app[DASHBOARD_SESSIONS_APP_KEY]
        for token, expires_at in tuple(sessions.items()):
            if expires_at <= now:
                del sessions[token]
        token = secrets.token_urlsafe(32)
        sessions[token] = now + SESSION_DURATION_SECONDS
        response = _redirect("/")
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=SESSION_DURATION_SECONDS,
            httponly=True,
            secure=True,
            samesite="Lax",
            path="/",
        )
        return response

    return _login_response("Identifiant ou mot de passe incorrect.", status=401)


async def logout(request: web.Request) -> web.Response:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        request.app[DASHBOARD_SESSIONS_APP_KEY].pop(token, None)
    response = _redirect("/login")
    response.del_cookie(SESSION_COOKIE_NAME, path="/")
    return response


def create_app() -> web.Application:
    username, password = _dashboard_credentials()
    app = web.Application(middlewares=[_dashboard_auth_middleware()])
    app[DASHBOARD_USERNAME_APP_KEY] = username or ""
    app[DASHBOARD_PASSWORD_APP_KEY] = password or ""
    app[DASHBOARD_SESSIONS_APP_KEY] = {}
    app.router.add_get("/", index)
    app.router.add_get("/assets/fonts/{filename}", font_asset)
    app.router.add_get("/login", login)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/history", api_history)
    app.router.add_get("/api/coupons", api_coupons)
    app.router.add_get("/coupons.html", coupons_page)
    app.router.add_get("/api/matches", api_matches)
    app.router.add_get("/api/finished-matches", api_finished_matches)
    app.router.add_get("/api/analyses", api_analyses)
    app.router.add_get("/api/health", api_health)
    return app


def main() -> None:
    app = create_app()
    print(f"🚀 Serveur Web Terminat-AI démarré sur http://localhost:{PORT}")
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
