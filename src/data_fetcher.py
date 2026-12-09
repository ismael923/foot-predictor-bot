"""Orchestrateur de récupération des données avec cache local (SQLite).

Ce module coordonne l'appel aux collecteurs existants :
  - collector.py (MatchHistoryRepository, persistance locale)
  - football_collector.py (RealFootballCollector, flux 1xBet)
  - livescore_results.py (LiveScoreResultsClient)
  - football_context.py (FootballContextProvider)

Un cache SQLite (data/cache.db) évite de refaire les mêmes requêtes API
pour un même match/endpoint dans une fenêtre de temps donnée.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from src.config import CACHE_DB_PATH
from src.api_endpoints import OneXBetEndpoints

logger = logging.getLogger(__name__)


class CacheDatabase:
    """Couche cache clé/valeur SQLite pour les réponses API."""

    def __init__(self, db_path: str = CACHE_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=5)

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    ttl_seconds INTEGER NOT NULL DEFAULT 300
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_api_cache_ttl "
                "ON api_cache(fetched_at + ttl_seconds)"
            )

    def get(self, cache_key: str) -> Any | None:
        now = time.monotonic()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload, fetched_at, ttl_seconds FROM api_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        payload, fetched_at, ttl = row
        if now - fetched_at > ttl:
            return None
        try:
            return json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            return None

    def set(self, cache_key: str, payload: Any, ttl_seconds: int = 300) -> None:
        now = time.monotonic()
        serialized = json.dumps(payload, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO api_cache (cache_key, payload, fetched_at, ttl_seconds)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload = excluded.payload,
                    fetched_at = excluded.fetched_at
                """,
                (cache_key, serialized, now, ttl_seconds),
            )

    def clear_expired(self) -> int:
        now = time.monotonic()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM api_cache WHERE fetched_at + ttl_seconds <= ?",
                (now,),
            )
            return cursor.rowcount or 0


class DataFetcher:
    """Point d'entrée unique pour récupérer les données d'un match."""

    def __init__(self, cache_ttl_default: int = 300) -> None:
        self.cache = CacheDatabase()
        self.cache_ttl_default = cache_ttl_default
        self._collector = None
        self._livescore_client = None
        self._context_provider = None

    # --- lazy imports des modules historiques (rétrocompatibles) ---
    def _get_collector(self):
        if self._collector is None:
            from football_collector import RealFootballCollector
            self._collector = RealFootballCollector
        return self._collector

    def _get_livescore_client(self):
        if self._livescore_client is None:
            from livescore_results import LiveScoreResultsClient
            self._livescore_client = LiveScoreResultsClient()
        return self._livescore_client

    def _get_context_provider(self):
        if self._context_provider is None:
            from football_context import FootballContextProvider
            self._context_provider = FootballContextProvider()
        return self._context_provider

    # --- API publiques ---

    def fetch_match_detail(
        self,
        base_url: str,
        game_id: str,
        count_events: str | None = None,
        ttl: int = 120,
    ) -> dict[str, Any] | None:
        """Récupère le détail d'un match via l'endpoint gameEvents (1xBet)."""
        cache_key = f"match_detail:{game_id}:{count_events or 'default'}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        import requests

        params = dict(OneXBetEndpoints.GAME_EVENTS_PARAMS)
        params["gameId"] = game_id
        if count_events:
            params["countEvents"] = count_events

        try:
            response = requests.get(
                base_url + OneXBetEndpoints.GAME_EVENTS_PATH,
                params=params,
                headers=OneXBetEndpoints.DEFAULT_HEADERS,
                timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            logger.warning("Échec fetch match_detail %s: %s", game_id, exc)
            return None

        if isinstance(payload, dict):
            self.cache.set(cache_key, payload, ttl_seconds=ttl)
        return payload

    def fetch_match_statistics(
        self,
        game_id: str,
        ttl: int = 900,
    ) -> dict[str, Any] | None:
        """Récupère les statistiques HTML d'un match (eventsstat.com)."""
        cache_key = f"match_stats:{game_id}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        import requests

        url = OneXBetEndpoints.STATISTICS_PAGE_URL.format(game_id=game_id)
        try:
            response = requests.get(
                url, headers=OneXBetEndpoints.DEFAULT_HEADERS, timeout=15
            )
            response.raise_for_status()
            payload = {"html": response.text, "url": url}
        except Exception as exc:
            logger.warning("Échec fetch match_statistics %s: %s", game_id, exc)
            return None

        self.cache.set(cache_key, payload, ttl_seconds=ttl)
        return payload

    def clear_expired(self) -> int:
        return self.cache.clear_expired()

    def fetch_livescore_events(
        self,
        dates: list[str],
        ttl: int = 300,
    ) -> list[dict[str, Any]]:
        """Récupère les événements LiveScore pour une liste de dates."""
        all_events: list[dict[str, Any]] = []
        client = self._get_livescore_client()
        for date in dates:
            cache_key = f"livescore:{date}"
            cached = self.cache.get(cache_key)
            if cached is not None:
                all_events.extend(cached)
                continue
            try:
                events = client.fetch_date(date)
                self.cache.set(cache_key, events, ttl_seconds=ttl)
                all_events.extend(events)
            except Exception as exc:
                logger.warning("Échec LiveScore %s: %s", date, exc)
        return all_events

    def fetch_external_context(
        self,
        match: dict[str, Any],
        ttl: int = 1800,
    ) -> dict[str, Any] | None:
        """Construit le contexte externe (classements, blessures, météo) pour un match."""
        cache_key = f"context:{match.get('game_id', match.get('id', 'unknown'))}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        provider = self._get_context_provider()
        try:
            context = provider.build_context(match)
        except Exception as exc:
            logger.warning("Échec contexte externe: %s", exc)
            return None

        if isinstance(context, dict):
            self.cache.set(cache_key, context, ttl_seconds=ttl)
        return context

    def persist_match(
        self,
        match: dict[str, Any],
        **kwargs: Any,
    ) -> None:
        """Persist un match dans la base historique locale (football_history.db)."""
        from collector import MatchHistoryRepository

        repo = MatchHistoryRepository()
        try:
            repo.record_match(match, **kwargs)
        finally:
            repo.close()
