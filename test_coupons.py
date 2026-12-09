import unittest

from coupons import construire, depuis_historique


class CouponTests(unittest.TestCase):
    def test_builds_safe_equilibrated_and_value_coupons(self):
        preds = [
            {
                "titre": "A vs B",
                "sport": "football",
                "probas": {"A": 0.80, "Nul": 0.12, "B": 0.08},
                "cotes": {"A": 1.40, "Nul": 6.0, "B": 8.0},
                "fiable": True,
                "value_bet": "B",
            },
            {
                "titre": "C vs D",
                "sport": "football",
                "probas": {"C": 0.65, "Nul": 0.20, "D": 0.15},
                "cotes": {"C": 1.70},
                "fiable": True,
                "value_bet": None,
            },
        ]
        coupons = construire(preds)
        names = [coupon["nom"] for coupon in coupons]
        self.assertIn("Coupon SÛR", names)

    def test_history_rows_keep_only_pending_active_predictions(self):
        rows = [
            {
                "prediction_status": "PENDING",
                "effective_status": "LIVE",
                "confidence_pct": 72,
                "sport_name": "Football",
                "team1": "A",
                "team2": "B",
                "market_label": "Moins de 2.5 buts",
                "odds": 1.80,
            },
            {
                "prediction_status": "WON",
                "effective_status": "FINISHED",
                "confidence_pct": 90,
            },
        ]
        preds = depuis_historique(rows)
        self.assertEqual(len(preds), 1)
        self.assertEqual(preds[0]["sport"], "football")
        self.assertEqual(preds[0]["probas"]["Moins de 2.5 buts"], 0.72)
