"""Nettoie les prédictions bloquées en SENDING et diagnostique le bot."""
import sqlite3

con = sqlite3.connect('penalty_history.db')

print("=== Prédictions SENDING bloquées ===")
rows = con.execute(
    "SELECT id, game_id, phase, market_key, group_id, sent_at FROM sent_predictions WHERE delivery_status='SENDING'"
).fetchall()
for r in rows:
    print(r)

print(f"\n=> {len(rows)} prédiction(s) bloquée(s) en SENDING")

# Passer en SENT pour débloquer
if rows:
    con.execute("UPDATE sent_predictions SET delivery_status='SENT' WHERE delivery_status='SENDING'")
    con.commit()
    print("✅ SENDING → SENT : done")

print("\n=== Dernières 10 prédictions non-Group19 ===")
rows2 = con.execute(
    "SELECT id, market_key, group_id, delivery_status, prediction_status, sent_at "
    "FROM sent_predictions WHERE group_id != 19 ORDER BY id DESC LIMIT 10"
).fetchall()
for r in rows2:
    print(r)
