"""Diagnostic matches récents."""
import sqlite3
from datetime import datetime

con = sqlite3.connect('penalty_history.db')

print("=== 10 derniers matches ===")
rows = con.execute(
    "SELECT game_id, team1, team2, status, final_score1, final_score2, updated_at "
    "FROM matches_history ORDER BY rowid DESC LIMIT 10"
).fetchall()
for r in rows:
    print(r)

print("\n=== Matches PENDING (en cours) ===")
rows2 = con.execute(
    "SELECT game_id, team1, team2, status, updated_at FROM matches_history WHERE status != 'FINISHED' ORDER BY rowid DESC LIMIT 5"
).fetchall()
for r in rows2:
    print(r)

print("\n=== Prédictions pour les derniers matches ===")
rows3 = con.execute(
    "SELECT sp.game_id, sp.market_key, sp.delivery_status, sp.prediction_status, sp.sent_at "
    "FROM sent_predictions sp "
    "WHERE sp.game_id IN (SELECT game_id FROM matches_history ORDER BY rowid DESC LIMIT 5) "
    "ORDER BY sp.id DESC"
).fetchall()
for r in rows3:
    print(r)
