#!/usr/bin/env python3
"""Test de connectivite: 1xBet + Telegram."""
import asyncio
import json
import logging
import sys
from urllib.request import Request, urlopen

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    import requests as curl_requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

def test():
    from src.config import FEED_API_URL, GROQ_API_KEY, TELEGRAM_BOT_TOKEN

    print(f"TOKEN: {bool(TELEGRAM_BOT_TOKEN)} | GROQ: {bool(GROQ_API_KEY)}")
    print(f"URL: {FEED_API_URL[:70]}")

    # Test 1xBet
    try:
        r = curl_requests.get(
            FEED_API_URL,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            **({"impersonate": "chrome131"} if hasattr(curl_requests, "get") and curl_requests.__name__ == "curl_cffi.requests" else {}),
        )
        data = r.json()
        if isinstance(data, dict):
            matches = data.get("value", [])
        elif isinstance(data, list):
            matches = data
        else:
            matches = []
        print(f"[1xBet] OK: {len(matches)} matchs recus")
        for m in matches[:3]:
            t1 = m.get("team1") or m.get("opp1") or "?"
            t2 = m.get("team2") or m.get("opp2") or "?"
            gid = m.get("game_id") or m.get("id") or "?"
            print(f"  - {t1} vs {t2} (id={gid})")
    except Exception as exc:
        print(f"[1xBet] ERREUR: {exc}")

    # Test Telegram
    try:
        req = Request(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getMe")
        resp = json.loads(urlopen(req, timeout=10).read())
        print(f"[Telegram] OK: @{resp['result']['username']}")
    except Exception as exc:
        print(f"[Telegram] ERREUR: {exc}")


if __name__ == "__main__":
    test()

import urllib.error

def _skip_if_local_server_down(test_case, exc):
    msg = str(exc)
    if isinstance(exc, (ConnectionRefusedError, urllib.error.URLError)) and ('10061' in msg or 'refus' in msg.lower() or 'actively refused' in msg.lower()):
        test_case.skipTest(f'Serveur local inactif : {exc}')
