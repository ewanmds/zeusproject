"""Offline order-book scenarios for Outcome Boosted."""
from collections import deque
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_outcome_maker_exit import make_bot, MarketState, MarketSpec
from zeus.outcome_boosted import estimated_cost, rank_markets, entry_allowed
from zeus.outcome_rotation import OutcomeRotation
from zeus.safety import SafetyLatch


class BoostedTests(unittest.TestCase):
    def test_round_trip_notional_and_buffer(self):
        self.assertEqual(estimated_cost(-1), 100)
        self.assertEqual(estimated_cost(-6.6), 380)
        self.assertIsNone(estimated_cost(float("nan")))
        # Target 170 $/M keeps a touch spread from about 5.3 bps upward.
        self.assertFalse(entry_allowed(.5, .50024, 7.68))
        self.assertTrue(entry_allowed(.5, .50028, 7.68))
        self.assertFalse(entry_allowed(.5, .50035, None))

    def test_estimated_turnover_beats_raw_volume_with_long_queue(self):
        base = dict(bid=.5, ask=.5004, bid_queue_tokens=100, ask_queue_tokens=100,
                    buy_flow_tokens_min=1000, sell_flow_into_bid_tokens_min=1000,
                    volume_usd_1m=500, net_touch_edge_bps=.3, auto_eligible=True)
        rows = [dict(base, market="#1", volume_usd_1m=5000, ask_queue_tokens=9000),
                dict(base, market="#2"), dict(base, market="#3", net_touch_edge_bps=-6.6),
                dict(base, market="#4", buy_flow_tokens_min=0),
                dict(base, market="#5", net_touch_edge_bps=None)]
        eligible = rank_markets(rows, 50)
        self.assertEqual([r["market"] for r in eligible], ["#2", "#1"])
        self.assertEqual(eligible[0]["boosted_usd_min"], 250)
        observed = rank_markets(rows, 50, observed=True)
        self.assertEqual(len(observed), 5)
        self.assertEqual(sum(r["auto_eligible"] for r in observed), 2)
        self.assertTrue(all(r["auto_eligible"] for r in rows))

    def test_narrowing_book_pulls_bid_and_keeps_inventory_sale(self):
        st = MarketState(MarketSpec("#101", 0, balance_coin="+101"), position=40, available_position=40)
        bot = make_bot(boosted=True, boosted_fee_bps=7.68)
        st.update_bbo(.5, .5004)
        self.assertIn(True, bot.bilateral_requests(st))
        st.update_bbo(.5, .5001)
        plan = bot.bilateral_requests(st)
        self.assertNotIn(True, plan)
        self.assertEqual(plan[False]["order_type"]["limit"]["tif"], "Alo")
        self.assertIn(True, make_bot().bilateral_requests(st))
        st.bid_oid, st.quoted_bid = 9, .5
        bot.running, bot.safety = True, SafetyLatch(strict_maker_spot=True)
        bot.cancel_bilateral_side = Mock()
        bot.place_bilateral(st)
        bot.cancel_bilateral_side.assert_called_once_with(st, True, "boosted entry paused")

    def test_fee_change_blocks_entry_without_blocking_exit(self):
        bot = make_bot(boosted=True, boosted_scales=[1, 1], boosted_fee_bps=7.68)
        st = MarketState(MarketSpec("#101", 0, balance_coin="+101"))
        st.update_bbo(.5, .5004)
        with patch("zeus.outcome_costs.maker_profile", side_effect=[.000384, .0006, None]):
            self.assertIsNone(bot.risk_block_reason(st, closing_inventory=False))
            for _ in range(2):
                self.assertIn("Boosted", bot.risk_block_reason(st, closing_inventory=False))
            self.assertIsNone(bot.risk_block_reason(st, closing_inventory=True))


class BoostedRotationTests(unittest.TestCase):
    """A boosted leg leaves a market that no longer meets the cost target."""

    def fixture(self, folder):
        now = time.time()
        row = dict(session_id="one", market="#101", running=False, phase="failed",
                   cleanup_confirmed=True, stale=False, position_known=True,
                   position_usd=0.0, available_position=0.0, volume_usd=120, fills=5,
                   execution_state="Bid working", last_fill_at=now-100)
        owner = SimpleNamespace(procs={"one": {"stop_file": str(Path(folder)/"stop")}},
                                status=Mock(return_value={"bots": [row]}), start=Mock(),
                                held_outcome_markets=Mock(return_value=set()))
        rotation = OutcomeRotation(owner)
        with patch.object(rotation, "_loop"):
            rotation.register({"session_id": "one"}, dict(
                selection_mode="auto", boosted=True, auto_rotate=True, outcome_side="no",
                order_size_usd=70, auto_max_spread_bps=10, auto_rotation_after_sec=60),
                group_id="group")
        group = rotation.groups["group"]
        group["started"] = now-300
        group["samples"] = deque([(now-65, 120)])
        return rotation, owner, row, now

    @staticmethod
    def candidate(market, volume, ask_queue=100, edge=.3):
        return dict(market=market, bid=.5, ask=.5004, bid_queue_tokens=100,
                    ask_queue_tokens=ask_queue, buy_flow_tokens_min=1000,
                    sell_flow_into_bid_tokens_min=1000, volume_usd_1m=volume,
                    net_touch_edge_bps=edge, auto_eligible=True, rank=1)

    def test_rotation_prefers_the_faster_cycle_over_raw_volume(self):
        with tempfile.TemporaryDirectory() as folder:
            rotation, owner, row, now = self.fixture(folder)
            scan = dict(ready=True, updated_at=now, candidates=[
                self.candidate("#111", 5000, ask_queue=9000), self.candidate("#112", 500)])
            with patch("zeus.outcome_flow.scanner.snapshot", return_value=scan):
                rotation.tick(now=now)
            owner.start.assert_called_once()
            self.assertEqual(owner.start.call_args.args[0].market, "#112")
            self.assertTrue(owner.start.call_args.args[0].boosted)
            self.assertEqual(rotation.groups["group"]["state"], "observing")
            rotation.close()

    def test_rotation_waits_rather_than_quoting_above_the_cost_target(self):
        with tempfile.TemporaryDirectory() as folder:
            rotation, owner, row, now = self.fixture(folder)
            scan = dict(ready=True, updated_at=now, candidates=[
                self.candidate("#111", 5000, edge=-6.6)])
            with patch("zeus.outcome_flow.scanner.snapshot", return_value=scan):
                rotation.tick(now=now)
            owner.start.assert_not_called()
            group = rotation.groups["group"]
            self.assertEqual(group["state"], "draining")
            self.assertIn("170 $/M", group["reason"])
            self.assertFalse(group["cancelled"])
            rotation.close()
