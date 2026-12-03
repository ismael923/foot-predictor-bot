import sqlite3

con = sqlite3.connect("penalty_history.db")
teams = set()
for r in con.execute("SELECT DISTINCT team1 FROM matches_history UNION SELECT DISTINCT team2 FROM matches_history").fetchall():
    if r[0]:
        teams.add(r[0])
print(f"Total distinct teams: {len(teams)}")
print(sorted(teams))
