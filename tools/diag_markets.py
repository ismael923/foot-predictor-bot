"""Diagnostic complet des marchés prouvés."""
import sys
sys.path.insert(0, '.')
import sqlite3

con = sqlite3.connect('penalty_history.db')

# Check regulation_markets_history
print("=== Tables disponibles ===")
tables = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
for t in tables:
    cnt = con.execute(f"SELECT COUNT(*) FROM {t[0]}").fetchone()[0]
    print(f"  {t[0]}: {cnt} lignes")

print("\n=== regulation_markets_history par group_id ===")
try:
    rows = con.execute(
        "SELECT group_id, COUNT(*) as n FROM regulation_markets_history GROUP BY group_id ORDER BY n DESC LIMIT 20"
    ).fetchall()
    for r in rows:
        print(f"  group={r[0]}: {r[1]} lignes")
except Exception as e:
    print(f"Erreur: {e}")

print("\n=== sent_predictions par groupe (non-19) ===")
rows2 = con.execute(
    "SELECT group_id, delivery_status, COUNT(*) FROM sent_predictions WHERE group_id != 19 GROUP BY group_id, delivery_status ORDER BY group_id"
).fetchall()
for r in rows2:
    print(f"  group={r[0]}, status={r[1]}: {r[2]}")
