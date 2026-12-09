#!/usr/bin/env python3
"""Inspecte StageTableWhoWins id=106 et cherche les IDs Basket/Tennis."""
import requests
import json

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fr,fr-FR;q=0.9,en;q=0.8",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0",
    "x-app-n": "__BETTING_APP__",
    "x-requested-with": "XMLHttpRequest",
    "x-svc-source": "__BETTING_APP__",
    "Referer": "https://1xbet.sn/fr/top-events/la-liga",
}

# Inspecter id=106 en detail
print("=== id=106 (La Liga) ===")
url = "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=106&lng=fr&ref=161"
r = requests.get(url, timeout=8, headers=HEADERS)
data = r.json()
print(json.dumps(data, indent=2, ensure_ascii=False)[:1500])

# Chercher les IDs basket/tennis via l'endpoint de navigation
print("\n=== MENU SPORTS 1xBet ===")
nav_urls = [
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=4&lng=fr&ref=161",   # basket?
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=5&lng=fr&ref=161",   # tennis?
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=107&lng=fr&ref=161", # autre?
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=108&lng=fr&ref=161",
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=110&lng=fr&ref=161",
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=120&lng=fr&ref=161",
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=130&lng=fr&ref=161",
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=140&lng=fr&ref=161",
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=150&lng=fr&ref=161",
    "https://1xbet.sn/service-api/main-line-feed/v3/StageTableWhoWins?cfView=3&fcountry=165&gr=448&id=200&lng=fr&ref=161",
]
for url in nav_urls:
    id_val = url.split("id=")[1].split("&")[0]
    try:
        r = requests.get(url, timeout=5, headers=HEADERS)
        d = r.json()
        if isinstance(d, list) and d:
            item = d[0]
            sport_id = item.get("sportId", "?")
            groups = item.get("groups", [])
            g_name = groups[0].get("name", "?") if groups else "?"
            print(f"id={id_val}: sportId={sport_id}, group={g_name}, {len(groups)} groupes")
        elif isinstance(d, list):
            print(f"id={id_val}: liste vide")
    except Exception as exc:
        print(f"id={id_val}: ERR {str(exc)[:40]}")
