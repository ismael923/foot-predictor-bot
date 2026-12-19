#!/usr/bin/env python3
"""Entraîneur autonome continu 1xBet (Mode Nuit) + Sauvegardes BDD à chaud.

Fonctions assurées en totale autonomie (0 risque financier — paper-trading sur cotes réelles 1xBet) :
1. Archivage automatique des matchs terminés dans `finished_matches_archive` (SQLite).
2. Simulation continue (« shadow paper-trading ») sur les matchs actifs 1xBet :
   - Prédiction Score Exact (Poisson / Monte Carlo Rust FFI + calibration historique).
   - Sélection du meilleur marché 1xBet disponible (1X2, Double Chance, Over/Under, BTTS, Handicap, etc.).
3. Règlement automatique des paris simulés dès que les matchs se terminent dans `finished_matches_archive`.
4. Ré-entraînement automatique de `TerminatAI` (Scores Exacts + Tous les marchés + Brier Score / Log-Loss).
5. Sauvegarde à chaud sécurisée (`sqlite3.Connection.backup()`) de la base SQLite et de `ai_memory.json`
   dans `backups/` avec rotation automatique (12 sauvegardes max).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from collector import MatchHistoryRepository
from my_ai_brain import TerminatAI
from oryx_native_bridge import monte_carlo_match, poisson_1x2_btts
from src.config import HISTORY_DB_PATH

logger = logging.getLogger("overnight_trainer")

ROOT_DIR = Path(__file__).resolve().parent
BACKUPS_DIR = ROOT_DIR / "backups"
STATUS_FILE = BACKUPS_DIR / "overnight_status.json"
MAX_BACKUPS_TO_KEEP = 12


def _ensure_shadow_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_shadow_bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id TEXT NOT NULL,
            shadow_type TEXT NOT NULL CHECK (shadow_type IN ('MARKET', 'EXACT_SCORE')),
            sport_id INTEGER NOT NULL DEFAULT 1,
            team1 TEXT,
            team2 TEXT,
            market_key TEXT NOT NULL,
            market_label TEXT NOT NULL,
            group_id INTEGER,
            event_type INTEGER,
            threshold REAL,
            predicted_score TEXT,
            odds REAL NOT NULL,
            estimated_prob REAL NOT NULL,
            expected_value REAL NOT NULL,
            outcome TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (outcome IN ('PENDING', 'WON', 'LOST', 'PUSH')),
            pnl_units REAL,
            final_score1 INTEGER,
            final_score2 INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            settled_at TEXT,
            UNIQUE(game_id, shadow_type, market_key)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ai_shadow_bets_outcome
        ON ai_shadow_bets(outcome, shadow_type, created_at DESC)
        """
    )


def create_hot_backup(
    db_path: Path | str | None = None,
    memory_path: Path | str | None = None,
    *,
    backups_dir: Path = BACKUPS_DIR,
    keep_last: int = MAX_BACKUPS_TO_KEEP,
) -> dict[str, Any]:
    """Effectue une sauvegarde SQLite à chaud (sans corruption) + copie de ai_memory.json."""
    src_db = Path(db_path or HISTORY_DB_PATH)
    src_mem = Path(memory_path or (ROOT_DIR / "ai_memory.json"))
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    db_backup_path = backups_dir / f"football_history_{stamp}.db"
    mem_backup_path = backups_dir / f"ai_memory_{stamp}.json"

    db_size_kb = 0.0
    if src_db.is_file():
        with closing(sqlite3.connect(str(src_db), timeout=15)) as src_conn:
            with closing(sqlite3.connect(str(db_backup_path), timeout=15)) as dst_conn:
                src_conn.backup(dst_conn, pages=256, sleep=0.02)
        db_size_kb = round(db_backup_path.stat().st_size / 1024.0, 1)

    mem_saved = False
    if src_mem.is_file():
        shutil.copy2(src_mem, mem_backup_path)
        mem_saved = True

    # Rotation automatique pour ne pas saturer le disque dur
    for pattern in ("football_history_*.db", "ai_memory_*.json"):
        files = sorted(backups_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in files[max(1, int(keep_last)):]:
            try:
                stale.unlink()
            except OSError:
                pass

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "db_backup_file": db_backup_path.name if db_backup_path.is_file() else None,
        "db_size_kb": db_size_kb,
        "memory_backup_file": mem_backup_path.name if mem_saved else None,
        "backups_dir": str(backups_dir),
    }


def _record_shadow_predictions_from_active_xbet(
    db_path: Path,
    brain: TerminatAI,
    *,
    max_matches: int = 35,
) -> dict[str, int]:
    """Enregistre des paris simulés (Score Exact + Meilleur Marché) sur les matchs actifs 1xBet."""
    created_markets = 0
    created_exact = 0

    with closing(sqlite3.connect(str(db_path), timeout=10)) as conn, conn:
        _ensure_shadow_table(conn)
        mh_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(matches_history)").fetchall()
        }
        if not {"game_id", "team1", "team2", "status"}.issubset(mh_cols):
            return {"shadow_markets_added": 0, "shadow_exact_added": 0}
        sport_col = "sport_id" if "sport_id" in mh_cols else "1"
        active_rows = conn.execute(
            f"""
            SELECT game_id, COALESCE({sport_col}, 1) AS sport_id, team1, team2, status
            FROM matches_history
            WHERE status IN ('LIVE', 'PRE-MATCH')
              AND updated_at >= datetime('now', '-20 minutes')
              AND team1 IS NOT NULL AND team2 IS NOT NULL
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (max_matches,),
        ).fetchall()

        if not active_rows:
            return {"shadow_markets_added": 0, "shadow_exact_added": 0}

        overall = brain.memory.get("overall", {}) if isinstance(brain.memory, dict) else {}
        base_h = float(overall.get("average_score_team1") or 1.45)
        base_a = float(overall.get("average_score_team2") or 1.15)
        base_h = min(max(base_h, 0.8), 2.5)
        base_a = min(max(base_a, 0.6), 2.2)

        for gid, sid, team1, team2, _status in active_rows:
            gid_str = str(gid)
            sid_int = int(sid or 1)

            # 1. Shadow Score Exact (Football uniquement, propulsé par Rust FFI Monte Carlo)
            if sid_int == 1:
                try:
                    matchup = brain.analyze_matchup(str(team1), str(team2))
                    t1_prof = matchup.get("team1", {})
                    t2_prof = matchup.get("team2", {})
                    lam1 = float(t1_prof.get("average_goals_scored") or base_h)
                    lam2 = float(t2_prof.get("average_goals_scored") or base_a)
                    if t2_prof.get("average_goals_conceded") is not None:
                        lam1 = 0.6 * lam1 + 0.4 * float(t2_prof["average_goals_conceded"])
                    if t1_prof.get("average_goals_conceded") is not None:
                        lam2 = 0.6 * lam2 + 0.4 * float(t1_prof["average_goals_conceded"])
                    lam1 = min(max(lam1, 0.35), 3.6)
                    lam2 = min(max(lam2, 0.25), 3.4)

                    mc = monte_carlo_match(lam1, lam2, iterations=4000)
                    top_score = str(mc.get("top_score") or "1-1")
                    top_prob = max(0.03, min(0.45, float(mc.get("top_score_prob") or 0.10)))
                    fair_odds = round(1.0 / top_prob, 2)
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO ai_shadow_bets (
                            game_id, shadow_type, sport_id, team1, team2,
                            market_key, market_label, predicted_score,
                            odds, estimated_prob, expected_value
                        )
                        VALUES (?, 'EXACT_SCORE', 1, ?, ?, ?, ?, ?, ?, ?, 1.0)
                        """,
                        (
                            gid_str,
                            str(team1),
                            str(team2),
                            f"shadow-exact:{top_score}",
                            f"Score exact {top_score}",
                            top_score,
                            fair_odds,
                            round(top_prob, 4),
                        ),
                    )
                    if cur.rowcount > 0:
                        created_exact += 1
                except Exception:
                    pass

            # 2. Shadow Meilleur Marché 1xBet (d'après les cotes réelles collectées)
            quote_rows = conn.execute(
                """
                SELECT market_key, group_id, event_type, threshold, label, odds
                FROM regulation_markets_history
                WHERE game_id = ?
                  AND odds > 1.22 AND odds <= 4.20
                  AND group_id IN (1, 2, 8, 14, 15, 17, 19, 62)
                ORDER BY updated_at DESC
                LIMIT 60
                """,
                (gid_str,),
            ).fetchall()

            if not quote_rows:
                continue

            best_pick = None
            best_score = -1.0
            pois = poisson_1x2_btts(base_h, base_a) if sid_int == 1 else None
            for mkey, grp, etype, thresh, label, odds in quote_rows:
                odds_f = float(odds)
                if odds_f <= 1.22:
                    continue
                implied = 1.0 / odds_f
                prof = brain.market_profitability(mkey)
                hist_rate = prof.get("actual_rate")
                hist_bets = int(prof.get("bets", 0) or 0)
                verdict = str(prof.get("verdict") or "UNKNOWN").upper()
                if verdict == "AVOID":
                    continue

                est_prob = implied * 0.96
                if hist_rate is not None and hist_bets >= 10:
                    weight = min(0.65, hist_bets / 60.0)
                    est_prob = (1.0 - weight) * est_prob + weight * float(hist_rate)
                elif pois and grp == 1 and etype in (1, 2, 3):
                    p_map = {1: pois["p_home"], 2: pois["p_draw"], 3: pois["p_away"]}
                    est_prob = 0.55 * implied + 0.45 * float(p_map[etype])
                elif pois and grp == 17 and thresh == 2.5 and etype in (9, 10):
                    p_ov = float(pois["p_over25"])
                    est_prob = 0.55 * implied + 0.45 * (p_ov if etype == 9 else (1.0 - p_ov))

                est_prob = min(max(est_prob, 0.05), 0.95)
                ev = est_prob * odds_f
                rank_score = ev + (0.04 if verdict == "PROVEN" else 0.0)
                if rank_score > best_score and est_prob >= 0.38:
                    best_score = rank_score
                    best_pick = (mkey, grp, etype, thresh, str(label or mkey), odds_f, est_prob, ev)

            if best_pick is not None:
                mkey, grp, etype, thresh, label, odds_f, est_prob, ev = best_pick
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO ai_shadow_bets (
                        game_id, shadow_type, sport_id, team1, team2,
                        market_key, market_label, group_id, event_type, threshold,
                        odds, estimated_prob, expected_value
                    )
                    VALUES (?, 'MARKET', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        gid_str,
                        sid_int,
                        str(team1),
                        str(team2),
                        str(mkey),
                        label,
                        int(grp),
                        int(etype),
                        thresh,
                        round(odds_f, 3),
                        round(est_prob, 4),
                        round(ev, 4),
                    ),
                )
                if cur.rowcount > 0:
                    created_markets += 1

    return {
        "shadow_markets_added": created_markets,
        "shadow_exact_added": created_exact,
    }


def _settle_shadow_bets(db_path: Path) -> dict[str, int]:
    """Règle automatiquement les paris simulés dont le match est archivé comme FINISHED."""
    settled = 0
    won_cnt = 0
    lost_cnt = 0
    with closing(sqlite3.connect(str(db_path), timeout=10)) as conn, conn:
        _ensure_shadow_table(conn)
        tbls = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "finished_matches_archive" not in tbls:
            return {"settled_shadow": 0, "won": 0, "lost": 0}

        rows = conn.execute(
            """
            SELECT b.id, b.shadow_type, b.market_key, b.market_label,
                   b.group_id, b.event_type, b.threshold, b.predicted_score, b.odds,
                   a.final_score1, a.final_score2, a.half_time_score1, a.half_time_score2,
                   a.team1, a.team2
            FROM ai_shadow_bets b
            JOIN finished_matches_archive a ON a.game_id = b.game_id
            WHERE b.outcome = 'PENDING'
            """
        ).fetchall()

        for (
            bid,
            stype,
            mkey,
            mlabel,
            grp,
            etype,
            thresh,
            pred_score,
            odds,
            s1,
            s2,
            ht1,
            ht2,
            t1,
            t2,
        ) in rows:
            if s1 is None or s2 is None:
                continue
            outcome: str | None = None
            if stype == "EXACT_SCORE":
                actual = f"{int(s1)}-{int(s2)}"
                outcome = "WON" if str(pred_score or "") == actual else "LOST"
            else:
                res = TerminatAI._settle_regulation_market(
                    grp,
                    etype,
                    thresh,
                    mlabel,
                    "",
                    "",
                    False,
                    int(s1),
                    int(s2),
                    int(s1) + int(s2),
                    False,
                    t1,
                    t2,
                    market_key=mkey,
                    half_time_score1=ht1,
                    half_time_score2=ht2,
                )
                if res == "PUSH":
                    outcome = "PUSH"
                elif res is True:
                    outcome = "WON"
                elif res is False:
                    outcome = "LOST"

            if outcome is None:
                continue
            pnl = (float(odds) - 1.0) if outcome == "WON" else (-1.0 if outcome == "LOST" else 0.0)
            conn.execute(
                """
                UPDATE ai_shadow_bets
                SET outcome = ?, pnl_units = ?, final_score1 = ?, final_score2 = ?,
                    settled_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (outcome, round(pnl, 4), int(s1), int(s2), int(bid)),
            )
            settled += 1
            if outcome == "WON":
                won_cnt += 1
            elif outcome == "LOST":
                lost_cnt += 1

    return {"settled_shadow": settled, "won": won_cnt, "lost": lost_cnt}


def get_overnight_status(db_path: Path | str | None = None) -> dict[str, Any]:
    """Retourne les métriques temps réel de l'entraîneur de nuit 1xBet et des sauvegardes."""
    target_db = Path(db_path or HISTORY_DB_PATH)
    shadow_stats = {
        "total": 0,
        "pending": 0,
        "won": 0,
        "lost": 0,
        "push": 0,
        "winrate_pct": None,
        "roi_pct": None,
        "net_units": 0.0,
        "exact_won": 0,
        "exact_total_settled": 0,
    }
    try:
        with closing(sqlite3.connect(str(target_db), timeout=5)) as conn:
            tbls = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "ai_shadow_bets" in tbls:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*),
                        SUM(CASE WHEN outcome = 'PENDING' THEN 1 ELSE 0 END),
                        SUM(CASE WHEN outcome = 'WON' THEN 1 ELSE 0 END),
                        SUM(CASE WHEN outcome = 'LOST' THEN 1 ELSE 0 END),
                        SUM(CASE WHEN outcome = 'PUSH' THEN 1 ELSE 0 END),
                        COALESCE(SUM(CASE WHEN outcome IN ('WON', 'LOST') THEN pnl_units ELSE 0 END), 0.0),
                        SUM(CASE WHEN shadow_type = 'EXACT_SCORE' AND outcome = 'WON' THEN 1 ELSE 0 END),
                        SUM(CASE WHEN shadow_type = 'EXACT_SCORE' AND outcome IN ('WON', 'LOST') THEN 1 ELSE 0 END)
                    FROM ai_shadow_bets
                    """
                ).fetchone()
                if row:
                    tot, pend, won, lost, push, net_u, ex_w, ex_tot = (
                        int(row[0] or 0),
                        int(row[1] or 0),
                        int(row[2] or 0),
                        int(row[3] or 0),
                        int(row[4] or 0),
                        float(row[5] or 0.0),
                        int(row[6] or 0),
                        int(row[7] or 0),
                    )
                    decided = won + lost
                    shadow_stats.update(
                        {
                            "total": tot,
                            "pending": pend,
                            "won": won,
                            "lost": lost,
                            "push": push,
                            "winrate_pct": round(won / decided * 100.0, 1) if decided else None,
                            "roi_pct": round(net_u / decided * 100.0, 1) if decided else None,
                            "net_units": round(net_u, 2),
                            "exact_won": ex_w,
                            "exact_total_settled": ex_tot,
                        }
                    )
    except sqlite3.Error:
        pass

    backups: list[dict[str, Any]] = []
    if BACKUPS_DIR.is_dir():
        for f in sorted(
            BACKUPS_DIR.glob("football_history_*.db"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:6]:
            backups.append(
                {
                    "file": f.name,
                    "size_kb": round(f.stat().st_size / 1024.0, 1),
                    "modified_utc": datetime.fromtimestamp(
                        f.stat().st_mtime, tz=timezone.utc
                    ).isoformat(),
                }
            )

    persisted = {}
    if STATUS_FILE.is_file():
        try:
            persisted = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except Exception:
            persisted = {}

    return {
        "mode": "AUTONOME_1XBET_PAPER_TRADING",
        "real_money_betting": False,
        "cycles_completed": int(persisted.get("cycles_completed", 0) or 0),
        "last_cycle_utc": persisted.get("last_cycle_utc"),
        "last_backup": persisted.get("last_backup"),
        "last_archive": persisted.get("last_archive"),
        "shadow_bets": shadow_stats,
        "recent_backups": backups,
        "backups_dir": str(BACKUPS_DIR),
    }


def run_overnight_cycle(
    db_path: Path | str | None = None,
    *,
    do_backup: bool = True,
) -> dict[str, Any]:
    """Exécute un cycle complet : Règlement auto -> Ingestion Top 5 Europe -> Archivage -> Shadow Paper-Trading 1xBet -> Entraînement IA -> Backup."""
    target_db = Path(db_path or HISTORY_DB_PATH)
    try:
        from auto_result_settler import auto_reconcile_pending_results

        auto_reconcile_pending_results(target_db, force=False)
    except Exception as exc:
        logger.debug("Règlement automatique pré-cycle ignoré : %s", exc)

    prev_cycles = 0
    prev_backup = None
    prev_external_ingest_ts = 0.0
    if STATUS_FILE.is_file():
        try:
            old = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            prev_cycles = int(old.get("cycles_completed", 0) or 0)
            prev_backup = old.get("last_backup")
            prev_external_ingest_ts = float(old.get("last_external_ingest_ts") or 0.0)
        except Exception:
            pass

    now_epoch = time.time()
    external_ingest_ts = prev_external_ingest_ts
    if (now_epoch - prev_external_ingest_ts) >= 6 * 3600:
        try:
            from external_training_hub import (
                ingest_local_kaggle_csvs,
                ingest_public_kaggle_football_data,
            )

            pub_res = ingest_public_kaggle_football_data(db_path=target_db, max_leagues=10)
            csv_res = ingest_local_kaggle_csvs(db_path=target_db)
            external_ingest_ts = now_epoch
            logger.info(
                "Ingestion historique automatique : Top 5 Europe +%d matchs, CSV locaux +%d matchs",
                int(pub_res.get("inserted_matches") or 0),
                int(csv_res.get("inserted_matches") or 0),
            )
        except Exception as exc:
            logger.debug("Ingestion historique automatique ignorée : %s", exc)

    repo = MatchHistoryRepository(target_db)
    try:
        archive = repo.archive_finished_matches()
    finally:
        repo.close()

    brain = TerminatAI(db_path=target_db)
    shadow_added = _record_shadow_predictions_from_active_xbet(target_db, brain)
    shadow_settled = _settle_shadow_bets(target_db)
    trained = brain.maybe_train(force=True)
    diagnostics = brain.get_brain_diagnostics()

    backup_info = create_hot_backup(target_db) if do_backup else None

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "cycles_completed": prev_cycles + 1,
        "last_cycle_utc": now_iso,
        "last_external_ingest_ts": external_ingest_ts,
        "last_archive": archive,
        "last_shadow_added": shadow_added,
        "last_shadow_settled": shadow_settled,
        "last_backup": backup_info or prev_backup,
    }
    STATUS_FILE.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    logger.info(
        "Cycle autonome 1xBet #%d terminé | archivés=%d | shadow +%d marchés / +%d scores exacts | réglés=%d | backup=%s",
        snapshot["cycles_completed"],
        archive.get("total_archived", 0),
        shadow_added.get("shadow_markets_added", 0),
        shadow_added.get("shadow_exact_added", 0),
        shadow_settled.get("settled_shadow", 0),
        (backup_info or {}).get("db_backup_file") or "inchangé",
    )

    return {
        "ok": True,
        "cycle": snapshot["cycles_completed"],
        "trained": trained,
        "archive": archive,
        "shadow_added": shadow_added,
        "shadow_settled": shadow_settled,
        "backup": backup_info,
        "status": get_overnight_status(target_db),
        "diagnostics": diagnostics,
    }


class OvernightXBetTrainer:
    """Daemon léger en arrière-plan pour l'entraînement nocturne 1xBet + sauvegardes BDD."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        cycle_interval_sec: int | None = None,
        backup_interval_sec: int | None = None,
    ) -> None:
        self.db_path = Path(db_path or HISTORY_DB_PATH)
        self.cycle_interval_sec = max(
            120,
            int(
                cycle_interval_sec
                if cycle_interval_sec is not None
                else os.getenv("OVERNIGHT_CYCLE_SEC", "600")
            ),
        )
        self.backup_interval_sec = max(
            300,
            int(
                backup_interval_sec
                if backup_interval_sec is not None
                else os.getenv("BACKUP_INTERVAL_SEC", "1800")
            ),
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_backup_ts = 0.0

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="oryx-overnight-trainer",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "Entraîneur autonome 1xBet démarré (cycle=%ds, sauvegarde BDD=%ds, dossier=%s)",
            self.cycle_interval_sec,
            self.backup_interval_sec,
            BACKUPS_DIR,
        )
        return self._thread

    def stop(self) -> None:
        self._stop_event.set()

    def _loop(self) -> None:
        # Laisser 25 secondes au collecteur 1xBet pour remplir le premier cycle
        if self._stop_event.wait(25.0):
            return
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                need_backup = (now - self._last_backup_ts) >= self.backup_interval_sec
                run_overnight_cycle(self.db_path, do_backup=need_backup)
                if need_backup:
                    self._last_backup_ts = now
            except Exception:
                logger.exception("Erreur pendant le cycle autonome 1xBet")
            if self._stop_event.wait(float(self.cycle_interval_sec)):
                break


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    res = run_overnight_cycle(do_backup=True)
    print(
        json.dumps(
            {
                "cycle": res["cycle"],
                "archive": res["archive"],
                "shadow_added": res["shadow_added"],
                "shadow_settled": res["shadow_settled"],
                "backup": res["backup"],
                "shadow_bets": res["status"]["shadow_bets"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
