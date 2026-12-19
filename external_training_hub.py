"""Hub d'entraînement approfondi Kaggle, Hugging Face & Open Datasets pour Terminat-AI.

Permet d'alimenter `football_history.db` avec des milliers de matchs officiels
historiques (scores finaux, mi-temps et cotes bookmaker) provenant de :
1. Datasets locaux CSV téléchargés depuis Kaggle (dossier `datasets/*.csv`)
2. Jeux de données publics Football-Data (format standard Kaggle : Premier League,
   Ligue 1, La Liga, Serie A, Bundesliga — sans clé API)
3. API Hugging Face Datasets Server (`datasets-server.huggingface.co`)

Déclenche ensuite l'archivage et le ré-entraînement profond de `Terminat-Net`
(Ensemble 3×MLP) et de la calibration des scores exacts & marchés.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote_plus

import requests

from src.config import HISTORY_DB_PATH

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
DATASETS_DIR = PROJECT_ROOT / "datasets"
KAGGLE_NOTEBOOK_PATH = PROJECT_ROOT / "kaggle_terminat_training.ipynb"

# Sources publiques open-data au format standard Kaggle Football-Data (gratuites, sans clé)
DEFAULT_PUBLIC_LEAGUES: tuple[tuple[str, str, str], ...] = (
    ("Premier League 24/25", "2425", "E0"),
    ("Ligue 1 24/25", "2425", "F1"),
    ("La Liga 24/25", "2425", "SP1"),
    ("Serie A 24/25", "2425", "I1"),
    ("Bundesliga 24/25", "2425", "D1"),
    ("Premier League 25/26", "2526", "E0"),
    ("Ligue 1 25/26", "2526", "F1"),
    ("La Liga 25/26", "2526", "SP1"),
    ("Serie A 25/26", "2526", "I1"),
    ("Bundesliga 25/26", "2526", "D1"),
)

_HEADERS = {
    "User-Agent": "ORYX-Terminat-TrainingHub/1.0 (Academic Research)",
}


def _to_int(val: Any) -> int | None:
    try:
        s = str(val).strip()
        if not s:
            return None
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _to_float(val: Any) -> float | None:
    try:
        s = str(val).strip().replace(",", ".")
        if not s:
            return None
        f = float(s)
        return f if f > 1.01 else None
    except (TypeError, ValueError):
        return None


def _parse_date_ts(raw: Any) -> int | None:
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def _pick_col(row: Mapping[str, Any], candidates: tuple[str, ...]) -> Any:
    lower_map = {str(k).strip().casefold(): v for k, v in row.items() if k is not None}
    for cand in candidates:
        v = lower_map.get(cand.casefold())
        if v is not None and str(v).strip() != "":
            return v
    return None


def _normalize_external_row(
    row: Mapping[str, Any],
    *,
    source_tag: str,
    default_league: str = "",
) -> dict[str, Any] | None:
    """Convertit une ligne Kaggle CSV / Hugging Face en match normalisé."""
    t1 = _pick_col(row, ("HomeTeam", "home_team", "team1", "home", "Home", "hometeam"))
    t2 = _pick_col(row, ("AwayTeam", "away_team", "team2", "away", "Away", "awayteam"))
    s1 = _to_int(_pick_col(row, ("FTHG", "home_score", "home_goals", "score1", "final_score1", "HG", "HomeGoals")))
    s2 = _to_int(_pick_col(row, ("FTAG", "away_score", "away_goals", "score2", "final_score2", "AG", "AwayGoals")))
    if not t1 or not t2 or s1 is None or s2 is None or s1 < 0 or s2 < 0:
        return None
    team1 = str(t1).strip()[:80]
    team2 = str(t2).strip()[:80]
    ht1 = _to_int(_pick_col(row, ("HTHG", "ht_home", "half_time_score1")))
    ht2 = _to_int(_pick_col(row, ("HTAG", "ht_away", "half_time_score2")))
    raw_date = _pick_col(row, ("Date", "date", "match_date", "utc_date"))
    start_ts = _parse_date_ts(raw_date)
    league = str(_pick_col(row, ("Div", "league", "league_name", "competition")) or default_league or "Kaggle/HF").strip()[:80]

    o1 = _to_float(_pick_col(row, ("B365H", "AvgH", "PSH", "MaxH", "odds_home", "odd_1")))
    ox = _to_float(_pick_col(row, ("B365D", "AvgD", "PSD", "MaxD", "odds_draw", "odd_x")))
    o2 = _to_float(_pick_col(row, ("B365A", "AvgA", "PSA", "MaxA", "odds_away", "odd_2")))
    o_over25 = _to_float(_pick_col(row, ("B365>2.5", "Avg>2.5", "P>2.5", "odds_over25")))
    o_under25 = _to_float(_pick_col(row, ("B365<2.5", "Avg<2.5", "P<2.5", "odds_under25")))

    digest = hashlib.sha1(f"{source_tag}|{raw_date or ''}|{team1.casefold()}|{team2.casefold()}|{s1}-{s2}".encode("utf-8")).hexdigest()[:14]
    game_id = f"ext_{source_tag[:6]}_{digest}"
    return {
        "game_id": game_id,
        "sport_id": 1,
        "sport_name": "Football",
        "source": source_tag,
        "league_name": league,
        "team1": team1,
        "team2": team2,
        "start_ts": start_ts,
        "ht1": ht1,
        "ht2": ht2,
        "s1": s1,
        "s2": s2,
        "o1": o1,
        "ox": ox,
        "o2": o2,
        "o_over25": o_over25,
        "o_under25": o_under25,
    }


def _insert_normalized_matches(
    records: list[dict[str, Any]],
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Insère les matchs historiques + cotes 1X2/O2.5 dans SQLite sans écraser les matchs 1xBet."""
    target_db = Path(db_path or HISTORY_DB_PATH)
    if not records or not target_db.exists():
        return {"inserted_matches": 0, "inserted_markets": 0}

    inserted_m = 0
    inserted_q = 0
    with closing(sqlite3.connect(str(target_db), timeout=10)) as conn, conn:
        for rec in records:
            gid = rec["game_id"]
            s1, s2 = rec["s1"], rec["s2"]
            tot = s1 + s2
            o1, ox, o2 = rec["o1"], rec["ox"], rec["o2"]
            fav_team = None
            fav_odds = None
            if o1 and o2:
                if o1 <= o2:
                    fav_team, fav_odds = rec["team1"], o1
                else:
                    fav_team, fav_odds = rec["team2"], o2

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO matches_history (
                    game_id, sport_id, sport_name, source, league_name,
                    team1, team2, start_ts, hour_of_day, status,
                    half_time_score1, half_time_score2,
                    final_score1, final_score2, total_goals,
                    fav_team, fav_odds, center_total_line, over_odds, under_odds,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'FINISHED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (
                    gid,
                    rec["sport_id"],
                    rec["sport_name"],
                    rec["source"],
                    rec["league_name"],
                    rec["team1"],
                    rec["team2"],
                    rec["start_ts"],
                    18,
                    rec["ht1"],
                    rec["ht2"],
                    s1,
                    s2,
                    tot,
                    fav_team,
                    fav_odds,
                    2.5 if (rec["o_over25"] or rec["o_under25"]) else None,
                    rec["o_over25"],
                    rec["o_under25"],
                ),
            )
            if cur.rowcount > 0:
                inserted_m += 1

            # Cotes réglementaires pour entraîner Terminat-Net sur des vraies cotes historiques
            quotes: list[tuple[str, int, int, float | None, str, float]] = []
            if o1:
                quotes.append(("winner:1", 1, 1, None, f"1X2 : {rec['team1']}", o1))
            if ox:
                quotes.append(("winner:2", 1, 2, None, "1X2 : Match nul", ox))
            if o2:
                quotes.append(("winner:3", 1, 3, None, f"1X2 : {rec['team2']}", o2))
            if rec["o_over25"]:
                quotes.append(("total:17:9:2.5", 17, 9, 2.5, "Total : Plus de 2.5 buts", rec["o_over25"]))
            if rec["o_under25"]:
                quotes.append(("total:17:10:2.5", 17, 10, 2.5, "Total : Moins de 2.5 buts", rec["o_under25"]))

            for mkey, grp, etype, thresh, lbl, odd_val in quotes:
                qcur = conn.execute(
                    """
                    INSERT OR IGNORE INTO regulation_markets_history (
                        game_id, market_key, group_id, event_type, threshold,
                        label, group_label, outcome_label, is_extra_penalties,
                        is_center, odds, prematch_odds, status, hour_of_day, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, '', '', 0, 1, ?, ?, 'FINISHED', 18, CURRENT_TIMESTAMP)
                    """,
                    (gid, mkey, grp, etype, thresh, lbl, odd_val, odd_val),
                )
                if qcur.rowcount > 0:
                    inserted_q += 1

    return {"inserted_matches": inserted_m, "inserted_markets": inserted_q}


def ingest_local_kaggle_csvs(db_path: Path | str | None = None) -> dict[str, Any]:
    """Ingère tous les fichiers CSV Kaggle déposés dans `datasets/`."""
    DATASETS_DIR.mkdir(parents=True, exist_ok=True)
    csv_files = sorted(DATASETS_DIR.glob("*.csv"))
    total_records: list[dict[str, Any]] = []
    parsed_files: list[str] = []
    for path in csv_files:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="ignore")
            reader = csv.DictReader(io.StringIO(text))
            count_before = len(total_records)
            for row in reader:
                norm = _normalize_external_row(row, source_tag="kaggle_csv", default_league=path.stem)
                if norm is not None:
                    total_records.append(norm)
            if len(total_records) > count_before:
                parsed_files.append(path.name)
        except Exception as exc:
            logger.debug("Erreur lecture CSV Kaggle %s : %s", path.name, exc)

    res = _insert_normalized_matches(total_records, db_path=db_path)
    return {
        "source": "kaggle_local_csv",
        "files_scanned": len(csv_files),
        "files_ingested": parsed_files,
        "parsed_rows": len(total_records),
        **res,
    }


def ingest_public_kaggle_football_data(
    db_path: Path | str | None = None,
    *,
    max_leagues: int = 6,
) -> dict[str, Any]:
    """Télécharge et ingère les saisons récentes Top 5 Europe (format Kaggle Football-Data)."""
    all_records: list[dict[str, Any]] = []
    loaded_leagues: list[str] = []
    for label, season, code in DEFAULT_PUBLIC_LEAGUES[:max_leagues]:
        url = f"https://www.football-data.co.uk/mmz4281/{season}/{code}.csv"
        try:
            resp = requests.get(url, headers=_HEADERS, timeout=10)
            if resp.status_code != 200 or not resp.text:
                continue
            reader = csv.DictReader(io.StringIO(resp.text))
            before = len(all_records)
            for row in reader:
                norm = _normalize_external_row(row, source_tag="kaggle_fd", default_league=label)
                if norm is not None:
                    all_records.append(norm)
            if len(all_records) > before:
                loaded_leagues.append(f"{label} ({len(all_records) - before} m.)")
        except Exception as exc:
            logger.debug("Source Football-Data %s indisponible : %s", label, exc)

    res = _insert_normalized_matches(all_records, db_path=db_path)
    return {
        "source": "kaggle_football_data",
        "leagues_loaded": loaded_leagues,
        "parsed_rows": len(all_records),
        **res,
    }


def ingest_huggingface_dataset(
    dataset_id: str,
    *,
    config: str = "default",
    split: str = "train",
    limit: int = 400,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Ingère des matchs depuis l'API publique Hugging Face Datasets Server."""
    ds = str(dataset_id or "").strip()
    if not ds or "/" not in ds:
        return {"source": "huggingface", "error": "Identifiant dataset Hugging Face invalide (format auteur/nom).", "inserted_matches": 0}

    headers = dict(_HEADERS)
    hf_token = os.environ.get("HF_TOKEN", "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    records: list[dict[str, Any]] = []
    batch = 100
    max_rows = max(50, min(1000, int(limit)))
    for offset in range(0, max_rows, batch):
        url = (
            f"https://datasets-server.huggingface.co/rows"
            f"?dataset={quote_plus(ds)}&config={quote_plus(config)}&split={quote_plus(split)}"
            f"&offset={offset}&length={min(batch, max_rows - offset)}"
        )
        try:
            resp = requests.get(url, headers=headers, timeout=12)
            if resp.status_code != 200:
                if offset == 0:
                    return {
                        "source": "huggingface",
                        "dataset": ds,
                        "error": f"API Hugging Face HTTP {resp.status_code}",
                        "inserted_matches": 0,
                    }
                break
            rows = resp.json().get("rows") or []
            if not rows:
                break
            for item in rows:
                row_obj = item.get("row") if isinstance(item, dict) else None
                if isinstance(row_obj, Mapping):
                    norm = _normalize_external_row(row_obj, source_tag="huggingface", default_league=ds)
                    if norm is not None:
                        records.append(norm)
        except Exception as exc:
            if offset == 0:
                return {"source": "huggingface", "dataset": ds, "error": str(exc)[:140], "inserted_matches": 0}
            break

    res = _insert_normalized_matches(records, db_path=db_path)
    return {
        "source": "huggingface",
        "dataset": ds,
        "parsed_rows": len(records),
        **res,
    }


def get_training_hub_status(db_path: Path | str | None = None) -> dict[str, Any]:
    """Retourne l'état du Hub Kaggle / Hugging Face + moteurs natifs C++17 & Rust."""
    DATASETS_DIR.mkdir(parents=True, exist_ok=True)
    csv_files = [p.name for p in sorted(DATASETS_DIR.glob("*.csv"))]

    ext_counts: dict[str, int] = {}
    target_db = Path(db_path or HISTORY_DB_PATH)
    if target_db.exists():
        try:
            with closing(sqlite3.connect(str(target_db), timeout=5)) as conn:
                rows = conn.execute(
                    """
                    SELECT COALESCE(source, '1xbet'), COUNT(*)
                    FROM matches_history
                    WHERE UPPER(status) = 'FINISHED'
                    GROUP BY COALESCE(source, '1xbet')
                    """
                ).fetchall()
                for src, cnt in rows:
                    ext_counts[str(src)] = int(cnt or 0)
        except sqlite3.Error:
            pass

    return {
        "datasets_dir": str(DATASETS_DIR),
        "local_kaggle_csvs": csv_files,
        "kaggle_notebook_available": KAGGLE_NOTEBOOK_PATH.is_file(),
        "hf_token_configured": bool(os.environ.get("HF_TOKEN", "").strip()),
        "kaggle_key_configured": bool(os.environ.get("KAGGLE_KEY", "").strip()),
        "finished_by_source": ext_counts,
        "public_leagues_ready": len(DEFAULT_PUBLIC_LEAGUES),
    }
