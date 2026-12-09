"""Ponts de compatibilité entre les modules historiques (racine) et les nouveaux modules src/.

Ce fichier permet aux modules existants (telegram_bot.py, football_collector.py,
livescore_results.py, football_context.py, etc.) d'utiliser la configuration
centralisée (src.config) et les endpoints (src.api_endpoints) sans casser leur
fonctionnement actuel. Chaque fonction tente d'importer depuis src/, avec un
fallback vers les valeurs locales si le module src n'est pas disponible.
"""

from __future__ import annotations

from typing import Any


def get_config(key: str, default: Any = None, cast: type | None = None) -> Any:
    """Récupère une valeur depuis src.config, avec fallback sur os.environ."""
    try:
        from src.config import get as _get  # noqa: PLC0415

        return _get(key, default, cast)
    except ImportError:
        import os

        return os.environ.get(key, default)


def get_endpoint(service: str, key: str, default: Any = None) -> Any:
    """Récupère une valeur d'endpoint depuis src.api_endpoints."""
    try:
        from src.api_endpoints import get_endpoint as _get_ep  # noqa: PLC0415

        return _get_ep(service, key, default)
    except ImportError:
        return default


def get_all_endpoints() -> dict[str, Any]:
    """Retourne le registre complet des endpoints."""
    try:
        from src.api_endpoints import ALL_ENDPOINTS  # noqa: PLC0415

        return ALL_ENDPOINTS
    except ImportError:
        return {}


# Expositions pratiques pour les modules historiques
TELEGRAM_BOT_TOKEN = get_config("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = get_config("TELEGRAM_CHAT_ID", "")
GROQ_API_KEY = get_config("GROQ_API_KEY", "")
FEED_API_URL = get_config(
    "FEED_API_URL",
    "https://1xbet.sn/service-api/main-line-feed/v3/games1x2",
)
