"""Telegram sender and rolling odds-drop signal detector.

Signal settings are loaded from this folder's .env file:
    SIGNAL_DROP_PCT=15.0
    SIGNAL_WINDOW_SEC=15
"""

import asyncio
import json
import logging
import math
import os
import re
import socket
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html import escape, unescape
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

import aiohttp

# --- Pont vers la configuration centralisée (src/) — rétrocompatible ---
try:
    from src.config import (
        TELEGRAM_BOT_TOKEN as _CFG_TELEGRAM_BOT_TOKEN,
        TELEGRAM_CHAT_ID as _CFG_TELEGRAM_CHAT_ID,
        OLLAMA_BASE_URL as _CFG_OLLAMA_BASE_URL,
        OLLAMA_MODEL as _CFG_OLLAMA_MODEL,
        OLLAMA_SECOND_MODEL as _CFG_OLLAMA_SECOND_MODEL,
        OLLAMA_TIMEOUT_SECONDS as _CFG_OLLAMA_TIMEOUT_SECONDS,
        OLLAMA_STARTUP_TIMEOUT_SECONDS as _CFG_OLLAMA_STARTUP_TIMEOUT_SECONDS,
        OLLAMA_NUM_CTX as _CFG_OLLAMA_NUM_CTX,
        MATCH_PREDICTION_ENGINE_PATH as _CFG_MATCH_PREDICTION_ENGINE_PATH,
        SPORTS_PREDICTION_MODEL_PATH as _CFG_SPORTS_PREDICTION_MODEL_PATH,
        HISTORY_DB_PATH as _CFG_HISTORY_DB_PATH,
        FEED_API_URL as _CFG_FEED_API_URL,
        POLL_INTERVAL_SEC as _CFG_POLL_INTERVAL_SEC,
        SIGNAL_DROP_PCT as _CFG_SIGNAL_DROP_PCT,
        SIGNAL_WINDOW_SEC as _CFG_SIGNAL_WINDOW_SEC,
        MIN_ODDS as _CFG_MIN_ODDS,
        MAX_ODDS as _CFG_MAX_ODDS,
        MIN_CONFIDENCE as _CFG_MIN_CONFIDENCE,
    )

    from src.api_endpoints import TelegramEndpoints as _CFG_TELEGRAM_ENDPOINTS

    if _CFG_TELEGRAM_BOT_TOKEN:
        TELEGRAM_API = _CFG_TELEGRAM_ENDPOINTS.BASE_URL
except ImportError:
    _CFG_HISTORY_DB_PATH = Path(__file__).with_name("football_history.db")
    _CFG_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
    _CFG_OLLAMA_MODEL = "qwen3:0.6b"
    _CFG_OLLAMA_SECOND_MODEL = "qwen3:1.7b"
    _CFG_OLLAMA_TIMEOUT_SECONDS = 75.0
    _CFG_OLLAMA_STARTUP_TIMEOUT_SECONDS = 600.0
    _CFG_OLLAMA_NUM_CTX = 4096
    _CFG_MATCH_PREDICTION_ENGINE_PATH = r"D:\AI-Models\match-prediction-engine"
    _CFG_SPORTS_PREDICTION_MODEL_PATH = str(
        Path(__file__).with_name("artifacts")
        / "sports_prediction_model.joblib"
    )
    _CFG_FEED_API_URL = ""
    _CFG_POLL_INTERVAL_SEC = 5.0

from team_logo_registry import normalize_logo_id
from domain_models import (
    CycleStatistics,
    ExactScorePrediction,
    ExtraPenaltiesPrediction,
    GameAnalysis,
    MarketProbability,
    MarketQuote,
    MatchDeliveryState,
    OddsSample,
    OddsSignal,
    SignalReport,
    SUPPORTED_MATCH_TOTAL_LINES,
    is_settleable_total_line,
    TeamTotalPrediction,
    TotalBalance,
)


class AsyncCollector(Protocol):
    async def run(self) -> None: ...


TELEGRAM_API = "https://api.telegram.org"
AI_MATCH_COOLDOWN_SEC = 30.0
REJECTED_REPORT_PATH = Path(
    os.getenv("REJECTED_REPORT_PATH", "").strip() or "rapport_match.txt"
)
REJECTED_LOG_PATH = Path(
    os.getenv("REJECTED_LOG_PATH", "").strip() or "rejected_signals.log"
)
LOG_SECONDARY_REJECTED_MARKETS = (
    os.getenv("LOG_SECONDARY_REJECTED_MARKETS", "true").strip().lower()
    in {"1", "true", "yes", "on"}
)
try:
    MAX_CONSECUTIVE_SAME_MARKET_FAMILY = max(
        1, int(os.getenv("MAX_CONSECUTIVE_SAME_MARKET_FAMILY", "10").strip() or "10")
    )
except ValueError:
    MAX_CONSECUTIVE_SAME_MARKET_FAMILY = 10
try:
    MAX_PREDICTIONS_PER_MATCH = max(
        1, int(os.getenv("MAX_PREDICTIONS_PER_MATCH", "3").strip() or "3")
    )
except ValueError:
    MAX_PREDICTIONS_PER_MATCH = 3
logger = logging.getLogger(__name__)


def _detect_match_sport(match: Mapping[str, Any]) -> str:
    """Return normalized sport slug ('football', 'basketball', 'tennis')."""
    game_id = str(match.get("game_id") or match.get("gameId") or "")
    sport = match.get("sport")
    if isinstance(sport, Mapping):
        sport_name = str(
            match.get("sport_name")
            or sport.get("name")
            or sport.get("nameEng")
            or ""
        ).strip().casefold()
    else:
        sport_name = str(match.get("sport_name") or sport or "").strip().casefold()
    if "tennis" in sport_name:
        return "tennis"
    if "basket" in sport_name:
        return "basketball"
    if "football" in sport_name or "soccer" in sport_name:
        return "football"
    if game_id.startswith("espn_4_"):
        return "basketball"
    if game_id.startswith("espn_5_"):
        return "tennis"
    sport_id = match.get("_sport_id", match.get("sport_id"))
    if sport_id == 3:
        return "basketball"
    if sport_id == 4:
        return "basketball"
    if sport_id == 5:
        return "tennis"
    return "football"


REJECTED_LOG_MAX_BYTES = 10 * 1024 * 1024


def _rotate_log_if_needed(path: Path, max_bytes: int = REJECTED_LOG_MAX_BYTES) -> None:
    """Effectue une rotation simple vers `<nom>.1` si le fichier dépasse `max_bytes`."""
    try:
        if path.is_file() and path.stat().st_size >= max_bytes:
            backup = path.with_name(f"{path.name}.1")
            path.replace(backup)
    except OSError:
        pass


def log_rejected_match_report(
    match: Mapping[str, Any],
    review: Mapping[str, Any] | None = None,
    *,
    phase: str = "",
    reason_override: str | None = None,
    report_path: Path | None = None,
    log_path: Path | None = None,
    only_secondary: bool = False,
) -> bool:
    """Write a structured UTF-8 rejection report to rapport_match.txt and dedicated log.

    Never raises on I/O errors so Telegram/collector execution cannot crash.
    """
    target_report = REJECTED_REPORT_PATH if report_path is None else Path(report_path)
    target_log = REJECTED_LOG_PATH if log_path is None else Path(log_path)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    game_id = str(match.get("game_id") or match.get("gameId") or "inconnu")
    sport = _detect_match_sport(match)
    liga_obj = match.get("liga")
    liga_name = (
        liga_obj.get("name")
        if isinstance(liga_obj, Mapping)
        else None
    )
    competition = str(
        match.get("champ")
        or match.get("league")
        or liga_name
        or match.get("competition")
        or match.get("champName")
        or "Compétition inconnue"
    )
    team1 = str(match.get("team1") or "Équipe 1")
    team2 = str(match.get("team2") or "Équipe 2")
    match_phase = phase or str(match.get("status") or "INCONNU")

    evaluated = (
        review.get("evaluated_markets", ())
        if isinstance(review, Mapping)
        else ()
    )
    rejected_markets: list[Mapping[str, Any]] = []
    for item in evaluated:
        if not isinstance(item, Mapping):
            continue
        filter2 = str(item.get("filter2_status") or "")
        if item.get("qualified") is not True or filter2.startswith("REJECTED:"):
            rejected_markets.append(item)

    if only_secondary and not rejected_markets:
        return False

    global_reason = (
        reason_override
        or (
            str(review.get("reason") or "").strip()
            if isinstance(review, Mapping)
            else ""
        )
        or "Aucun marché qualifié"
    )
    status_label = (
        "VALIDÉ (marchés secondaires rejetés)" if only_secondary else "REFUSÉ"
    )

    lines = [
        "============================================================",
        f"[{timestamp}] {status_label} — {team1} vs {team2}",
        f"Sport : {sport} | Compétition : {competition}",
        f"Match ID : {game_id} | Phase : {match_phase}",
        f"Motif global : {global_reason}",
    ]
    ou_prediction = (
        review.get("football_ou_prediction")
        if isinstance(review, Mapping)
        else None
    )
    if isinstance(ou_prediction, Mapping):
        if ou_prediction.get("status") == "ok":
            over_probability = ou_prediction.get("over_25_probability")
            under_probability = ou_prediction.get("under_25_probability")
            if (
                isinstance(over_probability, (int, float))
                and math.isfinite(float(over_probability))
                and isinstance(under_probability, (int, float))
                and math.isfinite(float(under_probability))
            ):
                lines.append(
                    "Prévision indépendante du modèle O/U 2.5 : "
                    f"Over {float(over_probability) * 100:.1f}% / "
                    f"Under {float(under_probability) * 100:.1f}%"
                )
        elif ou_prediction.get("status") == "insufficient_history":
            history = ou_prediction.get("history")
            home_matches = history.get("home_matches") if isinstance(history, Mapping) else None
            away_matches = history.get("away_matches") if isinstance(history, Mapping) else None
            if isinstance(home_matches, int) and isinstance(away_matches, int):
                lines.append(
                    "Modèle O/U 2.5 abstenu : historique insuffisant "
                    f"({home_matches} matchs domicile/équipe 1, "
                    f"{away_matches} matchs extérieur/équipe 2)."
                )
    if rejected_markets:
        lines.append(f"Marchés rejetés ({len(rejected_markets)}) :")
        for m in rejected_markets:
            label = str(m.get("label") or m.get("market_key") or "Marché inconnu")
            key = str(m.get("market_key") or "-")
            odds = m.get("odds")
            odds_str = f"{float(odds):.2f}" if isinstance(odds, (int, float)) else "N/A"
            conf = m.get("confidence_pct")
            conf_str = f"{float(conf):.1f}%" if isinstance(conf, (int, float)) else "N/A"
            hist_rate = m.get("historical_win_rate_pct")
            hist_str = (
                f"{float(hist_rate):.1f}%"
                if isinstance(hist_rate, (int, float))
                else "N/A"
            )
            score = m.get("selection_score")
            score_str = (
                f"{float(score):.4f}" if isinstance(score, (int, float)) else "N/A"
            )
            reasons: list[str] = [
                str(reason) for reason in (m.get("rejection_reasons") or ())
            ]
            filter2 = str(m.get("filter2_status") or "")
            if filter2.startswith("REJECTED:"):
                reasons.append(filter2)
            reasons_str = ", ".join(str(r) for r in reasons) if reasons else "non précisé"
            detail = str(m.get("rejection_detail") or "").strip()
            detail_part = f" | détail={detail}" if detail else ""
            lines.append(
                f"  - [{sport}] {label} ({key}) | cote={odds_str} | prob={conf_str} "
                f"| freq_hist={hist_str} | score={score_str} "
                f"| motifs=[{reasons_str}]{detail_part}"
            )
    else:
        lines.append("Marchés rejetés : aucun marché évalué (abstention amont).")
    lines.append("============================================================")
    block = "\n".join(lines) + "\n\n"

    compact_line = (
        f"[{timestamp}] {status_label} | sport={sport} | comp={competition} "
        f"| match={team1} vs {team2} ({game_id}, {match_phase}) "
        f"| rejected={len(rejected_markets)} | motif={global_reason}\n"
    )

    wrote_any = False
    for path, content in ((target_report, block), (target_log, compact_line)):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_log_if_needed(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(content)
            wrote_any = True
        except Exception as exc:
            logger.warning(
                "Impossible d'écrire le rapport de rejet dans %s : %s",
                path,
                exc,
            )
    return wrote_any


def _temporarily_force_ipv4() -> Callable[[], None]:
    """Force IPv4 resolution for the duration of the call to avoid Telegram timeouts on IPv6 routes."""
    original_getaddrinfo = socket.getaddrinfo

    def ipv4_only(host, port, family=0, type=0, proto=0, flags=0):
        if family == 0:
            infos = original_getaddrinfo(host, port, socket.AF_UNSPEC, type, proto, flags)
            v4 = [info for info in infos if info[0] == socket.AF_INET]
            if v4:
                return v4
        return original_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = ipv4_only

    def restore() -> None:
        socket.getaddrinfo = original_getaddrinfo

    return restore


def _load_env_file() -> None:
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for line_number, raw_line in enumerate(
        env_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not separator or not key:
            raise ValueError(f"Ligne .env invalide : {line_number}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_env_file()


def _read_positive_setting(name: str, default: float) -> float:
    raw_value = os.getenv(name)
    try:
        value = default if raw_value is None else float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} doit être un nombre positif") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} doit être un nombre positif")
    return value


SIGNAL_DROP_PCT = _read_positive_setting("SIGNAL_DROP_PCT", 15.0)
SIGNAL_WINDOW_SEC = _read_positive_setting("SIGNAL_WINDOW_SEC", 15.0)
TELEGRAM_COMMANDS = [
    {"command": "start", "description": "Vérifier la connexion avec le bot"},
    {"command": "status", "description": "Voir l'état du bot et des matchs"},
    {"command": "stats", "description": "Voir les statistiques des matchs"},
    {"command": "ai", "description": "Voir l'apprentissage de TerminatAI"},
    {"command": "pause", "description": "Mettre les alertes en pause"},
    {"command": "resume", "description": "Reprendre les alertes"},
]


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _team_name(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for key in (
            "fullName",
            "name",
            "shortName",
            "nameEn",
            "nameFr",
            "nameRu",
            "title",
        ):
            name = value.get(key)
            if isinstance(name, str) and name.strip():
                value = name
                break
        else:
            return None
    if not isinstance(value, str):
        return None
    name = value.strip()
    normalized = _normalize_market_text(name)
    if not name or normalized in {
        "equipe 1",
        "equipe 2",
        "equipe locale",
        "equipe visiteuse",
    }:
        return None
    return name


def _match_team_name(
    data: Mapping[str, Any], team_number: int, fallback: str
) -> str:
    for key in (
        f"opponent{team_number}",
        f"team{team_number}",
        f"opponent{team_number}Name",
        f"team{team_number}Name",
    ):
        name = _team_name(data.get(key))
        if name is not None:
            return name
    return fallback


def _match_team_logo_id(data: Mapping[str, Any], team_number: int) -> str | None:
    logo_id = normalize_logo_id(data.get(f"team{team_number}_logo_id"))
    if logo_id is not None:
        return logo_id

    team = data.get(f"opponent{team_number}", data.get(f"team{team_number}"))
    if not isinstance(team, Mapping):
        return None
    opponents = team.get("opps")
    if isinstance(opponents, Mapping):
        candidates = (opponents,)
    elif isinstance(opponents, list):
        candidates = opponents
    else:
        candidates = ()
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        image = candidate.get("image")
        if not isinstance(image, str):
            continue
        image_path = urlsplit(image).path
        match = re.search(
            r"(?:^|/)sfiles/logo_teams/([^/]+)\.(?:png|webp)$",
            image_path,
            re.IGNORECASE,
        )
        if match is not None:
            logo_id = normalize_logo_id(match.group(1))
            if logo_id is not None:
                return logo_id
    return None


def _as_finite_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _iter_events(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_events(item)


def _exact_score_components(event: Mapping[str, Any]) -> tuple[int, int] | None:
    event_params = event.get("eventParams")
    score_params = (
        event_params.get("params")
        if isinstance(event_params, Mapping)
        else None
    )
    if isinstance(score_params, (list, tuple)) and len(score_params) >= 2:
        score_1 = _as_int(score_params[0])
        score_2 = _as_int(score_params[1])
        if score_1 is not None and score_2 is not None:
            return score_1, score_2

    parameter = event.get("parameter")
    if parameter is not None:
        match = re.fullmatch(r"(\d+)\.00(\d+)", str(parameter).strip())
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


_MARKET_TEXT_KEYS = (
    "name",
    "fullName",
    "shortName",
    "title",
    "groupName",
    "label",
    "description",
    "nameEn",
    "nameRu",
    "nameFr",
)


def _market_text(item: Mapping[str, Any]) -> str:
    return " ".join(
        str(item[key])
        for key in _MARKET_TEXT_KEYS
        if isinstance(item.get(key), str)
    )


def _normalize_market_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text.casefold())
    return "".join(character for character in normalized if not unicodedata.combining(character))


def _market_family(market: Any) -> str | None:
    if not isinstance(market, Mapping):
        return None

    market_key = str(market.get("market_key") or market.get("key") or "")
    if market_key.startswith("ht-total:"):
        return "Total 1ère mi-temps"
    if market_key.startswith("goal-range:"):
        return "Nombre exact de buts"
    if market_key.startswith("yellow-cards:"):
        return "Cartons jaunes"
    if market_key.startswith("corners:"):
        return "Corners"
    if market_key.startswith("fouls:"):
        return "Fautes"
    if market_key.startswith("var:"):
        return "VAR Oui/Non"

    market_type = market.get("market_type")
    if isinstance(market_type, str) and market_type.strip():
        return market_type.strip()

    group_id = _as_int(market.get("group_id"))
    if group_id == 1:
        return "Résultat 1X2"
    if group_id == 8:
        return "Double chance"
    if group_id == 2:
        return "Handicap"
    if group_id in (15, 62):
        return "Total équipe"
    if group_id == 17:
        sport_id = market.get("sport_id")
        try:
            sport_id = int(sport_id) if sport_id is not None else None
        except (TypeError, ValueError):
            sport_id = None
        if sport_id == 4:
            return "Total points"
        if sport_id == 5:
            return "Total jeux"
        label = _normalize_market_text(_market_text(market))
        if "points" in label:
            return "Total points"
        if "jeux" in label:
            return "Total jeux"
        return "Total buts"
    if group_id == 2270:
        return "Total pair / impair"
    if group_id in (2866, 2867):
        return "Sans encaisser"
    if group_id in (14, 19):
        return "Les deux équipes marquent"

    label = _normalize_market_text(_market_text(market))
    if "chaque equipe va marquer" in label or "les deux equipes marquent" in label:
        return "Les deux équipes marquent"
    return f"Groupe {group_id}" if group_id is not None else None


def _yes_no_outcome(event: Mapping[str, Any], index: int) -> str:
    words = set(re.findall(r"[a-z]+", _normalize_market_text(_market_text(event))))
    if words.intersection({"yes", "oui"}):
        return "Oui"
    if words.intersection({"no", "non"}):
        return "Non"
    event_type = _as_int(event.get("type"))
    if event_type == 1:
        return "Oui"
    if event_type == 2:
        return "Non"
    return "Oui" if index == 0 else "Non"


def _api_football_fixture_available(match: Mapping[str, Any]) -> bool:
    external_context = match.get("external_context")
    api_context = (
        external_context.get("api_football")
        if isinstance(external_context, Mapping)
        else None
    )
    return (
        isinstance(api_context, Mapping)
        and api_context.get("fixture_id") is not None
    )


def _is_stat_market_label(group_label: str, event_label: str) -> bool:
    text = _normalize_market_text(f"{group_label} {event_label}")
    return bool(
        re.search(
            r"\bvar\b|video assistant referee|yellow cards?|cartons? jaunes?|"
            r"red cards?|cartons? rouges?|\bcorners?\b|corner kicks?|"
            r"\bfouls?\b|\bfautes?\b",
            text,
        )
    )


def _extract_stat_market_quote(
    match: Mapping[str, Any],
    group_id: int | None,
    event_type: int | None,
    threshold: float | None,
    odds: float,
    is_center: bool,
    group_label: str,
    event_label: str,
) -> MarketQuote | None:
    """Reconnaît les marchés statistiques réglables par API-Football."""
    status = str(match.get("status") or "").upper()
    if (
        _detect_match_sport(match) != "football"
        or status != "PRE-MATCH"
        or not _api_football_fixture_available(match)
    ):
        return None

    text = _normalize_market_text(f"{group_label} {event_label}")
    if re.search(r"\bvar\b|video assistant referee", text):
        words = set(re.findall(r"[a-z]+", _normalize_market_text(event_label)))
        if words.intersection({"yes", "oui"}):
            outcome = "yes"
        elif words.intersection({"no", "non"}):
            outcome = "no"
        elif event_type in (180, 2210):
            outcome = "yes"
        elif event_type in (181, 2211):
            outcome = "no"
        else:
            return None
        outcome_label = "Oui" if outcome == "yes" else "Non"
        return MarketQuote(
            key=f"var:{outcome}",
            label=f"VAR : {outcome_label}",
            group_id=group_id or 0,
            event_type=180 if outcome == "yes" else 181,
            odds=odds,
            is_center=is_center,
            group_label="Intervention VAR",
            outcome_label=outcome_label,
        )

    if re.search(r"\byellow cards?\b|\bcartons? jaunes?\b", text):
        if re.search(r"\bred cards?\b|\bcartons? rouges?\b", text):
            return None
        metric = "yellow-cards"
        metric_label = "cartons jaunes"
    elif re.search(r"\bcorner kicks?\b|\bcorners?\b", text):
        metric = "corners"
        metric_label = "corners"
    elif re.search(r"\bfouls?\b|\bfautes?\b", text):
        metric = "fouls"
        metric_label = "fautes"
    else:
        return None
    if threshold is None:
        return None

    team1_name = _normalize_market_text(str(match.get("team1") or ""))
    team2_name = _normalize_market_text(str(match.get("team2") or ""))
    mentions_team1 = bool(team1_name and team1_name in text)
    mentions_team2 = bool(team2_name and team2_name in text)
    team_number: int | None = None
    if event_type in (11, 12):
        team_number = 1
    elif event_type in (13, 14):
        team_number = 2
    elif mentions_team1 != mentions_team2:
        team_number = 1 if mentions_team1 else 2
    elif re.search(r"\b(team|equipe)\s*1\b|\bhome\b|\bdomicile\b", text):
        team_number = 1
    elif re.search(r"\b(team|equipe)\s*2\b|\baway\b|\bexterieur\b", text):
        team_number = 2

    is_over = event_type in (9, 11, 13)
    is_under = event_type in (10, 12, 14)
    if not is_over and not is_under:
        if re.search(r"\b(over|plus de|superieur|more)\b", text):
            is_over = True
        elif re.search(r"\b(under|moins de|inferieur|less)\b", text):
            is_under = True
    if not is_over and not is_under:
        return None

    side = "over" if is_over else "under"
    if team_number == 1:
        normalized_type = 11 if is_over else 12
        scope = "team1"
        team_name = str(match.get("team1") or "Équipe 1")
        label = f"Total {metric_label} {team_name}"
    elif team_number == 2:
        normalized_type = 13 if is_over else 14
        scope = "team2"
        team_name = str(match.get("team2") or "Équipe 2")
        label = f"Total {metric_label} {team_name}"
    else:
        normalized_type = 9 if is_over else 10
        scope = "match"
        label = f"Total {metric_label} du match"
    side_label = "Plus de" if is_over else "Moins de"
    return MarketQuote(
        key=f"{metric}:{scope}:{side}:{threshold:g}",
        label=f"{label} : {side_label} {threshold:g}",
        group_id=group_id or 0,
        event_type=normalized_type,
        odds=odds,
        threshold=threshold,
        is_center=is_center,
        group_label=label,
        outcome_label=side_label,
    )


def _keep_complete_var_markets(markets: list[MarketQuote]) -> list[MarketQuote]:
    var_outcomes = {
        quote.outcome_label.casefold()
        for quote in markets
        if quote.key.startswith("var:")
    }
    if {"oui", "non"} <= var_outcomes:
        return markets
    return [quote for quote in markets if not quote.key.startswith("var:")]


def _is_first_half_label(text: str) -> bool:
    normalized = _normalize_market_text(text)
    if re.search(r"\b(?:2[eè]me?|2nd|second)\b", normalized):
        return False
    return bool(
        re.search(
            r"\b(?:1[eè]re?|1re|1st|first|premiere)\s*(?:mi[-\s]*temps|half)\b|\b1\s*half\b",
            normalized,
        )
    )


def _extract_first_half_total_quote(
    match: Mapping[str, Any],
    group_id: int | None,
    event_type: int | None,
    threshold: float | None,
    odds: float,
    is_center: bool,
    group_label: str,
    event_label: str,
    *,
    is_first_half_context: bool = False,
) -> MarketQuote | None:
    """Reconnaît les marchés Total buts en 1ère mi-temps (ex: Plus de 1.5 1ère MT)."""
    if _detect_match_sport(match) != "football":
        return None
    if threshold is None or threshold < 0.5 or threshold > 5.5:
        return None
    if not math.isclose(threshold * 2, round(threshold * 2), abs_tol=1e-9):
        return None

    combined_text = _normalize_market_text(f"{group_label} {event_label}")
    if not is_first_half_context and not _is_first_half_label(combined_text):
        return None
    if event_type in (11, 12, 13, 14) or group_id in (15, 62):
        return None
    if re.search(
        r"\b(?:team|equipe)\s*[12]\b|\bhome\b|\baway\b|\bdomicile\b|\bexterieur\b",
        combined_text,
    ):
        return None
    if not is_first_half_context and group_id not in (None, 17, 19, 25, 26) and not re.search(
        r"\b(?:total|buts?|goals?|over|under|plus\s+de|moins\s+de)\b",
        combined_text,
    ):
        return None

    is_over = event_type == 9
    is_under = event_type == 10
    if not is_over and not is_under:
        if re.search(r"\b(?:over|plus\s+de|superieur|more)\b", combined_text):
            is_over = True
        elif re.search(r"\b(?:under|moins\s+de|inferieur|less)\b", combined_text):
            is_under = True
    if not is_over and not is_under:
        return None

    side_slug = "over" if is_over else "under"
    side_label = "Plus de" if is_over else "Moins de"
    return MarketQuote(
        key=f"ht-total:{side_slug}:{threshold:g}",
        label=f"Total. ({threshold:g}) {side_label}. 1ère mi-temps",
        group_id=group_id or 17,
        event_type=9 if is_over else 10,
        odds=odds,
        threshold=threshold,
        is_center=is_center,
        group_label="Total 1ère mi-temps",
        outcome_label=side_label,
        sport_id=1,
    )


def _extract_goal_range_quote(
    match: Mapping[str, Any],
    group_id: int | None,
    event_type: int | None,
    event: Mapping[str, Any],
    odds: float,
    is_center: bool,
    group_label: str,
    event_label: str,
) -> MarketQuote | None:
    """Reconnaît les marchés « Nombre exact de buts / Plage de buts » (ex: De 2 à 4)."""
    if _detect_match_sport(match) != "football" or group_id == 136:
        return None
    combined_text = _normalize_market_text(f"{group_label} {event_label}")
    if _is_first_half_label(combined_text):
        return None
    if re.search(
        r"\b(?:team|equipe)\s*[12]\b|\bhome\b|\baway\b|\bdomicile\b|\bexterieur\b|"
        r"\bcorners?\b|\bcartons?\b|\bfautes?\b|\bcards?\b|\bfouls?\b",
        combined_text,
    ):
        return None
    if not re.search(
        r"nombre\s*exact|exact\s*(?:number|goals?)|multibut|multi[-\s]*goal|"
        r"goals?\s*range|plage\s*de\s*buts|total\s+de\s+buts",
        combined_text,
    ):
        return None

    low: int | None = None
    high: int | None = None
    range_match = re.search(
        r"\b(?:de|from|entre)\s+(\d+)\s+(?:a|to|et)\s+(\d+)\b",
        combined_text,
    )
    if range_match is None:
        range_match = re.search(r"\b(\d+)\s*[-–]\s*(\d+)\b", combined_text)
    if range_match is not None:
        low = int(range_match.group(1))
        high = int(range_match.group(2))
    else:
        params = event.get("eventParams")
        values = params.get("params") if isinstance(params, Mapping) else None
        if isinstance(values, (list, tuple)) and len(values) >= 2:
            p0 = _as_int(values[0])
            p1 = _as_int(values[1])
            if p0 is not None and p1 is not None:
                low, high = p0, p1
        else:
            single_match = re.search(
                r"\b(?:exact(?:ement)?|nombre\s+exact)\s*:?\s*(\d+)\b",
                combined_text,
            )
            if single_match is not None:
                val = int(single_match.group(1))
                low, high = val, val

    if low is None or high is None or low < 0 or high > 12 or low > high:
        return None

    outcome_words = set(re.findall(r"[a-z]+", _normalize_market_text(event_label)))
    is_no = bool(outcome_words.intersection({"non", "no", "false"}))
    outcome_slug = "no" if is_no else "yes"
    outcome_label = "Non" if is_no else "Oui"
    range_label = (
        f"Nombre exact. De {low} à {high} - {outcome_label}"
        if low != high
        else f"Nombre exact. {low} buts - {outcome_label}"
    )
    return MarketQuote(
        key=f"goal-range:{low}:{high}:{outcome_slug}",
        label=range_label,
        group_id=group_id or 0,
        event_type=event_type or 0,
        odds=odds,
        threshold=float(low),
        is_center=is_center,
        group_label="Nombre exact de buts",
        outcome_label=outcome_label,
        sport_id=1,
    )


def _extract_btts_total_quote(
    match: Mapping[str, Any],
    group_id: int | None,
    event_type: int | None,
    threshold: float | None,
    odds: float,
    is_center: bool,
    group_label: str,
    event_label: str,
) -> MarketQuote | None:
    """Extrait les marchés combinés Football « Les deux équipes marquent + Total »."""
    if _detect_match_sport(match) != "football" or group_id == 136:
        return None
    norm_group = _normalize_market_text(group_label)
    norm_event = _normalize_market_text(event_label)
    combined = f"{norm_group} {norm_event}".strip()
    if not combined:
        return None
    has_btts = any(
        marker in combined
        for marker in (
            "les deux equipes marquent",
            "chacune marquera",
            "chaque equipe va marquer",
            "both teams to score",
            "both teams score",
            "btts",
        )
    )
    has_total = any(
        marker in combined
        for marker in ("total", "plus de", "moins de", "over", "under")
    )
    if not (has_btts and has_total):
        return None

    # Déterminer Oui / Non pour BTTS
    btts_no = bool(
        re.search(
            r"(?:chacune\s+marquera|marquent|btts|score|equipe)\s*[-:]?\s*(?:non|no)\b",
            combined,
        )
    )
    btts_yes = bool(
        re.search(
            r"(?:chacune\s+marquera|marquent|btts|score|equipe)\s*[-:]?\s*(?:oui|yes)\b",
            combined,
        )
    )
    if not btts_yes and not btts_no:
        event_words = set(re.findall(r"[a-z]+", norm_event))
        if event_words.intersection({"non", "no"}):
            btts_no = True
        elif event_words.intersection({"oui", "yes"}):
            btts_yes = True
        else:
            return None
    btts_slug = "no" if (btts_no and not btts_yes) else "yes"

    # Déterminer Plus de / Moins de
    is_over = any(m in combined for m in ("plus de", "over", "au dessus", "superieur"))
    is_under = any(m in combined for m in ("moins de", "under", "en dessous", "inferieur"))
    if is_over == is_under:
        return None
    side_slug = "over" if is_over else "under"

    line: float | None = threshold
    if line is None:
        line_match = re.search(
            r"(?:plus\s+de|moins\s+de|over|under|total)\s*\(?(\d+(?:[.,]\d+)?)\)?",
            combined,
        )
        if line_match is None:
            line_match = re.search(r"\((\d+(?:[.,]\d+)?)\)", combined)
        if line_match is not None:
            try:
                line = float(line_match.group(1).replace(",", "."))
            except ValueError:
                line = None
    if line is None or not math.isfinite(line) or not (0.5 <= line <= 6.5):
        return None
    # Accepter les lignes standards par pas de 0.5
    if not math.isclose(line * 2.0, round(line * 2.0), abs_tol=1e-6):
        return None

    btts_fr = "Oui" if btts_slug == "yes" else "Non"
    side_fr = "Plus de" if side_slug == "over" else "Moins de"
    return MarketQuote(
        key=f"btts-total:{btts_slug}:{side_slug}:{line:g}",
        label=(
            f"Les deux équipes marquent + Total. "
            f"Chacune Marquera - {btts_fr} + Total {side_fr} ({line:g})"
        ),
        group_id=group_id or 0,
        event_type=event_type or 0,
        odds=odds,
        threshold=float(line),
        is_center=is_center,
        group_label="Les deux équipes marquent + Total",
        outcome_label=f"{btts_fr} + {side_fr} {line:g}",
        sport_id=1,
    )


def _is_blocked_or_unreadable(event: Mapping[str, Any]) -> bool:
    if event.get("blocked") is True:
        return True
    label = _market_text(event).strip()
    return bool(re.match(r"^issue(?:\s|$)", label, flags=re.IGNORECASE))


def _unique_market_keys(markets: list[MarketQuote]) -> list[MarketQuote]:
    occurrences: dict[str, int] = {}
    seen_stat_markets: set[str] = set()
    unique_markets = []
    for market in markets:
        if market.key.startswith(
            ("yellow-cards:", "corners:", "fouls:", "var:")
        ):
            if market.key in seen_stat_markets:
                continue
            seen_stat_markets.add(market.key)
            unique_markets.append(market)
            continue
        occurrences[market.key] = occurrences.get(market.key, 0) + 1
        if occurrences[market.key] > 1:
            market = replace(
                market,
                key=f"{market.key}:{occurrences[market.key]}",
            )
        unique_markets.append(market)
    return unique_markets


def _parse_threshold_number(value: Any) -> float | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.startswith("(") and cleaned.endswith(")"):
            cleaned = cleaned[1:-1].strip()
        value = cleaned
    return _as_finite_float(value)


def _event_threshold(event: Mapping[str, Any]) -> float | None:
    threshold = _parse_threshold_number(event.get("parameter"))
    if threshold is not None:
        return threshold
    params = event.get("eventParams")
    if isinstance(params, Mapping):
        values = params.get("params")
        if isinstance(values, (list, tuple)):
            # 1xBet code une ligne 6.5 sous la forme params=[6, 5]. Lire
            # seulement le premier nombre donnait 6.0, une ligne qui n'existe
            # pas : il faut recomposer la partie décimale.
            if len(values) >= 2:
                whole = _parse_threshold_number(values[0])
                decimal = _parse_threshold_number(values[1])
                if whole is not None and decimal is not None:
                    fraction = int(decimal)
                    if fraction >= 0:
                        digits = 1
                        while fraction >= 10 ** digits:
                            digits += 1
                        return whole + fraction / (10 ** digits)
            for value in values:
                threshold = _parse_threshold_number(value)
                if threshold is not None:
                    return threshold
    return None


def _is_finished_match(data: Mapping[str, Any]) -> bool:
    sources = [data]
    for key in ("event", "scores"):
        value = data.get(key)
        if isinstance(value, Mapping):
            sources.append(value)
    if any(
        source.get(key) is True
        for source in sources
        for key in (
            "isFinished",
            "is_finished",
            "finished",
            "isEnded",
            "ended",
            "completed",
        )
    ):
        return True

    finished_labels = {
        "complete",
        "completed",
        "ended",
        "final",
        "finished",
        "ft",
        "termine",
        "termines",
    }
    for source in sources:
        for key in ("status", "gameStatus", "state", "statusName", "statusLineStr"):
            value = source.get(key)
            if isinstance(value, str):
                words = set(
                    re.findall(r"[a-z]+", _normalize_market_text(value))
                )
                if words.intersection(finished_labels) or "fin du match" in _normalize_market_text(value):
                    return True
    return False


def _extract_exact_score_group(
    group: Mapping[str, Any],
) -> list[MarketQuote]:
    if _as_int(group.get("groupId")) != 136:
        return []
    raw_events = group.get("events", [])
    if not isinstance(raw_events, (list, tuple)):
        return []

    markets: list[MarketQuote] = []
    for outcome_index, outcome_events in enumerate(raw_events):
        for event in _iter_events(outcome_events):
            if (
                _as_int(event.get("type")) != 731
                or _is_blocked_or_unreadable(event)
            ):
                continue
            odds = _as_finite_float(event.get("cf"))
            components = _exact_score_components(event)
            if odds is None or odds <= 0 or components is None:
                continue
            high_score, low_score = max(components), min(components)
            score_pair = (
                (high_score, low_score)
                if outcome_index == 0
                else (low_score, high_score)
            )
            markets.append(
                MarketQuote(
                    key=f"score:{score_pair[0]}:{score_pair[1]}",
                    label=f"Score exact {score_pair[0]}-{score_pair[1]}",
                    group_id=136,
                    event_type=731,
                    odds=odds,
                    score=score_pair,
                )
            )
    return markets


def _extract_markets(
    match: Mapping[str, Any],
) -> list[MarketQuote]:
    markets: list[MarketQuote] = []
    event_groups = match.get("eventGroups", [])
    if not isinstance(event_groups, list) or not event_groups:
        return _unique_market_keys(_extract_flat_markets(match))

    # Sport ID pour les lignes Over/Under multi-sports
    _match_sport_id: int | None = match.get("_sport_id") or match.get("sport_id")
    try:
        _match_sport_id = int(_match_sport_id) if _match_sport_id is not None else None
    except (TypeError, ValueError):
        _match_sport_id = None
    if _match_sport_id == 3:
        _match_sport_id = 4

    for group in event_groups:
        if not isinstance(group, Mapping):
            continue
        group_id = _as_int(group.get("groupId"))
        raw_events = group.get("events", [])
        group_label = _market_text(group)
        group_events = list(_iter_events(raw_events))
        events_to_parse = group_events

        if group_id == 136:
            markets.extend(_extract_exact_score_group(group))
            continue

        for event_index, event in enumerate(events_to_parse):
            if _is_blocked_or_unreadable(event):
                continue
            odds = _as_finite_float(event.get("cf"))
            if odds is None or odds <= 0:
                continue

            event_type = _as_int(event.get("type"))
            threshold = _event_threshold(event)
            is_center = event.get("isCenter") is True
            event_label = _market_text(event).strip()
            normalized_group_label = _normalize_market_text(group_label)
            is_labeled_extra_penalties = (
                any(
                    penalty_stem in normalized_group_label
                    for penalty_stem in ("penalt", "penalit")
                )
                and (
                    "supplement" in normalized_group_label
                    or "extra" in normalized_group_label
                )
            )
            numeric_extra_penalties_outcome = None
            if group_id == 21 and event_type in (180, 181):
                numeric_extra_penalties_outcome = (
                    "Oui" if event_type == 180 else "Non"
                )
            elif group_id == 1094 and event_type in (2210, 2211):
                numeric_extra_penalties_outcome = (
                    "Oui" if event_type == 2210 else "Non"
                )

            special_market = _extract_stat_market_quote(
                match,
                group_id,
                event_type,
                threshold,
                odds,
                is_center,
                group_label,
                event_label,
            )
            if special_market is not None:
                markets.append(special_market)
                continue
            if _is_stat_market_label(group_label, event_label):
                continue

            ht_total_quote = _extract_first_half_total_quote(
                match,
                group_id,
                event_type,
                threshold,
                odds,
                is_center,
                group_label,
                event_label,
            )
            if ht_total_quote is not None:
                markets.append(ht_total_quote)
                continue

            goal_range_quote = _extract_goal_range_quote(
                match,
                group_id,
                event_type,
                event,
                odds,
                is_center,
                group_label,
                event_label,
            )
            if goal_range_quote is not None:
                markets.append(goal_range_quote)
                continue

            btts_total_quote = _extract_btts_total_quote(
                match,
                group_id,
                event_type,
                threshold,
                odds,
                is_center,
                group_label,
                event_label,
            )
            if btts_total_quote is not None:
                markets.append(btts_total_quote)
                continue

            if is_labeled_extra_penalties or numeric_extra_penalties_outcome:
                if numeric_extra_penalties_outcome is not None:
                    outcome_label = numeric_extra_penalties_outcome
                elif event_type in (1, 2) or event_label:
                    outcome_label = _yes_no_outcome(event, event_index)
                else:
                    continue
                if outcome_label not in {"Oui", "Non"}:
                    continue
                markets.append(
                    MarketQuote(
                        key=f"extra-penalties:{outcome_label.casefold()}",
                        label=f"Pénalités supplémentaires : {outcome_label}",
                        group_id=group_id or 0,
                        event_type=event_type or 0,
                        odds=odds,
                        is_center=is_center,
                        group_label="Pénalités supplémentaires",
                        outcome_label=outcome_label,
                        is_extra_penalties=True,
                    )
                )
                continue

            if group_id in (77, 776, 1094):
                continue

            if group_id == 1 and event_type in (1, 2, 3):
                team1 = str(match.get("team1") or "Équipe 1")
                team2 = str(match.get("team2") or "Équipe 2")
                label = {1: team1, 2: "Match nul", 3: team2}[event_type]
                markets.append(
                    MarketQuote(
                        key=f"winner:{event_type}",
                        label=label,
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label=group_label,
                    )
                )
            elif group_id == 101 and event_type in (401, 402):
                team1 = str(match.get("team1") or "Équipe 1")
                team2 = str(match.get("team2") or "Équipe 2")
                mapped_type = 1 if event_type == 401 else 3
                label = team1 if mapped_type == 1 else team2
                markets.append(
                    MarketQuote(
                        key=f"winner:{mapped_type}",
                        label=label,
                        group_id=1,
                        event_type=mapped_type,
                        odds=odds,
                        is_center=is_center,
                        group_label=group_label or "Vainqueur du match",
                    )
                )
            elif group_id == 8 and event_type in (4, 5, 6):
                label = {4: "1X", 5: "12", 6: "2X"}[event_type]
                markets.append(
                    MarketQuote(
                        key=f"double-chance:{event_type}",
                        label=label,
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label=group_label,
                    )
                )
            elif group_id == 2 and event_type in (7, 8):
                if threshold is None:
                    continue
                team = str(match.get("team1") or "Équipe 1") if event_type == 7 else str(
                    match.get("team2") or "Équipe 2"
                )
                markets.append(
                    MarketQuote(
                        key=f"handicap:{event_type}:{threshold:g}",
                        label=f"Handicap {team} ({threshold:+g})",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        threshold=threshold,
                        is_center=is_center,
                        group_label=group_label,
                    )
                )
            elif group_id == 2 and event_type in (1, 3) and _match_sport_id in (4, 5):
                # ESPN Basket/Tennis : spread avec type 1 (home) / 3 (away)
                hcap = event.get("handicap") or threshold
                if hcap is None:
                    continue
                try:
                    hcap = float(hcap)
                except (TypeError, ValueError):
                    continue
                team = str(match.get("team1") or "Équipe 1") if event_type == 1 else str(
                    match.get("team2") or "Équipe 2"
                )
                # Remappe en type 7/8 pour compatibilité settler
                remap_type = 7 if event_type == 1 else 8
                markets.append(
                    MarketQuote(
                        key=f"handicap:{remap_type}:{hcap:g}",
                        label=f"Handicap {team} ({hcap:+g})",
                        group_id=group_id,
                        event_type=remap_type,
                        odds=odds,
                        threshold=hcap,
                        is_center=is_center,
                        group_label=group_label,
                        sport_id=_match_sport_id,
                    )
                )
            elif group_id == 19 and event_type in (11273, 11274):
                # Only group 17 is currently supported for full-match totals.
                continue
            elif group_id == 19 and event_type in (180, 181):
                outcome_label = "Oui" if event_type == 180 else "Non"
                markets.append(
                    MarketQuote(
                        key=f"btts:{event_type}:{outcome_label}",
                        label=f"Les deux équipes marquent : {outcome_label}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label="Les deux équipes marquent",
                        outcome_label=outcome_label,
                    )
                )
            elif group_id == 19:
                parity_market = bool(
                    re.search(
                        r"\b(pair|impair|even|odd)\b",
                        _normalize_market_text(
                            f"{group_label} {event_label}"
                        ),
                    )
                )
                outcome_label = event_label if parity_market else ""
                if not parity_market and (
                    event_type in (1, 2)
                    or re.search(
                        r"\b(yes|oui|no|non)\b",
                        _normalize_market_text(event_label),
                    )
                ):
                    outcome_label = _yes_no_outcome(event, 0)
                label = event_label or f"Groupe 19, type {event_type}"
                threshold_key = "" if threshold is None else f":{threshold:g}"
                markets.append(
                    MarketQuote(
                        key=f"group-19:{event_type}{threshold_key}",
                        label=label,
                        group_id=group_id,
                        event_type=event_type or 0,
                        odds=odds,
                        threshold=threshold,
                        is_center=is_center,
                        group_label=group_label,
                        outcome_label=outcome_label,
                    )
                )
            elif group_id == 17 and event_type in (9, 10):
                if threshold is None:
                    continue
                side = "Plus de" if event_type == 9 else "Moins de"
                # Label adapté au sport
                if _match_sport_id == 4:
                    total_unit = "points"
                elif _match_sport_id == 5:
                    total_unit = "jeux"
                else:
                    total_unit = "buts"
                markets.append(
                    MarketQuote(
                        key=f"total:{event_type}:{threshold:g}",
                        label=f"{side} {threshold:g} {total_unit}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        threshold=threshold,
                        is_center=is_center,
                        group_label=group_label,
                        sport_id=_match_sport_id,
                    )
                )
            elif group_id == 15 and event_type in (11, 12):
                if threshold is None:
                    continue
                side = "Plus" if event_type == 11 else "Moins"
                markets.append(
                    MarketQuote(
                        key=f"team-total:1:{event_type}:{threshold:g}",
                        label=f"Total 1 {side} {threshold:g}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        threshold=threshold,
                        is_center=is_center,
                        group_label=group_label,
                    )
                )
            elif group_id == 62 and event_type in (13, 14):
                if threshold is None:
                    continue
                side = "Plus" if event_type == 13 else "Moins"
                markets.append(
                    MarketQuote(
                        key=f"team-total:2:{event_type}:{threshold:g}",
                        label=f"Total 2 {side} {threshold:g}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        threshold=threshold,
                        is_center=is_center,
                        group_label=group_label,
                    )
                )
            elif group_id == 14 and event_type in (182, 183):
                outcome_label = "Oui" if event_type == 183 else "Non"
                markets.append(
                    MarketQuote(
                        key=f"btts:{event_type}:{outcome_label}",
                        label=f"Chaque équipe va marquer : {outcome_label}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label="Chaque équipe va marquer",
                        outcome_label=outcome_label,
                    )
                )
            elif group_id == 2270 and event_type in (2511, 2512):
                outcome_label = "Total pair" if event_type == 2511 else "Total impair"
                markets.append(
                    MarketQuote(
                        key=f"even-odd:{event_type}:{outcome_label}",
                        label=outcome_label,
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label="Total pair / impair",
                        outcome_label=outcome_label,
                    )
                )
            elif group_id == 2866 and event_type in (200, 205):
                team1 = str(match.get("team1") or "Équipe 1")
                outcome_label = "Oui" if event_type == 200 else "Non"
                markets.append(
                    MarketQuote(
                        key=f"clean-sheet-win:1:{event_type}:{outcome_label}",
                        label=f"{team1} gagne sans prendre de but : {outcome_label}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label=f"{team1} gagne sans prendre de but",
                        outcome_label=outcome_label,
                    )
                )
            elif group_id == 2867 and event_type in (195, 210):
                team2 = str(match.get("team2") or "Équipe 2")
                outcome_label = "Oui" if event_type == 195 else "Non"
                markets.append(
                    MarketQuote(
                        key=f"clean-sheet-win:2:{event_type}:{outcome_label}",
                        label=f"{team2} gagne sans prendre de but : {outcome_label}",
                        group_id=group_id,
                        event_type=event_type,
                        odds=odds,
                        is_center=is_center,
                        group_label=f"{team2} gagne sans prendre de but",
                        outcome_label=outcome_label,
                    )
                )
            else:
                outcome_label = event_label
                if not outcome_label and event_type in (1, 2):
                    outcome_label = _yes_no_outcome(event, event_index)
                label = (
                    f"{group_label}: {outcome_label}".strip(": ")
                    if group_label
                    else outcome_label
                )
                if not label:
                    label = f"Groupe {group_id or 'inconnu'}, type {event_type or event_index + 1}"
                markets.append(
                    MarketQuote(
                        key=(
                            f"market:{group_id}:{event_type or 0}:"
                            f"{threshold if threshold is not None else ''}:"
                            f"{outcome_label or event_index}"
                        ),
                        label=label,
                        group_id=-1 if group_id is None else group_id,
                        event_type=event_type or 0,
                        odds=odds,
                        threshold=threshold,
                        is_center=is_center,
                        group_label=group_label,
                        outcome_label=outcome_label,
                    )
                )
    raw_subgames = match.get("subGames") or match.get("subgames")
    if isinstance(raw_subgames, list):
        for sub in raw_subgames:
            if not isinstance(sub, Mapping):
                continue
            sub_title = _market_text(sub)
            period = sub.get("period")
            if period != 1 and not _is_first_half_label(sub_title):
                continue
            sub_groups = sub.get("eventGroups")
            if not isinstance(sub_groups, list):
                continue
            for sub_group in sub_groups:
                if not isinstance(sub_group, Mapping):
                    continue
                sg_id = _as_int(sub_group.get("groupId"))
                sg_label = _market_text(sub_group)
                for event in _iter_events(sub_group.get("events", [])):
                    if _is_blocked_or_unreadable(event):
                        continue
                    sg_odds = _as_finite_float(event.get("cf"))
                    if sg_odds is None or sg_odds <= 0:
                        continue
                    ht_quote = _extract_first_half_total_quote(
                        match,
                        sg_id,
                        _as_int(event.get("type")),
                        _event_threshold(event),
                        sg_odds,
                        event.get("isCenter") is True,
                        sg_label,
                        _market_text(event).strip(),
                        is_first_half_context=True,
                    )
                    if ht_quote is not None:
                        markets.append(ht_quote)
    return _keep_complete_var_markets(_unique_market_keys(markets))


def _extract_flat_markets(match: Mapping[str, Any]) -> list[MarketQuote]:
    events = match.get("events", [])
    if not isinstance(events, list):
        return []

    markets: list[MarketQuote] = []
    team1 = str(match.get("team1") or "Équipe 1")
    team2 = str(match.get("team2") or "Équipe 2")
    for event_index, event in enumerate(_iter_events(events)):
        if _is_blocked_or_unreadable(event):
            continue
        group_id = _as_int(event.get("groupId"))
        event_type = _as_int(event.get("type"))
        odds = _as_finite_float(event.get("cf"))
        if (
            event_type is None
            or odds is None
            or odds <= 0
        ):
            continue

        threshold = _event_threshold(event)
        group_label = _market_text(event.get("group", {})) if isinstance(event.get("group"), Mapping) else ""
        event_label = _market_text(event).strip()
        special_market = _extract_stat_market_quote(
            match,
            group_id,
            event_type,
            threshold,
            odds,
            event.get("isCenter") is True,
            group_label,
            event_label,
        )
        if special_market is not None:
            markets.append(special_market)
            continue
        if _is_stat_market_label(group_label, event_label):
            continue
        ht_total_quote = _extract_first_half_total_quote(
            match,
            group_id,
            event_type,
            threshold,
            odds,
            event.get("isCenter") is True,
            group_label,
            event_label,
        )
        if ht_total_quote is not None:
            markets.append(ht_total_quote)
            continue
        goal_range_quote = _extract_goal_range_quote(
            match,
            group_id,
            event_type,
            event,
            odds,
            event.get("isCenter") is True,
            group_label,
            event_label,
        )
        if goal_range_quote is not None:
            markets.append(goal_range_quote)
            continue
        if group_id in (77, 776, 1094):
            continue
        if group_id == 19 and event_type in (11273, 11274):
            continue
        if group_id == 1:
            label = {
                1: team1,
                2: "Match nul",
                3: team2,
            }.get(event_type, f"1X2 type {event_type}")
        elif group_id == 8 and event_type in (4, 5, 6):
            label = {4: "1X", 5: "12", 6: "2X"}[event_type]
        elif group_id == 2 and event_type in (7, 8):
            team = team1 if event_type == 7 else team2
            parameter_label = (
                f" ({threshold:+g})" if threshold is not None else ""
            )
            label = f"Handicap {team}{parameter_label}"
        elif group_id == 19 and event_type in (180, 181):
            outcome_label = "Oui" if event_type == 180 else "Non"
            markets.append(
                MarketQuote(
                    key=f"btts:{event_type}:{outcome_label}",
                    label=f"Les deux équipes marquent : {outcome_label}",
                    group_id=group_id,
                    event_type=event_type,
                    odds=odds,
                    threshold=threshold,
                    group_label="Les deux équipes marquent",
                    outcome_label=outcome_label,
                )
            )
            continue
        elif group_id == 19:
            label = event_label or f"Groupe 19, type {event_type}"
        elif group_id == 17 and event_type in (9, 10):
            side = "Plus de" if event_type == 9 else "Moins de"
            label = (
                f"{side} {threshold:g} buts"
                if threshold is not None
                else f"Total type {event_type}"
            )
        else:
            outcome_label = event_label
            if not outcome_label and event_type in (1, 2):
                outcome_label = _yes_no_outcome(event, event_index)
            label = (
                f"{group_label}: {outcome_label}".strip(": ")
                if group_label
                else outcome_label
            )
            if not label:
                label = f"Groupe {group_id or 'inconnu'}, type {event_type}"

        threshold_key = "" if threshold is None else f":{threshold:g}"
        markets.append(
            MarketQuote(
                key=(
                    f"flat:{group_id}:{event_type}{threshold_key}:{event_index}"
                ),
                label=label,
                group_id=-1 if group_id is None else group_id,
                event_type=event_type,
                odds=odds,
                threshold=threshold,
                is_center=event.get("isCenter") is True,
                group_label=group_label,
                outcome_label=(
                    _yes_no_outcome(event, event_index)
                    if event_type in (1, 2)
                    else event_label
                ),
            )
        )
    return _keep_complete_var_markets(_unique_market_keys(markets))


def _live_score(match: Mapping[str, Any]) -> tuple[bool, tuple[int, int] | None]:
    score_1 = _as_int(match.get("score1"))
    score_2 = _as_int(match.get("score2"))
    score_data = match.get("SC")
    is_live = str(match.get("status", "")).upper() == "LIVE" or isinstance(
        score_data, Mapping
    )
    if score_1 is not None and score_2 is not None:
        return is_live, (score_1, score_2)
    if not isinstance(score_data, Mapping):
        return is_live, None

    full_score = score_data.get("FS")
    if not isinstance(full_score, Mapping):
        return is_live, None
    score_1 = _as_int(full_score.get("S1"))
    score_2 = _as_int(full_score.get("S2"))
    if score_1 is None or score_2 is None:
        return is_live, None
    return is_live, (score_1, score_2)


def _exact_half_time_score(
    data: Mapping[str, Any],
) -> tuple[int, int] | None:
    """Extract a confirmed first-half score from every score representation."""
    containers: list[Any] = [data]
    for key in ("scores", "SC", "score", "scoreData"):
        value = data.get(key)
        if isinstance(value, Mapping):
            containers.append(value)
        elif isinstance(value, (list, tuple)):
            containers.extend(item for item in value if isinstance(item, Mapping))

    half_keys = (
        "halfTimeScore",
        "half_time_score",
        "firstHalfScore",
        "first_half_score",
        "halfTime",
        "firstHalf",
        "HT",
        "ht",
        "H1",
        "P1",
        "period1",
        "HALF",
    )
    for container in containers:
        for key in half_keys:
            candidate = container.get(key)
            parsed = _parse_score_pair(candidate)
            if parsed is not None:
                return parsed

        for nested_key in ("H", "1H", "FIRST_HALF", "HALFTIME"):
            nested = container.get(nested_key)
            if isinstance(nested, Mapping):
                parsed = _parse_score_pair(nested)
                if parsed is not None:
                    return parsed

    return None


def _parse_score_pair(candidate: Any) -> tuple[int, int] | None:
    if isinstance(candidate, Mapping):
        for keys in (
            ("S1", "S2"),
            ("score1", "score2"),
            ("scoreOpp1", "scoreOpp2"),
            ("home", "away"),
            ("team1", "team2"),
        ):
            left = _as_int(candidate.get(keys[0]))
            right = _as_int(candidate.get(keys[1]))
            if left is not None and right is not None:
                return left, right
    if isinstance(candidate, (list, tuple)) and len(candidate) >= 2:
        left = _as_int(candidate[0])
        right = _as_int(candidate[1])
        if left is not None and right is not None:
            return left, right
    if isinstance(candidate, str):
        parts = candidate.strip().replace(":", "-").split("-", 1)
        if len(parts) == 2:
            left = _as_int(parts[0].strip())
            right = _as_int(parts[1].strip())
            if left is not None and right is not None:
                return left, right
    return None


def parse_game_event(data: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize gameEvents and flattened top-game responses."""
    if ("events" in data or "event" in data) and not data.get("eventGroups"):
        return _parse_flat_match(data)

    game_id = data.get("id", data.get("gameId"))
    if game_id is None:
        raise ValueError("gameEvents doit contenir un identifiant de match")

    scores = data.get("scores")
    score_data = data.get("SC")
    if not isinstance(scores, Mapping):
        scores = {}
        if isinstance(score_data, Mapping):
            full_score = score_data.get("FS")
            if isinstance(full_score, Mapping):
                scores = {
                    "scoreOpp1": full_score.get("S1", 0),
                    "scoreOpp2": full_score.get("S2", 0),
                    "fullScore": full_score,
                }

    score_1 = _as_int(scores.get("scoreOpp1"))
    score_2 = _as_int(scores.get("scoreOpp2"))
    if score_1 is None or score_2 is None:
        if isinstance(score_data, Mapping):
            full_score = score_data.get("FS")
            if isinstance(full_score, Mapping):
                score_1 = _as_int(full_score.get("S1"))
                score_2 = _as_int(full_score.get("S2"))
        if score_1 is None or score_2 is None:
            raise ValueError("gameEvents.scores contient un score invalide")
    full_score = scores.get("fullScore")
    if full_score is None and isinstance(score_data, Mapping):
        full_score = score_data.get("FS")

    timer = data.get("timer", scores.get("timer"))
    if not isinstance(timer, Mapping):
        timer = {}
    is_finished = _is_finished_match(data)
    status = (
        "FINISHED"
        if is_finished
        else (
            "PRE-MATCH"
            if data.get("nonStarted") is True or timer.get("timeRun") is False
            else "LIVE"
        )
    )

    team1 = _match_team_name(data, 1, "Équipe locale")
    team2 = _match_team_name(data, 2, "Équipe visiteuse")

    parsed = dict(data)
    half_time_score = _exact_half_time_score(data)
    parsed.update(
        {
            "game_id": game_id,
            "gameId": game_id,
            "team1": str(team1),
            "team2": str(team2),
            "team1_logo_id": _match_team_logo_id(data, 1),
            "team2_logo_id": _match_team_logo_id(data, 2),
            "status": status,
            "is_finished": is_finished,
            "statusLineStr": data.get(
                "statusLineStr", scores.get("statusLineStr", "")
            ),
            "timeSec": _as_finite_float(timer.get("timeSec")),
            "score1": score_1,
            "score2": score_2,
            "full_score": full_score,
            "half_time_score": (
                {"S1": half_time_score[0], "S2": half_time_score[1]}
                if half_time_score is not None
                else None
            ),
            "half_time_score1": (
                half_time_score[0] if half_time_score is not None else None
            ),
            "half_time_score2": (
                half_time_score[1] if half_time_score is not None else None
            ),
            "SC": {"FS": {"S1": score_1, "S2": score_2}}
            if status == "LIVE"
            else None,
            "eventGroups": data.get("eventGroups", []),
        }
    )
    return parsed


def _is_upcoming_prediction_match(
    match: Mapping[str, Any],
    now: datetime | None = None,
) -> bool:
    if str(match.get("status") or "").upper() != "PRE-MATCH":
        return False

    raw_start = next(
        (
            match.get(key)
            for key in ("startTs", "start_ts", "start_time", "kickoff", "commence_time")
            if match.get(key) is not None
        ),
        None,
    )
    kickoff: datetime | None = None
    if isinstance(raw_start, datetime):
        kickoff = raw_start
    elif isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool):
        timestamp = float(raw_start)
        if math.isfinite(timestamp):
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            try:
                kickoff = datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return False
    elif isinstance(raw_start, str) and raw_start.strip():
        value = raw_start.strip()
        try:
            timestamp = float(value)
        except ValueError:
            try:
                kickoff = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return False
        else:
            if not math.isfinite(timestamp):
                return False
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            try:
                kickoff = datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return False
    if kickoff is None:
        return False
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    kickoff = kickoff.astimezone(timezone.utc)

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    start_of_today = current.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_tomorrow = start_of_today + timedelta(days=2)
    return current < kickoff < end_of_tomorrow


def _match_start_timestamp(match: Mapping[str, Any]) -> int | None:
    raw_start = next(
        (
            match.get(key)
            for key in (
                "startTs",
                "start_ts",
                "start_time",
                "kickoff",
                "commence_time",
            )
            if match.get(key) is not None
        ),
        None,
    )
    try:
        if isinstance(raw_start, datetime):
            kickoff = raw_start
            if kickoff.tzinfo is None:
                kickoff = kickoff.replace(tzinfo=timezone.utc)
            timestamp = kickoff.timestamp()
        elif isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool):
            timestamp = float(raw_start)
        elif isinstance(raw_start, str) and raw_start.strip():
            value = raw_start.strip()
            try:
                timestamp = float(value)
            except ValueError:
                kickoff = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if kickoff.tzinfo is None:
                    kickoff = kickoff.replace(tzinfo=timezone.utc)
                timestamp = kickoff.timestamp()
        else:
            return None
    except (OverflowError, OSError, ValueError):
        return None

    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    if timestamp >= 10_000_000_000:
        timestamp /= 1000
    return int(timestamp)


def _parse_flat_match(data: Mapping[str, Any]) -> dict[str, Any]:
    game_id = data["id"]
    scores = data.get("scores")
    if not isinstance(scores, Mapping):
        raise ValueError("Le match doit contenir un objet scores")

    score_1 = _as_int(scores.get("scoreOpp1", 0))
    score_2 = _as_int(scores.get("scoreOpp2", 0))
    if score_1 is None or score_2 is None:
        raise ValueError("scores.scoreOpp1/scoreOpp2 doit être numérique")

    timer = scores.get("timer")
    if not isinstance(timer, Mapping):
        raise ValueError("scores.timer doit être un objet")
    time_run = timer.get("timeRun")
    is_finished = _is_finished_match(data)
    if is_finished:
        status = "FINISHED"
    elif isinstance(data.get("event"), Mapping):
        if data.get("nonStarted") is True:
            status = "PRE-MATCH"
        elif time_run is True or (
            scores.get("currentPeriod") is not None
            or scores.get("currentPeriodName")
        ):
            status = "LIVE"
        else:
            status = "PRE-MATCH"
    elif time_run is True:
        status = "LIVE"
    elif time_run is False:
        status = "PRE-MATCH"
    else:
        raise ValueError("scores.timer.timeRun doit être un booléen")

    team1 = _match_team_name(data, 1, "Équipe 1")
    team2 = _match_team_name(data, 2, "Équipe 2")
    half_time_score = _exact_half_time_score(data)

    parsed = dict(data)
    if not isinstance(parsed.get("events"), list):
        event = parsed.get("event")
        parsed["events"] = [event] if isinstance(event, Mapping) else []
    parsed.update(
        {
            "game_id": game_id,
            "gameId": game_id,
            "team1": str(team1),
            "team2": str(team2),
            "team1_logo_id": _match_team_logo_id(data, 1),
            "team2_logo_id": _match_team_logo_id(data, 2),
            "status": status,
            "is_finished": is_finished,
            "statusLineStr": scores.get(
                "statusLineStr", data.get("statusLineStr", "")
            ),
            "timeSec": _as_finite_float(timer.get("timeSec")),
            "score1": score_1,
            "score2": score_2,
            "full_score": scores.get("fullScore", f"{score_1}-{score_2}"),
            "half_time_score": (
                {"S1": half_time_score[0], "S2": half_time_score[1]}
                if half_time_score is not None
                else None
            ),
            "half_time_score1": (
                half_time_score[0] if half_time_score is not None else None
            ),
            "half_time_score2": (
                half_time_score[1] if half_time_score is not None else None
            ),
            "SC": {"FS": {"S1": score_1, "S2": score_2}}
            if status == "LIVE"
            else None,
            "eventGroups": [],
        }
    )
    return parsed


def analyze_game_event(match: Mapping[str, Any]) -> GameAnalysis:
    exact_scores: list[ExactScorePrediction] = []
    totals: dict[tuple[int, float], dict[int, MarketQuote]] = {}
    team_total_lines: dict[int, dict[float, dict[int, MarketQuote]]] = {}
    market_probabilities: list[MarketProbability] = []

    quotes = _extract_markets(match)
    for quote in quotes:
        if quote.group_id == 136 and quote.score is not None:
            exact_scores.append(
                ExactScorePrediction(
                    score=quote.score,
                    odds=quote.odds,
                    probability_pct=100 / quote.odds,
                )
            )
        elif quote.group_id == 17 and quote.threshold is not None:
            if quote.threshold not in SUPPORTED_MATCH_TOTAL_LINES:
                continue
            total_type = {9: 11273, 10: 11274}.get(quote.event_type)
            if total_type is not None:
                totals.setdefault((17, quote.threshold), {})[total_type] = quote
        elif quote.group_id == 15 and quote.threshold is not None:
            team_total_lines.setdefault(15, {}).setdefault(
                quote.threshold, {}
            )[quote.event_type] = quote
        elif quote.group_id == 62 and quote.threshold is not None:
            team_total_lines.setdefault(62, {}).setdefault(
                quote.threshold, {}
            )[quote.event_type] = quote
        elif quote.group_id in (1, 2):
            market_probabilities.append(
                MarketProbability(
                    group_id=quote.group_id,
                    event_type=quote.event_type,
                    label=quote.label,
                    odds=quote.odds,
                    probability_pct=100 / quote.odds,
                )
            )

    exact_scores.sort(key=lambda prediction: prediction.probability_pct, reverse=True)

    balanced_total = None
    candidates: list[
        tuple[float, float, MarketQuote, MarketQuote, float, float]
    ] = []
    for (total_group_id, threshold), outcomes in totals.items():
        if total_group_id != 17:
            continue
        over = outcomes.get(11273)
        under = outcomes.get(11274)
        if over is None or under is None:
            continue
        over_probability = 100 / over.odds
        under_probability = 100 / under.odds
        probability_sum = over_probability + under_probability
        normalized_over = over_probability / probability_sum * 100
        normalized_under = under_probability / probability_sum * 100
        balance_gap = abs(over.odds - under.odds)
        candidates.append(
            (
                0 if over.is_center or under.is_center else 1,
                balance_gap,
                over,
                under,
                normalized_over,
                normalized_under,
            )
        )
    if candidates:
        _, _, over, under, normalized_over, normalized_under = min(
            candidates, key=lambda candidate: (candidate[0], candidate[1])
        )
        over_probability = 100 / over.odds
        under_probability = 100 / under.odds
        selected_over = normalized_over >= normalized_under
        balanced_total = TotalBalance(
            threshold=over.threshold if over.threshold is not None else 0,
            over_odds=over.odds,
            under_odds=under.odds,
            over_probability_pct=over_probability,
            under_probability_pct=under_probability,
            selected_side="Plus de" if selected_over else "Moins de",
            selected_odds=over.odds if selected_over else under.odds,
            selected_probability_pct=max(normalized_over, normalized_under),
        )

    team_totals: list[TeamTotalPrediction] = []
    for group_id, team_number, over_type, under_type in (
        (15, 1, 11, 12),
        (62, 2, 13, 14),
    ):
        centered_lines = [
            (threshold, outcomes)
            for threshold, outcomes in team_total_lines.get(group_id, {}).items()
            if any(quote.is_center for quote in outcomes.values())
        ]
        if not centered_lines:
            continue

        def line_gap(item: tuple[float, dict[int, MarketQuote]]) -> float:
            over = item[1].get(over_type)
            under = item[1].get(under_type)
            if over is None or under is None:
                return math.inf
            return abs(over.odds - under.odds)

        threshold, outcomes = min(
            centered_lines,
            key=line_gap,
        )
        options = [
            (side, outcomes[event_type])
            for side, event_type in (("Plus", over_type), ("Moins", under_type))
            if event_type in outcomes
        ]
        if options:
            selected_side, selected_quote = min(options, key=lambda option: option[1].odds)
            team_totals.append(
                TeamTotalPrediction(
                    team_number=team_number,
                    threshold=threshold,
                    selected_side=selected_side,
                    selected_odds=selected_quote.odds,
                )
            )

    extra_penalties_quotes = {
        quote.outcome_label: quote
        for quote in quotes
        if quote.is_extra_penalties and quote.outcome_label in {"Oui", "Non"}
    }
    yes_quote = extra_penalties_quotes.get("Oui")
    no_quote = extra_penalties_quotes.get("Non")
    extra_penalties = None
    if yes_quote is not None and no_quote is not None:
        likely_quote = min((yes_quote, no_quote), key=lambda quote: quote.odds)
        extra_penalties = ExtraPenaltiesPrediction(
            yes_odds=yes_quote.odds,
            no_odds=no_quote.odds,
            likely_outcome=likely_quote.outcome_label,
            likely_odds=likely_quote.odds,
        )

    return GameAnalysis(
        tuple(exact_scores),
        balanced_total,
        tuple(market_probabilities),
        tuple(team_totals),
        tuple(
            quote
            for quote in quotes
            if quote.group_id != 136
        ),
        extra_penalties=extra_penalties,
    )


class OddsSignalTracker:
    """Keep 15-second odds history per match and report newly triggered drops."""

    def __init__(self) -> None:
        self._history: dict[str, dict[str, deque[OddsSample]]] = {}
        self._active_signals: set[tuple[str, str]] = set()

    def _prune(self, now: float) -> None:
        for game_id, market_history in list(self._history.items()):
            for market, samples in list(market_history.items()):
                while samples and now - samples[0].timestamp > SIGNAL_WINDOW_SEC:
                    samples.popleft()
                if not samples:
                    del market_history[market]
            if not market_history:
                del self._history[game_id]

        retained = {
            (game_id, market)
            for game_id, market_history in self._history.items()
            for market in market_history
        }
        self._active_signals.intersection_update(retained)

    def update(
        self, match: Mapping[str, Any], *, timestamp: float | None = None
    ) -> SignalReport:
        game_value = match.get("gameId")
        if game_value is None:
            raise ValueError("Le match doit contenir gameId")
        game_id = str(game_value)
        now = time.monotonic() if timestamp is None else timestamp
        if not math.isfinite(now):
            raise ValueError("timestamp doit être un nombre fini")
        self._prune(now)

        is_live, current_score = _live_score(match)
        game_history = self._history.setdefault(game_id, {})
        seen_markets: set[str] = set()
        signals: list[OddsSignal] = []

        for quote in _extract_markets(match):
            if quote.group_id == 1:
                continue
            market_key = quote.key
            seen_markets.add(market_key)
            samples = game_history.setdefault(market_key, deque())
            valid_score = (
                not is_live
                or quote.score is None
                or (
                    current_score is not None
                    and current_score[0] <= quote.score[0]
                    and current_score[1] <= quote.score[1]
                )
            )
            candidates = []
            if valid_score:
                for sample in samples:
                    elapsed = now - sample.timestamp
                    if 0 < elapsed <= SIGNAL_WINDOW_SEC and sample.odds > quote.odds:
                        drop_pct = (sample.odds - quote.odds) / sample.odds * 100
                        if drop_pct >= SIGNAL_DROP_PCT:
                            candidates.append((drop_pct, sample.odds))

            signal_key = (game_id, market_key)
            if candidates:
                if signal_key not in self._active_signals:
                    drop_pct, old_odds = max(candidates, key=lambda item: item[0])
                    signals.append(
                        OddsSignal(
                            game_id=game_id,
                            market=quote.label,
                            old_odds=old_odds,
                            current_odds=quote.odds,
                            drop_pct=drop_pct,
                            market_key=quote.key,
                        )
                    )
                self._active_signals.add(signal_key)
            else:
                self._active_signals.discard(signal_key)

            samples.append(OddsSample(timestamp=now, odds=quote.odds))

        for active_game, market in tuple(self._active_signals):
            if active_game == game_id and market not in seen_markets:
                self._active_signals.discard((active_game, market))

        return SignalReport(tuple(signals))


def _add_strong_signal_badge(
    text: str, signal: SignalReport | None
) -> str:
    if signal is None or not signal.STRONG_SIGNAL or text.startswith("🚨 SIGNAL FORT ("):
        return text
    largest_drop = max(item.drop_pct for item in signal.signals)
    return (
        f"🚨 <b>SIGNAL FORT</b> "
        f"(Chute de cote -{largest_drop:.1f}%)\n\n{text}"
    )


def _telegram_team_logo_url(
    match: Mapping[str, Any], team_number: int
) -> str | None:
    try:
        from src.api_endpoints import TeamLogoEndpoints

        allowed_hosts = TeamLogoEndpoints.ALLOWED_IMAGE_HOSTS
    except ImportError:
        allowed_hosts = frozenset(
            {"v3.traincdn.com", "a.espncdn.com", "www.thesportsdb.com", "r2.thesportsdb.com"}
        )

    image_url = match.get(f"team{team_number}_logo_url")
    if isinstance(image_url, str) and image_url.strip():
        candidate = image_url.strip()
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            parsed = None
        if parsed is not None:
            host = (parsed.hostname or "").casefold()
            trusted_host = (
                host in allowed_hosts
                or host.endswith(".traincdn.com")
                or host.endswith(".espncdn.com")
            )
            if (
                parsed.scheme in ("http", "https")
                and trusted_host
                and parsed.username is None
                and parsed.password is None
            ):
                return candidate

    logo_id = normalize_logo_id(match.get(f"team{team_number}_logo_id"))
    if logo_id is not None:
        return (
            "https://v3.traincdn.com/resized/size160/"
            f"sfiles/logo_teams/{logo_id}.png"
        )

    team_name = str(match.get(f"team{team_number}") or "").strip()
    if team_name:
        try:
            from team_logo_service import resolve_team_logo

            resolved = resolve_team_logo(
                team_name,
                sport=_detect_match_sport(match),
                allow_remote=True,
            )
            resolved_url = resolved.get("logo_url")
            if isinstance(resolved_url, str) and resolved_url.strip():
                return resolved_url.strip()
        except Exception:
            pass
    return None


def _build_multipart_form_data(
    fields: Mapping[str, str],
    files: Sequence[tuple[str, str, bytes, str]],
) -> tuple[bytes, str]:
    """Encode des champs et fichiers images en multipart/form-data (stdlib pure)."""
    boundary = f"----OryxBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for field_name, filename, payload, content_type in files:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{field_name}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(payload)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _fetch_raster_team_logos(
    match: Mapping[str, Any],
) -> list[tuple[str, bytes, str]]:
    """Télécharge les logos raster (PNG/JPG/WEBP) des 2 équipes pour upload Telegram."""
    logos: list[tuple[str, bytes, str]] = []
    sport = _detect_match_sport(match)
    try:
        from team_logo_service import get_team_logo_image
    except ImportError:
        return logos

    ext_by_ctype = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
    }
    for team_number in (1, 2):
        team_name = str(match.get(f"team{team_number}") or "").strip()
        logo_id = normalize_logo_id(match.get(f"team{team_number}_logo_id"))
        existing_url = _telegram_team_logo_url(match, team_number)
        if not team_name and not logo_id and not existing_url:
            continue
        try:
            data, content_type, _ = get_team_logo_image(
                team_name or f"Team {team_number}",
                sport=sport,
                logo_id=logo_id,
                existing_url=existing_url,
            )
        except Exception:
            continue
        ext = ext_by_ctype.get(content_type.lower())
        if not ext or not data:
            # Telegram n'accepte pas image/svg+xml en sendPhoto/sendMediaGroup
            continue
        logos.append((f"team{team_number}.{ext}", data, content_type))
    return logos


def send_prediction_message(
    text: str,
    match: Mapping[str, Any],
    signal: SignalReport | None = None,
) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID manquant dans .env")

    full_text = _add_strong_signal_badge(text, signal)
    raster_logos = _fetch_raster_team_logos(match)
    if not raster_logos:
        return send_message(text, signal)

    caption_too_long = len(full_text) > 1000
    if caption_too_long:
        team1 = escape(str(match.get("team1") or "Équipe 1"))
        team2 = escape(str(match.get("team2") or "Équipe 2"))
        competition = _format_match_competition(match)
        comp_line = f"\n🏆 <b>{escape(competition)}</b>" if competition else ""
        caption = f"◆ <b>ORYX · PREMIUM</b>{comp_line}\n🏟 <b>{team1} vs {team2}</b>"
    else:
        caption = full_text

    if len(raster_logos) >= 2:
        method = "sendMediaGroup"
        media = [
            {"type": "photo", "media": "attach://logo1", "caption": caption, "parse_mode": "HTML"},
            {"type": "photo", "media": "attach://logo2"},
        ]
        fields = {"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)}
        files = [
            ("logo1", raster_logos[0][0], raster_logos[0][1], raster_logos[0][2]),
            ("logo2", raster_logos[1][0], raster_logos[1][1], raster_logos[1][2]),
        ]
    else:
        method = "sendPhoto"
        fields = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
        files = [("photo", raster_logos[0][0], raster_logos[0][1], raster_logos[0][2])]

    body, content_type_header = _build_multipart_form_data(fields, files)
    restore_getaddrinfo = _temporarily_force_ipv4()
    try:
        for attempt in range(1, 4):
            try:
                request = Request(
                    f"{TELEGRAM_API}/bot{token}/{method}",
                    data=body,
                    headers={"Content-Type": content_type_header},
                )
                with urlopen(request, timeout=25) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if result.get("ok"):
                    logger.info("Pronostic Telegram envoyé avec les logos des équipes (%s)", method)
                    if caption_too_long:
                        return send_message(text, signal)
                    return True
                logger.warning(
                    "Envoi Telegram avec logos refusé (code %s)",
                    result.get("error_code", 500),
                )
                if result.get("error_code") in (400, 401, 403):
                    break
            except HTTPError as exc:
                logger.warning("HTTP Telegram avec logos : %s", exc.code)
                if exc.code in (400, 401, 403):
                    break
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                logger.warning(
                    "Envoi Telegram avec logos échoué (%s), tentative %s/3",
                    type(exc).__name__,
                    attempt,
                )
            if attempt < 3:
                time.sleep(2 * attempt)
    finally:
        restore_getaddrinfo()

    logger.info("Envoi du pronostic Telegram en texte seul après échec des logos")
    return send_message(text, signal)


def _telegram_plain_text(text: str) -> str:
    return unescape(re.sub(r"</?[A-Za-z][^>]*>", "", text))


def _telegram_text_chunks(text: str, max_units: int = 4000) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_units = 0
    for character in text:
        units = 2 if ord(character) > 0xFFFF else 1
        if current_units + units > max_units:
            chunks.append("".join(current))
            current = []
            current_units = 0
        current.append(character)
        current_units += units
    if current:
        chunks.append("".join(current))
    return chunks


def _is_telegram_format_error(description: Any) -> bool:
    if not isinstance(description, str):
        return False
    normalized = description.casefold()
    return any(
        phrase in normalized
        for phrase in (
            "message is too long",
            "can't parse entities",
            "cannot parse entities",
            "unsupported start tag",
            "can't find end tag",
        )
    )


def _send_telegram_plain_fallback(
    token: str,
    chat_id: str,
    text: str,
) -> bool:
    plain_text = _telegram_plain_text(text)
    if not plain_text.strip():
        logger.error("Le message Telegram est vide après simplification")
        return False
    chunks = _telegram_text_chunks(plain_text)
    for chunk_index, chunk in enumerate(chunks, 1):
        delivered = False
        for attempt in range(1, 4):
            try:
                request = Request(
                    f"{TELEGRAM_API}/bot{token}/sendMessage",
                    data=urlencode(
                        {
                            "chat_id": chat_id,
                            "text": chunk,
                            "disable_web_page_preview": True,
                        }
                    ).encode("utf-8"),
                )
                with urlopen(request, timeout=15) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload.get("ok"):
                    delivered = True
                    break
                error_code = payload.get("error_code", 500)
                logger.warning(
                    "Échec Telegram du texte simplifié (%s : %s), bloc %s/%s",
                    error_code,
                    payload.get("description", "Erreur inconnue"),
                    chunk_index,
                    len(chunks),
                )
                if error_code in (400, 401, 403):
                    return False
            except HTTPError as exc:
                logger.warning(
                    "HTTP Telegram %s pour le texte simplifié, bloc %s/%s",
                    exc.code,
                    chunk_index,
                    len(chunks),
                )
                if exc.code in (400, 401, 403):
                    return False
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                logger.warning(
                    "Échec du texte simplifié Telegram (%s), bloc %s/%s, tentative %s/3",
                    type(exc).__name__,
                    chunk_index,
                    len(chunks),
                    attempt,
                )
            if attempt < 3:
                time.sleep(2 * attempt)
        if not delivered:
            logger.error(
                "Bloc Telegram %s/%s non envoyé après trois tentatives",
                chunk_index,
                len(chunks),
            )
            return False
    logger.info(
        "Message Telegram envoyé en texte simplifié (%d bloc(s))",
        len(chunks),
    )
    return True


def send_message(text: str, signal: SignalReport | None = None) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID manquant dans .env")

    text = _add_strong_signal_badge(text, signal)

    restore_getaddrinfo = _temporarily_force_ipv4()
    try:
        for attempt in range(1, 4):
            try:
                request = Request(
                    f"{TELEGRAM_API}/bot{token}/sendMessage",
                    data=urlencode(
                        {
                            "chat_id": chat_id,
                            "text": text,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        }
                    ).encode("utf-8"),
                )
                with urlopen(request, timeout=15) as response:
                    payload = json.loads(response.read().decode("utf-8"))

                if payload.get("ok"):
                    logger.info("Notification Telegram envoyée")
                    return True

                error_code = payload.get("error_code", 500)
                description = payload.get("description", "Erreur inconnue")
                logger.warning(
                    "Échec Telegram (%s : %s) - tentative %s/3",
                    error_code,
                    description,
                    attempt,
                )
                if error_code in (400, 401, 403):
                    if error_code == 400 and _is_telegram_format_error(description):
                        logger.info(
                            "Nouvel essai Telegram en texte simplifié après rejet du format HTML"
                        )
                        return _send_telegram_plain_fallback(
                            token,
                            chat_id,
                            text,
                        )
                    return False
            except HTTPError as exc:
                error_code = exc.code
                body = exc.read().decode("utf-8", errors="replace")
                logger.warning(
                    "HTTP Telegram %s - tentative %s/3 : %s",
                    error_code,
                    attempt,
                    body[:200],
                )
                if error_code in (400, 401, 403):
                    if error_code == 400:
                        try:
                            error_payload = json.loads(body)
                        except ValueError:
                            error_payload = {}
                        if _is_telegram_format_error(
                            error_payload.get("description")
                        ):
                            logger.info(
                                "Nouvel essai Telegram en texte simplifié après rejet du format HTML"
                            )
                            return _send_telegram_plain_fallback(
                                token,
                                chat_id,
                                text,
                            )
                    return False
            except URLError as exc:
                logger.warning(
                    "Erreur réseau Telegram - tentative %s/3 : %s",
                    attempt,
                    exc,
                )
            except Exception as exc:  # pragma: no cover - défensive fallback
                logger.warning(
                    "Erreur Telegram imprévue - tentative %s/3 : %s",
                    attempt,
                    exc,
                )

            if attempt < 3:
                time.sleep(2 * attempt)

        logger.error("Impossible d'envoyer le message Telegram après 3 tentatives.")
        return False
    finally:
        restore_getaddrinfo()


def _format_stats_message(db_path: Path | None = None) -> str:
    from collector import MatchHistoryRepository

    database = Path(_CFG_HISTORY_DB_PATH) if db_path is None else Path(db_path)
    if not database.is_file():
        return "📊 Aucun historique de matchs enregistré."

    try:
        repository = MatchHistoryRepository(database, initialize=False)
        total_matches = repository.get_match_count()
        recent_matches = repository.get_recent_matches(15)
        cycle_stats = repository.get_cycle_statistics()
        prediction_stats = repository.get_prediction_statistics()
        live_signal_stats = repository.get_live_signal_statistics()
    except (OSError, sqlite3.Error):
        logger.exception("Impossible de lire la base de statistiques Telegram")
        return "⚠️ Impossible de lire les statistiques enregistrées."

    lines = [
        "📊 STATISTIQUES FOOTBALL HUMAIN",
        f"Matchs suivis : {total_matches}",
        (
            f"Bilan des 15 derniers matchs terminés : "
            f"{len(recent_matches)} match(s)"
        ),
        (
            "Moyenne récente : "
            f"{cycle_stats['recent_average_goals']:.1f} buts"
            if cycle_stats["recent_average_goals"] is not None
            else "Moyenne récente : indisponible"
        ),
        "Derniers scores terminés :",
    ]
    if not recent_matches:
        lines.append("Aucun match terminé enregistré.")
    else:
        for _, match_number, team1, score1, score2, team2, *_ in recent_matches:
            match_prefix = f"#{match_number} · " if match_number else ""
            lines.append(
                f"• {match_prefix}{team1 or 'Équipe 1'} "
                f"{score1}-{score2} {team2 or 'Équipe 2'}"
            )
    wins = int(prediction_stats["won"] or 0)
    losses = int(prediction_stats["lost"] or 0)
    settled_predictions = wins + losses
    win_rate = prediction_stats["win_rate_pct"]
    lines.extend(
        [
            "",
            "🎯 Tickets envoyés",
            f"Envoyés : {prediction_stats['sent']}",
            (
                f"Gagnés : {wins} · "
                f"Perdus : {losses} · "
                f"Annulés : {prediction_stats['void']} · "
                f"En attente : {prediction_stats['pending']} · "
                f"Envois à confirmer : "
                f"{prediction_stats['delivery_uncertain']}"
            ),
            (
                f"Taux de réussite réel : "
                f"{win_rate:.1f}%"
                if settled_predictions and win_rate is not None
                else "Taux de réussite réel : indisponible (aucun ticket réglé)"
            ),
        ]
    )
    live_win_rate = live_signal_stats["win_rate_pct"]
    live_wins = int(live_signal_stats["won"] or 0)
    live_losses = int(live_signal_stats["lost"] or 0)
    lines.extend(
        [
            "",
            "📡 Signaux LIVE",
            f"Signaux détectés : {live_signal_stats['detected']}",
            f"Tickets envoyés : {live_signal_stats['sent']}",
            (
                "Taux de réussite réel : "
                f"{live_win_rate:.1f}% "
                f"({live_wins}/{live_wins + live_losses})"
                if live_win_rate is not None
                else "Taux de réussite réel : indisponible "
                "(aucun ticket LIVE réglé)"
            ),
        ]
    )
    return "\n".join(lines)


async def _send_telegram_text(
    session: aiohttp.ClientSession,
    token: str,
    chat_id: str,
    text: str,
) -> None:
    async with session.post(
        f"{TELEGRAM_API}/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text},
    ) as response:
        payload = await response.json(content_type=None)
    if response.status >= 400 or not isinstance(payload, Mapping) or not payload.get("ok"):
        raise RuntimeError("Échec de réponse à une commande Telegram")


async def _register_telegram_commands(
    session: aiohttp.ClientSession, token: str
) -> None:
    commands = list(TELEGRAM_COMMANDS)
    if not any(isinstance(c, Mapping) and c.get("command") == "coupons" for c in commands):
        commands.append(
            {"command": "coupons", "description": "Coupons combinés actifs du jour"}
        )
    if not any(isinstance(c, Mapping) and c.get("command") == "live" for c in commands):
        commands.append(
            {"command": "live", "description": "Matchs en direct (scores & pronos LIVE)"}
        )
    async with session.post(
        f"{TELEGRAM_API}/bot{token}/setMyCommands",
        json={"commands": commands},
    ) as response:
        payload = await response.json(content_type=None)
    if response.status >= 400 or not isinstance(payload, Mapping) or not payload.get("ok"):
        raise RuntimeError("Échec d'enregistrement des commandes Telegram")
    logger.info("Commandes Telegram enregistrées dans le menu")


async def _poll_telegram_updates(
    session: aiohttp.ClientSession,
    token: str,
    offset: int | None,
) -> list[Any]:
    params: dict[str, Any] = {
        "timeout": 30,
        "allowed_updates": json.dumps(["message"]),
    }
    if offset is not None:
        params["offset"] = offset

    async with session.get(
        f"{TELEGRAM_API}/bot{token}/getUpdates",
        params=params,
    ) as response:
        payload = await response.json(content_type=None)
    if response.status >= 400 or not isinstance(payload, Mapping) or not payload.get("ok"):
        raise RuntimeError("Échec de récupération des commandes Telegram")

    updates = payload.get("result")
    if not isinstance(updates, list):
        raise ValueError("Réponse getUpdates invalide")
    return updates


def _format_coupon_telegram_html(coupon: Mapping[str, Any]) -> str:
    """Formate un coupon combiné ORYX Sport en HTML Telegram."""
    icone = escape(str(coupon.get("icone") or "🎫"))
    nom = escape(str(coupon.get("nom") or "Coupon combiné"))
    desc = escape(str(coupon.get("desc") or ""))
    cote_tot = float(coupon.get("cote_totale") or coupon.get("cote") or 1.0)
    proba_tot = float(coupon.get("proba_estimee") or coupon.get("proba") or 0.0)
    if 0.0 < proba_tot <= 1.0:
        proba_tot *= 100.0
    proba_tot = min(max(proba_tot, 0.0), 100.0)
    statut_lbl = escape(str(coupon.get("statut_label") or "⏳ EN ATTENTE"))
    lines = [
        f"{icone} <b>{nom}</b>",
        f"<i>{desc}</i>" if desc else "",
        f"📊 Statut : <b>{statut_lbl}</b>",
        "",
    ]
    selections = coupon.get("selections") or ()
    for idx, sel in enumerate(selections, start=1):
        if not isinstance(sel, Mapping):
            continue
        titre = escape(str(sel.get("titre") or "Match"))
        choix = escape(str(sel.get("choix") or ""))
        cote = float(sel.get("cote") or 1.0)
        proba = float(sel.get("proba") or 0.0) * 100.0
        comp = escape(str(sel.get("competition") or sel.get("sport") or ""))
        badge = escape(str(sel.get("statut_badge") or "⏳"))
        comp_txt = f" ({comp})" if comp else ""
        lines.append(f"{idx}. <b>{titre}</b>{comp_txt}")
        lines.append(f"   ➤ {choix} · <b>@{cote:.2f}</b> · {proba:.0f}% · {badge}")
    lines.extend(
        [
            "",
            f"💰 <b>Cote totale : {cote_tot:.2f}</b> · Chance estimée : <b>{proba_tot:.0f}%</b>",
            "⚠️ <i>Analyse statistique ORYX Sport — gérez votre mise avec prudence.</i>",
        ]
    )
    return "\n".join(line for line in lines if line != "" or lines.count("") < 4)


def sync_and_notify_coupons_telegram(
    db_path: Path | str | None = None,
    *,
    force_send_all: bool = False,
) -> int:
    """Construit les coupons du jour et envoie les nouveaux coupons actifs sur Telegram."""
    target_db = Path(_CFG_HISTORY_DB_PATH if db_path is None else db_path)
    if not target_db.is_file():
        return 0
    if not (os.getenv("TELEGRAM_BOT_TOKEN", "").strip() and os.getenv("TELEGRAM_CHAT_ID", "").strip()):
        return 0

    import coupons as _coupons_mod
    from contextlib import closing
    from dashboard_data import get_predictions_history

    history = get_predictions_history(200, db_path=target_db)
    all_coupons = _coupons_mod.construire_avec_suivi(history, db_path=target_db)
    active_coupons = [
        c
        for c in all_coupons
        if isinstance(c, Mapping)
        and c.get("is_active") is True
        and str(c.get("statut") or "PENDING").upper() == "PENDING"
        and len(c.get("selections") or ()) >= (1 if force_send_all else 2)
    ]
    if not active_coupons:
        return 0

    sent_count = 0
    seen_signatures: set[tuple[tuple[str, str], ...]] = set()
    with closing(sqlite3.connect(str(target_db), timeout=15)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_coupons_telegram (
                coupon_key TEXT PRIMARY KEY,
                coupon_name TEXT,
                sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        already_sent = {
            str(r[0])
            for r in conn.execute("SELECT coupon_key FROM sent_coupons_telegram").fetchall()
        }
        for coupon in active_coupons:
            ckey = str(coupon.get("coupon_key") or "").strip()
            if not ckey:
                continue
            if not force_send_all and ckey in already_sent:
                continue
            sig = tuple(
                sorted(
                    (str(s.get("game_id") or s.get("titre") or ""), str(s.get("choix") or ""))
                    for s in (coupon.get("selections") or ())
                    if isinstance(s, Mapping)
                )
            )
            if not force_send_all and sig in seen_signatures:
                continue
            msg = _format_coupon_telegram_html(coupon)
            if send_message(msg):
                seen_signatures.add(sig)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sent_coupons_telegram (coupon_key, coupon_name)
                    VALUES (?, ?)
                    """,
                    (ckey, str(coupon.get("nom") or "")),
                )
                sent_count += 1
    return sent_count


def _fetch_live_matches_snapshot(
    db_path: Path | str | None = None,
    *,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], str]:
    """Retourne uniquement les matchs LIVE sur lesquels un pronostic a été envoyé."""
    from contextlib import closing

    target_db = Path(_CFG_HISTORY_DB_PATH if db_path is None else db_path)
    if not target_db.is_file():
        return [], ""

    with closing(sqlite3.connect(str(target_db), timeout=15)) as conn:
        conn.row_factory = sqlite3.Row
        mh_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(matches_history)").fetchall()
        }
        has_time = "current_time_sec" in mh_cols
        has_line = "current_status_line" in mh_cols
        has_league = "league_name" in mh_cols
        has_sport_id = "sport_id" in mh_cols
        has_sport_name = "sport_name" in mh_cols

        extra_cols = []
        if has_time:
            extra_cols.append("mh.current_time_sec")
        if has_line:
            extra_cols.append("mh.current_status_line")
        if has_league:
            extra_cols.append("mh.league_name")
        if has_sport_id:
            extra_cols.append("mh.sport_id")
        if has_sport_name:
            extra_cols.append("mh.sport_name")
        extra_sql = (", " + ", ".join(extra_cols)) if extra_cols else ""

        rows = conn.execute(
            f"""
            SELECT mh.game_id, mh.team1, mh.team2,
                   mh.current_score1, mh.current_score2{extra_sql}
            FROM matches_history mh
            WHERE UPPER(COALESCE(mh.status, '')) = 'LIVE'
              AND mh.updated_at >= datetime('now', '-3 hours')
              AND EXISTS (
                  SELECT 1
                  FROM sent_predictions sp
                  WHERE sp.game_id = mh.game_id
                    AND sp.delivery_status = 'SENT'
              )
            ORDER BY mh.updated_at DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 30)),),
        ).fetchall()

        items: list[dict[str, Any]] = []
        sig_parts: list[str] = []
        for row in rows:
            item = dict(row)
            gid = str(item.get("game_id") or "")
            if not gid:
                continue
            sp_rows = conn.execute(
                """
                SELECT market_label, odds, prediction_status
                FROM sent_predictions
                WHERE game_id = ? AND delivery_status = 'SENT'
                ORDER BY id DESC
                """,
                (gid,),
            ).fetchall()
            if not sp_rows:
                continue
            item["tickets"] = [
                {
                    "label": r["market_label"],
                    "odds": r["odds"],
                    "status": r["prediction_status"],
                }
                for r in sp_rows
            ]
            item["ticket_label"] = sp_rows[0]["market_label"]
            item["ticket_odds"] = sp_rows[0]["odds"]
            item["ticket_status"] = sp_rows[0]["prediction_status"]
            items.append(item)
            sig_parts.append(
                f"{gid}:{item.get('current_score1')}-{item.get('current_score2')}"
            )
    return items, "|".join(sorted(sig_parts))


def _format_live_matches_telegram_html(items: Sequence[Mapping[str, Any]]) -> str:
    """Formate les matchs LIVE pronostiqués par sport pour Telegram (HTML)."""
    if not items:
        return "🔴 Aucun de vos pronostics envoyés n'est en match LIVE actuellement."

    sport_groups: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        sport_slug = _detect_match_sport(item)
        sport_groups.setdefault(sport_slug, []).append(item)

    sport_titles = {
        "football": "⚽ FOOTBALL EN DIRECT",
        "basketball": "🏀 BASKETBALL EN DIRECT",
        "hockey": "🏒 HOCKEY SUR GLACE EN DIRECT",
        "tennis": "🎾 TENNIS EN DIRECT",
    }
    lines = [f"🔴 <b>VOS PRONOSTICS EN DIRECT ({len(items)})</b>", ""]
    for slug in ("football", "basketball", "hockey", "tennis"):
        group = sport_groups.get(slug)
        if not group:
            continue
        lines.append(f"<b>{sport_titles.get(slug, slug.upper())}</b>")
        for item in group[:8]:
            t1 = escape(str(item.get("team1") or "Équipe 1"))
            t2 = escape(str(item.get("team2") or "Équipe 2"))
            s1 = item.get("current_score1")
            s2 = item.get("current_score2")
            score_txt = f"<b>{s1} - {s2}</b>" if (s1 is not None and s2 is not None) else "<b>vs</b>"
            time_sec = item.get("current_time_sec")
            status_line = str(item.get("current_status_line") or "").strip()
            chrono = ""
            if isinstance(time_sec, (int, float)) and not isinstance(time_sec, bool) and time_sec > 0:
                chrono = f" · ⏱ {int(time_sec // 60)}'"
            elif status_line:
                chrono = f" · {escape(status_line)}"
            league = str(item.get("league_name") or "").strip()
            league_txt = f" <i>({escape(league)})</i>" if league else ""
            lines.append(f"• {t1} {score_txt} {t2}{chrono}{league_txt}")
            tickets = item.get("tickets") or []
            if not tickets and item.get("ticket_label"):
                tickets = [
                    {
                        "label": item["ticket_label"],
                        "odds": item.get("ticket_odds"),
                        "status": item.get("ticket_status"),
                    }
                ]
            for tk in tickets[:3]:
                t_lbl = escape(str(tk.get("label") or ""))
                t_odds = float(tk.get("odds") or 1.0)
                t_st = str(tk.get("status") or "PENDING").upper()
                st_icon = "✅" if t_st == "WON" else ("❌" if t_st == "LOST" else "⏳")
                lines.append(f"   {st_icon} Ticket : <b>{t_lbl}</b> @{t_odds:.2f}")
        lines.append("")
    return "\n".join(lines).strip()


async def _run_live_matches_telegram_notifier(history_repository: Any) -> None:
    """Publie un bulletin LIVE sur Telegram uniquement quand les matchs/scores évoluent."""
    db_path = getattr(history_repository, "db_path", None)
    try:
        interval_sec = max(
            60, int(os.getenv("LIVE_TELEGRAM_INTERVAL_SEC", "300").strip() or "300")
        )
    except ValueError:
        interval_sec = 300

    last_sig = ""
    await asyncio.sleep(40)
    while True:
        try:
            items, sig = await asyncio.to_thread(_fetch_live_matches_snapshot, db_path, limit=18)
            if items and sig and sig != last_sig:
                msg = _format_live_matches_telegram_html(items)
                if await asyncio.to_thread(send_message, msg):
                    last_sig = sig
                    logger.info("Bulletin LIVE (%d match(s)) envoyé sur Telegram", len(items))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Échec ponctuel de l'envoi du bulletin LIVE Telegram")
        await asyncio.sleep(interval_sec)


async def _run_coupons_telegram_notifier(history_repository: Any) -> None:
    """Vérifie périodiquement s'il y a de nouveaux coupons actifs à publier sur Telegram."""
    db_path = getattr(history_repository, "db_path", None)
    await asyncio.sleep(25)
    while True:
        try:
            sent = await asyncio.to_thread(sync_and_notify_coupons_telegram, db_path)
            if sent > 0:
                logger.info("%d nouveau(x) coupon(s) combiné(s) envoyé(s) sur Telegram", sent)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Échec ponctuel de l'envoi automatique des coupons Telegram")
        await asyncio.sleep(180)


async def _handle_telegram_update(
    update: Mapping[str, Any],
    processor: "GameEventProcessor",
    authorized_chat_id: str,
    token: str,
    session: aiohttp.ClientSession,
) -> None:
    message = update.get("message")
    if not isinstance(message, Mapping):
        return
    chat = message.get("chat")
    if not isinstance(chat, Mapping):
        return
    incoming_chat_id = str(chat.get("id"))

    text = message.get("text")
    if not isinstance(text, str) or not text.startswith("/"):
        return
    command = text.split(maxsplit=1)[0].split("@", maxsplit=1)[0].lower()

    if incoming_chat_id != authorized_chat_id:
        logger.warning("Commande Telegram ignorée pour un chat non autorisé")
        return

    if command in ("/start", "/help"):
        reply = (
            "⚽ Bonjour ! Le bot Terminat-AI pour le football réel est connecté et actif !\n\n"
            "✅ Votre compte Telegram est parfaitement synchronisé.\n"
            "📡 Surveillance des matchs humains de Ligue 1 et Premier League en cours...\n"
            "🎯 Vous recevrez automatiquement les alertes de paris dès qu'une opportunité est détectée.\n\n"
            "Commandes disponibles :\n"
            "/status - État du bot et matchs analysés\n"
            "/live - Matchs en direct (scores & tickets)\n"
            "/stats - Statistiques de réussite et historique\n"
            "/coupons - Coupons combinés actifs du jour\n"
            "/ai - État du cerveau IA Terminat-AI\n"
            "/pause - Mettre en pause les alertes\n"
            "/resume - Réactiver les alertes"
        )
    elif command == "/pause":
        processor.is_paused = True
        reply = "⏸️ Alertes mises en pause. Envoyez /resume pour reprendre."
    elif command == "/resume":
        processor.is_paused = False
        reply = "▶️ Alertes réactivées ! Surveillance du football réel en cours."
    elif command == "/status":
        bot_status = "⏸️ En pause" if processor.is_paused else "🟢 Actif"
        reply = (
            f"🤖 Bot : {bot_status}\n"
            f"Matchs traités durant la session : {processor.processed_match_count}\n"
            f"Seuil SIGNAL_DROP_PCT : {SIGNAL_DROP_PCT:g}%\n"
            f"Fenêtre SIGNAL_WINDOW_SEC : {SIGNAL_WINDOW_SEC:g} s"
        )
    elif command == "/live":
        def _build_live_reply() -> str:
            items, _ = _fetch_live_matches_snapshot(limit=20)
            return _format_live_matches_telegram_html(items)

        reply_html = await asyncio.to_thread(_build_live_reply)
        await asyncio.to_thread(send_message, reply_html)
        return
    elif command == "/stats":
        reply = await asyncio.to_thread(_format_stats_message)
    elif command == "/coupons":
        def _build_coupons_reply() -> str:
            import coupons as _coupons_mod
            from dashboard_data import get_predictions_history

            history = get_predictions_history(200)
            all_c = _coupons_mod.construire_avec_suivi(history)
            actifs = [
                c
                for c in all_c
                if isinstance(c, Mapping) and c.get("is_active") is True and c.get("selections")
            ]
            if not actifs:
                return "🎫 Aucun coupon combiné actif disponible pour le moment. De nouveaux coupons se forment automatiquement dès que des sélections pré-match sont validées."
            return "\n\n━━━━━━━━━━━━━━\n\n".join(
                _format_coupon_telegram_html(c) for c in actifs[:3]
            )

        reply_html = await asyncio.to_thread(_build_coupons_reply)
        await asyncio.to_thread(send_message, reply_html)
        return
    elif command == "/ai":
        if processor.ai_brain is None:
            reply = "🧠 TerminatAI n'est pas initialisé."
        else:
            reply = await asyncio.to_thread(processor.ai_brain.format_status)
    else:
        return

    await _send_telegram_text(session, token, authorized_chat_id, reply)


async def _run_command_listener(processor: "GameEventProcessor") -> None:
    _load_env_file()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN et TELEGRAM_CHAT_ID doivent être définis")

    offset: int | None = None
    timeout = aiohttp.ClientTimeout(total=35)
    connector = aiohttp.TCPConnector(family=socket.AF_INET)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        commands_registered = False
        while True:
            if not commands_registered:
                try:
                    await _register_telegram_commands(session, token)
                    commands_registered = True
                    try:
                        await _send_telegram_text(
                            session,
                            token,
                            chat_id,
                            "🚀 Terminat-AI connecté avec succès !\n\n"
                            "⚽ Surveillance du football réel en cours.\n"
                            "📊 Les notifications de paris arriveront ici dès qu'une opportunité sera validée.\n\n"
                            "Tapez /status ou /start pour tester à tout moment.",
                        )
                        logger.info("Notification de démarrage envoyée sur Telegram à %s", chat_id)
                    except Exception as notify_err:
                        logger.warning("Notification Telegram de démarrage non envoyée : %s", notify_err)
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    RuntimeError,
                    ValueError,
                ) as exc:
                    logger.warning(
                        "Enregistrement des commandes Telegram indisponible (%s)",
                        type(exc).__name__,
                    )
                    await asyncio.sleep(2)
                    continue

            try:
                updates = await _poll_telegram_updates(session, token, offset)
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                RuntimeError,
                ValueError,
            ) as exc:
                logger.warning(
                    "Pause écoute Telegram suite à erreur temporaire : %s",
                    exc,
                )
                await asyncio.sleep(5)
                continue
            except Exception as exc:  # pragma: no cover - garde-fou défensif
                logger.warning(
                    "Pause écoute Telegram suite à erreur inattendue : %s",
                    exc,
                )
                await asyncio.sleep(5)
                continue

            for update in updates:
                if not isinstance(update, Mapping):
                    continue
                update_id = _as_int(update.get("update_id"))
                if update_id is not None:
                    offset = max(offset or 0, update_id + 1)
                try:
                    await _handle_telegram_update(
                        update, processor, chat_id, token, session
                    )
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    RuntimeError,
                    ValueError,
                ) as exc:
                    logger.error(
                        "Échec de traitement d'une commande Telegram (%s)",
                        type(exc).__name__,
                    )


def _format_match_competition(match: Mapping[str, Any]) -> str | None:
    """Formate le nom du pays et du championnat/ligue pour les alertes Telegram."""
    direct = match.get("league_name")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    country = ""
    raw_country = match.get("country")
    if isinstance(raw_country, Mapping):
        for key in ("name", "nameFr", "nameEn", "nameEng", "title"):
            val = raw_country.get(key)
            if isinstance(val, str) and val.strip():
                country = val.strip()
                break
    elif isinstance(raw_country, str) and raw_country.strip():
        country = raw_country.strip()
    if not country:
        for key in ("countryName", "regionName"):
            val = match.get(key)
            if isinstance(val, str) and val.strip():
                country = val.strip()
                break

    league = ""
    liga = match.get("liga")
    if isinstance(liga, Mapping):
        for key in ("name", "fullName", "nameFr", "nameEng", "fullNameEng"):
            val = liga.get(key)
            if isinstance(val, str) and val.strip():
                league = val.strip()
                break
    for key in ("competition", "competition_name", "champ", "league"):
        if league:
            break
        val = match.get(key)
        if isinstance(val, str) and val.strip():
            league = val.strip()
    if not league:
        ext = match.get("external_context")
        if isinstance(ext, Mapping) and isinstance(ext.get("league_name"), str):
            league = ext["league_name"].strip()

    if not league:
        return country or None
    if country and country.casefold() not in league.casefold():
        return f"{country} · {league}"
    return league


def format_prediction_message(
    match: Mapping[str, Any],
    analysis: GameAnalysis,
    cycle_stats: CycleStatistics | None = None,
    ai_review: Mapping[str, Any] | None = None,
    signal: SignalReport | None = None,
    ai_analysis: str | None = None,
) -> str:
    if cycle_stats is None:
        cycle_stats = CycleStatistics(current_hour=datetime.now().hour)

    score1 = match.get("score1")
    score2 = match.get("score2")
    if not isinstance(score1, (int, float)):
        score1 = 0
    if not isinstance(score2, (int, float)):
        score2 = 0
    status = str(match.get("status", "")).upper()
    is_prematch = status == "PRE-MATCH"
    team1_name = str(match.get("team1") or "Équipe 1")
    team2_name = str(match.get("team2") or "Équipe 2")
    game_id = escape(str(match.get("game_id", match.get("id", ""))))
    match_number = match.get("match_number")
    if match_number is None:
        match_number = match.get("dopInfo")
    match_identity = (
        f"#{escape(str(match_number))} · ID {game_id}"
        if match_number is not None and str(match_number).strip()
        else f"ID {game_id}"
    )

    def _sorted_exact_scores() -> list[ExactScorePrediction]:
        exact_scores = tuple(analysis.exact_scores)
        if not exact_scores:
            return []
        return sorted(
            exact_scores,
            key=lambda prediction: prediction.probability_pct,
            reverse=True,
        )[:3]

    def _market_history_summary(market: Mapping[str, Any]) -> str | None:
        bets = market.get("historical_market_bets")
        wins = market.get("historical_market_wins")
        rate = market.get("historical_win_rate_pct")
        if (
            not isinstance(bets, int)
            or isinstance(bets, bool)
            or bets <= 0
            or not isinstance(wins, int)
            or isinstance(wins, bool)
            or wins < 0
            or wins > bets
        ):
            return None
        if not isinstance(rate, (int, float)) or not math.isfinite(float(rate)):
            rate = wins / bets * 100
        return f"{float(rate):.1f}% ({wins}/{bets})"

    def _format_kickoff_countdown(match: Mapping[str, Any]) -> str:
        """Calcule et formate le compte à rebours jusqu'au coup d'envoi.

        Lit startTs (ISO string ou Unix timestamp), calcule le temps restant
        en UTC et retourne une ligne HTML prête à l'emploi.
        """
        raw_ts = (
            match.get("startTs")
            or match.get("start_time")
            or match.get("kickoff")
            or match.get("commence_time")
        )
        kickoff_dt: datetime | None = None
        if raw_ts is not None:
            try:
                if isinstance(raw_ts, str):
                    # ISO 8601 (ESPN renvoie "2026-11-29T00:00Z")
                    kickoff_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                    if kickoff_dt.tzinfo is None:
                        kickoff_dt = kickoff_dt.replace(tzinfo=timezone.utc)
                elif isinstance(raw_ts, (int, float)):
                    ts = float(raw_ts)
                    # Millisecondes si > 1e10
                    if ts > 1e10:
                        ts = ts / 1000.0
                    if ts > 0:
                        kickoff_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                kickoff_dt = None

        if kickoff_dt is None:
            return "📅 Horaire à confirmer"

        now_utc = datetime.now(timezone.utc)
        remaining = (kickoff_dt - now_utc).total_seconds()
        date_label = kickoff_dt.astimezone(timezone.utc).strftime(
            "%d/%m/%Y · %H:%M UTC"
        )
        if remaining <= 0:
            return f"📅 {date_label}\n⏰ Coup d'envoi imminent"

        total_min = int(remaining // 60)
        sec = int(remaining % 60)
        if total_min >= 60:
            h = total_min // 60
            m = total_min % 60
            return f"📅 {date_label}\n⏳ Coup d'envoi dans <b>{h}h {m:02d}min</b>"
        if total_min > 0:
            return f"📅 {date_label}\n⏳ Coup d'envoi dans <b>{total_min} min {sec:02d} s</b>"
        return f"📅 {date_label}\n⏳ Coup d'envoi dans <b>{sec} s</b>"

    sport_slug = _detect_match_sport(match)
    if sport_slug == "tennis":
        sport_icon = "🎾"
        sport_display = "TENNIS"
    elif sport_slug == "basketball":
        sport_icon = "🏀"
        sport_display = "BASKETBALL"
    else:
        sport_icon = "⚽"
        sport_display = "FOOTBALL"
    competition = _format_match_competition(match)
    lines: list[str] = [
        "◆ <b>ORYX · PREMIUM</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"{sport_icon} <b>MATCH INTELLIGENCE · {sport_display}</b>",
        "",
    ]
    if (
        signal is not None
        and signal.STRONG_SIGNAL
        and not (
            isinstance(ai_review, Mapping)
            and ai_review.get("odds_free_mode") is True
        )
    ):
        largest_drop = max(item.drop_pct for item in signal.signals)
        lines.append(f"🚨 SIGNAL FORT (Chute de cote -{largest_drop:.1f}%)")
    if is_prematch:
        lines.append(f"{sport_icon} PRE-MATCH")
    else:
        lines.append(f"🔴 LIVE · Score : {int(score1)} - {int(score2)}")
    if competition:
        lines.append(f"🏆 <b>{escape(competition)}</b>")
    lines.append(f"🏟 <b>{escape(team1_name.upper())} vs {escape(team2_name.upper())}</b>")
    odds_source = (
        ai_review.get("odds_source")
        if isinstance(ai_review, Mapping)
        else None
    )
    if isinstance(odds_source, str) and odds_source.strip():
        lines.append(f"📡 Cotes : <b>{escape(odds_source.strip())}</b>")
    approved_decision = (
        ai_review.get("decision")
        if isinstance(ai_review, Mapping) and ai_review.get("approved") is True
        else None
    )
    if not isinstance(approved_decision, Mapping):
        lines.append(match_identity)
    if is_prematch:
        kickoff_line = _format_kickoff_countdown(match)
        if kickoff_line:
            lines.append(kickoff_line)
    lines.append("")
    ou_prediction = (
        ai_review.get("football_ou_prediction")
        if isinstance(ai_review, Mapping)
        else None
    )
    if (
        isinstance(ou_prediction, Mapping)
        and ou_prediction.get("status") == "ok"
        and not isinstance(approved_decision, Mapping)
    ):
        over_probability = ou_prediction.get("over_25_probability")
        under_probability = ou_prediction.get("under_25_probability")
        if (
            isinstance(over_probability, (int, float))
            and math.isfinite(float(over_probability))
            and isinstance(under_probability, (int, float))
            and math.isfinite(float(under_probability))
        ):
            lines.append("<b>🧪 MODÈLE FOOTBALL · OVER/UNDER 2.5</b>")
            lines.append(
                f"Plus de 2,5 : {float(over_probability) * 100:.1f}%"
                f" · Moins de 2,5 : {float(under_probability) * 100:.1f}%"
            )
            lines.append("Estimation indicative, indépendante des filtres de ticket.")
            lines.append("")

    if isinstance(ai_review, Mapping) and ai_review.get("odds_free_mode") is True:
        lines.append("📊 ANALYSE STATISTIQUE INDICATIVE")
        if isinstance(ai_analysis, str) and ai_analysis.strip():
            lines.append(escape(ai_analysis.strip()))
        try:
            from context_enricher import format_telegram_context_lines

            context_lines = format_telegram_context_lines(match, ai_review)
            if context_lines:
                lines.extend(context_lines)
        except ImportError:
            pass
        suggestions = ai_review.get("indicative_markets")
        if isinstance(suggestions, (list, tuple)) and suggestions:
            lines.append("<b>Résultats estimés depuis la forme et l'historique :</b>")
            for suggestion in suggestions:
                if not isinstance(suggestion, Mapping):
                    continue
                label = str(suggestion.get("label") or "").strip()
                confidence = suggestion.get("confidence_pct")
                if not label:
                    continue
                entry = f"• {escape(label)}"
                if isinstance(confidence, (int, float)) and math.isfinite(
                    float(confidence)
                ):
                    entry += f" — taux estimé {float(confidence):.1f}%"
                sample_count = suggestion.get("historical_matches")
                if isinstance(sample_count, int) and not isinstance(
                    sample_count, bool
                ):
                    entry += f" · échantillon récent/H2H : {sample_count}"
                lines.append(entry)
        else:
            lines.append("Historique insuffisant : aucune estimation fiable disponible.")
        lines.append("Les cotes sont ignorées. Aucune mise ni aucun ticket n'est généré.")
        return "\n".join(lines)

    decision = ai_review.get("decision") if isinstance(ai_review, Mapping) else None
    if isinstance(ai_review, Mapping) and (
        ai_review.get("approved") is not True or not isinstance(decision, Mapping)
    ):
        lines.append("🧠 <b>ANALYSE OLLAMA</b>")
        lines.append("Aucun ticket envoyé : Ollama n'a pas retenu un marché fiable.")
        lines.append("")
        try:
            from context_enricher import format_telegram_context_lines

            context_lines = format_telegram_context_lines(match, ai_review)
            if context_lines:
                lines.extend(context_lines)
        except ImportError:
            pass
        return "\n".join(lines)

    if isinstance(decision, Mapping) and isinstance(ai_review, Mapping):
        label = str(decision.get("label") or decision.get("market_key") or "Marché")
        odds = decision.get("odds")
        confidence = decision.get("confidence_pct")
        history_summary = _market_history_summary(decision)
        selection_source = str(
            ai_review.get("selection_source") or "Ollama"
        ).strip()
        ai_diagnostics = ai_review.get("ai_diagnostics")
        if not isinstance(ai_diagnostics, (list, tuple)):
            ai_diagnostics = []
        ollama_reason = next(
            (
                str(item.get("reason") or "").strip()
                for item in ai_diagnostics
                if isinstance(item, Mapping)
                and str(item.get("provider") or "").casefold()
                == selection_source.casefold()
                and item.get("status") == "sélection"
            ),
            "",
        )
        lines.append(f"🎯 <b>PRONOSTIC · {escape(selection_source.upper())}</b>")
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append(f"<b>{escape(label)}</b>")
        if isinstance(odds, (int, float)) and math.isfinite(float(odds)):
            lines.append(f"💹 Cote : <b>@{float(odds):g}</b>")
        if isinstance(confidence, (int, float)) and math.isfinite(float(confidence)):
            lines.append(f"📊 Estimation : <b>{float(confidence):.1f}%</b>")
        if history_summary:
            lines.append(f"📈 Historique : <b>{history_summary}</b>")
        if ollama_reason:
            lines.append(f"📝 {escape(ollama_reason[:280])}")
        else:
            pro_note = str(
                ai_review.get("reason")
                or decision.get("pro_summary")
                or ""
            ).strip()
            if pro_note:
                lines.append(f"📝 {escape(pro_note[:280])}")
        return "\n".join(lines)

    _match_sport_id: int | None = None
    raw_sport_id = match.get("_sport_id") or match.get("sport_id")
    try:
        _match_sport_id = int(raw_sport_id) if raw_sport_id is not None else None
    except (TypeError, ValueError):
        _match_sport_id = None

    indicative_markets = []
    if ai_review is not None:
        indicative_markets = [
            market
            for market in (ai_review.get("indicative_markets") or [])
            if isinstance(market, Mapping)
            and not (
                market.get("group_id") == 17
                and market.get("model_ou") is not True
                and not is_settleable_total_line(market.get("threshold"), _match_sport_id)
            )
        ]

    if ai_review is not None:
        lines.append("🧠 DÉCISION IA")
        decision = ai_review.get("decision")
        if isinstance(decision, Mapping):
            threshold = decision.get("threshold")
            if (
                decision.get("group_id") == 17
                and decision.get("model_ou") is not True
                and not is_settleable_total_line(threshold, _match_sport_id)
            ):
                lines.append("❌ Aucun pari fiable validé")
            else:
                label = str(decision.get("label", ""))
                odds = decision.get("odds")
                confidence = decision.get("confidence_pct")
                lines.append(f"<b>👉 {escape(label)}</b>")
                if isinstance(odds, (int, float)) and math.isfinite(float(odds)):
                    lines.append(f"✅ Cote : @{float(odds):g}")
                estimated_odds = decision.get("ai_estimated_odds")
                if isinstance(estimated_odds, (int, float)) and math.isfinite(
                    float(estimated_odds)
                ):
                    lines.append(
                        "Cote théorique IA (sans marge bookmaker, non garantie) : "
                        f"@{float(estimated_odds):g}"
                    )
                if isinstance(confidence, (int, float)) and math.isfinite(float(confidence)):
                    lines.append(
                        "Estimation hybride (cotes + historique) : "
                        f"{float(confidence):.1f}%"
                    )
                history_summary = _market_history_summary(decision)
                if history_summary:
                    lines.append(f"Réussite historique de ce marché : {history_summary}")
        else:
            lines.append("❌ Aucun pari fiable validé")
            if indicative_markets:
                best_signal = indicative_markets[0]
                label = str(best_signal.get("label") or "")
                odds = best_signal.get("odds")
                confidence = best_signal.get("confidence_pct")
                if label and isinstance(odds, (int, float)) and math.isfinite(float(odds)):
                    summary = (
                        f"Signal le plus probable, non validé : "
                        f"{escape(label)} @{float(odds):g}"
                    )
                    if isinstance(confidence, (int, float)) and math.isfinite(float(confidence)):
                        summary += f" · estimation {float(confidence):.1f}%"
                    lines.append(summary)
        lines.append("")
        diagnostics = ai_review.get("ai_diagnostics")
        if isinstance(diagnostics, (list, tuple)) and diagnostics:
            lines.append("<b>AVIS DES IA</b>")
            for item in diagnostics:
                if not isinstance(item, Mapping):
                    continue
                provider = " ".join(
                    str(item.get("provider") or "IA").split()
                )[:40]
                status = " ".join(str(item.get("status") or "").split())[:36]
                market = " ".join(str(item.get("market") or "").split())[:80]
                reason = " ".join(str(item.get("reason") or "").split())[:170]
                detail = f"• <b>{escape(provider)}</b> — {escape(status)}"
                markets_analyzed = item.get("markets_analyzed")
                if (
                    isinstance(markets_analyzed, int)
                    and not isinstance(markets_analyzed, bool)
                ):
                    detail += f" · {markets_analyzed} marchés analysés"
                if market:
                    detail += f" · {escape(market)}"
                if reason:
                    detail += f"\n  {escape(reason)}"
                web_research = item.get("web_research")
                if isinstance(web_research, str) and web_research.strip():
                    research_excerpt = " ".join(web_research.split())[:900]
                    detail += f"\n  Recherche Web : {escape(research_excerpt)}"
                lines.append(detail)
            lines.append("")

    if ai_review is not None and ai_review.get("approved") is True:
        selection_source = str(
            ai_review.get("selection_source") or "Ollama"
        )
        lines.append(f"📊 Sélection retenue par {escape(selection_source)}")
        lines.append("⚠️ Filtres passés, pari non garanti")
        lines.append("📌 Sélection IA (risque présent)")
        lines.append("")
        try:
            from context_enricher import format_telegram_context_lines
            ctx_lines = format_telegram_context_lines(match, ai_review)
            if ctx_lines:
                lines.extend(ctx_lines)
                lines.append("")
        except ImportError:
            pass

    top_markets = []
    decision_key = None
    if ai_review is not None:
        top_markets = [
            market
            for market in (ai_review.get("top_markets") or [])
            if isinstance(market, Mapping)
            and not (
                market.get("group_id") == 17
                and market.get("model_ou") is not True
                and market.get("threshold") not in SUPPORTED_MATCH_TOTAL_LINES
            )
        ]
        decision = ai_review.get("decision")
        if isinstance(decision, Mapping):
            decision_key = decision.get("market_key")
    if any(
        item.group_id == 1 for item in analysis.market_probabilities
    ):
        lines.append("<b>⚽ COTES 1X2</b>")
        favorite = None
        rendered_items: list[tuple[str, float]] = []
        for item in analysis.market_probabilities:
            if item.group_id != 1:
                continue
            rendered_items.append((str(item.label), float(item.odds)))
            if item.group_id == 1 and item.event_type in {1, 3}:
                if favorite is None or item.odds < favorite.odds:
                    favorite = item
        if favorite is not None:
            lines.append(f"<b>{escape(favorite.label)}</b> ⭐ Favori")
            lines.append(f"@{favorite.odds:g}")
        for label, odds in rendered_items:
            if favorite is not None and label == favorite.label and odds == favorite.odds:
                continue
            lines.append(f"{escape(label)} @ {odds:g}")
        lines.append("")

    if ai_review is not None and ai_review.get("approved") is True:
        validated_alternatives = [
            market
            for market in top_markets
            if decision_key is None or market.get("market_key") != decision_key
        ]
        if validated_alternatives:
            lines.append("<b>✅ AUTRES MARCHÉS VALIDÉS</b>")
            for market in validated_alternatives:
                market_type = escape(str(market.get("market_type") or "Marché"))
                label = escape(str(market.get("label") or ""))
                odds = market.get("odds")
                confidence = market.get("confidence_pct")
                if (
                    not isinstance(odds, (int, float))
                    or not math.isfinite(float(odds))
                    or not label
                ):
                    continue
                entry = f"• <b>{market_type}</b> — {label} @{float(odds):g}"
                if isinstance(confidence, (int, float)) and math.isfinite(
                    float(confidence)
                ):
                    entry += f" · {float(confidence):.1f}% estimés"
                history_summary = _market_history_summary(market)
                if history_summary:
                    entry += f" · historique {history_summary}"
                lines.append(entry)
            lines.append("")
    elif ai_review is not None:
        if indicative_markets:
            reason_labels = {
                "odds": "cote hors filtre",
                "confidence": "confiance sous le seuil",
                "history": "historique insuffisant",
                "score": "score live incohérent",
                "value": "value attendue insuffisante",
                "profitability": "rentabilité non validée",
            }
            lines.append("<b>🧭 OPTIONS INDICATIVES — NON VALIDÉES</b>")
            lines.append(
                "Marchés réels disponibles; estimations non garanties et "
                "aucune option ci-dessous n'est un ticket validé."
            )
            for market in indicative_markets:
                market_type = escape(str(market.get("market_type") or "Marché"))
                label = escape(str(market.get("label") or ""))
                odds = market.get("odds")
                confidence = market.get("confidence_pct")
                if (
                    not isinstance(odds, (int, float))
                    or not math.isfinite(float(odds))
                    or not label
                ):
                    continue
                entry = f"• <b>{market_type}</b> — {label} @{float(odds):g}"
                if isinstance(confidence, (int, float)) and math.isfinite(
                    float(confidence)
                ):
                    entry += f" · estimation {float(confidence):.1f}%"
                lines.append(entry)
                rejection_reasons = market.get("rejection_reasons", ())
                reasons = [
                    reason_labels[reason]
                    for reason in rejection_reasons
                    if isinstance(reason, str) and reason in reason_labels
                ] if isinstance(rejection_reasons, (list, tuple)) else []
                filter_status = market.get("filter2_status")
                if isinstance(filter_status, str) and filter_status.startswith(
                    "REJECTED:"
                ):
                    reasons.append(
                        "second filtre: "
                        + escape(filter_status[9:].strip())
                    )
                if reasons:
                    lines.append("  Non validé : " + ", ".join(reasons))
                else:
                    lines.append("  Non validé par la sélection stricte.")
            lines.append("")

    if (
        analysis.balanced_total is not None
        and analysis.balanced_total.threshold in SUPPORTED_MATCH_TOTAL_LINES
    ):
        total = analysis.balanced_total
        if ai_review is not None:
            lines.append(
                f"<b>📋 COTES 1XBET — TOTAL MATCH {total.threshold:g} "
                "(non sélection IA)</b>"
            )
            lines.append(
                f"Plus de {total.threshold:g} @{total.over_odds:g} · "
                f"Moins de {total.threshold:g} @{total.under_odds:g}"
            )
            lines.append("")
        else:
            selected_side = total.selected_side
            selected_odds = total.selected_odds
            selected_probability_pct = total.selected_probability_pct
            cycle_regime = cycle_stats.regime.casefold()
            if "cycle court" in cycle_regime or "under" in cycle_regime:
                selected_side = "Moins de"
                selected_odds = total.under_odds
                over_probability = 100 / total.over_odds
                under_probability = 100 / total.under_odds
                selected_probability_pct = (
                    under_probability
                    / (over_probability + under_probability)
                    * 100
                )
            elif "cycle prolongations" in cycle_regime or "over" in cycle_regime:
                selected_side = "Plus de"
                selected_odds = total.over_odds
                over_probability = 100 / total.over_odds
                under_probability = 100 / total.under_odds
                selected_probability_pct = (
                    over_probability
                    / (over_probability + under_probability)
                    * 100
                )
            lines.append(f"<b>🌐 TOTAL {total.threshold:g}</b>")
            lines.append(f"<b>{selected_side} {total.threshold:g}</b>")
            lines.append(f"@{selected_odds:g} ({selected_probability_pct:.1f}%)")
            lines.append("")

    for team_total in analysis.team_totals:
        team_name = team1_name if team_total.team_number == 1 else team2_name
        emoji = "🏠" if team_total.team_number == 1 else "✈️"
        if ai_review is not None:
            lines.append(
                f"<b>📋 {emoji} TOTAL ÉQUIPE {escape(team_name)} "
                f"({team_total.threshold:g}) — NON VALIDÉ</b>"
            )
            lines.append(
                f"Côté à la cote la plus basse : {team_total.selected_side} "
                f"@{team_total.selected_odds:g} (pas un pari IA)"
            )
        else:
            lines.append(
                f"<b>{emoji} TOTAL ÉQUIPE {escape(team_name)} "
                f"({team_total.threshold:g})</b>"
            )
            lines.append(f"<b>{team_total.selected_side}</b>")
        lines.append("")

    if analysis.extra_penalties is not None:
        penalties = analysis.extra_penalties
        lines.append("<b>⏱️ PÉNALITÉS SUPPLÉMENTAIRES</b>")
        lines.append(f"<b>Oui</b> @{penalties.yes_odds:g}")
        lines.append(f"<b>Non</b> @{penalties.no_odds:g}")
        high_odds_market = any(
            quote.group_id == 17
            and quote.threshold is not None
            and quote.threshold >= 8.5
            and (quote.is_center or quote.odds <= 1.72)
            for quote in analysis.regulation_markets
        )
        high_odds_cycle = (
            cycle_stats.recent_sudden_death_pct >= 25.0
            or cycle_stats.hour_sudden_death_pct >= 25.0
        )
        high_odds_opportunity = (
            is_prematch
            and penalties.yes_odds <= 4.5
            and high_odds_market
            and high_odds_cycle
        )
        live_sudden_death_signal = (
            not is_prematch
            and int(score1) == int(score2)
            and 3 <= int(score1) <= 5
        )
        recommended_outcome = (
            "Oui"
            if penalties.yes_odds <= 3.0
            or live_sudden_death_signal
            or high_odds_opportunity
            else "Non"
        )
        lines.append(f"Recommandé : <b>{recommended_outcome}</b>")
        if high_odds_opportunity:
            lines.append("🔥 OPPORTUNITÉ COTE ÉLEVÉE")
        lines.append("")

    extended_scores = sorted(
        (
            prediction
            for prediction in analysis.exact_scores
            if prediction.score[0] >= 5 and prediction.score[1] >= 5
        ),
        key=lambda prediction: prediction.probability_pct,
        reverse=True,
    )[:3]
    if extended_scores:
        lines.append("<b>🔥 SCORES PROLONGÉS</b>")
        medals = ("🥇", "🥈", "🥉")
        for medal, prediction in zip(medals, extended_scores):
            lines.append(f"{medal} {prediction.score[0]}-{prediction.score[1]}")
        lines.append("")

    if analysis.exact_scores:
        lines.append("<b>🎯 SCORES EXACTS VALIDÉS</b>")
        for index, score in enumerate(_sorted_exact_scores(), start=1):
            a, b = score.score
            prefix = ["1️⃣", "2️⃣", "3️⃣"][index - 1]
            lines.append(f"{prefix} {a}-{b}")
        lines.append("")

    if ai_review is not None and isinstance(ai_review.get("matchup"), Mapping):
        matchup = ai_review["matchup"]
        h2h = matchup.get("h2h", {})
        if isinstance(h2h, Mapping):
            matches_played = h2h.get("matches_played")
            score1_avg = h2h.get("average_score_team1")
            score2_avg = h2h.get("average_score_team2")
            if isinstance(matches_played, (int, float)) and isinstance(score1_avg, (int, float)) and isinstance(score2_avg, (int, float)):
                lines.append("<b>📊 CONFRONTATIONS DIRECTES</b>")
                lines.append(f"{int(matches_played)} matchs · score moyen {float(score1_avg):.1f} - {float(score2_avg):.1f}")
                lines.append("")

    if isinstance(ai_analysis, str) and ai_analysis.strip():
        lines.append("<b>🤖 SYNTHÈSE AZURE OPENAI</b>")
        lines.append(escape(ai_analysis.strip()[:1200]))
        lines.append("")

    lines.append(f"<b>📈 TENDANCE · {max(int(cycle_stats.recent_count), 0)} DERNIERS MATCHS</b>")
    if cycle_stats.recent_average_goals is not None:
        lines.append(f"Moyenne : {cycle_stats.recent_average_goals:.1f} buts")
    else:
        lines.append("Moyenne : indisponible")
    return "\n".join(lines)


class GameEventProcessor:
    """Parse gameEvents and enforce bounded, distinct-family match tickets."""

    def __init__(
        self,
        sender: Callable[..., Any] | None = None,
        tracker: OddsSignalTracker | None = None,
        history_repository: Any | None = None,
        ai_brain: Any | None = None,
        ollama_reviewer: Any | None = None,
        ollama_booster_reviewer: Any | None = None,
        ai_analysis_generator: Callable[[dict[str, Any]], str] | None = None,
        football_ou_model: Any | None = None,
        match_prediction_engine: Any | None = None,
        sports_prediction_model: Any | None = None,
    ) -> None:
        self._sender = send_message if sender is None else sender
        self._tracker = OddsSignalTracker() if tracker is None else tracker
        self._history_repository = history_repository
        self.ai_brain = ai_brain
        self._ollama_reviewer = ollama_reviewer
        self._ollama_booster_reviewer = ollama_booster_reviewer
        self._football_ou_model = football_ou_model
        self._match_prediction_engine = match_prediction_engine
        self._sports_prediction_model = sports_prediction_model
        self._ai_analysis_generator = ai_analysis_generator
        self._delivery_state: dict[str, MatchDeliveryState] = {}
        self._last_ai_analysis_at: dict[str, float] = {}
        self._provider_backoff_until: dict[str, float] = {}
        self._ai_vetoes: dict[str, tuple[float, str]] = {}
        self._last_rejection_summaries: dict[
            tuple[str, str], tuple[tuple[str, int], ...]
        ] = {}
        self._source_dedupe_lock = threading.Lock()
        self.is_paused = False
        self._processed_match_ids: set[str] = set()
        self._terminat_api: Any | None = None

    def get_terminat_ai_api(self) -> Any:
        """Retourne l'instance de l'API spéciale Terminat-AI v1 liée au bot."""
        if self._terminat_api is None:
            from terminat_ai_api import TerminatAIAPIService

            db_path = (
                getattr(self._history_repository, "db_path", None)
                or _CFG_HISTORY_DB_PATH
            )
            self._terminat_api = TerminatAIAPIService(
                db_path=db_path,
                brain=self.ai_brain,
            )
        return self._terminat_api

    def query_terminat_ai_api(
        self,
        question: str,
        *,
        use_web: bool = True,
        mode: str = "auto",
    ) -> dict[str, Any]:
        """Appelle directement l'API spéciale Terminat-AI depuis le bot."""
        return self.get_terminat_ai_api().chat(
            question,
            web_search=use_web,
            mode=mode,
        )

    def _predict_football_ou(
        self,
        match: Mapping[str, Any],
        analysis: GameAnalysis,
        phase: str,
    ) -> dict[str, Any] | None:
        model = self._football_ou_model
        if model is None or phase != "PRE-MATCH":
            return None

        sport_id = match.get("_sport_id", match.get("sport_id"))
        try:
            normalized_sport_id = int(sport_id) if sport_id is not None else None
        except (TypeError, ValueError):
            normalized_sport_id = None
        if normalized_sport_id not in (None, 1):
            return None
        if normalized_sport_id is None and _detect_match_sport(match) != "football":
            return None

        over_quotes = [
            quote
            for quote in analysis.regulation_markets
            if quote.group_id == 17
            and quote.event_type == 9
            and quote.threshold is not None
            and math.isclose(quote.threshold, 2.5, abs_tol=1e-6)
            and quote.sport_id in (None, 1)
        ]
        under_quotes = [
            quote
            for quote in analysis.regulation_markets
            if quote.group_id == 17
            and quote.event_type == 10
            and quote.threshold is not None
            and math.isclose(quote.threshold, 2.5, abs_tol=1e-6)
            and quote.sport_id in (None, 1)
        ]
        over_quotes.sort(key=lambda quote: not quote.is_center)
        under_quotes.sort(key=lambda quote: not quote.is_center)
        quote_pair = next(
            (
                (over, under)
                for over in over_quotes
                for under in under_quotes
                if over.threshold is not None
                and under.threshold is not None
                and math.isclose(over.threshold, under.threshold, abs_tol=1e-6)
            ),
            None,
        )
        start_ts = _match_start_timestamp(match)
        if quote_pair is None or start_ts is None:
            return None

        over, under = quote_pair
        try:
            prediction = model.predict(
                game_id=match.get("game_id", match.get("id")),
                start_ts=start_ts,
                home_team=str(match.get("team1") or ""),
                away_team=str(match.get("team2") or ""),
                over_odds=over.odds,
                under_odds=under.odds,
            )
        except (OSError, RuntimeError, sqlite3.Error, ValueError):
            logger.exception(
                "Échec de la prédiction du modèle O/U 2.5 pour le match %s",
                match.get("game_id", match.get("id")),
            )
            return None
        return dict(prediction)

    @staticmethod
    def _mark_model_ou_markets(analysis: GameAnalysis) -> GameAnalysis:
        return replace(
            analysis,
            regulation_markets=tuple(
                replace(quote, is_model_ou=True)
                if quote.group_id == 17
                and quote.threshold is not None
                and math.isclose(quote.threshold, 2.5, abs_tol=1e-6)
                and quote.event_type in (9, 10)
                else quote
                for quote in analysis.regulation_markets
            ),
        )

    @staticmethod
    def _mark_quantitative_markets(
        analysis: GameAnalysis,
        prediction: Mapping[str, Any],
    ) -> GameAnalysis:
        over_under = prediction.get("over_under")
        if prediction.get("status") != "ok" or not isinstance(over_under, Mapping):
            return analysis
        available = {
            key
            for key, value in over_under.items()
            if isinstance(key, str)
            and isinstance(value, Mapping)
            and isinstance(value.get("prob"), (int, float))
            and not isinstance(value.get("prob"), bool)
        }
        return replace(
            analysis,
            regulation_markets=tuple(
                replace(quote, is_model_ou=True)
                if quote.group_id == 17
                and quote.threshold is not None
                and (
                    f"over_{str(quote.threshold).replace('.', '_')}"
                    if quote.event_type == 9
                    else f"under_{str(quote.threshold).replace('.', '_')}"
                    if quote.event_type == 10
                    else None
                )
                in available
                else quote
                for quote in analysis.regulation_markets
            ),
        )

    @staticmethod
    def _fallback_to_local_approval(
        review: dict[str, Any],
        candidates: Any,
        reason: str,
        all_reviewers_unavailable: bool = False,
    ) -> None:
        review["approved"] = False
        review["decision"] = None
        review["reason"] = f"{reason}; aucune sélection Ollama disponible"
        review["selection_source"] = "Ollama indisponible"
        review["motif_abstention"] = (
            "ia_indisponible"
            if all_reviewers_unavailable
            else GameEventProcessor._classify_abstention(review)
        )

    @staticmethod
    def _classify_abstention(review: Mapping[str, Any]) -> str:
        raw_evaluated = review.get("evaluated_markets", [])
        evaluated = (
            [item for item in raw_evaluated if isinstance(item, Mapping)]
            if isinstance(raw_evaluated, (list, tuple))
            else []
        )
        reason_text = str(review.get("reason") or "").casefold()
        if any(
            phrase in reason_text
            for phrase in (
                "données insuffisantes",
                "donnees insuffisantes",
                "historique insuffisant",
                "absence de données",
                "aucune donnée",
                "aucune preuve",
                "insufficient data",
                "not enough data",
            )
        ):
            return "donnees_insuffisantes"
        if any(
            phrase in reason_text
            for phrase in ("non rentable", "rentabilité insuffisante", "not profitable")
        ):
            return "marche_non_rentable"

        rejected_reasons = []
        for market in evaluated:
            reasons = market.get("rejection_reasons", ())
            if isinstance(reasons, (list, tuple)):
                rejected_reasons.append(
                    {reason for reason in reasons if isinstance(reason, str)}
                )
        if rejected_reasons and all(
            reasons and reasons.intersection(
                {"no_historical_evidence", "history", "insufficient_history", "no_data"}
            )
            for reasons in rejected_reasons
        ):
            return "donnees_insuffisantes"
        if rejected_reasons and all(
            reasons and "profitability" in reasons for reasons in rejected_reasons
        ):
            return "marche_non_rentable"
        if not evaluated:
            return "donnees_insuffisantes"
        return "seuils_non_atteints"

    def _external_reviewers(self) -> list[tuple[str, Any]]:
        reviewers: list[tuple[str, Any]] = []
        if self._ollama_reviewer is not None:
            reviewers.append(("Ollama", self._ollama_reviewer))
        return reviewers

    @staticmethod
    def _confirmed_odds_source(match: Mapping[str, Any]) -> str | None:
        source = str(match.get("_source") or "").strip().casefold()
        return "1xBet API" if source == "1xbet" else None

    def _consult_external_reviewers(
        self,
        review: dict[str, Any],
        match: Mapping[str, Any],
        phase: str,
        game_id: str,
        matchup: Any,
        candidates: Any,
        analysis_candidates: Any = None,
    ) -> None:
        reviewers = self._external_reviewers()
        review["ai_diagnostics"] = []
        local_decision = review.get("decision")
        if (
            not reviewers
            and not candidates
            and review.get("approved") is True
            and isinstance(local_decision, Mapping)
        ):
            candidates = (local_decision,)
        local_key = (
            local_decision.get("market_key")
            if isinstance(local_decision, Mapping)
            else None
        )
        local_market = next(
            (
                item
                for item in candidates
                if isinstance(item, Mapping)
                and item.get("market_key") == local_key
            ),
            None,
        )
        review["ai_diagnostics"].append(
            {
                "provider": "Terminat-AI",
                "status": "preuves statistiques",
                "market": (
                    str(local_market.get("label") or local_key)
                    if isinstance(local_market, Mapping)
                    else "analyse quantitative"
                ),
                "reason": (
                    "Données, probabilités et historique fournis à Ollama; "
                    "Terminat-AI ne décide pas le ticket."
                ),
            }
        )

        if not reviewers:
            odds_source = self._confirmed_odds_source(match)
            if (
                odds_source is not None
                and review.get("approved") is True
                and isinstance(local_decision, Mapping)
                and local_decision.get("qualified") is True
            ):
                review["odds_source"] = odds_source
                review["selection_source"] = "Terminat-AI Pro"
                review["motif_abstention"] = None
                pro_reason = str(
                    review.get("reason")
                    or local_decision.get("pro_summary")
                    or "Mode léger sans Ollama : sélection statistique qualifiée Terminat-AI Pro retenue."
                ).strip()
                review["reason"] = pro_reason
                review["ai_diagnostics"].append(
                    {
                        "provider": "Terminat-AI Pro",
                        "status": "sélection",
                        "market": str(local_decision.get("label") or local_key),
                        "reason": pro_reason,
                    }
                )
                return
            review["approved"] = False
            review["decision"] = None
            review["selection_source"] = "Terminat-AI Pro"
            if not str(review.get("reason") or "").strip():
                review["reason"] = "Aucun marché ne satisfait les seuils Terminat-AI Pro."
            review["motif_abstention"] = self._classify_abstention(review)
            review["ai_diagnostics"].append(
                {
                    "provider": "Terminat-AI Pro",
                    "status": "abstention",
                    "market": "aucun",
                    "reason": str(review["reason"]),
                }
            )
            return

        candidates_for_analysis = (
            candidates if analysis_candidates is None else analysis_candidates
        )
        try:
            from ollama_reviewer import audit_1xbet_odds

            odds_audit = audit_1xbet_odds(candidates_for_analysis)
        except (ImportError, RuntimeError, ValueError, TypeError):
            odds_audit = {
                "status": "clear",
                "severe": False,
                "anomalies": [],
                "suspicious_keys": [],
            }
        candidate_payload = []
        for item in candidates_for_analysis:
            if not isinstance(item, Mapping):
                continue
            market_key = item.get("market_key")
            odds = item.get("odds")
            if not isinstance(market_key, str) or not market_key.strip():
                continue
            if (
                not isinstance(odds, (int, float))
                or isinstance(odds, bool)
                or not math.isfinite(float(odds))
                or odds <= 1
            ):
                continue
            candidate = dict(item)
            is_qualified = item.get("qualified") is True
            candidate["ticket_eligible"] = is_qualified
            candidate["terminat_ai_qualified"] = is_qualified
            candidate_payload.append(candidate)
        candidate_by_key = {
            item["market_key"]: item
            for item in candidate_payload
            if isinstance(item.get("market_key"), str)
        }
        evaluated_by_key = {
            item["market_key"]: item
            for item in review.get("evaluated_markets", [])
            if isinstance(item, Mapping)
            and isinstance(item.get("market_key"), str)
        }
        if not candidate_payload:
            self._fallback_to_local_approval(
                review,
                candidates,
                "Aucun marché candidat fourni aux IA externes",
            )
            for provider_name, _ in reviewers:
                review["ai_diagnostics"].append(
                    {
                        "provider": provider_name,
                        "status": "non consultée",
                        "market": "aucun",
                        "reason": "Aucun candidat statistiquement admissible",
                        "markets_analyzed": 0,
                    }
                )
            return

        odds_source = self._confirmed_odds_source(match)
        if odds_source is None:
            self._fallback_to_local_approval(
                review,
                candidates,
                "Source des cotes non confirmée; analyse Ollama ignorée",
            )
            for provider_name, _ in reviewers:
                review["ai_diagnostics"].append(
                    {
                        "provider": provider_name,
                        "status": "non consultée",
                        "market": "aucun",
                        "reason": "Aucun fournisseur de cotes vérifié pour ce match",
                        "markets_analyzed": 0,
                    }
                )
            return
        review["odds_source"] = odds_source

        now = time.monotonic()
        last_analysis_at = self._last_ai_analysis_at.get(game_id)
        if (
            last_analysis_at is not None
            and now - last_analysis_at < AI_MATCH_COOLDOWN_SEC
        ):
            logger.debug(
                "Analyse des réviseurs différée pour %s (intervalle minimal %.0f s)",
                game_id,
                AI_MATCH_COOLDOWN_SEC,
            )
            cached_veto = self._ai_vetoes.get(game_id)
            if cached_veto is not None and cached_veto[0] > now:
                review["approved"] = False
                review["decision"] = None
                review["motif_abstention"] = cached_veto[1]
                review["reason"] = "Veto de l'arbitrage IA conservé pendant le délai de consultation."
                review["selection_source"] = "Arbitrage IA (veto conservé)"
                return
            self._fallback_to_local_approval(
                review,
                candidates,
                "Nouvelle analyse IA différée",
                all_reviewers_unavailable=True,
            )
            for provider_name, _ in reviewers:
                review["ai_diagnostics"].append(
                    {
                        "provider": provider_name,
                        "status": "différée",
                        "market": "aucun",
                        "reason": "Délai minimal entre deux analyses du match",
                    }
                )
            return

        cycle_stats = self._cycle_statistics()
        match_statistics = match.get("match_statistics")
        review_context = {
            "sport": match.get("sport_name") or match.get("sport"),
            "sport_id": match.get("_sport_id", match.get("sport_id")),
            "odds_source": odds_source,
            "competition": match.get("competition")
            or match.get("competition_name"),
            "start_time": match.get("start_time") or match.get("start_ts"),
            "phase": phase,
            "team1": match.get("team1"),
            "team2": match.get("team2"),
            "score1": match.get("score1"),
            "score2": match.get("score2"),
            "matchup": matchup if isinstance(matchup, Mapping) else {},
            "match_statistics": match_statistics,
            "external_context": (
                match.get("external_context")
                if isinstance(match.get("external_context"), Mapping)
                else {}
            ),
            "recent_goal_average": cycle_stats.recent_average_goals,
            "terminat_ai_learning": self._terminat_ai_learning_context(),
            "football_ou_prediction": (
                match.get("football_ou_prediction")
                if isinstance(match.get("football_ou_prediction"), Mapping)
                else None
            ),
            "match_prediction_engine": (
                match.get("match_prediction_engine")
                if isinstance(match.get("match_prediction_engine"), Mapping)
                else None
            ),
            "sports_prediction_model": (
                match.get("sports_prediction_model")
                if isinstance(match.get("sports_prediction_model"), Mapping)
                else None
            ),
            "odds_anomaly_audit": odds_audit,
        }
        reviewer_results: list[tuple[str, str | None, str]] = []
        primary_selection_key: str | None = None
        primary_selection_reason = ""
        for provider_name, reviewer in reviewers:
            provider_backoff_until = self._provider_backoff_until.get(
                provider_name,
                0.0,
            )
            if now < provider_backoff_until:
                review["ai_diagnostics"].append(
                    {
                        "provider": provider_name,
                        "status": "rate_limited",
                        "status_code": 429,
                        "market": "aucun",
                        "reason": f"Reprise {provider_name} différée après une limite HTTP 429",
                    }
                )
                continue
            try:
                if (
                    provider_name == "Ollama-Booster"
                    and hasattr(reviewer, "review_selection")
                ):
                    if primary_selection_key is None:
                        review["ai_diagnostics"].append(
                            {
                                "provider": provider_name,
                                "status": "non_consulté",
                                "market": "aucun",
                                "reason": (
                                    "Premier arbitre sans sélection à vérifier."
                                ),
                            }
                        )
                        continue
                    response = reviewer.review_selection(
                        review_context,
                        candidate_payload,
                        primary_market_key=primary_selection_key,
                        primary_reason=primary_selection_reason,
                    )
                else:
                    response = reviewer.analyze_match(review_context, candidate_payload)
                if response is None:
                    review["ai_diagnostics"].append(
                        {
                            "provider": provider_name,
                            "status": "indisponible",
                            "market": "aucun",
                            "reason": "Aucune réponse exploitable du service",
                        }
                    )
                    continue
                if isinstance(response, Mapping):
                    selected_key = response.get("market_key")
                    selection_reason = response.get("reason")
                    web_research = response.get("web_research")
                else:
                    selected_key = getattr(response, "market_key", None)
                    selection_reason = getattr(response, "reason", None)
                    web_research = getattr(response, "web_research", None)
                if selected_key is not None and not isinstance(selected_key, str):
                    raise ValueError("La clé de marché retournée n'est pas valide")
                if (
                    selected_key is not None
                    and odds_audit.get("severe") is True
                    and selected_key in odds_audit.get("suspicious_keys", [])
                ):
                    rejection_reason = (
                        "Cote bloquée : anomalie critique vérifiable détectée "
                        "par le détective des cotes."
                    )
                    review["ai_diagnostics"].append(
                        {
                            "provider": provider_name,
                            "status": "cote suspecte",
                            "market": str(selected_key),
                            "reason": rejection_reason,
                            "odds_audit": odds_audit,
                            "markets_analyzed": (
                                response.get("markets_analyzed", len(candidate_payload))
                                if isinstance(response, Mapping)
                                else getattr(
                                    response,
                                    "markets_analyzed",
                                    len(candidate_payload),
                                )
                            ),
                        }
                    )
                    reviewer_results.append((provider_name, None, rejection_reason))
                    continue
                if selected_key is not None and (
                    selected_key not in candidate_by_key
                ):
                    rejection_reason = (
                        "Sélection bloquée : marché absent des candidats réels "
                        "ayant une cote 1xBet vérifiable."
                    )
                    review["ai_diagnostics"].append(
                        {
                            "provider": provider_name,
                            "status": "sélection rejetée",
                            "market": str(selected_key),
                            "reason": rejection_reason,
                            "markets_analyzed": (
                                response.get("markets_analyzed", len(candidate_payload))
                                if isinstance(response, Mapping)
                                else getattr(
                                    response,
                                    "markets_analyzed",
                                    len(candidate_payload),
                                )
                            ),
                        }
                    )
                    reviewer_results.append(
                        (provider_name, None, rejection_reason)
                    )
                    continue
                if (
                    selected_key is not None
                    and candidate_by_key[selected_key].get("ticket_eligible")
                    is not True
                ):
                    rejection_reason = (
                        "Sélection refusée : le marché ne satisfait pas les "
                        "filtres statistiques locaux."
                    )
                    review["ai_diagnostics"].append(
                        {
                            "provider": provider_name,
                            "status": "sélection rejetée",
                            "market": str(selected_key),
                            "reason": rejection_reason,
                            "markets_analyzed": len(candidate_payload),
                        }
                    )
                    reviewer_results.append(
                        (provider_name, None, rejection_reason)
                    )
                    continue
                if not isinstance(selection_reason, str) or not selection_reason.strip():
                    raise ValueError("L'IA n'a fourni aucune justification textuelle")
                result_reason = selection_reason.strip()
                reviewer_results.append((provider_name, selected_key, result_reason))
                if provider_name == "Ollama" and selected_key is not None:
                    primary_selection_key = selected_key
                    primary_selection_reason = result_reason
                selected_market = (
                    evaluated_by_key.get(selected_key)
                    if selected_key is not None
                    else None
                )
                diagnostic: dict[str, Any] = {
                    "provider": provider_name,
                    "status": (
                        "sélection" if selected_key is not None else "abstention"
                    ),
                    "market": (
                        str(selected_market.get("label") or selected_key)
                        if isinstance(selected_market, Mapping)
                        else "aucun marché"
                    ),
                    "reason": result_reason,
                    "markets_analyzed": (
                        response.get("markets_analyzed", len(candidate_payload))
                        if isinstance(response, Mapping)
                        else getattr(
                            response,
                            "markets_analyzed",
                            len(candidate_payload),
                        )
                    ),
                }
                if provider_name == "Ollama":
                    if selected_key is not None:
                        diagnostic["market_key"] = selected_key
                        if isinstance(selected_market, Mapping):
                            for field in (
                                "group_id",
                                "event_type",
                                "threshold",
                                "odds",
                            ):
                                if field in selected_market:
                                    diagnostic[field] = selected_market[field]
                    if isinstance(web_research, str) and web_research.strip():
                        diagnostic["web_research"] = web_research.strip()[:6000]
                if provider_name == "Ollama-Booster" and selected_key is not None:
                    diagnostic["market_key"] = selected_key
                    diagnostic["role"] = "second_pass_confirmation"
                review["ai_diagnostics"].append(diagnostic)
            except Exception as exc:
                status_code = getattr(exc, "status_code", None)
                if not isinstance(status_code, int) or isinstance(status_code, bool):
                    status_code = None
                is_rate_limited = status_code == 429
                if is_rate_limited:
                    retry_after = getattr(exc, "retry_after", None)
                    response = getattr(exc, "response", None)
                    headers = getattr(response, "headers", {})
                    if retry_after is None and isinstance(headers, Mapping):
                        retry_after = headers.get("retry-after")
                    if isinstance(retry_after, (int, float)):
                        retry_after_value: float | None = float(retry_after)
                    elif isinstance(retry_after, str):
                        try:
                            retry_after_value = float(retry_after.strip())
                        except (TypeError, ValueError):
                            retry_after_value = None
                    else:
                        retry_after_value = None
                    try:
                        backoff_sec = (
                            retry_after_value if retry_after_value is not None else 60.0
                        )
                    except (TypeError, ValueError):
                        backoff_sec = 60.0
                    if not math.isfinite(backoff_sec) or backoff_sec <= 0:
                        backoff_sec = 60.0
                    backoff_sec = min(backoff_sec, 3600.0)
                    backoff_until = time.monotonic() + backoff_sec
                    self._provider_backoff_until[provider_name] = max(
                        self._provider_backoff_until.get(provider_name, 0.0),
                        backoff_until,
                    )
                    logger.warning(
                        "Limite %s atteinte; nouvelles requêtes suspendues pendant %.0f s",
                        provider_name,
                        backoff_sec,
                    )
                logger.warning(
                    "Échec de l'analyse %s pour %s (%s): %s: %s",
                    provider_name,
                    game_id,
                    phase,
                    f"HTTP {status_code}" if status_code else type(exc).__name__,
                    str(exc)[:300],
                )
                diagnostic: dict[str, Any] = {
                    "provider": provider_name,
                    "status": "rate_limited" if is_rate_limited else "erreur",
                    "market": "aucun",
                    "reason": (
                        f"Limite {provider_name} atteinte (HTTP 429)"
                        if is_rate_limited
                        else (
                            f"Échec de l'analyse {provider_name}: "
                            f"{str(exc).strip()[:300] or type(exc).__name__}"
                        )
                    ),
                }
                if isinstance(status_code, int):
                    diagnostic["status_code"] = status_code
                review["ai_diagnostics"].append(diagnostic)

        if not reviewer_results:
            provider_names = " + ".join(name for name, _ in reviewers)
            self._fallback_to_local_approval(
                review,
                candidates,
                f"IA externe indisponible ({provider_names})",
                all_reviewers_unavailable=True,
            )
            return

        self._last_ai_analysis_at[game_id] = time.monotonic()

        selected_keys = {
            selected_key for _, selected_key, _ in reviewer_results
        }
        provider_names = [name for name, _, _ in reviewer_results]
        if any(selected_key is None for _, selected_key, _ in reviewer_results):
            abstaining = [
                name
                for name, selected_key, _ in reviewer_results
                if selected_key is None
            ]
            rejected_selection = any(
                "marché non admissible" in reason.casefold()
                for _, selected_key, reason in reviewer_results
                if selected_key is None
            )
            explicit_block = any(
                phrase in reason.casefold()
                for _, selected_key, reason in reviewer_results
                if selected_key is None
                for phrase in (
                    "insuffis",
                    "donnée",
                    "donnee",
                    "rentab",
                    "admissib",
                    "suspect",
                    "anomal",
                    "rejet",
                    "invalid",
                )
            )
            local_fallback = None
            if (
                len(reviewers) == 1
                and reviewers[0][0] == "Ollama"
                and len(reviewer_results) == 1
                and not rejected_selection
                and not explicit_block
                and isinstance(candidates, (list, tuple))
            ):
                suspicious_keys = set(odds_audit.get("suspicious_keys", ()))
                local_fallback = next(
                    (
                        candidate
                        for candidate in candidates
                        if isinstance(candidate, Mapping)
                        and candidate.get("qualified") is True
                        and isinstance(candidate.get("market_key"), str)
                        and candidate["market_key"] in evaluated_by_key
                        and candidate["market_key"] in candidate_by_key
                        and candidate_by_key[candidate["market_key"]].get(
                            "ticket_eligible"
                        ) is True
                        and not (
                            odds_audit.get("severe") is True
                            and candidate["market_key"] in suspicious_keys
                        )
                    ),
                    None,
                )

            if local_fallback is not None:
                selected_key = local_fallback["market_key"]
                chosen_market = evaluated_by_key[selected_key]
                review["approved"] = True
                review["decision"] = chosen_market
                review["motif_abstention"] = None
                review["reason"] = (
                    "Sélection locale qualifiée retenue malgré l'abstention "
                    f"d'Ollama : {reviewer_results[0][2]}"
                )
                review["selection_source"] = "Terminat-AI (repli après abstention Ollama)"
                review["top_markets"] = [chosen_market] + [
                    item
                    for item in review.get("top_markets", [])
                    if isinstance(item, Mapping)
                    and item.get("market_key") != selected_key
                ]
                review["ai_diagnostics"].append(
                    {
                        "provider": "Terminat-AI",
                        "status": "sélection locale de secours",
                        "market": str(chosen_market.get("label") or selected_key),
                        "reason": (
                            "Marché qualifié localement, cote 1xBet vérifiée et "
                            "aucune anomalie critique sur ce marché."
                        ),
                    }
                )
                self._ai_vetoes.pop(game_id, None)
                return

            review["approved"] = False
            review["decision"] = None
            review["motif_abstention"] = (
                "seuils_non_atteints"
                if rejected_selection
                else "donnees_insuffisantes"
            )
            review["reason"] = (
                f"Abstention de {', '.join(abstaining)} : "
                + (
                    "la sélection proposée ne passe pas les filtres statistiques."
                    if rejected_selection
                    else "aucun marché n'a obtenu l'accord des IA consultées."
                )
            )
            review["selection_source"] = "Arbitrage IA (abstention)"
            self._ai_vetoes[game_id] = (
                time.monotonic() + AI_MATCH_COOLDOWN_SEC,
                review["motif_abstention"],
            )
        elif len(selected_keys) > 1:
            review["approved"] = False
            review["decision"] = None
            review["motif_abstention"] = "donnees_insuffisantes"
            review["reason"] = (
                "Désaccord entre les IA consultées; aucun pronostic n'est validé."
            )
            review["selection_source"] = "Arbitrage IA (désaccord)"
            self._ai_vetoes[game_id] = (
                time.monotonic() + AI_MATCH_COOLDOWN_SEC,
                "donnees_insuffisantes",
            )
        else:
            selected_key = next(iter(selected_keys))
            chosen_market = evaluated_by_key[selected_key]
            reasons = [
                f"{name}: {reason}"
                for name, _, reason in reviewer_results
            ]
            review["approved"] = True
            review["decision"] = chosen_market
            review["motif_abstention"] = None
            review["reason"] = (
                "Accord sur le marché retenu. " + " | ".join(reasons)
            )
            review["selection_source"] = "Ollama"
            review["top_markets"] = [chosen_market] + [
                item
                for item in review.get("top_markets", [])
                if isinstance(item, Mapping)
                and item.get("market_key") != selected_key
            ]

    @property
    def processed_match_count(self) -> int:
        return len(self._processed_match_ids)

    def _cycle_statistics(self) -> CycleStatistics:
        if self._history_repository is None:
            return CycleStatistics(current_hour=datetime.now().hour)
        return CycleStatistics(**self._history_repository.get_cycle_statistics())

    def _terminat_ai_learning_context(self) -> dict[str, Any]:
        memory = getattr(self.ai_brain, "memory", None)
        if not isinstance(memory, Mapping):
            return {}
        context: dict[str, Any] = {}
        trained_matches = memory.get("trained_matches")
        if isinstance(trained_matches, int) and not isinstance(
            trained_matches, bool
        ):
            context["trained_matches"] = max(0, trained_matches)
        overall = memory.get("overall")
        if isinstance(overall, Mapping):
            context["overall"] = {
                field: overall[field]
                for field in (
                    "average_goals",
                    "average_score_team1",
                    "average_score_team2",
                )
                if isinstance(overall.get(field), (int, float))
                and math.isfinite(float(overall[field]))
            }
        return context

    def _notify_settled_predictions(
        self,
        match: Mapping[str, Any],
        predictions: list[Mapping[str, Any]],
    ) -> None:
        if not predictions:
            return

        outcomes = {
            "WON": "✅ GAGNÉ",
            "LOST": "❌ PERDU",
            "VOID": "↩️ REMBOURSÉ",
        }
        lines = []
        for prediction in predictions:
            status = str(prediction.get("prediction_status", "")).upper()
            outcome = outcomes.get(status)
            if outcome is None:
                raise ValueError(f"Statut de règlement inconnu: {status!r}")
            label = escape(str(prediction.get("market_label") or "Pronostic"))
            try:
                numeric_odds = float(prediction.get("odds"))
            except (TypeError, ValueError):
                numeric_odds = math.nan
            odds_text = (
                f"@{numeric_odds:.2f}"
                if math.isfinite(numeric_odds) and numeric_odds > 0
                else "cote indisponible"
            )
            lines.append(f"• <b>{label}</b> — {outcome} ({odds_text})")

        team1 = escape(str(match.get("team1") or "Équipe 1"))
        team2 = escape(str(match.get("team2") or "Équipe 2"))
        score1 = escape(str(match.get("score1", "?")))
        score2 = escape(str(match.get("score2", "?")))
        sport_slug = _detect_match_sport(match)
        sport_icon = (
            "🎾" if sport_slug == "tennis" else "🏀" if sport_slug == "basketball" else "⚽"
        )
        competition = _format_match_competition(match) or (
            str(predictions[0].get("league_name") or "").strip() if predictions else ""
        )
        ht1 = match.get("half_time_score1")
        ht2 = match.get("half_time_score2")
        if ht1 is None and predictions:
            ht1 = predictions[0].get("half_time_score1")
            ht2 = predictions[0].get("half_time_score2")
        ht_suffix = (
            f" <i>(MT {escape(str(ht1))}–{escape(str(ht2))})</i>"
            if ht1 is not None and ht2 is not None
            else ""
        )
        comp_line = f"🏆 {escape(competition)}\n" if competition else ""
        message = (
            "🏁 <b>RÉSULTAT FINAL — PRONOSTICS</b>\n"
            f"{comp_line}"
            f"{sport_icon} <b>{team1} {score1}–{score2} {team2}</b>{ht_suffix}\n\n"
            + "\n".join(lines)
        )
        if not self._sender(message):
            logger.warning(
                "Échec de l'envoi Telegram du résultat final du match %s",
                match.get("game_id", "inconnu"),
            )

    def _record_history(self, match: Mapping[str, Any], analysis: GameAnalysis) -> None:
        if self._history_repository is None:
            return

        outcomes = {
            market.event_type: market
            for market in analysis.market_probabilities
            if market.group_id == 1 and market.event_type in (1, 3)
        }
        home, away = outcomes.get(1), outcomes.get(3)
        if home is None or away is None or home.odds == away.odds:
            favorite_team = favorite_odds = None
        elif home.odds < away.odds:
            favorite_team, favorite_odds = match.get("team1"), home.odds
        else:
            favorite_team, favorite_odds = match.get("team2"), away.odds

        total = analysis.balanced_total
        self._history_repository.record_match(
            match,
            fav_team=favorite_team,
            fav_odds=favorite_odds,
            center_total_line=None if total is None else total.threshold,
            over_odds=None if total is None else total.over_odds,
            under_odds=None if total is None else total.under_odds,
            regulation_markets=(
                {
                    "key": quote.key,
                    "group_id": quote.group_id,
                    "event_type": quote.event_type,
                    "threshold": quote.threshold,
                    "label": quote.label,
                    "group_label": quote.group_label,
                    "outcome_label": quote.outcome_label,
                    "is_extra_penalties": quote.is_extra_penalties,
                    "is_center": quote.is_center,
                    "odds": quote.odds,
                }
                for quote in analysis.regulation_markets
            ),
        )
        if match["status"] == "FINISHED":
            settled = self._history_repository.settle_sent_predictions_with_results(
                match
            )
            self._notify_settled_predictions(match, settled)
            self._history_repository.settle_exact_score_predictions(match)
            self._history_repository.settle_half_time_exact_score_predictions(match)
            if self.ai_brain is not None and self.ai_brain.maybe_train():
                summary = self.ai_brain.format_training_summary()
                logger.info("Cycle d'apprentissage terminé:\n%s", summary)
                self._sender(summary)

    def _format_prediction(
        self,
        match: Mapping[str, Any],
        analysis: GameAnalysis,
        ai_review: Mapping[str, Any],
        signal: SignalReport,
    ) -> str:
        ai_analysis = None
        if self._ai_analysis_generator is not None:
            ai_analysis = self._ai_analysis_generator(
                self._build_ai_analysis_data(match, analysis, ai_review)
            )
        return format_prediction_message(
            match,
            analysis,
            self._cycle_statistics(),
            ai_review,
            signal,
            ai_analysis,
        )

    def _send_prediction(
        self,
        message: str,
        match: Mapping[str, Any],
        signal: SignalReport,
    ) -> Any:
        if self._sender is send_message:
            return send_prediction_message(message, match, signal)
        return self._sender(message, signal)

    @staticmethod
    def _build_ai_analysis_data(
        match: Mapping[str, Any],
        analysis: GameAnalysis,
        ai_review: Mapping[str, Any],
    ) -> dict[str, Any]:
        def _matchup_profile(value: Any) -> dict[str, Any] | None:
            if not isinstance(value, Mapping):
                return None
            keys = (
                "matches",
                "win_rate_pct",
                "average_goals_scored",
                "average_goals_conceded",
                "samples",
            )
            profile = {key: value[key] for key in keys if key in value}
            if isinstance(profile.get("samples"), list):
                profile["samples"] = profile["samples"][-5:]
            return profile

        def _team_context(value: Any) -> dict[str, Any] | None:
            if not isinstance(value, Mapping):
                return None
            result = {
                key: value[key]
                for key in (
                    "name",
                    "record",
                    "standing",
                    "domestic_standing",
                    "domestic_league",
                    "recent_matches",
                    "injuries",
                    "stats",
                    "lineup",
                )
                if key in value
            }
            for key in ("recent_matches", "injuries"):
                if isinstance(result.get(key), list):
                    result[key] = result[key][:5]
            if isinstance(result.get("stats"), Mapping):
                result["stats"] = dict(list(result["stats"].items())[:12])
            return result

        league = match.get("liga")
        competition = (
            next(
                (
                    league.get(key)
                    for key in ("name", "nameEng", "fullName", "fullNameEng")
                    if league.get(key)
                ),
                None,
            )
            if isinstance(league, Mapping)
            else None
        )
        sport = match.get("sport")
        sport_name = (
            sport.get("name") or sport.get("nameEng")
            if isinstance(sport, Mapping)
            else match.get("sport_name")
        )
        external_context = match.get("external_context")
        external_teams = (
            external_context.get("teams")
            if isinstance(external_context, Mapping)
            else None
        )
        matchup = ai_review.get("matchup")
        matchup = matchup if isinstance(matchup, Mapping) else {}
        statistics = match.get("match_statistics")
        statistics = statistics if isinstance(statistics, Mapping) else {}
        h2h = matchup.get("h2h") or statistics.get("head_to_head")

        teams: dict[str, Any] = {}
        recent_form: dict[str, Any] = {}
        known_absences: dict[str, Any] = {}
        for key, name in (
            ("team1", match.get("team1")),
            ("team2", match.get("team2")),
        ):
            external_team = (
                external_teams.get(key)
                if isinstance(external_teams, Mapping)
                else None
            )
            teams[key] = {
                "name": name,
                "contexte_externe": _team_context(external_team),
                "historique_interne": _matchup_profile(matchup.get(key)),
            }
            team_label = "domicile" if key == "team1" else "exterieur"
            team_recent_form = (
                external_team.get("recent_matches")
                if isinstance(external_team, Mapping)
                else None
            )
            if team_recent_form is None:
                match_form = statistics.get("recent_form")
                team_recent_form = (
                    match_form.get(key)
                    if isinstance(match_form, Mapping)
                    else None
                )
            if isinstance(team_recent_form, list):
                team_recent_form = team_recent_form[:5]
            recent_form[team_label] = team_recent_form
            injuries = (
                external_team.get("injuries")
                if isinstance(external_team, Mapping)
                else None
            )
            known_absences[team_label] = (
                injuries[:5] if isinstance(injuries, list) else injuries
            )

        odds_free_mode = ai_review.get("odds_free_mode") is True
        if odds_free_mode:
            probabilities = [
                {
                    "marché": item.get("label"),
                    "probabilité_calculée_pct": item.get("confidence_pct"),
                }
                for item in ai_review.get("indicative_markets", [])
                if isinstance(item, Mapping)
            ]
        else:
            probabilities = [
                {
                    "marché": item.label,
                    "cote": item.odds,
                    "probabilité_calculée_pct": item.probability_pct,
                }
                for item in analysis.market_probabilities[:20]
            ]
        decision = ai_review.get("decision")
        selected_market = (
            {
                key: decision[key]
                for key in ("label", "odds", "confidence_pct")
                if key in decision
            }
            if isinstance(decision, Mapping) and not odds_free_mode
            else None
        )
        match_date = next(
            (
                match[key]
                for key in (
                    "startTs",
                    "start_ts",
                    "start_time",
                    "kickoff",
                    "commence_time",
                )
                if match.get(key) is not None
            ),
            None,
        )
        calculated_scores = (
            []
            if odds_free_mode
            else [
                {
                    "score": item.score,
                    "cote": item.odds,
                    "probabilité_pct": item.probability_pct,
                }
                for item in analysis.exact_scores[:5]
            ]
        )
        model_ou_prediction = ai_review.get(
            "football_ou_prediction",
            match.get("football_ou_prediction"),
        )
        return {
            "sport": sport_name or match.get("sport_name"),
            "date": match_date,
            "domicile": teams["team1"],
            "exterieur": teams["team2"],
            "competition": competition
            or (
                external_context.get("league_name")
                if isinstance(external_context, Mapping)
                else None
            ),
            "compétition": competition
            or (
                external_context.get("league_name")
                if isinstance(external_context, Mapping)
                else None
            ),
            "statut": match.get("status"),
            "score_live": (
                {"team1": match.get("score1"), "team2": match.get("score2")}
                if str(match.get("status") or "").upper() == "LIVE"
                else None
            ),
            "équipes": teams,
            "forme_récente": recent_form,
            "statistiques_clés": dict(statistics),
            "absences_connues": known_absences,
            "statistiques_du_match": dict(statistics),
            "confrontations_directes": h2h,
            "probabilités_calculées": probabilities,
            "prévision_modèle_ou_football": (
                dict(model_ou_prediction)
                if isinstance(model_ou_prediction, Mapping)
                else None
            ),
            "scores_calculés": calculated_scores,
            "sélection_existante": selected_market,
            "mode_analyse": (
                "statistiques uniquement; ignorer totalement les cotes; "
                "ne jamais proposer de mise ou de ticket"
                if odds_free_mode
                else None
            ),
        }

    def _review_prediction(
        self,
        match: Mapping[str, Any],
        analysis: GameAnalysis,
        signal_drops: Mapping[str, float] | None = None,
        *,
        unfiltered: bool = False,
    ) -> Mapping[str, Any] | None:
        if self.ai_brain is None:
            return None
        cycle_stats = self._cycle_statistics()
        prediction_match = dict(match)
        prediction_match["hour_of_day"] = cycle_stats.current_hour
        return self.ai_brain.review_and_approve(
            prediction_match,
            analysis,
            signal_drops,
            unfiltered=unfiltered,
        )

    @staticmethod
    def _has_historical_evidence(
        matchup: Any, match_statistics: Any
    ) -> bool:
        if isinstance(matchup, Mapping):
            for team in ("team1", "team2"):
                profile = matchup.get(team)
                if isinstance(profile, Mapping):
                    count = profile.get("matches")
                    samples = profile.get("samples")
                    if (
                        isinstance(count, int)
                        and not isinstance(count, bool)
                        and count > 0
                    ) or (isinstance(samples, list) and samples):
                        return True
            h2h = matchup.get("h2h")
            if isinstance(h2h, Mapping):
                count = h2h.get("matches_played")
                samples = h2h.get("samples")
                if (
                    isinstance(count, int)
                    and not isinstance(count, bool)
                    and count > 0
                ) or (isinstance(samples, list) and samples):
                    return True

        if not isinstance(match_statistics, Mapping):
            return False
        recent_form = match_statistics.get("recent_form")
        if isinstance(recent_form, Mapping):
            for team in ("team1", "team2"):
                metrics = recent_form.get(team)
                if isinstance(metrics, Mapping) and any(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    for value in metrics.values()
                ):
                    return True
        h2h = match_statistics.get("head_to_head")
        if isinstance(h2h, Mapping):
            count = h2h.get("matches_played")
            comparisons = h2h.get("comparisons")
            if (
                isinstance(count, int)
                and not isinstance(count, bool)
                and count > 0
            ) or (
                isinstance(comparisons, Mapping)
                and any(
                    isinstance(sides, Mapping) and bool(sides)
                    for sides in comparisons.values()
                )
            ):
                return True
        return False

    def _send_indicative_analysis(
        self,
        match: Mapping[str, Any],
        analysis: GameAnalysis,
        review: Mapping[str, Any],
        signal: SignalReport,
        state: MatchDeliveryState,
        is_live: bool,
    ) -> bool:
        # Les analyses indicatives ne sont jamais envoyées comme pronostics.
        # Elles ne montrent ni cote exploitable ni ticket validé.
        return False

    def process_game_event(
        self, data: Mapping[str, Any] | list[Any]
    ) -> bool:
        if isinstance(data, list):
            sent_any = False
            for index, item in enumerate(data):
                if not isinstance(item, Mapping):
                    raise ValueError(f"Match invalide à l'index {index}")
                sent_any = self.process_game_event(item) or sent_any
            return sent_any
        if not isinstance(data, Mapping):
            raise TypeError("gameEvents doit être un objet ou une liste de matchs")

        match = parse_game_event(data)
        analysis = analyze_game_event(match)
        game_id = str(match["game_id"])
        if self._history_repository is not None:
            with self._source_dedupe_lock:
                find_duplicate = getattr(
                    self._history_repository,
                    "find_duplicate_source_match",
                    None,
                )
                duplicate = (
                    find_duplicate(match) if callable(find_duplicate) else None
                )
                if isinstance(duplicate, tuple) and len(duplicate) == 2:
                    duplicate_id, duplicate_source = duplicate
                    match_status_upper = str(match.get("status") or "").upper()
                    raw_s1 = match.get("score1")
                    raw_s2 = match.get("score2")
                    ext_s1 = (
                        raw_s1
                        if isinstance(raw_s1, int) and not isinstance(raw_s1, bool)
                        else (int(raw_s1) if isinstance(raw_s1, str) and raw_s1.strip().isdigit() else None)
                    )
                    ext_s2 = (
                        raw_s2
                        if isinstance(raw_s2, int) and not isinstance(raw_s2, bool)
                        else (int(raw_s2) if isinstance(raw_s2, str) and raw_s2.strip().isdigit() else None)
                    )
                    if (
                        match_status_upper == "FINISHED"
                        and ext_s1 is not None
                        and ext_s2 is not None
                        and self._history_repository is not None
                        and hasattr(
                            self._history_repository, "apply_external_final_score"
                        )
                    ):
                        try:
                            raw_ht1 = match.get("half_time_score1")
                            raw_ht2 = match.get("half_time_score2")
                            ext_ht1 = (
                                raw_ht1
                                if isinstance(raw_ht1, int) and not isinstance(raw_ht1, bool)
                                else None
                            )
                            ext_ht2 = (
                                raw_ht2
                                if isinstance(raw_ht2, int) and not isinstance(raw_ht2, bool)
                                else None
                            )
                            settled = self._history_repository.apply_external_final_score(
                                str(duplicate_id),
                                ext_s1,
                                ext_s2,
                                half_time_score1=ext_ht1,
                                half_time_score2=ext_ht2,
                                external_team1=str(match.get("team1") or "") or None,
                                external_team2=str(match.get("team2") or "") or None,
                                source=str(match.get("_source") or "espn"),
                            )
                            if settled:
                                settled_match = {
                                    "game_id": str(duplicate_id),
                                    "team1": settled[0].get("team1") or match.get("team1"),
                                    "team2": settled[0].get("team2") or match.get("team2"),
                                    "status": "FINISHED",
                                    "score1": settled[0].get("final_score1", ext_s1),
                                    "score2": settled[0].get("final_score2", ext_s2),
                                }
                                self._notify_settled_predictions(
                                    settled_match, settled
                                )
                                logger.info(
                                    "Match doublon %s (%s) a réglé automatiquement %d pronostic(s) du match %s",
                                    game_id,
                                    match.get("_source") or "externe",
                                    len(settled),
                                    duplicate_id,
                                )
                                return True
                        except Exception:
                            logger.exception(
                                "Règlement via doublon %s -> %s échoué",
                                game_id,
                                duplicate_id,
                            )

                    is_espn_fallback = (
                        str(match.get("_source") or "").lower() == "espn"
                        and str(duplicate_source or "").lower() == "1xbet"
                    )
                    if is_espn_fallback:
                        logger.info(
                            "Match ESPN %s ignoré après association au match "
                            "1xBet %s; ses cotes ne sont pas des cotes 1xBet",
                            game_id,
                            duplicate_id,
                        )
                    else:
                        logger.info(
                            "Match %s ignoré comme doublon inter-sources de %s (source %s)",
                            game_id,
                            duplicate_id,
                            duplicate_source or "inconnue",
                        )
                    return False
                self._record_history(match, analysis)
        else:
            self._record_history(match, analysis)
        self._processed_match_ids.add(game_id)
        state = self._delivery_state.setdefault(game_id, MatchDeliveryState())

        phase = match["status"]
        if phase == "FINISHED":
            self._last_rejection_summaries.pop((game_id, "LIVE"), None)
            self._last_rejection_summaries.pop((game_id, "PRE-MATCH"), None)
            return False
        if match.get("status_estimated") is True:
            return False

        if phase not in ("PRE-MATCH", "LIVE"):
            return False
        if phase == "PRE-MATCH" and not _is_upcoming_prediction_match(match):
            logger.debug(
                "Match %s ignoré pour les nouveaux pronostics : hors fenêtre "
                "pré-match UTC aujourd'hui/demain ou horaire absent",
                game_id,
            )
            return False

        is_live = phase == "LIVE"
        existing_predictions = (
            self._history_repository.get_reserved_predictions(game_id, phase)
            if self._history_repository is not None
            else []
        )
        team_reservations_reader = (
            getattr(
                self._history_repository,
                "get_reserved_predictions_for_teams",
                None,
            )
            if self._history_repository is not None
            else None
        )
        if callable(team_reservations_reader):
            team_existing = team_reservations_reader(
                str(match.get("team1") or ""),
                str(match.get("team2") or ""),
                phase,
                start_ts=_match_start_timestamp(match),
            )
            seen_existing = {
                (item.get("market_key"), item.get("market_label"))
                for item in existing_predictions
            }
            for item in team_existing:
                sig = (item.get("market_key"), item.get("market_label"))
                if sig not in seen_existing:
                    existing_predictions.append(item)
                    seen_existing.add(sig)
        if phase == "PRE-MATCH":
            if len(existing_predictions) >= MAX_PREDICTIONS_PER_MATCH:
                logger.debug(
                    "Match %s (%s vs %s) ignoré : déjà %d ticket(s) envoyé(s)/réservé(s)",
                    game_id,
                    match.get("team1"),
                    match.get("team2"),
                    len(existing_predictions),
                )
                return False
            if self._history_repository is None and (
                state.prematch_alert_sent or state.live_alert_sent
            ):
                return False
        if not is_live and (
            self._history_repository is None and state.prematch_alert_sent
        ):
            return False

        odds_free_mode = (
            getattr(self.ai_brain, "odds_free_mode", False) is True
        )
        signal = (
            self._tracker.update(match)
            if is_live and not odds_free_mode
            else SignalReport(())
        )

        quotes = {quote.key: quote for quote in analysis.regulation_markets}
        signal_drops: dict[str, float] = {}
        snapshot_ids: dict[str, int] = {}
        for item in signal.signals:
            market_key = item.market_key or item.market
            quote = quotes.get(market_key)
            if quote is None:
                quote = next(
                    (
                        market
                        for market in analysis.regulation_markets
                        if market.label == item.market
                    ),
                    None,
                )
                if quote is not None:
                    market_key = quote.key
            signal_drops[market_key] = item.drop_pct
            if self._history_repository is not None:
                odds = (
                    quote.odds
                    if quote is not None
                    else item.current_odds
                )
                snapshot_ids[market_key] = (
                    self._history_repository.record_live_signal_snapshot(
                        match,
                        trigger_time_sec=match["timeSec"],
                        score1_at_trigger=match["score1"],
                        score2_at_trigger=match["score2"],
                        drop_pct=item.drop_pct,
                        market_key=market_key,
                        market_label=(
                            quote.label if quote is not None else item.market
                        ),
                        odds_at_trigger=odds,
                        estimated_prob=1 / odds,
                        group_id=None if quote is None else quote.group_id,
                        event_type=None if quote is None else quote.event_type,
                        threshold=None if quote is None else quote.threshold,
                    )
                )

        ou_prediction = self._predict_football_ou(match, analysis, phase)
        if ou_prediction is not None:
            match["football_ou_prediction"] = ou_prediction
            if ou_prediction.get("status") == "ok":
                analysis = self._mark_model_ou_markets(analysis)

        quantitative_prediction = None
        if self._match_prediction_engine is not None:
            try:
                quantitative_prediction = self._match_prediction_engine.predict(
                    match,
                    analysis.regulation_markets,
                )
            except (OSError, RuntimeError, ValueError):
                logger.exception(
                    "Échec du moteur probabiliste pour le match %s",
                    game_id,
                )
        if isinstance(quantitative_prediction, Mapping):
            match["match_prediction_engine"] = dict(quantitative_prediction)
            if quantitative_prediction.get("status") == "ok":
                analysis = self._mark_quantitative_markets(
                    analysis,
                    quantitative_prediction,
                )

        sports_prediction = None
        sport_id = match.get("_sport_id", match.get("sport_id"))
        if sport_id is None:
            is_football = True
        else:
            try:
                is_football = int(sport_id) == 1
            except (TypeError, ValueError):
                is_football = False
        if self._sports_prediction_model is not None and is_football:
            try:
                start_ts = _match_start_timestamp(match)
                if start_ts is None:
                    raise ValueError(
                        "Horodatage de coup d'envoi absent pour le modèle sportif"
                    )
                sports_prediction = self._sports_prediction_model.predict(
                    game_id=game_id,
                    start_ts=start_ts,
                    home_team=match["team1"],
                    away_team=match["team2"],
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                logger.exception(
                    "Échec du modèle sportif pour le match %s",
                    game_id,
                )
        if isinstance(sports_prediction, Mapping):
            match["sports_prediction_model"] = dict(sports_prediction)

        review = self._review_prediction(
            match,
            analysis,
            signal_drops or None,
            unfiltered=False,
        )
        if review is None:
            return False
        review = dict(review)
        if ou_prediction is not None:
            review["football_ou_prediction"] = ou_prediction
        if isinstance(quantitative_prediction, Mapping):
            review["match_prediction_engine"] = dict(quantitative_prediction)
        if isinstance(sports_prediction, Mapping):
            review["sports_prediction_model"] = dict(sports_prediction)
        review.setdefault("selection_source", "Ollama")
        recent_markets_reader = (
            getattr(self._history_repository, "get_recent_sent_markets", None)
            if self._history_repository is not None
            else None
        )
        previous_market_reader = (
            getattr(self._history_repository, "get_latest_sent_market", None)
            if self._history_repository is not None
            else None
        )
        raw_recent_markets = (
            recent_markets_reader(MAX_CONSECUTIVE_SAME_MARKET_FAMILY)
            if callable(recent_markets_reader)
            else (
                [previous_market_reader()]
                if callable(previous_market_reader) and previous_market_reader()
                else []
            )
        )
        recent_markets: list[Mapping[str, Any]] = []
        if isinstance(raw_recent_markets, (list, tuple)):
            recent_markets = [
                item for item in raw_recent_markets
                if isinstance(item, Mapping)
            ]
        previous_market = recent_markets[0] if recent_markets else None
        previous_family = _market_family(previous_market)
        consecutive_same_family = 0
        if previous_family:
            for item in recent_markets:
                if _market_family(item) == previous_family:
                    consecutive_same_family += 1
                else:
                    break
        raw_candidates = review.get("ai_candidates")
        if raw_candidates is None:
            raw_candidates = [
                item
                for item in (review.get("top_markets") or [])
                if isinstance(item, Mapping) and item.get("qualified") is True
            ]
            review["ai_candidates"] = raw_candidates
        diversity_blocked = False
        eligible_candidates: list[Mapping[str, Any]] | None = None
        if previous_family:
            if isinstance(raw_candidates, list):
                diversified_candidates = [
                    candidate
                    for candidate in raw_candidates
                    if isinstance(candidate, Mapping)
                    and _market_family(candidate) != previous_family
                ]
                # Si une autre famille est disponible, on la privilégie; sinon on n'applique
                # le blocage strict qu'après MAX_CONSECUTIVE_SAME_MARKET_FAMILY envois consécutifs.
                if diversified_candidates or consecutive_same_family >= MAX_CONSECUTIVE_SAME_MARKET_FAMILY:
                    eligible_candidates = diversified_candidates
                    review["ai_candidates"] = eligible_candidates
                else:
                    eligible_candidates = list(raw_candidates)
            decision = review.get("decision")
            decision_family = _market_family(decision) if isinstance(decision, Mapping) else None
            if (
                review.get("approved") is True
                and decision_family == previous_family
            ):
                # La décision est du même type que le dernier pari envoyé.
                # On essaie de passer sur un candidat d'une autre famille s'il existe.
                has_alternate_family = bool(
                    eligible_candidates
                    and any(
                        _market_family(c) != previous_family
                        for c in eligible_candidates
                        if isinstance(c, Mapping)
                    )
                )
                if (
                    not self._external_reviewers()
                    and has_alternate_family
                    and eligible_candidates
                ):
                    alternate_key = eligible_candidates[0].get("market_key")
                    alternate = next(
                        (
                            item
                            for item in review.get("evaluated_markets", [])
                            if isinstance(item, Mapping)
                            and item.get("market_key") == alternate_key
                        ),
                        None,
                    )
                    if alternate is not None:
                        review["decision"] = alternate
                        review["top_markets"] = [alternate] + [
                            item
                            for item in review.get("top_markets", [])
                            if isinstance(item, Mapping)
                            and item.get("market_key") != alternate_key
                        ]
                        review["reason"] = (
                            "Marché retenu pour éviter la répétition du type "
                            "de pari précédent."
                        )
                    else:
                        eligible_candidates = []
                if not eligible_candidates and consecutive_same_family >= MAX_CONSECUTIVE_SAME_MARKET_FAMILY:
                    logger.debug(
                        "Rotation stricte ignorée pour %s (%s consécutif %d fois) afin de ne pas bloquer un pronostic qualifié",
                        game_id,
                        previous_family,
                        consecutive_same_family,
                    )
            # Si la décision est d'une famille DIFFÉRENTE → on laisse passer même si
            # eligible_candidates est vide (le marché courant est déjà diversifié).
        if (
            phase == "PRE-MATCH"
            and not diversity_blocked
            and review.get("odds_free_mode") is not True
        ):
            matchup = review.get("matchup")
            match_statistics = match.get("match_statistics")
            candidates = review.get("ai_candidates") or ()
            analysis_candidates = []
            raw_evaluated_markets = review.get("evaluated_markets")
            if isinstance(raw_evaluated_markets, (list, tuple)):
                for item in raw_evaluated_markets:
                    if not isinstance(item, Mapping):
                        continue
                    market_key = item.get("market_key")
                    odds = item.get("odds")
                    rejection_reasons = item.get("rejection_reasons", ())
                    if not isinstance(market_key, str) or not market_key.strip():
                        continue
                    if (
                        not isinstance(odds, (int, float))
                        or isinstance(odds, bool)
                        or not math.isfinite(float(odds))
                        or odds <= 1
                    ):
                        continue
                    if isinstance(rejection_reasons, (list, tuple)) and any(
                        reason in {"phase", "unsettleable", "invalid_odds"}
                        for reason in rejection_reasons
                        if isinstance(reason, str)
                    ):
                        continue
                    candidate = dict(item)
                    is_qualified = item.get("qualified") is True
                    candidate["ticket_eligible"] = is_qualified
                    candidate["terminat_ai_qualified"] = is_qualified
                    analysis_candidates.append(candidate)
            self._consult_external_reviewers(
                review,
                match,
                phase,
                game_id,
                matchup,
                candidates,
                analysis_candidates,
            )
        if is_live and review.get("approved") is True:
            review["approved"] = False
            review["decision"] = None
            review["reason"] = (
                "Match déjà commencé : suivi interne uniquement, "
                "aucun nouveau pronostic envoyé."
            )
            review["selection_source"] = "Suivi LIVE (sans ticket)"
        if review.get("approved") is True:
            review["motif_abstention"] = None
        elif phase == "PRE-MATCH" and review.get("motif_abstention") not in {
            "seuils_non_atteints",
            "ia_indisponible",
            "marche_non_rentable",
            "donnees_insuffisantes",
        }:
            review["motif_abstention"] = self._classify_abstention(review)
        if self._history_repository is not None:
            from context_enricher import format_telegram_context_lines

            context_lines = format_telegram_context_lines(match, review)
            review["dashboard_context_lines"] = [
                unescape(line) for line in context_lines[1:]
            ]
            self._history_repository.record_ai_analysis(match, review)
        if review.get("approved") is not True:
            rejection_counts = Counter()
            for market in review.get("evaluated_markets", []):
                if not isinstance(market, Mapping):
                    continue
                reasons = market.get("rejection_reasons", ())
                if isinstance(reasons, (list, tuple)):
                    rejection_counts.update(
                        reason for reason in reasons if isinstance(reason, str)
                    )
                filter_status = market.get("filter2_status")
                if isinstance(filter_status, str) and filter_status.startswith(
                    "REJECTED:"
                ):
                    rejection_counts["second_filter"] += 1
            summary = tuple(sorted(rejection_counts.items()))
            summary_key = (game_id, phase)
            if self._last_rejection_summaries.get(summary_key) != summary:
                self._last_rejection_summaries[summary_key] = summary
                logger.info(
                    "Aucun pronostic admissible pour %s (%s): %s; %d marchés évalués; motifs=%s",
                    game_id,
                    phase,
                    review.get("reason", "raison indisponible"),
                    len(review.get("evaluated_markets", [])),
                    dict(summary),
                )
                log_rejected_match_report(match, review, phase=phase)
        for market in review.get("evaluated_markets", []):
            if not isinstance(market, Mapping):
                continue
            market_key = market.get("market_key")
            if not isinstance(market_key, str):
                continue
            snapshot_id = snapshot_ids.get(market_key)
            probability_pct = market.get("confidence_pct")
            if (
                self._history_repository is not None
                and snapshot_id is not None
                and isinstance(probability_pct, (int, float))
                and math.isfinite(probability_pct)
            ):
                self._history_repository.update_live_signal_snapshot(
                    snapshot_id,
                    estimated_prob=probability_pct / 100,
                )

        if is_live and review.get("odds_free_mode") is not True:
            return False

        decision = review.get("decision")
        decision_key = (
            decision.get("market_key")
            if isinstance(decision, Mapping)
            else None
        )
        snapshot_id = (
            snapshot_ids.get(decision_key)
            if isinstance(decision_key, str)
            else None
        )
        if self.is_paused:
            return False
        if review.get("approved") is not True or not isinstance(
            decision, Mapping
        ):
            return False

        existing_keys = {
            item["market_key"]
            for item in existing_predictions
            if isinstance(item.get("market_key"), str)
        }
        selected_families = {
            family
            for family in (_market_family(item) for item in existing_predictions)
            if family is not None
        }
        prediction_candidates: list[Mapping[str, Any]] = [decision]
        for item in review.get("top_markets", []) or []:
            if (
                isinstance(item, Mapping)
                and item.get("qualified") is True
                and item.get("market_key") != decision_key
            ):
                prediction_candidates.append(item)

        predictions_to_send: list[Mapping[str, Any]] = []
        prediction_limit = (
            MAX_PREDICTIONS_PER_MATCH
            if phase == "PRE-MATCH"
            else min(2, MAX_PREDICTIONS_PER_MATCH)
        )
        for candidate in prediction_candidates:
            market_key = candidate.get("market_key")
            family = _market_family(candidate)
            if (
                not isinstance(market_key, str)
                or not market_key
                or market_key in existing_keys
                or family is None
                or family in selected_families
            ):
                continue
            predictions_to_send.append(candidate)
            existing_keys.add(market_key)
            selected_families.add(family)
            if (
                len(existing_predictions) + len(predictions_to_send)
                >= prediction_limit
            ):
                break

        if not predictions_to_send:
            return False
        if self._history_repository is not None:
            self._history_repository.record_exact_score_predictions(
                match,
                review.get("top_exact_scores", ()),
            )

        sent_any = False
        for candidate in predictions_to_send:
            candidate_key = str(candidate["market_key"])
            # Ne réserver en base que le marché principal réellement envoyé afin
            # d'éviter des lignes orphelines au statut SENDING.
            if candidate_key != decision_key:
                continue
            if (
                self._history_repository is not None
                and not self._history_repository.reserve_sent_prediction(
                    match, candidate
                )
            ):
                continue

            ticket_review = dict(review)
            ticket_review["decision"] = candidate
            message = self._format_prediction(
                match, analysis, ticket_review, signal
            )
            if self._history_repository is None:
                if is_live:
                    state.live_alert_sent = True
                else:
                    state.prematch_alert_sent = True
            send_result = self._send_prediction(message, match, signal)
            if send_result is False:
                raise RuntimeError("L'envoi du ticket Telegram a échoué")
            candidate_snapshot_id = snapshot_ids.get(candidate_key)
            if (
                self._history_repository is not None
                and candidate_snapshot_id is not None
            ):
                self._history_repository.update_live_signal_snapshot(
                    candidate_snapshot_id,
                    approved=True,
                )
            if self._history_repository is not None:
                self._history_repository.mark_prediction_sent(
                    game_id, phase, candidate_key
                )
            sent_any = True

        if sent_any and self._history_repository is not None:
            if is_live:
                state.live_alert_sent = True
            else:
                state.prematch_alert_sent = True
        if LOG_SECONDARY_REJECTED_MARKETS:
            log_rejected_match_report(
                match,
                review,
                phase=phase,
                only_secondary=True,
            )
        return sent_any

    def get_unsettled_matches(self, limit: int = 500) -> list[dict[str, Any]]:
        if self._history_repository is None:
            return []
        return self._history_repository.get_unsettled_matches(limit)

    def get_pending_card_var_matches(
        self, limit: int = 100
    ) -> list[dict[str, Any]]:
        if self._history_repository is None:
            return []
        return self._history_repository.get_pending_card_var_matches(limit)

    def process_finished_game_event(self, data: Mapping[str, Any]) -> bool:
        if not isinstance(data, Mapping):
            raise TypeError("gameEvents doit être un objet de match")
        if parse_game_event(data)["status"] != "FINISHED":
            return False
        return self.process_game_event(data)

    def process_livescore_event(
        self, event: Mapping[str, Any]
    ) -> dict[str, Any]:
        if self._history_repository is None:
            return {
                "event_id": event.get("event_id"),
                "game_id": None,
                "status": "UNAVAILABLE",
            }
        result = self._history_repository.record_livescore_event(event)
        if (
            result["status"] == "RECONCILED"
            and result["result_status"] == "FINISHED"
            and result["game_id"] is not None
        ):
            finished_match = {
                "game_id": result["game_id"],
                "team1": result.get("team1"),
                "team2": result.get("team2"),
                "status": "FINISHED",
                "score1": result["score1"],
                "score2": result["score2"],
            }
            settled = self._history_repository.settle_sent_predictions_with_results(
                finished_match
            )
            self._notify_settled_predictions(finished_match, settled)
            self._history_repository.settle_exact_score_predictions(
                finished_match
            )
            self._history_repository.settle_half_time_exact_score_predictions(
                finished_match
            )
            self._history_repository.settle_live_signal_snapshots(finished_match)
        return result

    def record_live_game_event(self, data: Mapping[str, Any]) -> bool:
        if not isinstance(data, Mapping):
            raise TypeError("gameEvents doit être un objet de match")
        match = parse_game_event(data)
        if match["status"] != "LIVE" or match.get("status_estimated") is True:
            return False
        if self._history_repository is None:
            return False
        self._record_history(match, analyze_game_event(match))
        return True


async def _warm_ollama_reviewer(
    reviewer: Any,
    model: str,
) -> None:
    started_at = time.monotonic()
    try:
        await asyncio.to_thread(reviewer.warmup)
    except (OSError, RuntimeError, TimeoutError) as exc:
        logger.exception(
            "Impossible de charger le modèle Ollama %s au démarrage (%s)",
            model,
            type(exc).__name__,
        )
        raise RuntimeError(
            f"Le modèle Ollama {model} n'a pas pu être chargé au démarrage"
        ) from exc
    logger.info(
        "Modèle Ollama %s prêt en %.1f s",
        model,
        time.monotonic() - started_at,
    )

async def _reconcile_pending_predictions_in_background(
    repository: Any,
    processor: GameEventProcessor,
) -> None:
    started_at = time.monotonic()
    try:
        reconciled = await asyncio.to_thread(
            repository.reconcile_pending_predictions
        )
    except sqlite3.Error:
        logger.exception(
            "Rattrapage des pronostics échoué; les collecteurs continuent"
        )
        return
    settled_predictions = list(reconciled.pop("settled_predictions", []) or [])
    try:
        from auto_result_settler import auto_reconcile_pending_results

        db_path = getattr(repository, "db_path", None)
        auto_res = await asyncio.to_thread(
            auto_reconcile_pending_results,
            db_path if db_path else "football_history.db",
            force=True,
        )
        auto_settled = auto_res.get("newly_settled_predictions") or []
        if auto_settled:
            settled_predictions.extend(auto_settled)
            reconciled["auto_settled_count"] = len(auto_settled)
            reconciled["auto_by_source"] = auto_res.get("by_source") or {}
    except Exception:
        logger.exception(
            "Rattrapage externe automatique échoué; poursuite avec les données locales"
        )

    grouped_predictions: dict[str, dict[str, Any]] = {}
    for prediction in settled_predictions:
        if not isinstance(prediction, Mapping):
            continue
        game_id = str(prediction.get("game_id") or "")
        if not game_id:
            continue
        batch = grouped_predictions.setdefault(
            game_id,
            {
                "match": {
                    "game_id": game_id,
                    "team1": prediction.get("team1"),
                    "team2": prediction.get("team2"),
                    "status": "FINISHED",
                    "score1": prediction.get("final_score1"),
                    "score2": prediction.get("final_score2"),
                },
                "predictions": [],
            },
        )
        batch["predictions"].append(prediction)
    for batch in grouped_predictions.values():
        await asyncio.to_thread(
            processor._notify_settled_predictions,
            batch["match"],
            batch["predictions"],
        )

    logger.info(
        "Rattrapage des pronostics terminé en %.1f s: %s",
        time.monotonic() - started_at,
        reconciled,
    )


def _log_startup_task_failure(
    task: asyncio.Task[Any],
    operation: str,
) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "%s a échoué de façon inattendue",
            operation,
            exc_info=(type(error), error, error.__traceback__),
        )


async def _run_collector() -> None:
    _load_env_file()
    data_source = os.getenv("DATA_SOURCE", "").strip().upper() or "API"
    if data_source != "API":
        raise RuntimeError(
            "DATA_SOURCE doit être API; le mode de fichier local n'est plus pris en charge"
        )
    feed_api_url = os.getenv("FEED_API_URL", "").strip()
    football_feed_url = feed_api_url or str(_CFG_FEED_API_URL).strip()
    if not football_feed_url:
        raise RuntimeError("FEED_API_URL doit être configurée pour démarrer le bot")

    from collector import MatchHistoryRepository
    from football_collector import RealFootballCollector
    from my_ai_brain import TerminatAI

    history_repository = MatchHistoryRepository(Path(_CFG_HISTORY_DB_PATH))
    ai_brain = TerminatAI(
        db_path=str(history_repository.db_path),
        odds_free_mode=False,
    )
    low_memory_mode = (
        os.getenv("LOW_MEMORY_MODE", "false").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    football_ou_model = None
    match_prediction_engine = None
    sports_prediction_model = None
    if low_memory_mode:
        logger.info(
            "Mode basse mémoire (LOW_MEMORY_MODE=true) : modèles scikit-learn/pandas désactivés, Terminat-AI actif."
        )
    else:
        try:
            from football_ou_model import FootballOUModel, train_football_ou_model

            football_ou_model = FootballOUModel(
                history_db_path=history_repository.db_path
            )
            try:
                await asyncio.to_thread(football_ou_model.load)
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError, EOFError):
                logger.warning(
                    "Artefact O/U incompatible ou absent; réentraînement automatique"
                )
                await asyncio.to_thread(
                    train_football_ou_model,
                    history_db_path=history_repository.db_path,
                    model_path=football_ou_model.model_path,
                )
                await asyncio.to_thread(football_ou_model.load)
            logger.info(
                "Modèle football O/U 2.5 chargé depuis %s",
                football_ou_model.model_path,
            )
        except (ImportError, OSError, ValueError):
            logger.exception(
                "Modèle football O/U 2.5 indisponible; le bot conserve ses filtres habituels"
            )
            football_ou_model = None
        try:
            from match_prediction_engine import MatchPredictionEngine

            match_prediction_engine = MatchPredictionEngine(
                repository_path=_CFG_MATCH_PREDICTION_ENGINE_PATH
            )
            logger.info(
                "Moteur probabiliste match-prediction-engine activé depuis %s",
                _CFG_MATCH_PREDICTION_ENGINE_PATH,
            )
        except (ImportError, OSError, RuntimeError, ValueError):
            logger.exception(
                "Moteur probabiliste indisponible; les autres modèles restent actifs"
            )
        try:
            from sports_prediction_model import (
                SportsPredictionModel,
                train_sports_prediction_model,
            )

            sports_prediction_model = SportsPredictionModel(
                model_path=_CFG_SPORTS_PREDICTION_MODEL_PATH,
                history_db_path=history_repository.db_path,
            )
            try:
                sports_prediction_model.load()
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError, EOFError):
                logger.warning(
                    "Artefact sportif incompatible ou absent; réentraînement automatique"
                )
                await asyncio.to_thread(
                    train_sports_prediction_model,
                    db_path=history_repository.db_path,
                    model_path=sports_prediction_model.model_path,
                )
                sports_prediction_model.load()
            logger.info(
                "Modèle sportif 1X2 chargé depuis %s",
                sports_prediction_model.model_path,
            )
        except (ImportError, OSError, RuntimeError, ValueError):
            logger.exception(
                "Modèle sportif indisponible; Ollama conserve les autres preuves"
            )
            sports_prediction_model = None
    enable_ollama = (
        os.getenv("ENABLE_OLLAMA", "true").strip().lower()
        not in {"0", "false", "no", "off"}
    )
    ollama_required = (
        os.getenv("OLLAMA_REQUIRED", "false").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    ollama_reviewer = None
    if not enable_ollama:
        logger.info(
            "Ollama désactivé (ENABLE_OLLAMA=false) : démarrage en mode léger Terminat-AI seul."
        )
    else:
        try:
            from ollama_reviewer import OllamaMatchReviewer

            ollama_reviewer = OllamaMatchReviewer(
                base_url=_CFG_OLLAMA_BASE_URL,
                model=_CFG_OLLAMA_MODEL,
                timeout_seconds=_CFG_OLLAMA_TIMEOUT_SECONDS,
                startup_timeout_seconds=_CFG_OLLAMA_STARTUP_TIMEOUT_SECONDS,
                num_ctx=_CFG_OLLAMA_NUM_CTX,
            )
        except (ImportError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            logger.warning(
                "Initialisation du modèle Ollama %s impossible (%s)",
                _CFG_OLLAMA_MODEL,
                exc,
            )
            if ollama_required:
                raise RuntimeError(
                    "Le bot ne démarre pas sans son modèle Ollama principal"
                ) from exc
            logger.warning(
                "Poursuite sans Ollama (OLLAMA_REQUIRED=false) en mode léger Terminat-AI."
            )
            ollama_reviewer = None
    processor = GameEventProcessor(
        history_repository=history_repository,
        ai_brain=ai_brain,
        ollama_reviewer=ollama_reviewer,
        ollama_booster_reviewer=None,
        ai_analysis_generator=None,
        football_ou_model=football_ou_model,
        match_prediction_engine=match_prediction_engine,
        sports_prediction_model=sports_prediction_model,
    )
    if getattr(ai_brain, "training_completed_on_load", False) is True:
        logger.info("%s", ai_brain.format_training_summary())
    poll_interval = _read_positive_setting(
        "POLL_INTERVAL_SEC", _CFG_POLL_INTERVAL_SEC
    )
    collectors: list[AsyncCollector] = [
        RealFootballCollector(
            feed_api_url=football_feed_url,
            processor=processor,
            poll_interval_sec=poll_interval,
            expected_sport_id=None,
        )
    ]

    if ollama_reviewer is not None:
        try:
            await _warm_ollama_reviewer(ollama_reviewer, _CFG_OLLAMA_MODEL)
            loaded_models = await asyncio.to_thread(
                ollama_reviewer.get_loaded_models
            )
            required_models = {_CFG_OLLAMA_MODEL}
            missing_models = required_models - loaded_models
            if missing_models:
                missing = ", ".join(sorted(missing_models))
                raise RuntimeError(
                    f"Modèles Ollama absents de la mémoire après préchauffage: {missing}"
                )
            logger.info(
                "Le modèle Ollama principal est chargé en mémoire: %s",
                _CFG_OLLAMA_MODEL,
            )
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            if ollama_required:
                raise
            logger.warning(
                "Préchauffage Ollama indisponible (%s) : bascule automatique en mode léger Terminat-AI seul.",
                exc,
            )
            ollama_reviewer = None
            processor._ollama_reviewer = None

    if sports_prediction_model is not None:
        sports_prediction_model.start_auto_training(
            interval_seconds=3600,
            on_trained=lambda result: logger.info(
                "Modèle sportif réentraîné: %d échantillons, logloss %.3f",
                result.samples,
                result.metrics["logloss"],
            ),
        )

    ai_brain.start_auto_training(
        on_trained=lambda: logger.info(
            "%s", ai_brain.format_training_summary()
        )
    )
    try:
        logger.info(
            "Matchs et cotes collectés via l'API 1xBet uniquement "
            "(sports autorisés par ALLOWED_SPORT_IDS)"
        )

        startup_tasks: list[asyncio.Task[None]] = []
        if history_repository is not None:
            reconciliation_task = asyncio.create_task(
                _reconcile_pending_predictions_in_background(
                    history_repository, processor
                ),
                name="reconciliation-historique",
            )
            reconciliation_task.add_done_callback(
                lambda task: _log_startup_task_failure(
                    task,
                    "Rattrapage des pronostics",
                )
            )
            startup_tasks.append(reconciliation_task)

        try:
            await asyncio.gather(
                *(item.run() for item in collectors),
                _run_command_listener(processor),
                _run_coupons_telegram_notifier(history_repository),
                _run_live_matches_telegram_notifier(history_repository),
            )
        finally:
            for task in startup_tasks:
                if not task.done():
                    task.cancel()
            if startup_tasks:
                await asyncio.gather(*startup_tasks, return_exceptions=True)
            ai_brain.stop_auto_training()
    finally:
        if sports_prediction_model is not None:
            sports_prediction_model.stop_auto_training()
        if ollama_reviewer is not None:
            close_reviewer = getattr(ollama_reviewer, "close", None)
            if callable(close_reviewer):
                close_reviewer()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(_run_collector())
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Arrêt demandé par l'utilisateur")


if __name__ == "__main__":
    main()
