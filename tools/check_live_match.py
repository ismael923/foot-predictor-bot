import sqlite3

con = sqlite3.connect("penalty_history.db")
print("=== Matches around 15:50 ===")
for r in con.execute("SELECT game_id, team1, team2, updated_at FROM matches_history ORDER BY updated_at DESC LIMIT 5").fetchall():
    print(r)
