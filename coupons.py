"""Construction de coupons à partir des pronostics envoyés."""

from __future__ import annotations

import html
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from team_logo_service import build_team_logo_api_path

try:
    from src.config import DATA_DIR, HISTORY_DB_PATH
except ImportError:
    DATA_DIR = str(Path(__file__).with_name("data"))
    HISTORY_DB_PATH = str(Path(__file__).with_name("football_history.db"))

DOSSIER_SITE = DATA_DIR
AVERTISSEMENT = (
    "Pronostics statistiques, pas une garantie de gain. "
    "Ne misez que ce que vous pouvez perdre."
)

ICONES = {
    "football": "⚽",
    "basketball": "🏀",
    "basket": "🏀",
    "hockey": "🏒",
    "hockey sur glace": "🏒",
}


def _selection(p: dict[str, Any], double_chance: bool = False) -> dict[str, Any] | None:
    labels = list(p.get("probas") or {})
    if not labels:
        return None
    k = max(labels, key=lambda label: p["probas"][label])
    proba = float(p["probas"][k])
    choix = str(k)
    cotes = p.get("cotes") or {}
    cote = cotes.get(k)
    estimee = False

    if (
        p.get("sport") == "football"
        and len(labels) == 3
        and double_chance
        and proba < 0.62
    ):
        nul = "Nul"
        alternatives = [label for label in labels if label not in (k, nul)]
        if alternatives:
            autre = max(alternatives, key=lambda label: p["probas"][label])
            pdc = proba + float(p["probas"].get(nul, 0))
            if pdc >= 0.70:
                choix = f"{k} ou Nul"
                proba = pdc
                cote = None

    if not isinstance(cote, (int, float)) or float(cote) <= 1.0:
        cote = round(1.0 / max(proba, 0.01), 2)
        estimee = True

    return {
        "id": p.get("id"),
        "game_id": p.get("game_id"),
        "titre": p["titre"],
        "team1": p.get("team1") or "",
        "team2": p.get("team2") or "",
        "team1_logo_id": p.get("team1_logo_id"),
        "team2_logo_id": p.get("team2_logo_id"),
        "team1_logo_url": p.get("team1_logo_url"),
        "team2_logo_url": p.get("team2_logo_url"),
        "team1_logo_api": p.get("team1_logo_api"),
        "team2_logo_api": p.get("team2_logo_api"),
        "sport": p["sport"],
        "date": p.get("date", ""),
        "start_ts": p.get("start_ts"),
        "start_time": p.get("start_time"),
        "competition": p.get("competition", ""),
        "choix": choix,
        "proba": proba,
        "cote": float(cote),
        "estimee": estimee,
        "fiable": bool(p.get("fiable", True)),
        "value": p.get("value_bet") == k,
        "statut": str(p.get("prediction_status") or "PENDING").upper(),
        "effective_status": str(p.get("effective_status") or "PRE-MATCH").upper(),
        "final_score1": p.get("final_score1"),
        "final_score2": p.get("final_score2"),
        "current_score1": p.get("current_score1"),
        "current_score2": p.get("current_score2"),
    }


def _calculer_statut_coupon(selections: list[dict[str, Any]]) -> dict[str, Any]:
    gagnes = sum(1 for s in selections if str(s.get("statut") or "").upper() == "WON")
    perdus = sum(1 for s in selections if str(s.get("statut") or "").upper() == "LOST")
    annules = sum(1 for s in selections if str(s.get("statut") or "").upper() == "VOID")
    en_attente = len(selections) - gagnes - perdus - annules
    actifs = len(selections) - annules

    if perdus > 0:
        statut = "LOST"
        statut_label = f"✕ PERDU ({gagnes}/{len(selections)} validés · {perdus} perdu{'s' if perdus > 1 else ''})"
    elif actifs > 0 and gagnes == actifs:
        statut = "WON"
        statut_label = f"✓ VALIDÉ ({gagnes}/{len(selections)})"
    else:
        statut = "PENDING"
        statut_label = (
            f"⏳ EN COURS ({gagnes}/{len(selections)} validés)"
            if gagnes > 0
            else f"⏳ EN ATTENTE (0/{len(selections)})"
        )
    return {
        "statut": statut,
        "statut_label": statut_label,
        "gagnes": gagnes,
        "perdus": perdus,
        "en_attente": en_attente,
        "total_selections": len(selections),
    }


def _statut_leg_badge(statut: str, effective_status: str = "") -> str:
    st = str(statut or "PENDING").upper()
    if st == "WON":
        return "✓ VALIDÉ"
    if st == "LOST":
        return "✕ PERDU"
    if st == "VOID":
        return "⊘ ANNULÉ"
    if str(effective_status or "").upper() == "LIVE":
        return "🔴 EN DIRECT"
    return "⏳ EN ATTENTE"


def _evaluate_leg_from_score(
    choix: str,
    team1: str,
    team2: str,
    s1: int | None,
    s2: int | None,
) -> str | None:
    """Évalue automatiquement un choix de coupon (WON/LOST/VOID) dès que le score final est connu."""
    if not isinstance(s1, int) or isinstance(s1, bool) or not isinstance(s2, int) or isinstance(s2, bool):
        return None
    label = str(choix or "").strip()
    low = label.casefold()
    t1_low = str(team1 or "").strip().casefold()
    t2_low = str(team2 or "").strip().casefold()
    total = s1 + s2

    # 1. Chaque équipe va marquer (BTTS)
    if "chaque équipe va marquer" in low or "les deux équipes marquent" in low or "btts" in low:
        both = s1 > 0 and s2 > 0
        if "+ total" in low or "plus de" in low or "moins de" in low:
            m_line = re.search(r"([0-9]+(?:[.,][0-9]+)?)", low)
            if m_line:
                line = float(m_line.group(1).replace(",", "."))
                want_yes = "oui" in low
                if "plus de" in low:
                    ok = (both if want_yes else (not both)) and (total > line)
                    return "WON" if ok else "LOST"
                if "moins de" in low:
                    ok = (both if want_yes else (not both)) and (total < line)
                    return "WON" if ok else "LOST"
        if "non" in low:
            return "WON" if not both else "LOST"
        if "oui" in low:
            return "WON" if both else "LOST"

    # 2. Gagne sans prendre de but (Clean sheet)
    if "sans prendre de but" in low:
        want_no = low.endswith("non") or ": non" in low
        is_t1 = bool(t1_low) and t1_low in low
        is_t2 = bool(t2_low) and t2_low in low
        if is_t1 and not is_t2:
            won_cs = s1 > s2 and s2 == 0
            return ("WON" if not won_cs else "LOST") if want_no else ("WON" if won_cs else "LOST")
        if is_t2 and not is_t1:
            won_cs = s2 > s1 and s1 == 0
            return ("WON" if not won_cs else "LOST") if want_no else ("WON" if won_cs else "LOST")

    # 3. Total équipe individuelle : ex. "Total Crystal Palace : (2) Moins de"
    if low.startswith("total ") and (":" in low):
        m_line = re.search(r"([0-9]+(?:[.,][0-9]+)?)", low)
        if m_line:
            line = float(m_line.group(1).replace(",", "."))
            target_score: int | None = None
            if t1_low and t1_low in low and (not t2_low or t2_low not in low):
                target_score = s1
            elif t2_low and t2_low in low and (not t1_low or t1_low not in low):
                target_score = s2
            elif low.startswith("total :"):
                target_score = total
            if target_score is not None:
                if "plus de" in low or "over" in low:
                    if target_score == line:
                        return "VOID"
                    return "WON" if target_score > line else "LOST"
                if "moins de" in low or "under" in low:
                    if target_score == line:
                        return "VOID"
                    return "WON" if target_score < line else "LOST"

    # 4. Total global (Plus de / Moins de X buts / points)
    if ("plus de" in low or "moins de" in low) and "mi-temps" not in low:
        m_line = re.search(r"([0-9]+(?:[.,][0-9]+)?)", low)
        if m_line:
            line = float(m_line.group(1).replace(",", "."))
            if "plus de" in low:
                if total == line:
                    return "VOID"
                return "WON" if total > line else "LOST"
            if "moins de" in low:
                if total == line:
                    return "VOID"
                return "WON" if total < line else "LOST"

    # 5. Handicap équipe : ex. "Handicap Madura United (+2.5)"
    if "handicap" in low:
        m_h = re.search(r"\(([+-]?[0-9]+(?:[.,][0-9]+)?)\)", low)
        if m_h:
            hcap = float(m_h.group(1).replace(",", "."))
            if t1_low and t1_low in low and (not t2_low or t2_low not in low):
                diff = (s1 + hcap) - s2
                return "VOID" if diff == 0 else ("WON" if diff > 0 else "LOST")
            if t2_low and t2_low in low and (not t1_low or t1_low not in low):
                diff = (s2 + hcap) - s1
                return "VOID" if diff == 0 else ("WON" if diff > 0 else "LOST")

    # 6. Double chance : 1X, X2, 12, "ou Nul"
    if label.upper() == "12" or "double chance : 12" in low:
        return "WON" if s1 != s2 else "LOST"
    if label.upper() == "1X" or "double chance : 1x" in low or (t1_low and f"{t1_low} ou nul" in low):
        return "WON" if s1 >= s2 else "LOST"
    if label.upper() == "X2" or "double chance : x2" in low or (t2_low and f"{t2_low} ou nul" in low):
        return "WON" if s2 >= s1 else "LOST"

    # 7. Match nul / 1X2
    if "match nul" in low or label.upper() in ("X", "NUL"):
        return "WON" if s1 == s2 else "LOST"
    if low.startswith("1x2") or label.upper() in ("1", "2"):
        if label.upper() == "1" or (t1_low and t1_low in low and (not t2_low or t2_low not in low)):
            return "WON" if s1 > s2 else "LOST"
        if label.upper() == "2" or (t2_low and t2_low in low and (not t1_low or t1_low not in low)):
            return "WON" if s2 > s1 else "LOST"

    return None


def _coupon(
    nom: str,
    icone: str,
    desc: str,
    selections: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not selections:
        return None
    proba = 1.0
    cote = 1.0
    for selection in selections:
        proba *= selection["proba"]
        cote *= selection["cote"]
    suivi = _calculer_statut_coupon(selections)
    return {
        "nom": nom,
        "icone": icone,
        "desc": desc,
        "selections": selections,
        "proba": proba,
        "cote": cote,
        "estimee": any(selection["estimee"] for selection in selections),
        **suivi,
    }


def construire(
    preds: list[dict[str, Any]],
    *,
    rotation_offset: int = 0,
) -> list[dict[str, Any]]:
    """Construit jusqu'à quatre coupons distincts depuis les pronostics actuels."""
    selections = [
        selection
        for selection in (
            _selection(prediction, double_chance=True)
            for prediction in preds
        )
        if selection is not None
    ]
    # Dédupliquer par game_id (1 seule sélection max par match dans les coupons actifs)
    dedup: dict[str, dict[str, Any]] = {}
    for sel in selections:
        gid = str(sel.get("game_id") or sel.get("titre") or "")
        if gid not in dedup or sel["proba"] > dedup[gid]["proba"]:
            dedup[gid] = sel
    selections = list(dedup.values())

    base = [selection for selection in selections if selection["fiable"]] or selections
    base.sort(key=lambda selection: (-selection["proba"], str(selection.get("game_id") or "")))
    if rotation_offset > 0 and len(base) > 2:
        shift = rotation_offset % len(base)
        base = base[shift:] + base[:shift]

    sur = []
    for seuil in (0.70, 0.62, 0.55, 0.0):
        sur = [selection for selection in base if selection["proba"] >= seuil][:3]
        if len(sur) >= 2 or seuil == 0.0:
            break

    sur_ids = {str(s.get("game_id") or s.get("titre")) for s in sur}
    reste = [selection for selection in base if str(selection.get("game_id") or selection.get("titre")) not in sur_ids]
    equi = [selection for selection in reste if 0.50 <= selection["proba"] < 0.78][:4]
    if not equi:
        equi = reste[:4]

    vals = sorted(
        (selection for selection in selections if selection["value"]),
        key=lambda selection: -(selection["proba"] * selection["cote"]),
    )
    if rotation_offset > 0 and len(vals) > 2:
        shift = rotation_offset % len(vals)
        vals = vals[shift:] + vals[:shift]
    vals = vals[:3]

    # Coupon Spécial Matchs Nuls (X) — Football à forte cote combinée
    nuls = sorted(
        (
            selection
            for selection in selections
            if selection.get("sport") == "football"
            and (
                "match nul" in str(selection.get("choix") or "").casefold()
                or str(selection.get("choix") or "").strip().upper() in ("X", "NUL")
            )
        ),
        key=lambda selection: -selection["proba"],
    )[:6]

    coupons = [
        _coupon("Coupon SÛR", "🛡️", "Les sélections les plus probables du moment", sur),
        _coupon("Coupon ÉQUILIBRÉ", "⚖️", "Risque maîtrisé, cote combinée plus élevée", equi),
        _coupon("Coupon VALUE", "💎", "Cotes jugées généreuses par Terminat-AI", vals),
        _coupon("Coupon SPÉCIAL NULS (X)", "🎯", "Combiné Matchs Nuls (X) à forte cote", nuls),
    ]
    return [coupon for coupon in coupons if coupon is not None]


def depuis_historique(
    rows: list[dict[str, Any]],
    *,
    include_settled: bool = False,
    exclude_game_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Convertit les lignes sent_predictions du dashboard en prédictions coupons (sans matchs expirés)."""
    preds: list[dict[str, Any]] = []
    now_ts = time.time()
    excluded = exclude_game_ids or set()
    for row in rows:
        gid = str(row.get("game_id") or "")
        if gid and gid in excluded:
            continue
        pred_status = str(row.get("prediction_status") or "PENDING").upper()
        eff_status = str(row.get("effective_status") or row.get("match_status") or "PRE-MATCH").upper()
        if not include_settled:
            if pred_status != "PENDING":
                continue
            if eff_status not in ("LIVE", "PRE-MATCH"):
                continue
            raw_start = row.get("start_ts")
            if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool) and raw_start > 1_000_000_000:
                st_val = float(raw_start) / 1000.0 if raw_start > 100_000_000_000 else float(raw_start)
                # Exclut les matchs pré-match déjà passés depuis plus de 3 h (évite de recycler de vieux matchs morts)
                if eff_status != "LIVE" and st_val < now_ts - 3 * 3600:
                    continue
        confidence = max(0.0, min(1.0, float(row.get("confidence_pct") or 0) / 100))
        if confidence <= 0:
            continue
        sport_name = str(row.get("sport_name") or "").casefold()
        sport_id_raw = row.get("sport_id")
        if "tennis" in sport_name or sport_id_raw in (5, "5"):
            continue
        sport = (
            "hockey"
            if ("hockey" in sport_name or "glace" in sport_name or sport_id_raw in (2, "2"))
            else "basket"
            if ("basket" in sport_name or sport_id_raw in (3, 4, "3", "4"))
            else "football"
        )
        sport_slug = "basketball" if sport == "basket" else sport
        team1 = str(row.get("team1") or "Équipe 1")
        team2 = str(row.get("team2") or "Équipe 2")
        market = str(row.get("market_label") or "Sélection")
        choice = market
        odds = float(row.get("odds") or 0)
        is_value = odds >= 1.65 and confidence >= 0.55
        t1_api = row.get("team1_logo_api") or build_team_logo_api_path(
            team1,
            sport=sport_slug,
            logo_id=row.get("team1_logo_id"),
            logo_url=row.get("team1_logo_url"),
        )
        t2_api = row.get("team2_logo_api") or build_team_logo_api_path(
            team2,
            sport=sport_slug,
            logo_id=row.get("team2_logo_id"),
            logo_url=row.get("team2_logo_url"),
        )
        preds.append(
            {
                "id": row.get("id"),
                "game_id": row.get("game_id"),
                "titre": f"{team1} vs {team2}",
                "team1": team1,
                "team2": team2,
                "team1_logo_id": row.get("team1_logo_id"),
                "team2_logo_id": row.get("team2_logo_id"),
                "team1_logo_url": row.get("team1_logo_url"),
                "team2_logo_url": row.get("team2_logo_url"),
                "team1_logo_api": t1_api,
                "team2_logo_api": t2_api,
                "sport": sport,
                "date": str(row.get("start_time") or row.get("sent_at") or ""),
                "start_ts": row.get("start_ts"),
                "start_time": row.get("start_time"),
                "competition": str(row.get("league_name") or row.get("match_number") or ""),
                "probas": {choice: confidence},
                "cotes": {choice: odds},
                "fiable": confidence >= 0.58,
                "value_bet": choice if is_value else None,
                "prediction_status": pred_status,
                "effective_status": eff_status,
                "final_score1": row.get("final_score1") if row.get("final_score1") is not None else row.get("m_score1"),
                "final_score2": row.get("final_score2") if row.get("final_score2") is not None else row.get("m_score2"),
                "current_score1": row.get("current_score1"),
                "current_score2": row.get("current_score2"),
            }
        )
    return preds


def _build_draw_coupon_from_db(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Détecte les matchs Football équilibrés (profil nul X) depuis les cotes 1xBet actives."""
    try:
        rows = conn.execute(
            """
            SELECT mh.game_id, mh.team1, mh.team2, mh.team1_logo_id, mh.team2_logo_id,
                   mh.team1_logo_url, mh.team2_logo_url, mh.status, mh.league_name,
                   mh.current_score1, mh.current_score2, mh.start_ts,
                   rm.event_type, rm.odds
            FROM matches_history mh
            JOIN regulation_markets_history rm ON rm.game_id = mh.game_id
            WHERE mh.status IN ('PRE-MATCH', 'LIVE')
              AND mh.updated_at >= datetime('now', '-30 minutes')
              AND COALESCE(mh.sport_id, 1) = 1
              AND rm.group_id = 1
              AND rm.event_type IN (1, 2, 3)
              AND rm.odds > 1.05
            ORDER BY mh.updated_at DESC
            LIMIT 600
            """
        ).fetchall()
    except sqlite3.Error:
        return None

    by_game: dict[str, dict[str, Any]] = {}
    for (
        gid, t1, t2, l1_id, l2_id, l1_url, l2_url, st, league, c1, c2, sts, et, odds
    ) in rows:
        entry = by_game.setdefault(
            str(gid),
            {
                "game_id": str(gid),
                "team1": str(t1 or "Équipe 1"),
                "team2": str(t2 or "Équipe 2"),
                "team1_logo_id": l1_id,
                "team2_logo_id": l2_id,
                "team1_logo_url": l1_url,
                "team2_logo_url": l2_url,
                "status": str(st or "PRE-MATCH").upper(),
                "league_name": str(league or ""),
                "current_score1": c1,
                "current_score2": c2,
                "start_ts": sts,
                "odds": {},
            },
        )
        if int(et) not in entry["odds"]:
            entry["odds"][int(et)] = float(odds)

    candidates: list[dict[str, Any]] = []
    for entry in by_game.values():
        o = entry["odds"]
        if 1 not in o or 2 not in o or 3 not in o:
            continue
        o1, ox, o2 = o[1], o[2], o[3]
        if not (2.55 <= ox <= 3.70):
            continue
        inv_sum = (1.0 / o1) + (1.0 / ox) + (1.0 / o2)
        if inv_sum <= 0:
            continue
        p1 = (1.0 / o1) / inv_sum
        px = (1.0 / ox) / inv_sum
        p2 = (1.0 / o2) / inv_sum
        # Match équilibré : faible écart entre domicile et extérieur + forte proba de nul
        if abs(p1 - p2) > 0.14 or px < 0.27:
            continue
        t1_api = build_team_logo_api_path(
            entry["team1"],
            sport="football",
            logo_id=entry["team1_logo_id"],
            logo_url=entry["team1_logo_url"],
        )
        t2_api = build_team_logo_api_path(
            entry["team2"],
            sport="football",
            logo_id=entry["team2_logo_id"],
            logo_url=entry["team2_logo_url"],
        )
        candidates.append(
            {
                "id": None,
                "game_id": entry["game_id"],
                "titre": f"{entry['team1']} vs {entry['team2']}",
                "team1": entry["team1"],
                "team2": entry["team2"],
                "team1_logo_id": entry["team1_logo_id"],
                "team2_logo_id": entry["team2_logo_id"],
                "team1_logo_url": entry["team1_logo_url"],
                "team2_logo_url": entry["team2_logo_url"],
                "team1_logo_api": t1_api,
                "team2_logo_api": t2_api,
                "sport": "football",
                "date": "",
                "start_ts": entry.get("start_ts"),
                "start_time": None,
                "competition": entry["league_name"],
                "choix": "1X2 : Match nul (X)",
                "proba": round(px, 4),
                "cote": round(ox, 3),
                "estimee": False,
                "fiable": True,
                "value": True,
                "statut": "PENDING",
                "effective_status": entry["status"],
                "final_score1": None,
                "final_score2": None,
                "current_score1": entry["current_score1"],
                "current_score2": entry["current_score2"],
            }
        )

    candidates.sort(key=lambda item: -item["proba"])
    selected = candidates[:6]
    if len(selected) < 2:
        return None
    return _coupon(
        "Coupon SPÉCIAL NULS (X)",
        "🎯",
        "Combiné Matchs Nuls (X) — duels Football équilibrés à forte cote",
        selected,
    )


def _ensure_coupons_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coupons_history (
            coupon_key TEXT PRIMARY KEY,
            coupon_date TEXT NOT NULL,
            nom TEXT NOT NULL,
            icone TEXT NOT NULL,
            desc TEXT NOT NULL,
            legs_json TEXT NOT NULL,
            cote REAL NOT NULL,
            proba REAL NOT NULL,
            estimee INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            statut TEXT NOT NULL DEFAULT 'PENDING',
            version INTEGER NOT NULL DEFAULT 1,
            settled_at TEXT,
            replaced_flag INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(coupons_history)").fetchall()}
    migrations = (
        ("is_active", "ALTER TABLE coupons_history ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"),
        ("statut", "ALTER TABLE coupons_history ADD COLUMN statut TEXT NOT NULL DEFAULT 'PENDING'"),
        ("version", "ALTER TABLE coupons_history ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
        ("settled_at", "ALTER TABLE coupons_history ADD COLUMN settled_at TEXT"),
        ("replaced_flag", "ALTER TABLE coupons_history ADD COLUMN replaced_flag INTEGER NOT NULL DEFAULT 0"),
    )
    for col_name, ddl in migrations:
        if col_name not in cols:
            conn.execute(ddl)


def _load_fresh_approved_from_db(
    conn: sqlite3.Connection,
    *,
    exclude_game_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Récupère les analyses IA approuvées sur matchs actifs (PRE-MATCH/LIVE) non expirés."""
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "ai_analysis_history" not in tables or "matches_history" not in tables:
        return []
    now_ts = int(time.time())
    excluded = exclude_game_ids or set()
    try:
        rows = conn.execute(
            """
            SELECT ah.game_id, mh.team1, mh.team2, mh.team1_logo_id, mh.team2_logo_id,
                   mh.team1_logo_url, mh.team2_logo_url, mh.sport_id, mh.sport_name,
                   mh.league_name, mh.status, mh.start_ts, mh.current_score1, mh.current_score2,
                   ah.market_label, ah.odds, ah.confidence_pct
            FROM ai_analysis_history ah
            JOIN matches_history mh ON mh.game_id = ah.game_id
            WHERE ah.approved = 1
              AND mh.status IN ('PRE-MATCH', 'LIVE')
              AND mh.updated_at >= datetime('now', '-60 minutes')
              AND (mh.status = 'LIVE' OR mh.start_ts IS NULL OR mh.start_ts >= ?)
              AND COALESCE(mh.sport_id, 1) IN (1, 2, 3, 4)
              AND COALESCE(ah.odds, 0) > 1.10
              AND COALESCE(ah.confidence_pct, 0) >= 55.0
            ORDER BY ah.id DESC
            LIMIT 80
            """,
            (now_ts - 3 * 3600,),
        ).fetchall()
    except sqlite3.Error:
        return []

    seen: set[str] = set()
    preds: list[dict[str, Any]] = []
    for (
        gid, t1, t2, l1_id, l2_id, l1_url, l2_url, sid, sname, league,
        mst, sts, c1, c2, market, odds, conf_pct
    ) in rows:
        gid_s = str(gid or "")
        if not gid_s or gid_s in seen or gid_s in excluded:
            continue
        seen.add(gid_s)
        sname_l = str(sname or "").casefold()
        if "tennis" in sname_l:
            continue
        sport = (
            "hockey" if (sid == 2 or "hockey" in sname_l or "glace" in sname_l)
            else "basket" if (sid in (3, 4) or "basket" in sname_l)
            else "football"
        )
        sport_slug = "basketball" if sport == "basket" else sport
        team1 = str(t1 or "Équipe 1")
        team2 = str(t2 or "Équipe 2")
        choice = str(market or "Sélection")
        conf = max(0.0, min(1.0, float(conf_pct or 0.0) / 100.0))
        odds_f = float(odds or 0.0)
        t1_api = build_team_logo_api_path(team1, sport=sport_slug, logo_id=l1_id, logo_url=l1_url)
        t2_api = build_team_logo_api_path(team2, sport=sport_slug, logo_id=l2_id, logo_url=l2_url)
        preds.append(
            {
                "id": None,
                "game_id": gid_s,
                "titre": f"{team1} vs {team2}",
                "team1": team1,
                "team2": team2,
                "team1_logo_id": l1_id,
                "team2_logo_id": l2_id,
                "team1_logo_url": l1_url,
                "team2_logo_url": l2_url,
                "team1_logo_api": t1_api,
                "team2_logo_api": t2_api,
                "sport": sport,
                "date": "",
                "start_ts": sts,
                "start_time": None,
                "competition": str(league or ""),
                "probas": {choice: conf},
                "cotes": {choice: odds_f},
                "fiable": conf >= 0.58,
                "value_bet": choice if (odds_f >= 1.65 and conf >= 0.55) else None,
                "prediction_status": "PENDING",
                "effective_status": str(mst or "PRE-MATCH").upper(),
                "final_score1": None,
                "final_score2": None,
                "current_score1": c1,
                "current_score2": c2,
            }
        )
    return preds


def _refresh_leg_status(
    conn: sqlite3.Connection,
    leg: dict[str, Any],
    history_by_id: dict[int, dict[str, Any]],
    history_by_game_market: dict[tuple[str, str], dict[str, Any]],
    has_pred_results_db: bool,
) -> dict[str, Any]:
    """Met à jour et règle chaque sélection d'un coupon (VALIDÉ / PERDU / EN DIRECT / EN ATTENTE)."""
    leg_copy = dict(leg)
    gid = str(leg_copy.get("game_id") or "")
    choix = str(leg_copy.get("choix") or "")
    pred_id = leg_copy.get("id")

    # 1. Priorité absolue à prediction_results_db (règlement auto + manuel)
    if has_pred_results_db:
        row_pr = None
        if isinstance(pred_id, int):
            row_pr = conn.execute(
                """
                SELECT raw_status, final_score1, final_score2
                FROM prediction_results_db
                WHERE prediction_id = ?
                LIMIT 1
                """,
                (pred_id,),
            ).fetchone()
        if row_pr is None and gid and choix:
            row_pr = conn.execute(
                """
                SELECT raw_status, final_score1, final_score2
                FROM prediction_results_db
                WHERE game_id = ? AND market_label = ?
                ORDER BY prediction_id DESC LIMIT 1
                """,
                (gid, choix),
            ).fetchone()
        if row_pr is not None and str(row_pr[0] or "").upper() in ("WON", "LOST", "VOID"):
            leg_copy["statut"] = str(row_pr[0]).upper()
            if row_pr[1] is not None:
                leg_copy["final_score1"] = row_pr[1]
            if row_pr[2] is not None:
                leg_copy["final_score2"] = row_pr[2]
            leg_copy["effective_status"] = "FINISHED"

    # 2. Croisement avec l'historique sent_predictions
    matched = history_by_id.get(pred_id) if isinstance(pred_id, int) else None
    if matched is None and gid:
        matched = history_by_game_market.get((gid, choix))
    if matched is not None:
        m_st = str(matched.get("prediction_status") or "PENDING").upper()
        if str(leg_copy.get("statut") or "PENDING").upper() == "PENDING" and m_st in ("WON", "LOST", "VOID"):
            leg_copy["statut"] = m_st
        if str(leg_copy.get("statut") or "PENDING").upper() == "PENDING":
            leg_copy["effective_status"] = str(matched.get("effective_status") or "PRE-MATCH").upper()
        if leg_copy.get("final_score1") is None:
            leg_copy["final_score1"] = matched.get("final_score1") if matched.get("final_score1") is not None else matched.get("m_score1")
        if leg_copy.get("final_score2") is None:
            leg_copy["final_score2"] = matched.get("final_score2") if matched.get("final_score2") is not None else matched.get("m_score2")
        leg_copy["current_score1"] = matched.get("current_score1")
        leg_copy["current_score2"] = matched.get("current_score2")
        if matched.get("team1_logo_api"):
            leg_copy["team1_logo_api"] = matched["team1_logo_api"]
        if matched.get("team2_logo_api"):
            leg_copy["team2_logo_api"] = matched["team2_logo_api"]
    elif gid:
        row_sp = conn.execute(
            """
            SELECT sp.id, sp.prediction_status, sp.final_score1, sp.final_score2,
                   mh.status, mh.current_score1, mh.current_score2,
                   mh.final_score1 AS m_s1, mh.final_score2 AS m_s2
            FROM sent_predictions sp
            LEFT JOIN matches_history mh ON mh.game_id = sp.game_id
            WHERE sp.game_id = ? AND sp.market_label = ?
            ORDER BY sp.id DESC LIMIT 1
            """,
            (gid, choix),
        ).fetchone()
        if row_sp is not None:
            if leg_copy.get("id") is None and row_sp[0] is not None:
                leg_copy["id"] = int(row_sp[0])
            sp_st = str(row_sp[1] or "PENDING").upper()
            if str(leg_copy.get("statut") or "PENDING").upper() == "PENDING" and sp_st in ("WON", "LOST", "VOID"):
                leg_copy["statut"] = sp_st
            if leg_copy.get("final_score1") is None:
                leg_copy["final_score1"] = row_sp[2] if row_sp[2] is not None else row_sp[7]
            if leg_copy.get("final_score2") is None:
                leg_copy["final_score2"] = row_sp[3] if row_sp[3] is not None else row_sp[8]
            if str(leg_copy.get("statut") or "PENDING").upper() == "PENDING":
                leg_copy["effective_status"] = str(row_sp[4] or "PRE-MATCH").upper()
            leg_copy["current_score1"] = row_sp[5]
            leg_copy["current_score2"] = row_sp[6]

    # 3. Vérification directe dans matches_history + évaluation auto du pari si match FINISHED avec score
    if gid and str(leg_copy.get("statut") or "PENDING").upper() == "PENDING":
        row_mh = conn.execute(
            """
            SELECT status, final_score1, final_score2, current_score1, current_score2, start_ts
            FROM matches_history
            WHERE game_id = ?
            LIMIT 1
            """,
            (gid,),
        ).fetchone()
        if row_mh is not None:
            mh_st = str(row_mh[0] or "PRE-MATCH").upper()
            leg_copy["effective_status"] = mh_st
            if row_mh[1] is not None:
                leg_copy["final_score1"] = row_mh[1]
            if row_mh[2] is not None:
                leg_copy["final_score2"] = row_mh[2]
            leg_copy["current_score1"] = row_mh[3]
            leg_copy["current_score2"] = row_mh[4]
            if row_mh[5] is not None and leg_copy.get("start_ts") is None:
                leg_copy["start_ts"] = row_mh[5]
            if mh_st == "FINISHED" and isinstance(row_mh[1], int) and isinstance(row_mh[2], int):
                evaluated = _evaluate_leg_from_score(
                    choix,
                    str(leg_copy.get("team1") or ""),
                    str(leg_copy.get("team2") or ""),
                    row_mh[1],
                    row_mh[2],
                )
                if evaluated in ("WON", "LOST", "VOID"):
                    leg_copy["statut"] = evaluated

    # 4. Garantir des URLs de logos propres + badge explicite
    sport_slug = "basketball" if leg_copy.get("sport") == "basket" else str(leg_copy.get("sport") or "football")
    if not leg_copy.get("team1_logo_api") and leg_copy.get("team1"):
        leg_copy["team1_logo_api"] = build_team_logo_api_path(
            str(leg_copy["team1"]),
            sport=sport_slug,
            logo_id=leg_copy.get("team1_logo_id"),
            logo_url=leg_copy.get("team1_logo_url"),
        )
    if not leg_copy.get("team2_logo_api") and leg_copy.get("team2"):
        leg_copy["team2_logo_api"] = build_team_logo_api_path(
            str(leg_copy["team2"]),
            sport=sport_slug,
            logo_id=leg_copy.get("team2_logo_id"),
            logo_url=leg_copy.get("team2_logo_url"),
        )
    leg_copy["statut"] = str(leg_copy.get("statut") or "PENDING").upper()
    leg_copy["statut_badge"] = _statut_leg_badge(
        leg_copy["statut"], str(leg_copy.get("effective_status") or "")
    )
    return leg_copy


def _coupon_legs_expired(legs: list[dict[str, Any]], now_ts: float) -> bool:
    """True si toutes les sélections en attente d'un coupon portent sur des matchs passés depuis > 4 h."""
    if not legs:
        return True
    pending_legs = [l for l in legs if str(l.get("statut") or "PENDING").upper() == "PENDING"]
    if not pending_legs:
        return False
    for l in pending_legs:
        if str(l.get("effective_status") or "").upper() == "LIVE":
            return False
        raw_st = l.get("start_ts")
        if isinstance(raw_st, (int, float)) and not isinstance(raw_st, bool) and raw_st > 1_000_000_000:
            st_val = float(raw_st) / 1000.0 if raw_st > 100_000_000_000 else float(raw_st)
            if st_val >= now_ts - 4 * 3600:
                return False
        else:
            return False
    return True


def construire_avec_suivi(
    history: list[dict[str, Any]],
    db_path: Path | str | None = None,
    *,
    force_rotate: bool = False,
) -> list[dict[str, Any]]:
    """Construit, règle automatiquement chaque match (VALIDÉ/PERDU) et remplace les coupons terminés ou sur demande."""
    target_db = Path(db_path or HISTORY_DB_PATH)
    now_dt = datetime.now()
    today_key = now_dt.strftime("%Y-%m-%d")
    yesterday_key = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    now_ts = time.time()

    if not target_db.exists():
        active_preds = depuis_historique(history, include_settled=False)
        return construire(active_preds)

    # 1. Règlement automatique multi-sources (throttlé 45s) + synchronisation BDD avant mise à jour des coupons
    try:
        from auto_result_settler import auto_reconcile_pending_results

        auto_reconcile_pending_results(str(target_db), force=False)
    except Exception:
        pass

    try:
        from collector import MatchHistoryRepository

        repo = MatchHistoryRepository(target_db)
        try:
            repo.sync_settled_predictions_db()
        finally:
            repo.close()
    except Exception:
        pass

    history_by_id = {
        int(row["id"]): row
        for row in history
        if isinstance(row.get("id"), int)
    }
    history_by_game_market = {
        (str(row.get("game_id") or ""), str(row.get("market_label") or "")): row
        for row in history
    }

    active_coupons: list[dict[str, Any]] = []
    settled_coupons: list[dict[str, Any]] = []
    try:
        with closing(sqlite3.connect(str(target_db), timeout=5)) as conn, conn:
            _ensure_coupons_schema(conn)
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            has_pred_results_db = "prediction_results_db" in tables

            # 2. Mettre à jour tous les coupons récents (Hier & Aujourd'hui + tout coupon encore actif ou PENDING)
            saved_rows = conn.execute(
                """
                SELECT coupon_key, coupon_date, nom, icone, desc,
                       legs_json, cote, proba, estimee, is_active,
                       statut, version, settled_at, replaced_flag, created_at
                FROM coupons_history
                WHERE is_active = 1
                   OR (coupon_date >= ? AND (COALESCE(replaced_flag, 0) = 0 OR statut = 'PENDING'))
                ORDER BY is_active DESC, coupon_date DESC, created_at DESC
                LIMIT 24
                """,
                (yesterday_key,),
            ).fetchall()

            used_active_game_ids: set[str] = set()
            used_settled_game_ids: set[str] = set()
            active_names_today: set[str] = set()
            max_version_by_name: dict[str, int] = {}

            for (
                ckey, cdate, nom, icone, desc, legs_json, cote, proba, estimee,
                is_active_db, prev_statut, version_db, settled_at_db, replaced_db, created_at
            ) in saved_rows:
                try:
                    legs = json.loads(legs_json)
                except Exception:
                    continue
                if not isinstance(legs, list) or not legs:
                    continue

                ver = int(version_db or 1)
                if cdate == today_key:
                    max_version_by_name[nom] = max(max_version_by_name.get(nom, 0), ver)

                updated_legs = [
                    _refresh_leg_status(
                        conn, leg, history_by_id, history_by_game_market, has_pred_results_db
                    )
                    for leg in legs
                    if isinstance(leg, dict)
                ]
                suivi = _calculer_statut_coupon(updated_legs)
                new_statut = suivi["statut"]
                new_is_active = int(bool(is_active_db))
                new_replaced = int(bool(replaced_db))
                new_settled_at = settled_at_db

                # Si un coupon (actif ou expiré PENDING) est désormais VALIDÉ ou PERDU -> archiver dans le Bilan & le rendre visible !
                if new_statut in ("WON", "LOST"):
                    new_is_active = 0
                    new_replaced = 0
                    if not new_settled_at:
                        new_settled_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                # Si un coupon actif est d'hier ou a tous ses matchs expirés -> archiver pour laisser place à du neuf
                elif new_is_active == 1 and (cdate < today_key or _coupon_legs_expired(updated_legs, now_ts)):
                    new_is_active = 0
                    if suivi["gagnes"] == 0 and suivi["perdus"] == 0:
                        new_replaced = 1
                # Si l'utilisateur demande explicitement de CHANGER les coupons -> archiver les actifs actuels
                elif force_rotate and new_is_active == 1:
                    new_is_active = 0
                    if suivi["gagnes"] == 0 and suivi["perdus"] == 0:
                        new_replaced = 1

                conn.execute(
                    """
                    UPDATE coupons_history
                    SET legs_json = ?, statut = ?, is_active = ?, settled_at = ?, replaced_flag = ?
                    WHERE coupon_key = ?
                    """,
                    (
                        json.dumps(updated_legs, ensure_ascii=False),
                        new_statut,
                        new_is_active,
                        new_settled_at,
                        new_replaced,
                        ckey,
                    ),
                )

                day_bucket = (
                    "Aujourd'hui" if cdate == today_key
                    else ("Hier" if cdate == yesterday_key else "Archive BDD")
                )
                coupon_obj = {
                    "coupon_key": ckey,
                    "date": cdate,
                    "day_bucket": day_bucket,
                    "nom": nom,
                    "icone": icone,
                    "desc": desc,
                    "selections": updated_legs,
                    "cote": float(cote),
                    "proba": float(proba),
                    "estimee": bool(estimee),
                    "is_active": bool(new_is_active),
                    "version": ver,
                    "settled_at": new_settled_at,
                    "created_at": created_at,
                    **suivi,
                }
                for l in updated_legs:
                    if l.get("game_id"):
                        if new_is_active == 1:
                            used_active_game_ids.add(str(l["game_id"]))
                        else:
                            used_settled_game_ids.add(str(l["game_id"]))

                if new_is_active == 1:
                    active_coupons.append(coupon_obj)
                    if cdate == today_key:
                        active_names_today.add(nom)
                elif new_replaced == 0 and cdate >= yesterday_key and (
                    new_statut in ("WON", "LOST") or suivi["gagnes"] > 0 or suivi["perdus"] > 0
                ):
                    settled_coupons.append(coupon_obj)

            # 3. Générer de NOUVEAUX coupons actifs s'il manque des slots ou si rotation demandée
            need_fresh = force_rotate or len(active_coupons) < 3
            if need_fresh:
                # D'abord en évitant les matchs déjà utilisés dans les coupons précédents
                avoid_ids = used_active_game_ids | used_settled_game_ids
                fresh_preds = depuis_historique(
                    history, include_settled=False, exclude_game_ids=avoid_ids
                )
                db_preds = _load_fresh_approved_from_db(conn, exclude_game_ids=avoid_ids)
                known_gids = {str(p.get("game_id") or "") for p in fresh_preds}
                for dp in db_preds:
                    if str(dp.get("game_id") or "") not in known_gids:
                        fresh_preds.append(dp)
                        known_gids.add(str(dp.get("game_id") or ""))

                # Si le vivier inédit est trop petit, autoriser une combinaison renouvelée sur les matchs actifs à venir
                rotation_offset = max(max_version_by_name.values(), default=0) if force_rotate else 0
                if len(fresh_preds) < 2:
                    fresh_preds = depuis_historique(
                        history, include_settled=False, exclude_game_ids=used_active_game_ids
                    )
                    db_preds_all = _load_fresh_approved_from_db(conn, exclude_game_ids=used_active_game_ids)
                    known_gids = {str(p.get("game_id") or "") for p in fresh_preds}
                    for dp in db_preds_all:
                        if str(dp.get("game_id") or "") not in known_gids:
                            fresh_preds.append(dp)
                            known_gids.add(str(dp.get("game_id") or ""))

                new_coupons = construire(fresh_preds, rotation_offset=rotation_offset)
                for nc in new_coupons:
                    if nc["nom"] in active_names_today and not force_rotate:
                        continue
                    next_ver = max_version_by_name.get(nc["nom"], 0) + 1
                    max_version_by_name[nc["nom"]] = next_ver
                    ckey = f"{today_key}:{nc['nom']}:v{next_ver}"
                    # Si l'ancienne clé sans :vN existait déjà, s'assurer qu'elle est unique
                    while conn.execute(
                        "SELECT 1 FROM coupons_history WHERE coupon_key = ?", (ckey,)
                    ).fetchone():
                        next_ver += 1
                        ckey = f"{today_key}:{nc['nom']}:v{next_ver}"

                    # Enrichit les badges des sélections neuves
                    for sel in nc["selections"]:
                        sel["statut"] = str(sel.get("statut") or "PENDING").upper()
                        sel["statut_badge"] = _statut_leg_badge(
                            sel["statut"], str(sel.get("effective_status") or "")
                        )

                    conn.execute(
                        """
                        INSERT INTO coupons_history (
                            coupon_key, coupon_date, nom, icone, desc,
                            legs_json, cote, proba, estimee, is_active, statut, version
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'PENDING', ?)
                        """,
                        (
                            ckey,
                            today_key,
                            nc["nom"],
                            nc["icone"],
                            nc["desc"],
                            json.dumps(nc["selections"], ensure_ascii=False),
                            float(nc["cote"]),
                            float(nc["proba"]),
                            int(bool(nc["estimee"])),
                            next_ver,
                        ),
                    )
                    active_coupons.append(
                        {
                            "coupon_key": ckey,
                            "date": today_key,
                            "day_bucket": "Aujourd'hui",
                            "is_active": True,
                            "version": next_ver,
                            "settled_at": None,
                            "created_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                            **nc,
                        }
                    )
                    active_names_today.add(nc["nom"])
    except sqlite3.Error:
        return construire(depuis_historique(history, include_settled=False))

    # Toujours présenter : 1) Coupons actifs du moment, 2) Bilan des coupons réglés (Hier & Aujourd'hui)
    return [*active_coupons, *settled_coupons[:8]]


def rotate_coupons(
    history: list[dict[str, Any]],
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Archive/remplace les coupons actifs et génère un nouveau lot de coupons frais."""
    return construire_avec_suivi(history, db_path=db_path, force_rotate=True)


def settle_coupon_leg(
    coupon_key: str,
    leg_index: int,
    outcome: str,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Enregistre manuellement une sélection d'un coupon comme VALIDÉ (WON) ou PERDU (LOST) et synchronise la BDD."""
    norm_out = str(outcome or "").strip().upper()
    if norm_out not in ("WON", "LOST", "VOID"):
        raise ValueError("outcome doit valoir WON, LOST ou VOID")
    target_db = Path(db_path or HISTORY_DB_PATH)
    with closing(sqlite3.connect(str(target_db), timeout=5)) as conn, conn:
        _ensure_coupons_schema(conn)
        row = conn.execute(
            "SELECT legs_json, nom, is_active FROM coupons_history WHERE coupon_key = ?",
            (coupon_key,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Coupon introuvable : {coupon_key}")
        legs = json.loads(row[0])
        if not isinstance(legs, list) or not (0 <= leg_index < len(legs)):
            raise ValueError("Index de sélection invalide")
        leg = legs[leg_index]
        leg["statut"] = norm_out
        leg["effective_status"] = "FINISHED"
        leg["statut_badge"] = _statut_leg_badge(norm_out, "FINISHED")
        pred_id = leg.get("id")

        suivi = _calculer_statut_coupon(legs)
        new_statut = suivi["statut"]
        new_active = 0 if new_statut in ("WON", "LOST") else int(bool(row[2]))
        settled_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if new_statut in ("WON", "LOST") else None

        conn.execute(
            """
            UPDATE coupons_history
            SET legs_json = ?, statut = ?, is_active = ?, settled_at = COALESCE(?, settled_at)
            WHERE coupon_key = ?
            """,
            (
                json.dumps(legs, ensure_ascii=False),
                new_statut,
                new_active,
                settled_at,
                coupon_key,
            ),
        )

    # Synchronise aussi dans sent_predictions + prediction_results_db si un prediction_id est lié
    if isinstance(pred_id, int):
        try:
            from collector import MatchHistoryRepository

            repo = MatchHistoryRepository(target_db)
            try:
                repo.manual_settle_prediction(pred_id, norm_out)
            finally:
                repo.close()
        except Exception:
            pass

    return {
        "coupon_key": coupon_key,
        "leg_index": leg_index,
        "leg_outcome": norm_out,
        "coupon_statut": new_statut,
        "coupon_statut_label": suivi["statut_label"],
        "coupon_archived": new_active == 0,
    }


def telegram(coupons: list[dict[str, Any]]) -> list[str]:
    if not coupons:
        return ["🎟️ Aucun coupon possible aujourd'hui : pas assez de matchs analysés."]
    messages: list[str] = []
    for coupon in coupons:
        lines = [
            f"🎟️ {coupon['icone']} {coupon['nom']} ({datetime.now():%d/%m/%Y}) · {coupon.get('statut_label', '')}",
            coupon["desc"],
            "─" * 22,
        ]
        for index, selection in enumerate(coupon["selections"], 1):
            estimated = "~" if selection["estimee"] else ""
            badge = selection.get("statut_badge") or _statut_leg_badge(
                str(selection.get("statut") or "PENDING"),
                str(selection.get("effective_status") or ""),
            )
            lines.append(
                f"{index}. {ICONES.get(selection['sport'], '')} {selection['titre']} [{badge}]\n"
                f"   ➜ {selection['choix']} | cote {estimated}{selection['cote']:.2f}"
                f" | {selection['proba'] * 100:.0f}%"
            )
        lines.extend(
            [
                "─" * 22,
                f"💰 Cote totale : {'~' if coupon['estimee'] else ''}{coupon['cote']:.2f}",
                f"🎯 Chance estimée : {coupon['proba'] * 100:.0f}%",
            ]
        )
        if coupon["estimee"]:
            lines.append("ℹ️ Cote ~ estimée : vérifie la vraie cote avant de jouer.")
        lines.append(f"⚠️ {AVERTISSEMENT}")
        messages.append("\n".join(lines))
    return messages


CSS = """
:root{--bg:#f4f1ea;--carte:#fffdf8;--txt:#1d1b16;--doux:#6b665a;--bord:#d9d3c3;--vert:#1f7a4d;--or:#b8860b;--rouge:#b3412f}
@media(prefers-color-scheme:dark){:root{--bg:#14130f;--carte:#1d1c17;--txt:#f1ede2;--doux:#a39d8c;--bord:#35332a;--vert:#4cc38a;--or:#e0b54a;--rouge:#e5806e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.45 system-ui,Segoe UI,sans-serif;padding:20px 16px 40px}
.wrap{max-width:1040px;margin:auto}h1{font-size:22px;margin:0 0 4px}h3{margin:22px 0 10px;font-size:16px}.sous{color:var(--doux);margin:0 0 18px}
.grille{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:18px}
.ticket{background:var(--carte);border:1px solid var(--bord);border-radius:14px;overflow:hidden}
.ticket.won{border-color:var(--vert)}.ticket.lost{border-color:var(--rouge)}
.tete{padding:14px 16px;border-bottom:2px dashed var(--bord)}.ticket h2{margin:0;font-size:17px}.desc{color:var(--doux);font-size:13px}
.sel{padding:12px 16px;border-bottom:1px solid var(--bord)}.sel:last-of-type{border-bottom:0}
.m{font-weight:600}.c{color:var(--doux);font-size:12px}.l{display:flex;justify-content:space-between;align-items:center;margin-top:6px;gap:8px}
.choix{background:color-mix(in srgb,var(--vert) 14%,transparent);color:var(--vert);padding:3px 10px;border-radius:999px;font-weight:700;font-size:13px}
.cote{font-variant-numeric:tabular-nums;font-weight:700}.pc{color:var(--doux);font-size:12px}
.pied{background:color-mix(in srgb,var(--or) 10%,transparent);padding:14px 16px;display:flex;justify-content:space-between;border-top:2px dashed var(--bord)}
.gros{font-size:26px;font-weight:800;color:var(--or)}.p{font-size:12px;color:var(--doux)}
.note{padding:8px 16px 14px;font-size:12px;color:var(--rouge)}.avert{margin-top:22px;font-size:12px;color:var(--doux);text-align:center}
"""


def _render_ticket_html(coupon: dict[str, Any]) -> str:
    escape = html.escape
    st = str(coupon.get("statut") or "PENDING").upper()
    st_lbl = str(coupon.get("statut_label") or ("✓ VALIDÉ" if st == "WON" else "✕ PERDU" if st == "LOST" else "⏳ EN COURS"))
    st_col = "var(--vert)" if st == "WON" else ("var(--rouge)" if st == "LOST" else "var(--or)")
    cls = "won" if st == "WON" else ("lost" if st == "LOST" else "")
    sel_parts: list[str] = []
    for selection in coupon["selections"]:
        lst = str(selection.get("statut") or "PENDING").upper()
        lbadge = selection.get("statut_badge") or _statut_leg_badge(lst, str(selection.get("effective_status") or ""))
        lcol = "var(--vert)" if lst == "WON" else ("var(--rouge)" if lst == "LOST" else "var(--doux)")
        fs1, fs2 = selection.get("final_score1"), selection.get("final_score2")
        sc_txt = f" · Score {fs1}-{fs2}" if fs1 is not None and fs2 is not None else ""
        sel_parts.append(
            f'<div class="sel"><div class="m">{ICONES.get(selection["sport"], "")} {escape(selection["titre"])}</div>'
            f'<div class="c">{escape(selection["competition"])}{escape(sc_txt)} · <strong style="color:{lcol}">{escape(lbadge)}</strong></div>'
            f'<div class="l"><span class="choix">{escape(selection["choix"])}</span>'
            f'<span class="cote">{"~" if selection["estimee"] else ""}{selection["cote"]:.2f}</span>'
            f'<span class="pc">{selection["proba"] * 100:.0f}%</span></div></div>'
        )
    selections = "".join(sel_parts)
    note = (
        '<div class="note">Cote ~ estimée : vérifie la vraie cote avant de jouer.</div>'
        if coupon["estimee"]
        else ""
    )
    ver_txt = f" · Lot #{coupon['version']}" if coupon.get("version") else ""
    return (
        f'<div class="ticket {cls}"><div class="tete"><div style="display:flex;justify-content:space-between;align-items:center;gap:8px">'
        f'<h2>{coupon["icone"]} {escape(coupon["nom"])}</h2>'
        f'<span style="font-size:12px;font-weight:800;color:{st_col}">{escape(st_lbl)}</span></div>'
        f'<div class="desc">{escape(coupon["desc"])}{escape(ver_txt)}</div></div>{selections}'
        f'<div class="pied"><div><div class="p">Cote totale</div><div class="gros">'
        f'{"~" if coupon["estimee"] else ""}{coupon["cote"]:.2f}</div></div>'
        f'<div style="text-align:right"><div class="p">Chance estimée</div>'
        f'<div class="cote">{coupon["proba"] * 100:.0f}%</div></div></div>{note}</div>'
    )


def page(coupons: list[dict[str, Any]]) -> str:
    escape = html.escape
    if not coupons:
        body = "<p>Aucun coupon disponible pour le moment : en attente de nouvelles sélections validées.</p>"
    else:
        actifs = [c for c in coupons if c.get("is_active", True) and str(c.get("statut") or "PENDING").upper() == "PENDING"]
        regles = [c for c in coupons if c not in actifs]
        blocks: list[str] = []
        if actifs:
            blocks.append(f'<h3>🎟️ Nouveaux coupons actifs ({len(actifs)})</h3><div class="grille">{"".join(_render_ticket_html(c) for c in actifs)}</div>')
        if regles:
            blocks.append(f'<h3>📋 Bilan des coupons proposés · Validés / Perdus ({len(regles)})</h3><div class="grille">{"".join(_render_ticket_html(c) for c in regles)}</div>')
        body = "".join(blocks)

    return (
        "<!doctype html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="300"><title>Coupons du jour · ORYX Sport</title>'
        f"<style>{CSS}</style></head><body><div class=\"wrap\">"
        "<h1>🎟️ Coupons ORYX Sport · Suivi Validés / Perdus</h1>"
        f"<p class=\"sous\">{datetime.now():%d/%m/%Y %H:%M} · les coupons terminés affichent chaque match Validé/Perdu puis sont remplacés automatiquement</p>"
        f"{body}<p class=\"avert\">{escape(AVERTISSEMENT)} Une combinaison multiplie le risque : "
        "la chance de gagner baisse à chaque sélection ajoutée.</p>"
        "</div></body></html>"
    )


def ecrire_page(coupons: list[dict[str, Any]], dossier: str | None = None) -> Path:
    directory = Path(dossier or DOSSIER_SITE)
    directory.mkdir(parents=True, exist_ok=True)
    file_path = directory / "coupons.html"
    file_path.write_text(page(coupons), encoding="utf-8")
    return file_path
