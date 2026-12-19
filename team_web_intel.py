"""Module d'accès Internet temps réel (Google News + Web) pour Terminat-AI.

Permet à Terminat-AI de collecter automatiquement des informations fraîches sur
les équipes d'un match (blessures, suspensions, forme récente, dynamique, enjeux)
depuis Google News RSS et le Web public, avec mise en cache SQLite (TTL 2h)
et garde-fou anti-latence (timeout court non bloquant).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests

from src.config import HISTORY_DB_PATH
try:
    from gemini_web_engine import gemini_team_web_research as _gemini_team_web_research
except ImportError:
    _gemini_team_web_research = None

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_SEC = 3.5
_CACHE_TTL_SEC = 7200.0  # 2 heures par affiche
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}

_NEGATIVE_MARKERS = re.compile(
    r"\b(?:bless[ée]e?s?|blessure|forfait|absent[es]?|suspendu[es]?|suspension|"
    r"incertain[es]?|carton\s+rouge|crise|d[ée]faite|chute|limog[ée]|"
    r"injur(?:y|ed|ies)|ruled\s+out|suspended|doubtful|sidelined|crisis|losing\s+streak)\b",
    re.IGNORECASE,
)
_POSITIVE_MARKERS = re.compile(
    r"\b(?:invaincu[es]?|en\s+forme|s[ée]rie\s+de\s+victoires?|de\s+retour|retour|"
    r"qualifi[ée]e?s?|leader|en\s+t[êe]te|domine|succ[èe]s|triomphe|"
    r"unbeaten|winning\s+streak|in\s+form|returns?|boost|dominant)\b",
    re.IGNORECASE,
)

_MEM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MEM_LOCK = threading.Lock()


def _clean_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", unescape(str(raw or "")))
    return re.sub(r"\s+", " ", text).strip()


def _google_news_rss(query: str, *, lang: str = "fr", max_items: int = 4) -> list[dict[str, str]]:
    """Interroge Google News RSS (gratuit, sans clé API, actualités fraîches)."""
    q = str(query or "").strip()
    if not q:
        return []
    if lang == "en":
        hl, gl, ceid = "en-US", "US", "US:en"
    else:
        hl, gl, ceid = "fr", "FR", "FR:fr"
    url = (
        f"https://news.google.com/rss/search?q={quote_plus(q)}"
        f"&hl={hl}&gl={gl}&ceid={ceid}"
    )
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=_HTTP_TIMEOUT_SEC)
        if resp.status_code != 200 or not resp.text:
            return []
        root = ET.fromstring(resp.text)
    except Exception:
        return []

    results: list[dict[str, str]] = []
    for item in root.findall(".//item")[:max_items]:
        title = _clean_html(item.findtext("title") or "")
        link = str(item.findtext("link") or "").strip()
        pub_date = str(item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        source_name = (
            _clean_html(source_el.text)
            if source_el is not None and source_el.text
            else "Google News"
        )
        if title:
            results.append(
                {
                    "title": title[:180],
                    "url": link,
                    "source": source_name[:60],
                    "published": pub_date[:40],
                }
            )
    return results


def _score_articles(articles: list[dict[str, str]]) -> dict[str, Any]:
    """Détecte les signaux factuels (absences / dynamique) dans les titres Google News."""
    pos_hits = 0
    neg_hits = 0
    alerts: list[str] = []
    for art in articles:
        title = str(art.get("title") or "")
        has_neg = bool(_NEGATIVE_MARKERS.search(title))
        has_pos = bool(_POSITIVE_MARKERS.search(title))
        if has_neg:
            neg_hits += 1
            if len(alerts) < 2:
                alerts.append(f"Alerte : {title}")
        if has_pos:
            pos_hits += 1
            if not has_neg and len(alerts) < 2:
                alerts.append(f"Forme : {title}")
    # Indice borné [-1, +1]
    raw = (pos_hits - neg_hits) / max(1, len(articles))
    return {
        "positive_hits": pos_hits,
        "negative_hits": neg_hits,
        "sentiment_score": round(max(-1.0, min(1.0, raw)), 3),
        "alerts": alerts,
    }


def _ensure_cache_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS team_web_intel_cache (
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            fetched_at REAL NOT NULL
        )
        """
    )


def _read_db_cache(cache_key: str, db_path: Path | str | None) -> dict[str, Any] | None:
    path = Path(db_path or HISTORY_DB_PATH)
    if not path.exists():
        return None
    try:
        with closing(sqlite3.connect(str(path), timeout=3)) as conn:
            _ensure_cache_table(conn)
            row = conn.execute(
                "SELECT payload_json, fetched_at FROM team_web_intel_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            if (time.time() - float(row[1] or 0.0)) > _CACHE_TTL_SEC:
                return None
            data = json.loads(row[0])
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_db_cache(cache_key: str, payload: dict[str, Any], db_path: Path | str | None) -> None:
    path = Path(db_path or HISTORY_DB_PATH)
    if not path.exists():
        return
    try:
        with closing(sqlite3.connect(str(path), timeout=3)) as conn, conn:
            _ensure_cache_table(conn)
            conn.execute(
                """
                INSERT INTO team_web_intel_cache (cache_key, payload_json, fetched_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at
                """,
                (cache_key, json.dumps(payload, ensure_ascii=False, separators=(",", ":")), time.time()),
            )
    except Exception:
        pass


def fetch_match_web_intelligence(
    team1: str,
    team2: str,
    *,
    sport: str = "football",
    league: str = "",
    db_path: Path | str | None = None,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Collecte en parallèle les données Google News / Web des deux équipes d'un match."""
    t1 = str(team1 or "").strip()
    t2 = str(team2 or "").strip()
    sport_clean = str(sport or "football").strip().lower()
    if not t1 or not t2:
        return {"available": False, "sources": [], "summary_lines": [], "team1_edge": 0.0}

    cache_key = f"{sport_clean}|{t1.casefold()}|{t2.casefold()}"
    now = time.time()
    with _MEM_LOCK:
        cached = _MEM_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _CACHE_TTL_SEC:
            return dict(cached[1])

    db_cached = _read_db_cache(cache_key, db_path)
    if db_cached is not None:
        with _MEM_LOCK:
            _MEM_CACHE[cache_key] = (now, db_cached)
        return dict(db_cached)

    if not allow_network:
        return {"available": False, "sources": [], "summary_lines": [], "team1_edge": 0.0}

    sport_kw = "basketball" if "basket" in sport_clean else ("tennis" if "tennis" in sport_clean else "football")
    q_match = f'"{t1}" "{t2}" {sport_kw}'
    q_t1 = f'"{t1}" {sport_kw} (blessure OR forfait OR forme OR composition OR injury)'
    q_t2 = f'"{t2}" {sport_kw} (blessure OR forfait OR forme OR composition OR injury)'

    match_news: list[dict[str, str]] = []
    t1_news: list[dict[str, str]] = []
    t2_news: list[dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_match = pool.submit(_google_news_rss, q_match, lang="fr", max_items=3)
        f_t1 = pool.submit(_google_news_rss, q_t1, lang="fr", max_items=3)
        f_t2 = pool.submit(_google_news_rss, q_t2, lang="fr", max_items=3)
        wait([f_match, f_t1, f_t2], timeout=_HTTP_TIMEOUT_SEC + 0.5)
        try:
            if f_match.done():
                match_news = f_match.result() or []
        except Exception:
            pass
        try:
            if f_t1.done():
                t1_news = f_t1.result() or []
        except Exception:
            pass
        try:
            if f_t2.done():
                t2_news = f_t2.result() or []
        except Exception:
            pass

    # Fallback anglais si Google News FR n'a rien trouvé pour une équipe internationale
    if not t1_news and not t2_news and not match_news:
        match_news = _google_news_rss(f'"{t1}" "{t2}" {sport_kw}', lang="en", max_items=3)

    t1_eval = _score_articles(t1_news)
    t2_eval = _score_articles(t2_news)
    # Avantage net équipe 1 borné strictement à [-0.03, +0.03] (prudent)
    raw_edge = (t1_eval["sentiment_score"] - t2_eval["sentiment_score"]) * 0.025
    team1_edge = round(max(-0.03, min(0.03, raw_edge)), 4)

    summary_lines: list[str] = []
    if match_news:
        summary_lines.append(f"Presse match ({match_news[0]['source']}) : {match_news[0]['title']}")
    if t1_eval["alerts"]:
        summary_lines.append(f"{t1} — {t1_eval['alerts'][0]}")
    elif t1_news:
        summary_lines.append(f"{t1} ({t1_news[0]['source']}) : {t1_news[0]['title']}")
    if t2_eval["alerts"]:
        summary_lines.append(f"{t2} — {t2_eval['alerts'][0]}")
    elif t2_news:
        summary_lines.append(f"{t2} ({t2_news[0]['source']}) : {t2_news[0]['title']}")

    all_sources: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    for art in (match_news + t1_news + t2_news):
        tl = art["title"].casefold()
        if tl in seen_titles:
            continue
        seen_titles.add(tl)
        all_sources.append(art)
        if len(all_sources) >= 6:
            break

    # Enrichissement optionnel via Gemini Google Search Grounding (si GEMINI_API_KEY est définie)
    gemini_brief = ""
    provider_name = "Google News RSS + Web"
    if _gemini_team_web_research is not None:
        try:
            gem = _gemini_team_web_research(t1, t2, sport=sport_kw, league=league)
            if gem and gem.get("text"):
                gemini_brief = str(gem["text"])[:500]
                provider_name = str(gem.get("provider") or "Gemini Google Search")
                first_line = gemini_brief.splitlines()[0].strip("-*• ").strip()
                if first_line:
                    summary_lines.insert(0, f"Google Search (Gemini) : {first_line[:180]}")
                for gs in gem.get("sources") or []:
                    if isinstance(gs, dict) and gs.get("url") and len(all_sources) < 8:
                        all_sources.append(
                            {
                                "title": str(gs.get("title") or "Source Google")[:180],
                                "url": str(gs.get("url") or ""),
                                "source": "Google Search",
                                "published": "",
                            }
                        )
        except Exception:
            pass

    payload: dict[str, Any] = {
        "available": bool(all_sources or gemini_brief),
        "provider": provider_name,
        "team1": t1,
        "team2": t2,
        "league": league,
        "team1_sentiment": t1_eval,
        "team2_sentiment": t2_eval,
        "team1_edge": team1_edge,
        "summary_lines": summary_lines[:4],
        "gemini_brief": gemini_brief,
        "sources": all_sources,
        "fetched_at": int(now),
    }
    with _MEM_LOCK:
        _MEM_CACHE[cache_key] = (now, payload)
    _write_db_cache(cache_key, payload, db_path)
    return payload
