#!/usr/bin/env python3
"""main.py — Point d'entrée CLI du foot-predictor-bot.

Permet d'analyser un match ou une liste de matchs, d'afficher le rapport de
diagnostic et d'envoyer optionnellement les signaux sur Telegram via
telegram_bot.py.

Utilise uniquement les abstractions modulaires (src.config, src.api_endpoints,
src.data_fetcher, src.features, src.model, src.selector, src.formatter) tout en
restant rétrocompatible avec les modules historiques (collector.py,
football_collector.py, livescore_results.py, football_context.py, telegram_bot.py).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from collector import _match_start_timestamp
from src.config import Config, DATA_DIR, CACHE_DB_PATH
from src.data_fetcher import DataFetcher
from src.features import TeamFeatures, LeagueFeatures
from src.model import DynamicMarketModel
from src.selector import SignalSelector
from src.formatter import format_diagnostic

logger = logging.getLogger("foot-predictor-bot")
FICHIER_PRONOS = str(Path(__file__).with_name("pronos_courants.json"))
IA_API_URL = Config.get("IA_API_URL", "http://127.0.0.1:8000/predict")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def interroger_ia_pour_match(
    game_id: str | int,
    phase: str,
    sport: str,
    equipe_domicile: str,
    equipe_exterieur: str,
    cote_over_25: float,
    cote_under_25: float,
    start_ts: int | float,
) -> dict[str, Any] | None:
    """Envoie l'identité, le coup d'envoi, les équipes et les cotes à l'API IA."""
    normalized_game_id = str(game_id).strip()
    normalized_phase = phase.strip().upper() if isinstance(phase, str) else ""
    if not normalized_game_id or not normalized_phase:
        logger.error("game_id et phase sont obligatoires pour l'API IA")
        return None

    try:
        if isinstance(start_ts, bool):
            raise ValueError("horodatage booléen")
        normalized_start_ts = float(start_ts)
        if not math.isfinite(normalized_start_ts) or normalized_start_ts <= 0:
            raise ValueError("horodatage hors limites")
        if normalized_start_ts >= 1_000_000_000_000:
            normalized_start_ts /= 1000
        payload = {
            "game_id": normalized_game_id,
            "phase": normalized_phase,
            "start_ts": int(normalized_start_ts),
            "sport_nom": sport,
            "home_team": equipe_domicile,
            "away_team": equipe_exterieur,
            "cote_1": float(cote_over_25),
            "cote_2": float(cote_under_25),
        }
    except (TypeError, ValueError) as exc:
        logger.error("Horodatage ou cotes invalides pour l'API IA : %s", exc)
        return None

    try:
        response = requests.post(IA_API_URL, json=payload, timeout=10)
    except requests.exceptions.ConnectionError:
        logger.error(
            "API IA inaccessible à %s; démarrez son serveur avant de l'interroger",
            IA_API_URL,
        )
        return None
    except requests.exceptions.RequestException as exc:
        logger.error("Échec de la requête vers l'API IA : %s", exc)
        return None

    if not response.ok:
        logger.error(
            "Erreur API IA (HTTP %s) : %s",
            response.status_code,
            response.text,
        )
        return None
    try:
        resultat = response.json()
    except requests.exceptions.JSONDecodeError as exc:
        logger.error("Réponse JSON invalide de l'API IA : %s", exc)
        return None
    if not isinstance(resultat, dict):
        logger.error("La réponse de l'API IA doit être un objet JSON")
        return None

    decision = resultat.get("decision")
    decision = decision if isinstance(decision, dict) else {}
    logger.info(
        "Réponse IA — statut=%s, match=%s, recommandation=%s, confiance=%s",
        resultat.get("status"),
        resultat.get("match"),
        decision.get("pari_recommande"),
        decision.get("niveau_fiabilite"),
    )
    return resultat


def _iter_nested_mappings(value: Any):
    if isinstance(value, Mapping):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_nested_mappings(item)


def _valid_odds(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        odds = float(value)
    except (TypeError, ValueError):
        return None
    return odds if math.isfinite(odds) and odds > 1.0 else None


def _extract_over_under_25_odds(
    match: Mapping[str, Any],
) -> tuple[float, float] | None:
    """Extrait les cotes O/U 2.5 des groupes bruts ou marchés normalisés."""
    odds_by_type: dict[int, float] = {}

    def add_quote(event_type: Any, threshold: Any, odds: Any) -> None:
        try:
            parsed_type = int(event_type)
            parsed_threshold = float(threshold)
        except (TypeError, ValueError):
            return
        parsed_odds = _valid_odds(odds)
        if (
            parsed_type in (9, 10)
            and math.isclose(parsed_threshold, 2.5)
            and parsed_odds is not None
        ):
            odds_by_type.setdefault(parsed_type, parsed_odds)

    event_groups = match.get("eventGroups")
    if isinstance(event_groups, list):
        for group in event_groups:
            if not isinstance(group, Mapping):
                continue
            raw_group_id = group.get("groupId")
            if isinstance(raw_group_id, bool) or not isinstance(
                raw_group_id, (int, float, str)
            ):
                continue
            try:
                group_id = int(raw_group_id)
            except (OverflowError, TypeError, ValueError):
                continue
            if group_id != 17:
                continue
            for event in _iter_nested_mappings(group.get("events")):
                add_quote(
                    event.get("type"),
                    event.get("parameter", event.get("threshold")),
                    event.get("cf"),
                )

    if len(odds_by_type) < 2:
        for field in ("regulation_markets", "market_quotes", "markets"):
            markets = match.get(field)
            if not isinstance(markets, list):
                continue
            for market in markets:
                if not isinstance(market, Mapping):
                    continue
                try:
                    group_id = int(market.get("group_id", 17))
                except (TypeError, ValueError):
                    continue
                if group_id != 17:
                    continue
                event_type = market.get("event_type")
                if event_type is None:
                    try:
                        event_type = int(str(market.get("key", "")).split(":")[1])
                    except (IndexError, TypeError, ValueError):
                        continue
                add_quote(
                    event_type,
                    market.get("threshold", 2.5),
                    market.get("odds", market.get("cf")),
                )

    if 9 not in odds_by_type or 10 not in odds_by_type:
        return None
    return odds_by_type[9], odds_by_type[10]


def _entity_name(value: Any, fallback: str) -> str:
    if isinstance(value, Mapping):
        value = value.get("fullName") or value.get("name") or value.get("shortName")
    return str(value).strip() if value else fallback


def load_match_from_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _normalize_match_records(value: Any, source: str) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        candidates = [value]
    elif isinstance(value, list):
        candidates = value
    else:
        logger.error("%s doit contenir un objet match ou une liste de matchs", source)
        return []

    matches: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates, 1):
        if not isinstance(candidate, Mapping):
            logger.warning(
                "Entrée %d ignorée dans %s : un objet JSON était attendu",
                index,
                source,
            )
            continue
        matches.append({str(key): item for key, item in candidate.items()})
    return matches


def analyze_single_match(
    match: dict[str, Any],
    fetcher: DataFetcher,
    send_telegram: bool = False,
) -> str:
    """Analyse un match et retourne le rapport texte."""
    game_id = str(match.get("game_id", match.get("id", "inconnu")))

    # 1. Récupération des données (avec cache)
    try:
        context = fetcher.fetch_external_context(match)
        if context:
            match["external_context"] = context
    except Exception as exc:
        logger.warning("Contexte externe indisponible: %s", exc)

    # 2. Construction des features équipe + championnat
    league_name = (
        match.get("liga", {}).get("name")
        if isinstance(match.get("liga"), dict)
        else match.get("league", "inconnu")
    )
    league = LeagueFeatures(str(league_name))
    league.add_match(match)

    team1_name = _entity_name(
        match.get("team1") or match.get("opponent1"),
        "Équipe 1",
    )
    team2_name = _entity_name(
        match.get("team2") or match.get("opponent2"),
        "Équipe 2",
    )

    match_id = match.get("game_id") or match.get("id")
    phase_value = match.get("status")
    phase = (
        str(phase_value).strip().upper()
        if phase_value
        else "PRE-MATCH"
        if match.get("nonStarted") is True
        else ""
    )
    sport_value = match.get("sport_name") or match.get("sport")
    sport_name = _entity_name(sport_value, "Football")
    odds = _extract_over_under_25_odds(match)
    start_ts = _match_start_timestamp(match)
    if (
        phase == "PRE-MATCH"
        and match_id is not None
        and odds is not None
        and start_ts is not None
    ):
        interroger_ia_pour_match(
            game_id=str(match_id),
            phase=phase,
            sport=sport_name,
            equipe_domicile=team1_name,
            equipe_exterieur=team2_name,
            cote_over_25=odds[0],
            cote_under_25=odds[1],
            start_ts=start_ts,
        )
    elif phase == "PRE-MATCH":
        logger.debug(
            "Appel IA ignoré pour %s : identifiant, cotes O/U 2.5 ou coup d'envoi manquant",
            game_id,
        )

    team1 = TeamFeatures(str(team1_name))
    team2 = TeamFeatures(str(team2_name))
    team1.add_match(match, is_home=True)
    team2.add_match(match, is_home=False)

    # 3. Découverte dynamique des marchés + évaluation
    model = DynamicMarketModel()
    model.discover_from_match(match)

    evaluations = model.all_evaluations(team1, team2, league)

    # 4. Sélection des signaux (filtre anti-défaut)
    selector = SignalSelector()
    signals = selector.select(evaluations)

    # 5. Formatage du diagnostic
    report = format_diagnostic(
        match_id=game_id,
        league=league.summary(),
        team1=team1.summary(),
        team2=team2.summary(),
        signals=signals,
    )

    # 6. Envoi Telegram optionnel
    if send_telegram:
        try:
            from telegram_bot import send_message  # noqa: PLC0415
            if signals:
                best = signals[0]
                message = (
                    f"*Signal {game_id}*\n"
                    f"Marché: {best.get('market_key')}\n"
                    f"EV: {best.get('ev_pct', 0):+.2f}% · "
                    f"Edge: {best.get('edge_pct', 0):+.2f} pts\n"
                    f"Mise Kelly: {best.get('kelly_stake_pct', 0):.2f}%\n"
                    f"Confiance: {best.get('confidence', 0):.0%}\n"
                    f"{best.get('reason', '')}"
                )
                send_message(message)
                logger.info("Signal envoyé sur Telegram")
            else:
                logger.info("Aucun signal à envoyer sur Telegram")
        except ImportError:
            logger.warning("telegram_bot.py introuvable — envoi Telegram ignoré")
        except Exception as exc:
            logger.warning("Échec envoi Telegram: %s", exc)

    return report


def analyze_list(matches: list[dict[str, Any]], fetcher: DataFetcher) -> list[str]:
    """Analyse une liste de matchs et retourne les rapports."""
    reports: list[str] = []
    for idx, match in enumerate(matches, 1):
        logger.info("Analyse match %d/%d", idx, len(matches))
        try:
            report = analyze_single_match(match, fetcher)
            reports.append(report)
        except Exception as exc:
            logger.error("Erreur sur le match %d: %s", idx, exc)
            reports.append(f"ERREUR match {idx}: {exc}")
    return reports


def lancer(
    args: argparse.Namespace,
    seulement_nouveaux: bool = False,
) -> list[dict[str, Any]]:
    """Exécute une analyse et retourne les matchs/pronostics courants."""
    fetcher = DataFetcher()
    matches: list[dict[str, Any]] = []

    if args.match:
        matches = _normalize_match_records(
            load_match_from_json(args.match), args.match
        )
    elif args.list:
        matches = _normalize_match_records(
            load_match_from_json(args.list), args.list
        )
    else:
        try:
            saved: Any = json.loads(
                Path(FICHIER_PRONOS).read_text(encoding="utf-8")
            )
            matches = _normalize_match_records(saved, FICHIER_PRONOS)
        except (OSError, ValueError):
            matches = []

    reports: list[str] = []
    preds: list[dict[str, Any]] = []
    from collector import MatchHistoryRepository

    history = MatchHistoryRepository()
    try:
        for index, match in enumerate(matches, 1):
            logger.info("Analyse match %d/%d", index, len(matches))
            try:
                preds.append(match)
                game_id = str(match.get("game_id", match.get("id", "")))
                is_new = (
                    not seulement_nouveaux
                    or not history.has_sent_any_prediction(game_id)
                )
                report = analyze_single_match(
                    match,
                    fetcher,
                    send_telegram=bool(args.send_telegram and is_new),
                )
                reports.append(report)
            except Exception as exc:
                logger.error("Erreur sur le match %d: %s", index, exc)
                reports.append(f"ERREUR match {index}: {exc}")
    finally:
        history.close()

    if not getattr(args, "demo", False):
        try:
            Path(FICHIER_PRONOS).write_text(
                json.dumps(preds, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Sauvegarde des pronostics courants impossible: %s", exc)

    if args.output:
        output = "\n\n".join(reports)
        Path(args.output).write_text(output, encoding="utf-8")
        logger.info("Rapport écrit dans %s", args.output)
    elif reports:
        print("\n\n".join(reports))

    return preds


def actualiser_resultats(preds: list[dict[str, Any]]) -> int:
    """Met à jour les résultats terminés et ne contacte jamais Telegram."""
    if not preds:
        try:
            saved = json.loads(
                Path(FICHIER_PRONOS).read_text(encoding="utf-8")
            )
            preds = saved if isinstance(saved, list) else []
        except (OSError, ValueError):
            preds = []

    from collector import MatchHistoryRepository

    history = MatchHistoryRepository()
    resolus = 0
    try:
        reconciliation = history.reconcile_pending_predictions()
        resolus = sum(
            int(reconciliation.get(key, 0))
            for key in ("tickets", "exact_scores", "half_time_scores")
        )
    except Exception as exc:
        logger.warning("Rattrapage des résultats ignoré: %s", exc)
    finally:
        history.close()

    try:
        from dashboard_data import calculate_metrics

        calculate_metrics()
    except Exception as exc:
        logger.warning("Recalcul dashboard ignoré: %s", exc)

    print(
        f"[actualisation {datetime.now():%H:%M}] "
        f"{resolus} résultats trouvés"
    )
    return resolus


def boucle(args: argparse.Namespace) -> None:
    """Exécute les résultats en continu et les nouveaux pronostics par période."""
    pause = max(args.boucle, 5) * 60
    cycle_pronos = max(args.pronos_heures, 1) * 3600
    preds: list[dict[str, Any]] = []
    dernier = 0.0
    print(
        f"[boucle] résultats toutes les {pause // 60} min, "
        f"nouveaux pronostics toutes les {args.pronos_heures} h "
        "(Ctrl+C pour arrêter)"
    )
    while True:
        try:
            if time.time() - dernier >= cycle_pronos:
                preds = lancer(args, seulement_nouveaux=True)
                dernier = time.time()
            else:
                actualiser_resultats(preds)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            print(
                f"[boucle] erreur ignorée : "
                f"{type(exc).__name__}: {exc}"
            )
        time.sleep(pause)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="foot-predictor-bot — Analyse de matchs de football"
    )
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--match", help="Fichier JSON d'un match à analyser")
    group.add_argument("--list", help="Fichier JSON contenant une liste de matchs")
    parser.add_argument(
        "--send-telegram",
        action="store_true",
        help="Envoyer le(s) signal(s) sur Telegram",
    )
    parser.add_argument(
        "--output",
        help="Fichier de sortie pour le rapport (par défaut stdout)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Mode verbeux (logs détaillés)",
    )
    parser.add_argument(
        "--boucle",
        type=int,
        default=0,
        metavar="MIN",
        help="Tourne en continu : cherche les résultats toutes les MIN minutes",
    )
    parser.add_argument(
        "--pronos-heures",
        type=int,
        default=6,
        help="Intervalle en heures entre deux analyses en mode boucle",
    )
    parser.add_argument(
        "--resultats",
        action="store_true",
        help="Met une seule fois à jour les matchs terminés",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Ne sauvegarde pas pronos_courants.json",
    )
    args = parser.parse_args()

    if args.verbose:
        logger.setLevel(logging.DEBUG)

    if args.resultats:
        actualiser_resultats([])
        return
    if args.boucle:
        boucle(args)
        return

    if not Config.get("TELEGRAM_BOT_TOKEN") and args.send_telegram:
        logger.warning("TELEGRAM_BOT_TOKEN non configuré — envoi Telegram impossible")

    if not args.match and not args.list:
        parser.error(
            "Indiquez --match ou --list, ou utilisez --resultats/--boucle"
        )

    lancer(args)


if __name__ == "__main__":
    main()
