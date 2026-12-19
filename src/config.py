"""Chargement centralisé de la configuration (.env) et des paramètres du bot.

Toutes les clés API, tokens, identifiants, mots de passe et seuils sont lus
depuis le fichier `.env` à la racine. Aucun secret n'est codé en dur.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _load_env_file(env_path: Path | str | None = None) -> dict[str, str]:
    """Lit le fichier .env et retourne un dictionnaire clé -> valeur.

    Ne remplace jamais une variable d'environnement déjà définie (priorité
    à l'environnement système). Les commentaires (#) et les lignes vides sont
    ignorés. Les guillemets autour des valeurs sont retirés.
    """
    if env_path is None:
        env_path = Path(__file__).resolve().parent.parent / ".env"
    else:
        env_path = Path(env_path)

    values: dict[str, str] = {}
    if not env_path.exists():
        return values

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        # Retire les guillemets entourants éventuels
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        # Priorité à l'environnement système si déjà défini
        if key not in os.environ:
            os.environ[key] = value
        values[key] = os.environ[key]
    return values


# Charge le .env au premier import du module
_load_env_file()


def get(key: str, default: Any = None, cast: type | None = None) -> Any:
    """Récupère une valeur de configuration.

    Args:
        key: Nom de la variable d'environnement.
        default: Valeur retournée si la clé est absente.
        cast: Type de conversion (int, float, bool, str). Si None, retourne str.

    Returns:
        La valeur convertie ou default.
    """
    raw = os.environ.get(key, default)
    if raw is None:
        return default
    if cast is None or cast is str:
        return raw
    if cast is bool:
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if cast is int:
        try:
            return int(str(raw))
        except (TypeError, ValueError):
            return default
    if cast is float:
        try:
            return float(str(raw))
        except (TypeError, ValueError):
            return default
    return raw


# =====================================================================
# Clés API / identifiants / tokens (tous depuis .env)
# =====================================================================
TELEGRAM_BOT_TOKEN: str = get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str = get("TELEGRAM_CHAT_ID", "")
OLLAMA_BASE_URL: str = get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL: str = get("OLLAMA_MODEL", "qwen3:0.6b")
OLLAMA_SECOND_MODEL: str = get("OLLAMA_SECOND_MODEL", "qwen3:1.7b")
ENABLE_OLLAMA: bool = get("ENABLE_OLLAMA", True, cast=bool)
OLLAMA_REQUIRED: bool = get("OLLAMA_REQUIRED", False, cast=bool)
OLLAMA_TIMEOUT_SECONDS: float = get("OLLAMA_TIMEOUT_SECONDS", 180.0, cast=float)
OLLAMA_STARTUP_TIMEOUT_SECONDS: float = get(
    "OLLAMA_STARTUP_TIMEOUT_SECONDS", 600.0, cast=float
)
OLLAMA_NUM_CTX: int = get("OLLAMA_NUM_CTX", 4096, cast=int)
MATCH_PREDICTION_ENGINE_PATH: str = get(
    "MATCH_PREDICTION_ENGINE_PATH",
    r"D:\AI-Models\match-prediction-engine",
)
SPORTS_PREDICTION_MODEL_PATH: str = get(
    "SPORTS_PREDICTION_MODEL_PATH",
    str(Path(__file__).resolve().parent.parent / "artifacts" / "sports_prediction_model.joblib"),
)
API_BEARER_TOKEN: str = get("API_BEARER_TOKEN", "")

# =====================================================================
# Endpoints 1xBet / feed (surchargeables via .env)
# =====================================================================
FEED_API_URL: str = get(
    "FEED_API_URL",
    "https://1xbet.mobi/service-api/main-line-feed/v3/games1x2"
    "?cfView=3&count=40&fcountry=165&gr=448&grMode=4&lng=fr&ref=165",
)
BASKETBALL_FEED_URL: str = get(
    "BASKETBALL_FEED_URL",
    "https://1xbet.mobi/service-api/main-line-feed/v3/games1x2"
    "?cfView=3&count=40&fcountry=165&gr=448&grMode=4&lng=fr&ref=165&sportId=3",
)
ICE_HOCKEY_FEED_URL: str = get(
    "ICE_HOCKEY_FEED_URL",
    "https://1xbet.mobi/service-api/main-line-feed/v3/games1x2"
    "?cfView=3&count=40&fcountry=165&gr=448&grMode=4&lng=fr&ref=165&sportId=2",
)
TENNIS_FEED_URL: str = get("TENNIS_FEED_URL", ICE_HOCKEY_FEED_URL)
GAME_EVENTS_PATH: str = get(
    "GAME_EVENTS_PATH",
    "/service-api/main-live-feed/v3/gameEvents",
)
FEED_FCOUNTRY: str = get("FEED_FCOUNTRY", "165")
FEED_GR: str = get("FEED_GR", "448")
FEED_GR_MODE: str = get("FEED_GR_MODE", "4")
FEED_LNG: str = get("FEED_LNG", "fr")
FEED_REF: str = get("FEED_REF", "165")
FEED_CF_VIEW: str = get("FEED_CF_VIEW", "3")
FEED_COUNT_EVENTS: str = get("FEED_COUNT_EVENTS", "250")
FEED_MARKET_TYPE: str = get("FEED_MARKET_TYPE", "1")

# =====================================================================
# Seuils et paramètres métier
# =====================================================================
POLL_INTERVAL_SEC: float = max(get("POLL_INTERVAL_SEC", 45.0, cast=float), 25.0)
SIGNAL_DROP_PCT: float = get("SIGNAL_DROP_PCT", 10.0, cast=float)
SIGNAL_WINDOW_SEC: int = get("SIGNAL_WINDOW_SEC", 25, cast=int)
MIN_VALUE: float = get("MIN_VALUE", 1.02, cast=float)
MIN_LIVE_CALIBRATION_SAMPLES: int = get("MIN_LIVE_CALIBRATION_SAMPLES", 40, cast=int)
MIN_MARKET_HISTORY: int = get("MIN_MARKET_HISTORY", 12, cast=int)
MIN_PROVEN_BETS: int = get("MIN_PROVEN_BETS", 12, cast=int)
MIN_PROVEN_ROI_PCT: float = get("MIN_PROVEN_ROI_PCT", 0.0, cast=float)
MIN_CONFIDENCE: float = max(get("MIN_CONFIDENCE", 0.62, cast=float), 0.58)
MIN_ODDS: float = get("MIN_ODDS", 1.28, cast=float)
MAX_ODDS: float = get("MAX_ODDS", 3.85, cast=float)
MIN_HISTORICAL_WIN_RATE: float = max(get("MIN_HISTORICAL_WIN_RATE", 0.58, cast=float), 0.55)
VIRTUAL_MODE: str = get("VIRTUAL_MODE", "REAL")
BOOKMAKER_MARGIN: float = get("BOOKMAKER_MARGIN", 0.095, cast=float)
DE_VIG_METHOD: str = get("DE_VIG_METHOD", "multiplicative")

# Dashboard
DASHBOARD_USERNAME: str = get("DASHBOARD_USERNAME", "")
DASHBOARD_PASSWORD: str = get("DASHBOARD_PASSWORD", "")

# Ligues suivies
REAL_FOOTBALL_LEAGUE_IDS: str = get("REAL_FOOTBALL_LEAGUE_IDS", "all")

# Chemins
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR: str = str(Path(get("DATA_DIR", PROJECT_ROOT / "data")).expanduser())
SQLITE_DATA_DIR: Path = Path(
    get("SQLITE_DATA_DIR", PROJECT_ROOT)
).expanduser()
CACHE_DB_PATH: str = str(
    Path(get("CACHE_DB_PATH", Path(DATA_DIR) / "cache.db")).expanduser()
)
HISTORY_DB_PATH: str = str(
    Path(get("HISTORY_DB_PATH", SQLITE_DATA_DIR / "football_history.db")).expanduser()
)
SQLITE_JOURNAL_MODE: str = str(get("SQLITE_JOURNAL_MODE", "WAL")).strip().upper()
if SQLITE_JOURNAL_MODE not in {"DELETE", "WAL"}:
    raise ValueError("SQLITE_JOURNAL_MODE doit être DELETE ou WAL")


class Config:
    """Accès typé à la configuration (singleton implicite via les attributs
    de module). Permet d'écrire `from src.config import Config; Config.TELEGRAM_BOT_TOKEN`."""

    @classmethod
    def get(cls, key: str, default: Any = None, cast: type | None = None) -> Any:
        return get(key, default, cast)
