import sqlite3

con = sqlite3.connect("penalty_history.db")
cols = [c[1] for c in con.execute("PRAGMA table_info(matches_history)").fetchall()]
print("matches_history cols:", cols)
for r in con.execute("SELECT team1, team2 FROM matches_history WHERE team1 IS NOT NULL LIMIT 10").fetchall():
    print(r)
