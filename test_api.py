#!/usr/bin/env python3
"""Test script for API endpoints."""
import urllib.request
import urllib.parse
import http.cookiejar
import sys

from src.config import Config

endpoints = [
    "/api/stats",
    "/api/matches",
    "/api/history",
    "/api/exact-scores?limit=5",
    "/api/retro-reviews?limit=5",
]

cookie_jar = http.cookiejar.CookieJar()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(cookie_jar),
    NoRedirect(),
)

username = str(Config.get("DASHBOARD_USERNAME", "") or "")
password = str(Config.get("DASHBOARD_PASSWORD", "") or "")
login_ok = False
if username and password:
    login_request = urllib.request.Request(
        "http://localhost:8080/login",
        data=urllib.parse.urlencode(
            {"username": username, "password": password}
        ).encode("utf-8"),
        method="POST",
    )
    try:
        login_response = opener.open(login_request, timeout=5)
        login_ok = login_response.status in (200, 303)
    except urllib.error.HTTPError as exc:
        login_ok = exc.code == 303
    except Exception as exc:
        print(f"[ERREUR] /login: {exc}")

if not login_ok:
    print("[ERREUR] /login: identifiants dashboard indisponibles ou connexion refusee")
    sys.exit(1)

for endpoint in endpoints:
    try:
        url = "http://localhost:8080" + endpoint
        r = opener.open(url, timeout=5)
        body = r.read().decode('utf-8', errors='ignore')[:100]
        print(f"[OK] {endpoint}: Status {r.status}")
        print(f"   Body: {body}")
    except Exception as e:
        print(f"[ERREUR] {endpoint}: {e}")
    print()

sys.exit(0)