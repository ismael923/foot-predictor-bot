"""Vérifie les marchés PROVEN dans le brain."""
import sys
sys.path.insert(0, '.')
from my_ai_brain import TerminatAI

ai = TerminatAI()

print("=== market_profitability pour les marchés courants ===")
test_keys = [
    'even-odd:2512:Total impair',
    'even-odd:2511:Total pair',
    'extra-penalties:1094:2211:Non',
    'extra-penalties:1094:2211:Oui',
    'total:9:7.5',
    'total:9:8.5',
    'total:9:9.5',
    'winner:1:1',
    'winner:1:3',
]

for key in test_keys:
    r = ai.market_profitability(key)
    print(f"  {key}: verdict={r.get('verdict')}, bets={r.get('bets')}, roi={r.get('roi_pct'):.1f}%" if r.get('roi_pct') is not None else f"  {key}: verdict={r.get('verdict')}, bets={r.get('bets')}, roi=None")

print("\n=== Tous les marchés PROVEN ===")
# Lire tous les marchés de sent_predictions
import sqlite3
con = sqlite3.connect('penalty_history.db')
market_keys = con.execute("SELECT DISTINCT market_key FROM sent_predictions WHERE delivery_status='SENT'").fetchall()
proven = []
for (k,) in market_keys:
    if k and '11273' not in k and '11274' not in k:
        r = ai.market_profitability(k)
        if r.get('verdict') == 'PROVEN':
            proven.append((k, r.get('bets'), r.get('roi_pct')))

print(f"Marchés PROVEN: {len(proven)}")
for k, b, roi in proven:
    print(f"  {k}: bets={b}, roi={roi:.1f}%")

print("\n=== NEUTRAL ===")
neutral = []
for (k,) in market_keys:
    if k and '11273' not in k and '11274' not in k:
        r = ai.market_profitability(k)
        if r.get('verdict') == 'NEUTRAL':
            neutral.append((k, r.get('bets'), r.get('roi_pct')))
print(f"Marchés NEUTRAL: {len(neutral)}")
for k, b, roi in neutral:
    roi_str = f"{roi:.1f}%" if roi is not None else "None"
    print(f"  {k}: bets={b}, roi={roi_str}")
