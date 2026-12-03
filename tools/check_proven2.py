"""Vérifie quels marchés sont PROVEN dans la base."""
import sys
sys.path.insert(0, '.')
from my_ai_brain import TerminatAI

ai = TerminatAI()
# Lire les stats de marchés
market_stats = ai._read_regulation_markets()
print(f"=== Marchés en base: {len(market_stats)} ===")
for key, m in list(market_stats.items())[:20]:
    s = m.get('overall', {})
    roi = s.get('roi_pct')
    if roi is not None:
        print(f"  {key}: bets={s.get('bets',0)}, roi={roi:.1f}%")
    else:
        print(f"  {key}: bets={s.get('bets',0)}, roi=None")

print(f"\n=== Profitabilité (PROVEN/AVOID) ===")
prof = ai._build_market_profitability(market_stats)
proven = {k: v for k, v in prof.items() if v['verdict'] == 'PROVEN'}
avoid = {k: v for k, v in prof.items() if v['verdict'] == 'AVOID'}
neutral = {k: v for k, v in prof.items() if v['verdict'] == 'NEUTRAL'}
print(f"PROVEN: {len(proven)}, AVOID: {len(avoid)}, NEUTRAL: {len(neutral)}")
for k, v in proven.items():
    print(f"  PROVEN: {k} | bets={v['bets']} roi={v['roi_pct']:.1f}%")
