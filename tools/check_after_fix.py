import sqlite3
con = sqlite3.connect('penalty_history.db')
print("=== Prédictions après 05:00 ===")
rows = con.execute(
    "SELECT market_key, group_id, delivery_status, prediction_status, sent_at "
    "FROM sent_predictions WHERE sent_at > '2026-11-17 05:00:00' ORDER BY id"
).fetchall()
for r in rows:
    print(r)

print("\n=== Stats par group_id ===")
rows2 = con.execute(
    "SELECT group_id, COUNT(*) as n, delivery_status FROM sent_predictions GROUP BY group_id, delivery_status ORDER BY group_id"
).fetchall()
for r in rows2:
    print(r)

print("\n=== matches_history colonnes ===")
rows3 = con.execute("PRAGMA table_info(matches_history)").fetchall()
for r in rows3:
    print(r)
