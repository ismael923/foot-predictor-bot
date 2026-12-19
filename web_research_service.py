"""Service de recherche Web multi-sources et assistant intelligent Terminat-AI.

Sources Web publiques et gratuites (sans clé API, exécutées en parallèle) :
- DuckDuckGo Instant Answer API
- DuckDuckGo Recherche Web HTML
- Google News RSS (actualités françaises fraîches)
- Wikipédia FR (synthèse encyclopédique)
- ESPN Search API (équipes, joueurs et compétitions)

Combine systématiquement la base interne (`football_history.db` + `TerminatAI`)
avec le Web et mémorise les synthèses dans `ai_web_knowledge` (SQLite).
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
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

import requests

from src.config import HISTORY_DB_PATH

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_SEC = 5.5
_CACHE_TTL_SEC = 300.0
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}
_WIKI_HEADERS = {
    "User-Agent": "OryxAssistance/2.0 (Educational Project; https://localhost)",
    "Accept": "application/json",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}

_CONVERSATIONAL_PREFIX_RE = re.compile(
    r"^(?:"
    r"bonjour|salut|coucou|bonsoir|hello|hey|s'il\s+te\s+pla[îi]t|stp|svp|"
    r"dis[\s-]+moi|dites[\s-]+moi|explique[\s-]+moi|expliquez[\s-]+moi|"
    r"parle[\s-]+moi\s+(?:de|du|des|d')|donne[\s-]+moi|cherche[\s-]+moi|trouve[\s-]+moi|"
    r"peux[\s-]+tu\s+(?:me\s+)?(?:dire|expliquer|donner|chercher|trouver|r[ée]sumer)|"
    r"pourrais[\s-]+tu\s+(?:me\s+)?(?:dire|expliquer|donner|chercher|trouver|r[ée]sumer)|"
    r"est[\s-]+ce\s+que\s+tu\s+(?:sais|connais|peux\s+me\s+dire)|"
    r"je\s+(?:voudrais|veux|souhaite)\s+(?:savoir|comprendre|conna[îi]tre)|"
    r"qu['’]est[\s-]+ce\s+que\s+(?:c['’]est\s+(?:que\s+)?)?|"
    r"c['’]est\s+quoi|qui\s+est|qui\s+sont|quel\s+est|quelle\s+est|"
    r"quels\s+sont|quelles\s+sont|comment\s+fonctionne|comment\s+marche|"
    r"pourquoi|comment|quand|o[ùu]\s+se\s+trouve|combien\s+de"
    r")\b[\s,:;?!-]*",
    flags=re.IGNORECASE,
)
_LEADING_ARTICLE_RE = re.compile(
    r"^(?:un|une|le|la|les|l['’]|du|des|de\s+la|de\s+l['’]|de|d['’])\s*",
    flags=re.IGNORECASE,
)

_STOP_WORDS = frozenset(
    {
        "quoi",
        "quel",
        "quelle",
        "quels",
        "quelles",
        "comment",
        "pourquoi",
        "quand",
        "avec",
        "sans",
        "dans",
        "pour",
        "sur",
        "sous",
        "vers",
        "chez",
        "entre",
        "mais",
        "donc",
        "alors",
        "est",
        "sont",
        "être",
        "avoir",
        "fait",
        "faire",
        "peux",
        "peut",
        "moi",
        "mon",
        "ton",
        "son",
        "mes",
        "tes",
        "ses",
        "les",
        "des",
        "une",
        "par",
        "que",
        "qui",
        "qui",
        "tout",
        "tous",
        "toute",
        "toutes",
        "info",
        "infos",
        "match",
        "matchs",
        "terminat",
        "explique",
        "dis",
        "parle",
        "donne",
        "cherche",
        "trouve",
        "savoir",
        "connais",
        "connaître",
        "aider",
        "aide",
        "merci",
        "bonjour",
        "salut",
    }
)


def extract_search_query(question: str) -> str:
    """Nettoie les tournures conversationnelles françaises pour cibler les moteurs Web."""
    cleaned = " ".join(str(question or "").split()).strip()
    if not cleaned:
        return ""
    for _ in range(4):
        updated = _CONVERSATIONAL_PREFIX_RE.sub("", cleaned).strip(" ?!.,;:")
        if updated == cleaned:
            break
        cleaned = updated
    without_article = _LEADING_ARTICLE_RE.sub("", cleaned).strip(" ?!.,;:")
    if len(without_article) >= 3:
        cleaned = without_article
    return cleaned or " ".join(str(question or "").split()).strip(" ?!.,;:")


def extract_compact_keywords(question: str, max_words: int = 4) -> str:
    """Extrait jusqu'à `max_words` mots-clés significatifs les plus longs."""
    base = extract_search_query(question) or str(question or "")
    tokens = [
        tok
        for tok in re.findall(r"[a-zA-ZÀ-ÿ0-9-]{3,}", base)
        if tok.casefold() not in _STOP_WORDS
    ]
    if not tokens:
        return base
    # Conserve l'unicité tout en privilégiant les mots les plus informatifs
    unique_tokens: list[str] = []
    seen: set[str] = set()
    for tok in sorted(tokens, key=len, reverse=True):
        key = tok.casefold()
        if key not in seen:
            seen.add(key)
            unique_tokens.append(tok)
        if len(unique_tokens) >= max_words:
            break
    return " ".join(unique_tokens)


def _strip_html(raw: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", unescape(cleaned)).strip()


def _extract_ddg_url(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        target = qs.get("uddg")
        if target:
            return target[0]
    return href


def _search_duckduckgo_instant(query: str) -> list[dict[str, str]]:
    url = (
        "https://api.duckduckgo.com/?q="
        + quote_plus(query)
        + "&format=json&no_html=1&skip_disambig=1"
    )
    resp = requests.get(url, headers=_DEFAULT_HEADERS, timeout=_HTTP_TIMEOUT_SEC)
    resp.raise_for_status()
    payload = resp.json()
    results: list[dict[str, str]] = []
    abstract = str(payload.get("AbstractText") or "").strip()
    abstract_url = str(payload.get("AbstractURL") or "").strip()
    heading = str(payload.get("Heading") or query).strip()
    if abstract:
        results.append(
            {
                "source": "DuckDuckGo Synthèse",
                "title": heading,
                "url": abstract_url or "https://duckduckgo.com",
                "snippet": abstract[:380],
            }
        )
    for topic in payload.get("RelatedTopics") or []:
        if not isinstance(topic, dict):
            continue
        text = str(topic.get("Text") or "").strip()
        first_url = str(topic.get("FirstURL") or "").strip()
        if text and first_url:
            results.append(
                {
                    "source": "DuckDuckGo",
                    "title": text.split(" - ")[0][:110],
                    "url": first_url,
                    "snippet": text[:280],
                }
            )
        if len(results) >= 3:
            break
    return results


def _search_duckduckgo_html(query: str, max_results: int = 4) -> list[dict[str, str]]:
    url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
    resp = requests.get(url, headers=_DEFAULT_HEADERS, timeout=_HTTP_TIMEOUT_SEC)
    resp.raise_for_status()
    html_text = resp.text
    blocks = re.findall(
        r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?'
        r'(?:<a[^>]*class="result__snippet"[^>]*>(.*?)</a>|<div[^>]*class="result__snippet"[^>]*>(.*?)</div>)',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    results: list[dict[str, str]] = []
    for raw_href, raw_title, snippet_a, snippet_b in blocks:
        clean_url = _extract_ddg_url(unescape(raw_href))
        title = _strip_html(raw_title)
        snippet = _strip_html(snippet_a or snippet_b)
        if not title or not clean_url.startswith("http"):
            continue
        results.append(
            {
                "source": "Web (DuckDuckGo)",
                "title": title[:140],
                "url": clean_url,
                "snippet": snippet[:320] or title,
            }
        )
        if len(results) >= max_results:
            break
    return results


def _search_duckduckgo_lite(query: str, max_results: int = 4) -> list[dict[str, str]]:
    """Interroge DuckDuckGo Lite (plus léger et moins bloqué que html.duckduckgo.com)."""
    resp = requests.post(
        "https://lite.duckduckgo.com/lite/",
        data={"q": query, "kl": "fr-fr"},
        headers=_DEFAULT_HEADERS,
        timeout=_HTTP_TIMEOUT_SEC,
    )
    resp.raise_for_status()
    html_text = resp.text
    blocks = re.findall(
        r'<a\b(?=[^>]*class=["\'][^"\']*result-link[^"\']*["\'])(?=[^>]*href=["\']([^"\']+)["\'])[^>]*>(.*?)</a>'
        r'(?:.*?<td\b[^>]*class=["\'][^"\']*result-snippet[^"\']*["\'][^>]*>(.*?)</td>)?',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    results: list[dict[str, str]] = []
    for raw_href, raw_title, raw_snippet in blocks:
        clean_url = _extract_ddg_url(unescape(raw_href))
        title = _strip_html(raw_title)
        snippet = _strip_html(raw_snippet)
        if not title or not clean_url.startswith("http"):
            continue
        results.append(
            {
                "source": "Web (DuckDuckGo)",
                "title": title[:140],
                "url": clean_url,
                "snippet": snippet[:380] or title,
            }
        )
        if len(results) >= max_results:
            break
    return results


def _search_google_news_rss(query: str, max_results: int = 4) -> list[dict[str, str]]:
    url = (
        "https://news.google.com/rss/search?q="
        + quote_plus(query)
        + "&hl=fr&gl=FR&ceid=FR:fr"
    )
    resp = requests.get(url, headers=_DEFAULT_HEADERS, timeout=_HTTP_TIMEOUT_SEC)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    results: list[dict[str, str]] = []
    for item in root.findall("./channel/item"):
        title = _strip_html(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        desc = _strip_html(item.findtext("description") or "")
        if not title or not link:
            continue
        snippet = desc if desc and desc != title else title
        if pub_date:
            snippet = f"{snippet[:240]} ({pub_date[:16]})"
        results.append(
            {
                "source": "Actualités Web",
                "title": title[:140],
                "url": link,
                "snippet": snippet[:320],
            }
        )
        if len(results) >= max_results:
            break
    return results


def _search_wikipedia(
    query: str, *, lang: str = "fr", max_results: int = 2
) -> list[dict[str, str]]:
    """Recherche Wikipédia (FR ou EN) avec User-Agent conforme à la politique Wikimedia."""
    search_url = (
        f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&srsearch="
        + quote_plus(query)
        + "&format=json&utf8=1&srlimit="
        + str(max_results)
    )
    resp = requests.get(search_url, headers=_WIKI_HEADERS, timeout=_HTTP_TIMEOUT_SEC)
    resp.raise_for_status()
    items = (resp.json().get("query") or {}).get("search") or []
    source_label = "Wikipédia FR" if lang == "fr" else "Wikipédia EN"
    results: list[dict[str, str]] = []
    for entry in items[:max_results]:
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        summary_url = (
            f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
            + quote_plus(title.replace(" ", "_"))
        )
        search_snippet = _strip_html(str(entry.get("snippet") or ""))
        snippet = search_snippet
        page_url = f"https://{lang}.wikipedia.org/wiki/{quote_plus(title.replace(' ', '_'))}"
        try:
            sresp = requests.get(summary_url, headers=_WIKI_HEADERS, timeout=4.0)
            if sresp.ok:
                sdata = sresp.json()
                extract = str(sdata.get("extract") or "").strip()
                if extract:
                    # Conserve le passage ciblé de recherche s'il apporte une date/info absente de l'intro
                    if search_snippet and search_snippet[:40].casefold() not in extract.casefold():
                        snippet = f"{extract[:520]} … {search_snippet[:240]}"
                    else:
                        snippet = extract[:700]
                content_urls = (sdata.get("content_urls") or {}).get("desktop") or {}
                if content_urls.get("page"):
                    page_url = str(content_urls["page"])
        except Exception:
            pass
        results.append(
            {
                "source": source_label,
                "title": title[:140],
                "url": page_url,
                "snippet": snippet[:760] or title,
            }
        )
    return results


def _search_wikipedia_fr(query: str, max_results: int = 2) -> list[dict[str, str]]:
    return _search_wikipedia(query, lang="fr", max_results=max_results)


def _search_wikipedia_en(query: str, max_results: int = 2) -> list[dict[str, str]]:
    return _search_wikipedia(query, lang="en", max_results=max_results)


def suggest_wikipedia_spelling(
    query: str,
    *,
    lang: str = "fr",
    max_suggestions: int = 3,
) -> list[str]:
    """Propose des corrections orthographiques via Wikipédia (`srinfo=suggestion` + `opensearch`)."""
    cleaned = extract_search_query(query) or " ".join(str(query or "").split()).strip()
    if not cleaned:
        return []

    candidates: list[str] = []
    seen_lower: set[str] = {cleaned.casefold()}

    def _add(val: str) -> None:
        txt = " ".join(str(val or "").split()).strip()
        if not txt or len(txt) < 2:
            return
        key = txt.casefold()
        if key in seen_lower:
            return
        seen_lower.add(key)
        candidates.append(txt)

    def _probe_term(term: str) -> None:
        try:
            s_url = (
                f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search"
                f"&srinfo=suggestion&srlimit=3&format=json&utf8=1&srsearch={quote_plus(term)}"
            )
            resp = requests.get(s_url, headers=_WIKI_HEADERS, timeout=3.5)
            if resp.ok:
                q_obj = resp.json().get("query") or {}
                sugg = str((q_obj.get("searchinfo") or {}).get("suggestion") or "").strip()
                if sugg:
                    _add(sugg)
                for item in (q_obj.get("search") or [])[:2]:
                    t = str(item.get("title") or "").strip()
                    if t:
                        _add(t)
        except Exception:
            pass

        if len(candidates) >= max_suggestions:
            return

        try:
            o_url = (
                f"https://{lang}.wikipedia.org/w/api.php?action=opensearch&limit=3"
                f"&profile=fuzzy&format=json&search={quote_plus(term)}"
            )
            oresp = requests.get(o_url, headers=_WIKI_HEADERS, timeout=3.5)
            if oresp.ok:
                payload = oresp.json()
                if isinstance(payload, list) and len(payload) >= 2 and isinstance(payload[1], list):
                    for title in payload[1][:3]:
                        _add(str(title))
        except Exception:
            pass

    _probe_term(cleaned)

    # Si l'expression complète comporte plusieurs mots sans retour, tente sur le mot le plus long
    words = [w for w in re.findall(r"[a-zA-ZÀ-ÿ0-9-]{5,}", cleaned) if w.casefold() not in _STOP_WORDS]
    if not candidates and len(cleaned.split()) >= 2 and words:
        longest = max(words, key=len)
        _probe_term(longest)

    return candidates[:max_suggestions]


def _search_espn(query: str, max_results: int = 3) -> list[dict[str, str]]:
    url = (
        "https://site.api.espn.com/apis/common/v3/search?query="
        + quote_plus(query)
        + "&limit="
        + str(max_results)
    )
    resp = requests.get(url, headers=_DEFAULT_HEADERS, timeout=_HTTP_TIMEOUT_SEC)
    resp.raise_for_status()
    items = resp.json().get("items") or []
    results: list[dict[str, str]] = []
    for item in items[:max_results]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("displayName") or item.get("name") or "").strip()
        desc = str(item.get("description") or item.get("sport") or "").strip()
        links = item.get("links") or []
        href = ""
        if isinstance(links, list) and links and isinstance(links[0], dict):
            href = str(links[0].get("href") or "").strip()
        if not name:
            continue
        results.append(
            {
                "source": "ESPN Sport",
                "title": name[:140],
                "url": href or "https://www.espn.com",
                "snippet": f"{name} — {desc}".strip(" —")[:260],
            }
        )
    return results


class TerminatAssistant:
    """Assistant autonome Terminat-AI Pro combinant base SQLite interne et Web temps réel."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        brain: Any | None = None,
    ) -> None:
        self.db_path = str(HISTORY_DB_PATH if db_path is None else db_path)
        self._brain = brain
        self._cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
        self._lock = threading.Lock()
        self._ensure_knowledge_table()

    def _get_brain(self):
        if self._brain is None:
            from my_ai_brain import TerminatAI

            self._brain = TerminatAI(db_path=self.db_path)
        return self._brain

    def _ensure_knowledge_table(self) -> None:
        try:
            with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_web_knowledge (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        query TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        sources_json TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
        except sqlite3.Error as exc:
            logger.debug("Table ai_web_knowledge non initialisée : %s", exc)

    def _save_knowledge(
        self, query: str, summary: str, sources: list[dict[str, str]]
    ) -> None:
        if not sources:
            return
        try:
            with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
                conn.execute(
                    """
                    INSERT INTO ai_web_knowledge (query, summary, sources_json)
                    VALUES (?, ?, ?)
                    """,
                    (query[:300], summary[:1200], json.dumps(sources, ensure_ascii=False)),
                )
        except sqlite3.Error as exc:
            logger.debug("Impossible de mémoriser la recherche web : %s", exc)

    def search_web(self, query: str, max_results: int = 6) -> list[dict[str, str]]:
        """Interroge plusieurs sources Web gratuites en parallèle avec cache TTL."""
        norm_key = query.strip().casefold()
        with self._lock:
            cached = self._cache.get(norm_key)
            if cached is not None and cached[0] > time.monotonic():
                return cached[1][:max_results]

        cleaned_query = extract_search_query(query) or query.strip()
        providers = (
            ("DuckDuckGo Lite", lambda: _search_duckduckgo_lite(cleaned_query, 4)),
            ("DuckDuckGo HTML", lambda: _search_duckduckgo_html(cleaned_query, 4)),
            ("Google News FR", lambda: _search_google_news_rss(cleaned_query, 4)),
            ("DuckDuckGo Instant", lambda: _search_duckduckgo_instant(cleaned_query)),
            ("Wikipédia FR", lambda: _search_wikipedia_fr(cleaned_query, 2)),
            ("ESPN", lambda: _search_espn(cleaned_query, 2)),
        )
        collected: list[dict[str, str]] = []
        pool = ThreadPoolExecutor(max_workers=len(providers))
        try:
            futures = {pool.submit(fn): name for name, fn in providers}
            done, _ = wait(futures, timeout=6.5)
            for future in done:
                name = futures[future]
                try:
                    items = future.result() or []
                    collected.extend(items)
                except Exception as exc:
                    logger.debug("Source web %s indisponible : %s", name, exc)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        deduped: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        seen_titles: set[str] = set()
        for item in collected:
            url = str(item.get("url") or "").strip()
            title_key = str(item.get("title") or "").strip().casefold()
            if not title_key or url in seen_urls or title_key in seen_titles:
                continue
            seen_urls.add(url)
            seen_titles.add(title_key)
            deduped.append(item)
            if len(deduped) >= max_results:
                break

        with self._lock:
            self._cache[norm_key] = (time.monotonic() + _CACHE_TTL_SEC, deduped)
        return deduped

    def _find_internal_matches(self, question: str) -> list[dict[str, Any]]:
        tokens = [
            tok
            for tok in re.findall(r"[a-zA-ZÀ-ÿ0-9]{3,}", question.casefold())
            if tok not in _STOP_WORDS
        ]
        if not tokens:
            return []
        try:
            with closing(sqlite3.connect(self.db_path, timeout=5)) as conn:
                rows = conn.execute(
                    """
                    SELECT mh.game_id, mh.team1, mh.team2, mh.status,
                           mh.final_score1, mh.final_score2, mh.league_name,
                           sp.market_label, sp.odds, sp.confidence_pct, sp.prediction_status
                    FROM matches_history mh
                    LEFT JOIN sent_predictions sp ON sp.game_id = mh.game_id
                    ORDER BY mh.updated_at DESC
                    LIMIT 250
                    """
                ).fetchall()
        except sqlite3.Error:
            return []

        matches: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            gid = str(row[0])
            haystack = f"{row[1]} {row[2]} {row[6] or ''}".casefold()
            if any(tok in haystack for tok in tokens) and gid not in seen:
                seen.add(gid)
                matches.append(
                    {
                        "game_id": gid,
                        "team1": row[1],
                        "team2": row[2],
                        "status": row[3],
                        "score1": row[4],
                        "score2": row[5],
                        "league_name": row[6],
                        "market_label": row[7],
                        "odds": row[8],
                        "confidence_pct": row[9],
                        "prediction_status": row[10],
                    }
                )
            if len(matches) >= 4:
                break
        return matches

    def answer(self, question: str, *, use_web: bool = True) -> dict[str, Any]:
        """Répond en français en croisant la mémoire Terminat-AI, SQLite et le Web."""
        t0 = time.monotonic()
        clean_q = " ".join(str(question or "").split())[:400]
        if not clean_q:
            raise ValueError("La question ne peut pas être vide.")

        brain = self._get_brain()
        brain_diag = brain.get_brain_diagnostics()
        internal_matches = self._find_internal_matches(clean_q)
        web_sources = self.search_web(clean_q) if use_web else []

        q_lower = clean_q.casefold()
        asks_brain = any(
            kw in q_lower
            for kw in (
                "apprentissage",
                "apprend",
                "cerveau",
                "brier",
                "log",
                "seuil",
                "perform",
                "roi",
                "marché",
                "marche",
                "stratég",
                "strateg",
                "statut",
                "état",
                "etat",
                "soutenance",
                "modèle",
                "modele",
            )
        )

        sections: list[str] = []
        speech_parts: list[str] = []

        if asks_brain or (not internal_matches and not web_sources):
            adaptive = brain_diag.get("adaptive_thresholds") or {}
            brier = brain_diag.get("brier_score")
            logloss = brain_diag.get("log_loss")
            top_proven = brain_diag.get("top_proven_markets") or []
            top_str = (
                ", ".join(
                    f"{m['market_key']} ({m['winrate_pct']}% · ROI {m['roi_pct']:+.1f}%)"
                    for m in top_proven[:3]
                )
                or "calibration en cours"
            )
            brain_line = (
                f"🧠 Cerveau Terminat-AI Pro : {brain_diag.get('trained_matches', 0)} matchs appris, "
                f"{brain_diag.get('settled_tickets', 0)} tickets réglés, mode {adaptive.get('mode', 'STANDARD')} "
                f"(cote min @{adaptive.get('min_odds', 1.35)}, value ≥ {adaptive.get('min_value', 1.02)})."
            )
            if brier is not None and logloss is not None:
                brain_line += f" Calibration : Brier Score {brier:.4f}, Log-Loss {logloss:.4f}."
            brain_line += f" Meilleurs marchés : {top_str}."
            sections.append(brain_line)
            speech_parts.append(brain_line)

        if internal_matches:
            m_lines = []
            for m in internal_matches[:3]:
                desc = f"{m['team1']} vs {m['team2']} ({m['status']})"
                if m.get("score1") is not None and m.get("score2") is not None:
                    desc += f" · score {m['score1']}-{m['score2']}"
                if m.get("market_label"):
                    desc += f" · ticket : {m['market_label']} @{float(m['odds'] or 0):.2f} ({m.get('prediction_status')})"
                m_lines.append("• " + desc)
            sections.append("📊 Base interne Terminat-AI :\n" + "\n".join(m_lines))
            if not speech_parts:
                speech_parts.append("En base interne : " + m_lines[0].lstrip("• "))

        if web_sources:
            web_bullets = [
                f"• [{s['source']}] {s['title']} — {s['snippet'][:220]}"
                for s in web_sources[:4]
            ]
            sections.append("🌐 Résultats Web temps réel :\n" + "\n".join(web_bullets))
            top_web = web_sources[0]
            speech_parts.append(
                f"Selon {top_web['source']} : {top_web['title']}. {top_web['snippet'][:180]}"
            )
        elif use_web:
            sections.append(
                "🌐 Aucune source Web n'a répondu dans le délai imparti (vérifiez la connexion Internet ou reformulez)."
            )

        answer_text = "\n\n".join(sections).strip()
        speech_text = " ".join(speech_parts).strip()[:340]
        if web_sources:
            self._save_knowledge(clean_q, answer_text, web_sources)

        return {
            "question": clean_q,
            "answer": answer_text,
            "speech_text": speech_text,
            "sources": web_sources,
            "internal_matches": internal_matches,
            "brain_summary": {
                "trained_matches": brain_diag.get("trained_matches", 0),
                "brier_score": brain_diag.get("brier_score"),
                "mode": (brain_diag.get("adaptive_thresholds") or {}).get("mode"),
            },
            "used_web": bool(use_web),
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
