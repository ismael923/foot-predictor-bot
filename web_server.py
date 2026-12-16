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

DB_PATH = _dashboard_data.DB_PATH
FONT_ASSETS = {
    "NotoFlags.woff2": Path(__file__).with_name("assets") / "fonts" / "NotoFlags.woff2",
    "RobotoVariable.woff2": Path(__file__).with_name("assets") / "fonts" / "RobotoVariable.woff2",
}
FONT_ASSET_PATHS = {f"/assets/fonts/{name}" for name in FONT_ASSETS}
PWA_ICON_PATH = "/assets/terminattrader.svg"
PWA_ICON_ASSET = Path(__file__).with_name("assets") / "terminattrader.svg"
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

        if request.path in FONT_ASSET_PATHS or request.path in {PWA_ICON_PATH, "/healthz"}:
            return await handler(request)

        if request.path == "/login":
            if not username or not password:
                return _login_response(
                    "Authentification du tableau de bord non configurée.",
                    status=503,
                )
            return await handler(request)
        if request.path in {"/manifest.webmanifest", "/sw.js"}:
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


async def oryx_dashboard(request: web.Request) -> web.Response:
    dashboard_path = Path(__file__).with_name("oryx_dashboard.html")
    return web.FileResponse(
        dashboard_path,
        headers={"Content-Type": "text/html; charset=utf-8"},
    )


async def api_stats(request: web.Request) -> web.Response:
    metrics, latest = await asyncio.gather(
        asyncio.to_thread(calculate_metrics),
        asyncio.to_thread(get_latest_prediction),
    )
    return web.json_response({
        "metrics": metrics,
        "latest": latest,
    }, headers={"Cache-Control": "no-store"})


async def api_history(request: web.Request) -> web.Response:
    limit = int(request.query.get("limit", 100))
    history = await asyncio.to_thread(get_predictions_history, limit)
    return web.json_response(history, headers={"Cache-Control": "no-store"})


async def api_coupons(request: web.Request) -> web.Response:
    history = await asyncio.to_thread(get_predictions_history, 100)
    coupon_predictions = _coupons.depuis_historique(history)
    coupon_list = _coupons.construire(coupon_predictions)
    return web.json_response(coupon_list, headers={"Cache-Control": "no-store"})


async def coupons_page(request: web.Request) -> web.Response:
    history = await asyncio.to_thread(get_predictions_history, 100)
    coupon_predictions = _coupons.depuis_historique(history)
    coupon_list = _coupons.construire(coupon_predictions)
    return web.Response(
        text=_coupons.page(coupon_list),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def api_matches(request: web.Request) -> web.Response:
    feed = await asyncio.to_thread(get_live_feed)
    return web.json_response(feed, headers={"Cache-Control": "no-store"})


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

    matches = await asyncio.to_thread(
        get_finished_matches,
        page=page,
        page_size=page_size,
        sport_id=sport_id,
        search=request.query.get("q", ""),
    )
    return web.json_response(
        matches,
        headers={"Cache-Control": "no-store"},
    )


async def api_analyses(request: web.Request) -> web.Response:
    limit = int(request.query.get("limit", 25))
    analyses = await asyncio.to_thread(get_ai_analyses_history, limit)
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
            secure=request.secure,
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
    app.router.add_get("/assets/fonts/{filename}", font_asset)
    app.router.add_get("/login", login)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/sw.js", service_worker)
    app.router.add_get(PWA_ICON_PATH, pwa_icon)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/history", api_history)
    app.router.add_get("/api/coupons", api_coupons)
    app.router.add_get("/coupons.html", coupons_page)
    app.router.add_get("/api/matches", api_matches)
    app.router.add_get("/api/finished-matches", api_finished_matches)
    app.router.add_get("/api/analyses", api_analyses)
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/team-logo", api_team_logo)
    app.router.add_get("/api/team-logo/image", api_team_logo_image)
    return app


def main() -> None:
    app = create_app()
    print(f"Serveur Web ORYX SPORT demarre sur http://localhost:{PORT}")
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
