#!/usr/bin/env python3
"""
Serveur Web Dashboard en Direct pour Terminat-AI (FC24 Penalty)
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


def get_live_feed() -> dict[str, Any]:
    return _dashboard_data.get_live_feed(db_path=DB_PATH)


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


async def api_matches(request: web.Request) -> web.Response:
    return web.json_response(get_live_feed(), headers={"Cache-Control": "no-store"})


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
    <title>Terminat-AI · Dashboard FC24 Penalty</title>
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

        .live-markets {
            display: grid;
            gap: 7px;
        }

        .live-market {
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            padding: 8px 10px;
            border-radius: 8px;
            background: rgba(255, 255, 255, 0.04);
            font-size: 0.8rem;
        }

        .live-market-label {
            min-width: 0;
            color: var(--text-muted);
            overflow-wrap: anywhere;
        }

        .live-market-odds {
            flex-shrink: 0;
            color: #38bdf8;
            font-family: 'JetBrains Mono', monospace;
            font-weight: 700;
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
            background: rgba(255,255,255,0.06);
            border: 1px solid rgba(255,255,255,0.12);
            padding: 4px;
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
            width: 22px;
            height: 22px;
            border-radius: 50%;
            object-fit: contain;
            background: rgba(255,255,255,0.05);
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

            .live-market {
                padding: 6px 8px;
                font-size: 0.72rem;
                border-radius: 6px;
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

        body > *:not(script) {
            width: 100%;
            max-width: 1680px;
            min-width: 0;
            margin-inline: auto;
        }

        @media (max-width: 480px) {
            .brand-info { min-width: 0; }
            .brand-info h1 { flex-wrap: wrap; }
            .table-responsive { max-width: 100%; }
        }
    </style>
</head>
<body>

    <!-- HEADER -->
    <header>
        <div class="brand">
            <div class="brand-logo">⚽</div>
            <div class="brand-info">
                <h1>Terminat-AI <span class="badge-live feed-disconnected" id="feedBadge" aria-live="polite"><span class="pulse-dot"></span><span id="feedStatusText">Vérification du flux 1xBet</span></span></h1>
                <p style="color: var(--text-muted); font-size: 0.85rem;">Intelligence Artificielle de Prédiction · FC24 Penalty</p>
            </div>
        </div>
        <div class="header-actions">
            <button class="btn-sound" id="btnSound" onclick="toggleSound()">
                <span id="soundIcon">🔊</span> Son activé
            </button>
            <form class="logout-form" method="post" action="/logout">
                <button class="btn-sound" type="submit">Déconnexion</button>
            </form>
        </div>
    </header>

    <aside class="promo-banner" aria-label="Bannière promotionnelle">
        <img
            src="https://v3.traincdn.com/genfiles/banners-admin-api/v2/all/466f937217bd89fa9c758b45cd3b4d621024x248s2.webp"
            alt="Bannière promotionnelle"
            loading="lazy"
            referrerpolicy="no-referrer"
        >
    </aside>

    <!-- METRICS -->
    <div class="metrics-grid">
        <div class="metric-card">
            <div class="metric-title">Taux de Réussite</div>
            <div class="metric-value val-green" id="mWinrate">--%</div>
        </div>
        <div class="metric-card">
            <div class="metric-title">Bénéfice Net</div>
            <div class="metric-value val-purple" id="mNetProfit">+0.00u</div>
        </div>
        <div class="metric-card">
            <div class="metric-title">Pronostics Validés</div>
            <div class="metric-value" id="mWonLost">0 / 0</div>
        </div>
        <div class="metric-card">
            <div class="metric-title">Cote Moyenne</div>
            <div class="metric-value val-blue" id="mAvgOdds">@0.00</div>
        </div>
    </div>

    <!-- FEATURED CARD -->
    <div class="featured-section">
        <h2 style="font-size: 1.1rem; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px;">Pronostic validé en cours</h2>
        <div class="featured-card" id="featuredCard">
            <div class="featured-main">
                <div class="match-header">
                    <span class="badge-phase" id="fPhase">PRE-MATCH</span>
                    <span class="match-id" id="fMatchId">#-- · ID --------</span>
                </div>
                <div class="match-teams" id="fTeams">Chargement du flux...</div>
                <div class="prono-box">
                    <div class="prono-label-sub">Ticket validé par Terminat-AI</div>
                    <div class="prono-target" id="fMarket">Vérification des tickets actifs...</div>
                </div>
            </div>
            <div class="featured-odds-panel">
                <div class="odds-tag" id="fOdds">--</div>
                <div class="confidence-meter">Confiance : <strong id="fConf">--%</strong></div>
                <div id="fStatusBadge"><span class="badge-status status-pending">⏳ EN ATTENTE</span></div>
            </div>
        </div>
    </div>

    <section class="live-feed-section" aria-labelledby="liveFeedTitle">
        <div class="section-header">
            <h2 id="liveFeedTitle">Matchs et cotes 1xBet</h2>
            <span class="live-feed-meta" id="feedUpdatedAt">Dernière réception : --</span>
        </div>
        <div class="live-feed-meta">Flux 1xBet transmis par le collecteur vers le tableau de bord.</div>
        <div class="live-match-list" id="liveMatchesList">
            <div class="live-feed-empty">Chargement des matchs du flux 1xBet…</div>
        </div>
    </section>

    <!-- HISTORY CONTROLS & DUAL TABLES -->
    <div class="history-controls">
        <h2 style="font-size: 1.2rem; font-weight: 700;">Historique des Pronostics</h2>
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
            <h3>⏳ Pronostics Actuellement en Cours <span class="badge-count badge-count-pending" id="pendingBadge">0 match(s)</span></h3>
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

    <footer>
        Terminat-AI Engine · Modèle bayésien & algorithme de valeur prédictive · Données synchronisées 1xBet FC24 Penalty
    </footer>

    <script>
        let soundEnabled = true;
        let lastPredictionId = null;
        let activeTab = 'dual';
        let latestRows = [];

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
                renderAllTable(latestRows.filter(r => r.prediction_status !== 'WON' && r.prediction_status !== 'LOST'));
            } else if (tab === 'all') {
                dualGrid.style.display = 'none';
                allSection.style.display = 'flex';
                allSectionTitle.innerText = "📋 Tout l'Historique des Matchs";
                renderAllTable(latestRows);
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
                .split(/\s+/)
                .slice(0, 2)
                .map(part => part.charAt(0))
                .join('')
                .toUpperCase() || 'FC';
        }

        function isValidLogoId(value) {
            return /^[0-9]{1,12}$/.test(value) || /^[a-f0-9]{32}$/i.test(value);
        }

        function renderTeamBlock(name, logoId) {
            const label = String(name || 'Équipe');
            const safeName = escapeHtml(label);
            const initials = escapeHtml(teamInitials(label));
            const id = String(logoId || '');
            let logo = `<span class="club-avatar">${initials}</span>`;
            if (isValidLogoId(id)) {
                logo = `<img class="club-logo" src="https://v3.traincdn.com/resized/size24/sfiles/logo_teams/${id}.png" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="club-avatar" hidden>${initials}</span>`;
            }
            return `<span class="team-block">${logo}<strong>${safeName}</strong></span>`;
        }

        function renderMiniTeam(name, logoId) {
            const label = String(name || 'Équipe');
            const safeName = escapeHtml(label);
            const initials = escapeHtml(teamInitials(label));
            const id = String(logoId || '');
            let logo = `<span class="mini-avatar">${initials}</span>`;
            if (isValidLogoId(id)) {
                logo = `<img class="mini-logo" src="https://v3.traincdn.com/resized/size24/sfiles/logo_teams/${id}.png" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="mini-avatar" hidden>${initials}</span>`;
            }
            return `<span class="mini-team">${logo}${safeName}</span>`;
        }

        function formatFeedTimestamp(value) {
            return value ? `${String(value).replace('T', ' ')} UTC` : '--';
        }

        function renderLiveMatches(matches) {
            const container = document.getElementById('liveMatchesList');
            if (!matches.length) {
                container.innerHTML = '<div class="live-feed-empty">Aucun match récent reçu du collecteur 1xBet.</div>';
                return;
            }

            container.innerHTML = matches.map(match => {
                const hasScore = match.status === 'LIVE'
                    && match.current_score1 !== null
                    && match.current_score2 !== null;
                const score = hasScore
                    ? `${match.current_score1} - ${match.current_score2}`
                    : 'Score à venir';
                const status = match.status === 'LIVE' ? 'EN DIRECT' : 'À VENIR';
                const markets = Array.isArray(match.markets) ? match.markets : [];
                const marketHtml = markets.length
                    ? markets.map(market => {
                        const label = [market.group, market.label || market.outcome]
                            .filter(Boolean)
                            .join(' · ');
                        return `<div class="live-market">
                            <span class="live-market-label">${escapeHtml(label || 'Marché 1xBet')}</span>
                            <span class="live-market-odds">@${escapeHtml(Number(market.odds).toFixed(3))}</span>
                        </div>`;
                    }).join('')
                    : '<div class="live-feed-empty">Aucune cote récente pour ce match.</div>';

                return `<article class="live-match-card">
                    <div class="live-match-topline">
                        <span class="live-match-status">${status}</span>
                        <span class="live-match-score">${escapeHtml(score)}</span>
                    </div>
                    <div class="live-match-teams">
                        ${renderTeamBlock(match.team1, match.team1_logo_id)}
                        <span class="vs-tag">vs</span>
                        ${renderTeamBlock(match.team2, match.team2_logo_id)}
                    </div>
                    <span class="time-tag">Match #${escapeHtml(match.match_number || '--')}</span>
                    <div class="live-markets">${marketHtml}</div>
                </article>`;
            }).join('');
        }

        async function fetchLiveMatches() {
            const badge = document.getElementById('feedBadge');
            try {
                const res = await fetch('/api/matches', { cache: 'no-store' });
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
                renderLiveMatches(Array.isArray(data.matches) ? data.matches : []);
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
                
                // Metrics
                const m = data.metrics;
                document.getElementById('mWinrate').innerText = m.winrate + '%';
                document.getElementById('mNetProfit').innerText = (m.net_profit >= 0 ? '+' : '') + m.net_profit + 'u';
                document.getElementById('mWonLost').innerText = `${m.won}G / ${m.lost}P`;
                document.getElementById('mAvgOdds').innerText = '@' + m.avg_odds;

                // Latest featured
                const latest = data.latest;
                if (latest) {
                    if (lastPredictionId !== null && latest.id !== lastPredictionId) {
                        playAlertSound();
                    }
                    lastPredictionId = latest.id;

                    document.getElementById('fPhase').innerText = latest.phase || 'PRE-MATCH';
                    document.getElementById('fMatchId').innerText = `#${latest.match_number || '--'} · ID ${latest.game_id}`;
                    document.getElementById('fTeams').innerHTML =
                        `${renderTeamBlock(latest.team1, latest.team1_logo_id)} <span class="vs-tag">vs</span> ${renderTeamBlock(latest.team2, latest.team2_logo_id)}`;
                    document.getElementById('fMarket').innerText = `👉 ${latest.market_label}`;
                    document.getElementById('fOdds').innerText = '@' + latest.odds;
                    document.getElementById('fConf').innerText = latest.confidence_pct + '%';

                    let badgeHtml = '';
                    if (latest.prediction_status === 'WON') {
                        badgeHtml = '<span class="badge-status status-won">🟢 GAGNÉ</span>';
                    } else if (latest.prediction_status === 'LOST') {
                        badgeHtml = '<span class="badge-status status-lost">🔴 PERDU</span>';
                    } else {
                        badgeHtml = '<span class="badge-status status-pending">⏳ EN ATTENTE</span>';
                    }
                    document.getElementById('fStatusBadge').innerHTML = badgeHtml;
                } else {
                    document.getElementById('fPhase').innerText = 'AUCUN PARI';
                    document.getElementById('fMatchId').innerText = 'Aucun ticket actif';
                    document.getElementById('fTeams').innerText =
                        'Le flux des matchs continue ; aucun ticket validé en cours.';
                    document.getElementById('fMarket').innerText =
                        'Aucun pari ne satisfait actuellement les critères de validation.';
                    document.getElementById('fOdds').innerText = '--';
                    document.getElementById('fConf').innerText = '--';
                    document.getElementById('fStatusBadge').innerHTML =
                        '<span class="badge-status status-pending">AUCUN TICKET ACTIF</span>';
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
                const time = (r.sent_at || '').split(' ')[1] || r.sent_at || '--:--';

                return `
                    <tr>
                        <td class="time-tag">${time}</td>
                        <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${r.match_number || ''})</span></td>
                        <td>${r.market_label}</td>
                        <td class="odds-cell">@${r.odds}</td>
                        <td>${r.confidence_pct}%</td>
                        <td>${renderRowScore(r)}</td>
                        <td>${statusBadge}</td>
                    </tr>
                `;
            }).join('');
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
                latestRows = rows;
                
                const wonRows = rows.filter(r => r.prediction_status === 'WON');
                const lostRows = rows.filter(r => r.prediction_status === 'LOST');
                const pendingRows = rows.filter(r => r.prediction_status !== 'WON' && r.prediction_status !== 'LOST');

                // Mettre à jour les compteurs
                document.getElementById('countWon').innerText = wonRows.length;
                document.getElementById('countLost').innerText = lostRows.length;
                document.getElementById('countPending').innerText = pendingRows.length;
                document.getElementById('wonBadge').innerText = wonRows.length + ' match(s)';
                document.getElementById('lostBadge').innerText = lostRows.length + ' match(s)';
                document.getElementById('lostTotalCount').innerText = `${lostRows.length} défaites`;

                // Calcul du gain net cumulé sur les gagnés
                let wonProfit = wonRows.reduce((acc, r) => acc + (parseFloat(r.odds) - 1.0), 0);
                document.getElementById('wonProfitTotal').innerText = '+' + wonProfit.toFixed(2) + 'u net';

                // Gestion de la section En Cours
                const pendingSection = document.getElementById('pendingSection');
                if (pendingRows.length > 0 && activeTab === 'dual') {
                    pendingSection.style.display = 'flex';
                    document.getElementById('pendingBadge').innerText = pendingRows.length + ' match(s)';
                    document.getElementById('pendingTableBody').innerHTML = pendingRows.map(r => {
                        const time = (r.sent_at || '').split(' ')[1] || r.sent_at || '--:--';
                        return `
                            <tr>
                                <td class="time-tag">${time}</td>
                                <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${r.match_number || ''})</span></td>
                                <td>${r.market_label}</td>
                                <td class="odds-cell">@${r.odds}</td>
                                <td>${r.confidence_pct}%</td>
                                <td>${renderRowScore(r)}</td>
                                <td><span class="badge-status status-pending">⏳ EN ATTENTE</span></td>
                            </tr>
                        `;
                    }).join('');
                } else if (activeTab === 'dual') {
                    pendingSection.style.display = 'none';
                }

                // 🟢 Tableau des GAGNÉS
                const wonTbody = document.getElementById('wonTableBody');
                if (!wonRows.length) {
                    wonTbody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 25px;">Aucune victoire récente.</td></tr>';
                } else {
                    wonTbody.innerHTML = wonRows.map(r => {
                        const time = (r.sent_at || '').split(' ')[1] || r.sent_at || '--:--';
                        const profit = (parseFloat(r.odds) - 1.0).toFixed(2);
                        return `
                            <tr>
                                <td class="time-tag">${time}</td>
                                <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${r.match_number || ''})</span></td>
                                <td>${r.market_label}</td>
                                <td class="odds-cell">@${r.odds}</td>
                                <td>${renderRowScore(r)}</td>
                                <td><span class="gain-pos">+${profit}u</span></td>
                            </tr>
                        `;
                    }).join('');
                }

                // 🔴 Tableau des PERDUS
                const lostTbody = document.getElementById('lostTableBody');
                if (!lostRows.length) {
                    lostTbody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 25px;">Aucune défaite récente.</td></tr>';
                } else {
                    lostTbody.innerHTML = lostRows.map(r => {
                        const time = (r.sent_at || '').split(' ')[1] || r.sent_at || '--:--';
                        return `
                            <tr>
                                <td class="time-tag">${time}</td>
                                <td>${renderMiniTeam(r.team1 || 'Eq1', r.team1_logo_id)} <span class="vs-tag">vs</span> ${renderMiniTeam(r.team2 || 'Eq2', r.team2_logo_id)} <span style="color:var(--text-muted);font-size:0.75rem;">(#${r.match_number || ''})</span></td>
                                <td>${r.market_label}</td>
                                <td class="odds-cell">@${r.odds}</td>
                                <td>${renderRowScore(r)}</td>
                                <td><span class="gain-neg">-1.00u</span></td>
                            </tr>
                        `;
                    }).join('');
                }

                // Mise à jour de la table "Tout" si actuellement active
                if (activeTab === 'all' || activeTab === 'pending') {
                    if (activeTab === 'pending') {
                        renderAllTable(pendingRows);
                    } else {
                        renderAllTable(rows);
                    }
                }
            } catch (err) {
                console.error("Erreur historique:", err);
            }
        }

        // Rafraîchissement automatique toutes les 3 secondes
        fetchDashboard();
        fetchHistory();
        fetchLiveMatches();
        setInterval(() => {
            fetchDashboard();
            fetchHistory();
            fetchLiveMatches();
        }, 3000);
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
            border: 0; border-radius: 8px; color: #93a6bf; background: transparent; cursor: pointer;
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
        @media (max-height: 520px) { body { place-items: start center; } }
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
                        <svg class="icon-eye" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"></path><circle cx="12" cy="12" r="3"></circle></svg>
                        <svg class="icon-eye-off" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3 3 18 18"></path><path d="M10.6 10.6a2 2 0 0 0 2.8 2.8"></path><path d="M9.9 5.2A10.7 10.7 0 0 1 12 5c6.4 0 10 7 10 7a15.7 15.7 0 0 1-3.1 3.8"></path><path d="M6.2 6.2C3.5 8 2 12 2 12s3.6 7 10 7a10.7 10.7 0 0 0 4-.8"></path></svg>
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
            passwordToggle.setAttribute("aria-label", isVisible ? "Afficher le mot de passe" : "Masquer le mot de passe");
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
    app.router.add_get("/api/matches", api_matches)
    return app


def main() -> None:
    app = create_app()
    print(f"🚀 Serveur Web Terminat-AI démarré sur http://localhost:{PORT}")
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
