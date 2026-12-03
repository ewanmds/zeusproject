"""A leg that lost beyond the fee floor must not be re-entered immediately."""
import time
import unittest
from unittest.mock import Mock

from zeus.outcome_rotation import OutcomeRotation


def group(**config):
    return {"config": dict(config), "accounted": set(), "cooldown": {},
            "pnl_carry": 0.0, "volume_carry": 0.0}


class LossCooldownTests(unittest.TestCase):
    def setUp(self):
        self.bot = OutcomeRotation(Mock())

    def test_losing_leg_cools_the_market_down(self):
        g = group(auto_market_loss_per_m=500, auto_market_loss_cooldown_sec=2700)
        leg = {"market": "#101", "volume_usd": 500.0, "net_pnl": -2.5}
        self.bot._account_leg(g, "sid-1", leg)
        self.assertGreater(g["cooldown"]["#101"], time.time() + 2500)
        self.assertEqual(g["market_results"]["#101"]["last_cost_per_m"], 5000.0)

    def test_profitable_leg_keeps_the_base_cooldown(self):
        g = group()
        leg = {"market": "#102", "volume_usd": 5000.0, "net_pnl": 2.0}
        self.bot._account_leg(g, "sid-2", leg)
        self.assertNotIn("#102", g["cooldown"])

    def test_a_leg_is_accounted_only_once(self):
        g = group()
        leg = {"market": "#103", "volume_usd": 100.0, "net_pnl": -5.0}
        self.bot._account_leg(g, "sid-3", leg)
        first = g["cooldown"]["#103"]
        self.bot._account_leg(g, "sid-3", leg)
        self.assertEqual(g["cooldown"]["#103"], first)
        self.assertEqual(g["volume_carry"], 100.0)


if __name__ == "__main__":
    unittest.main()
