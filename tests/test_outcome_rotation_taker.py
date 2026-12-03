"""Bounded taker assist for a stalled automatic rotation. No exchange I/O."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_outcome_maker_exit import make_bot
from zeus.bots.outcome_worker import build_config
from zeus.bots.worldcup import MarketSpec, MarketState
from zeus.safety import SafetyLatch, SubmissionSkipped


class RotationTakerExitTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.drain = Path(self.folder.name) / "drain.json"
        self.rotation_intent()
        self.exchange = Mock()
        self.exchange.order = Mock(return_value={
            "status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": "40.0", "avgPx": "0.5", "oid": 99}}]}}})
        self.bot = make_bot()
        self.bot.cfg.rotation_file = str(self.drain)
        # Keep the fast-taker unit cases explicit; production also starts at 12 s.
        self.bot.cfg.rotation_taker_after_sec = 12.0
        self.bot.cfg.rotation_taker_force_after_sec = 120.0
        self.bot.running = True
        self.bot.safety = SafetyLatch(strict_maker_spot=True,
                                       opening_allowed=lambda: False)
        self.bot.safety.phase = "running"
        self.bot.exchange = self.bot.safety.wrap(self.exchange)
        self.bot.sync_account = Mock(return_value=True)

    def rotation_intent(self):
        self.drain.write_text(json.dumps({
            "requested_at": time.time(), "reason": "low executed $/min",
            "next_market": "#202"}), encoding="utf-8")

    def state(self, position=40, bid=.5, ask=.50001, drain_age=20.0):
        st = MarketState(MarketSpec("#101", 0, balance_coin="+101"),
                         position=position, available_position=position)
        st.update_bbo(bid, ask)
        st.book_bids = [(bid, position + 100.0)]
        st.book_depth_ts = time.time()
        st.drain_started_at = time.time() - drain_age
        return st

    def test_maker_exit_keeps_priority_before_the_delay(self):
        st = self.state(drain_age=5.0)
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()

    def test_wide_spread_never_crosses(self):
        st = self.state(bid=.50, ask=.52, drain_age=20.0)
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("spread", st.last_action)

    def test_two_ticks_are_already_wider_than_the_displayed_limit(self):
        st = self.state(bid=.50, ask=.50002, drain_age=20.0)
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("spread", st.last_action)

    def test_tight_spread_after_the_delay_sells_the_whole_inventory_at_the_bid(self):
        st = self.state()
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        order = self.exchange.order.call_args.kwargs
        self.assertFalse(order["is_buy"])
        self.assertEqual(order["sz"], 40.0)
        self.assertEqual(order["order_type"], {"limit": {"tif": "Ioc"}})
        self.assertEqual(order["limit_px"], .5)
        self.assertTrue(self.bot.safety.rotation_taker_close_requested)
        self.assertEqual(st.position, 0)
        self.bot.sync_account.assert_called_once_with(force=True)

    def test_resting_quotes_are_pulled_before_the_ioc(self):
        st = self.state()
        st.ask_oid = 7
        self.bot.cancel_all = Mock()
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.bot.cancel_all.assert_called_once_with("rotation taker", ["#101"])
        self.exchange.order.assert_not_called()

    def test_confirmed_cancel_sells_immediately(self):
        st = self.state()
        st.ask_oid = 7

        def cancel(*_args):
            st.ask_oid = None
            st.bid_oid = None

        self.bot.cancel_all = Mock(side_effect=cancel)
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.bot.cancel_all.assert_called_once()
        self.exchange.order.assert_called_once()
        self.assertEqual(self.exchange.order.call_args.kwargs["sz"], 40.0)

    def test_exit_started_keeps_forced_exit_age(self):
        st = self.state(bid=.50, ask=.50001, drain_age=0.0)
        st.drain_started_at = time.time()
        self.bot.exit_started = time.time() - 200
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.assertEqual(self.exchange.order.call_args.kwargs["limit_px"], .5)
        self.assertIn("forced", st.last_action)

    def test_thin_bid_depth_keeps_the_exit_ask(self):
        st = self.state()
        st.book_bids = [(.5, 5.0)]
        st.book_depth_ts = time.time()
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("depth", st.last_action)

    def test_taker_cancel_has_a_retry_cooldown(self):
        st = self.state()
        st.ask_oid = 7
        self.bot.cancel_all = Mock()
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.bot.cancel_all.assert_called_once()
        st.ask_oid = 8  # the maker re-placed the exit ask
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.bot.cancel_all.assert_called_once()
        self.assertIn("cooldown", st.last_action)

    def test_session_target_exit_stays_maker_only(self):
        self.drain.write_text(json.dumps({
            "requested_at": time.time(), "reason": "Session duration reached",
            "session_finished": True}), encoding="utf-8")
        st = self.state()
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()

    def test_unsellable_residual_is_topped_up_instead_of_rotated(self):
        st = self.state(position=5)
        st.book_asks = [(.50001, 100.0)]
        st.book_depth_ts = time.time()
        self.exchange.order.return_value = {
            "status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": "20.0", "avgPx": "0.50001", "oid": 98}}]}}}
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        order = self.exchange.order.call_args.kwargs
        self.assertTrue(order["is_buy"])
        self.assertEqual(order["sz"], 20.0)
        self.assertEqual(order["order_type"], {"limit": {"tif": "Ioc"}})
        self.assertTrue(self.bot.safety.rotation_topup_requested)
        self.assertEqual(st.position, 25.0)
        self.assertIn("topping up", st.last_action)

    def test_dust_is_topped_up_even_across_a_wide_spread(self):
        st = self.state(position=5, bid=.5, ask=.52)
        st.book_asks = [(.52, 100.0)]
        st.book_depth_ts = time.time()
        self.exchange.order.return_value = {
            "status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": "20.0", "avgPx": "0.52", "oid": 97}}]}}}
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        order = self.exchange.order.call_args.kwargs
        self.assertTrue(order["is_buy"])
        self.assertGreaterEqual(order["limit_px"], .52)
        self.assertEqual(st.position, 25.0)

    def test_residual_below_the_minimum_reports_residue_not_a_sale(self):
        st = self.state(position=6)
        state, reason = self.bot.execution_status(st)
        self.assertEqual(state, "Residual dust")
        self.assertIn("aucun ordre possible", reason)

    def test_a_full_lot_still_reports_the_drain(self):
        st = self.state(position=40)
        self.assertEqual(self.bot.execution_status(st)[0], "Draining inventory")

    def test_topup_then_the_next_pass_sells_the_whole_lot(self):
        st = self.state(position=5)
        st.book_asks = [(.50001, 100.0)]
        st.book_depth_ts = time.time()
        self.exchange.order.return_value = {
            "status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": "20.0", "avgPx": "0.50001", "oid": 98}}]}}}
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        st.reconcile_required = False
        st.pending_until = 0.0
        st.book_bids = [(.5, 100.0)]
        st.book_depth_ts = time.time()
        self.exchange.order.return_value = {
            "status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": "25.0", "avgPx": "0.5", "oid": 99}}]}}}
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        order = self.exchange.order.call_args.kwargs
        self.assertFalse(order["is_buy"])
        self.assertEqual(order["sz"], 25.0)
        self.assertEqual(st.position, 0)

    def test_topup_waits_for_ask_depth(self):
        st = self.state(position=5)
        st.book_asks = [(.50001, 5.0)]
        st.book_depth_ts = time.time()
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("depth", st.last_action)

    def test_topup_does_not_repeat_while_the_fill_is_settling(self):
        st = self.state(position=5)
        st.book_asks = [(.50001, 100.0)]
        st.book_depth_ts = time.time()
        self.exchange.order.return_value = {
            "status": "ok", "response": {"data": {"statuses": [
                {"filled": {"totalSz": "20.0", "avgPx": "0.50001", "oid": 98}}]}}}
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        st.position = 5  # a lagging REST snapshot
        st.reconcile_required = False
        st.pending_until = 0.0
        self.exchange.order.reset_mock()
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("settling", st.last_action)

    def test_topup_is_bounded(self):
        st = self.state(position=5)
        st.book_asks = [(.50001, 100.0)]
        st.book_depth_ts = time.time()
        st.rotation_topup_attempts = 3
        st.rotation_topup_cooldown_at = time.time() + 60
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("limit reached", st.last_action)

    def test_manual_stop_never_buys_a_topup(self):
        st = self.state(position=5)
        st.book_asks = [(.50001, 100.0)]
        st.book_depth_ts = time.time()
        self.bot.safety.manual_stop_requested = True
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()

    def test_stale_book_blocks_a_taker_decision(self):
        st = self.state()
        st.book_received_at = time.time() - 10
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("fresh book", st.last_action)

    def test_normal_taker_still_rejects_the_same_wider_spread(self):
        st = self.state(bid=.50, ask=.501, drain_age=20.0)
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("spread", st.last_action)

    def test_forced_taker_never_crosses_a_wider_spread(self):
        st = self.state(bid=.50, ask=.501, drain_age=400.0)
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("spread", st.last_action)

    def test_hard_timeout_sells_even_with_a_wide_spread(self):
        st = self.state(bid=.50, ask=.52, drain_age=700.0)
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        order = self.exchange.order.call_args.kwargs
        self.assertFalse(order["is_buy"])
        self.assertEqual(order["sz"], 40.0)
        self.assertEqual(order["limit_px"], .49875)
        self.assertIn("hard timeout", st.last_action)

    def test_hard_timeout_accepts_partial_bid_depth(self):
        st = self.state(bid=.50, ask=.52, drain_age=700.0)
        st.book_bids = [(.50, 5.0)]
        st.book_depth_ts = time.time()
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.assertEqual(self.exchange.order.call_args.kwargs["sz"], 40.0)

    def test_hard_timeout_is_not_used_before_ten_minutes(self):
        st = self.state(bid=.50, ask=.52, drain_age=599.0)
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()
        self.assertIn("spread", st.last_action)

    def test_inventory_stop_never_crosses_the_spread(self):
        self.drain.write_text(json.dumps({
            "requested_at": time.time() - 20,
            "reason": "inventory stop 250bps >= 200bps"}), encoding="utf-8")
        st = self.state(bid=.50, ask=.52, drain_age=20.0)
        st.avg_entry_px = .55
        self.bot.exit_reason = "inventory stop 250bps >= 200bps"
        self.bot.exit_started = time.time() - 20
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()

    def test_inventory_stop_stays_maker_only_after_ten_minutes(self):
        self.drain.write_text(json.dumps({
            "requested_at": time.time() - 900,
            "reason": "inventory stop 250bps >= 200bps"}), encoding="utf-8")
        st = self.state(bid=.50, ask=.52, drain_age=900.0)
        st.avg_entry_px = .55
        self.bot.exit_reason = "inventory stop 250bps >= 200bps"
        self.bot.exit_started = time.time() - 900
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.exchange.order.assert_not_called()

    def test_forced_taker_can_use_the_whole_bid_depth(self):
        st = self.state(bid=.50, ask=.50001, drain_age=400.0)
        st.book_bids = [(.50, 5.0), (.5, 40.0)]
        st.book_depth_ts = time.time()
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.assertEqual(self.exchange.order.call_args.kwargs["limit_px"], .5)

    def test_restart_preserves_old_drain_age_for_the_forced_exit(self):
        self.drain.write_text(json.dumps({
            "requested_at": time.time() - 400,
            "reason": "low executed $/min",
            "next_market": "#202"}), encoding="utf-8")
        st = self.state(bid=.50, ask=.50001, drain_age=0.0)
        st.drain_started_at = 0.0
        self.assertTrue(self.bot.maybe_rotation_taker_exit(st))
        self.assertEqual(self.exchange.order.call_args.kwargs["limit_px"], .5)
        self.assertIn("forced", st.last_action)

    def test_flat_fill_is_reconciled_immediately(self):
        st = self.state(position=0)
        st.reconcile_required = True
        self.assertFalse(self.bot.maybe_rotation_taker_exit(st))
        self.bot.sync_account.assert_called_once_with(force=True)


class RotationTakerSafetyGateTests(unittest.TestCase):
    def test_ioc_sell_requires_both_the_rotation_flag_and_scope(self):
        gate = SafetyLatch(strict_maker_spot=True)
        gate.phase = "running"
        sell = dict(is_buy=False, order_type={"limit": {"tif": "Ioc"}},
                    reduce_only=False)
        with self.assertRaises(SubmissionSkipped):
            gate.assert_allowed_action("order", kwargs=sell)
        gate.rotation_taker_close_requested = True
        with self.assertRaises(SubmissionSkipped):
            gate.assert_allowed_action("order", kwargs=sell)
        with gate.rotation_close_scope():
            gate.assert_allowed_action("order", kwargs=sell)
            for blocked in ({**sell, "is_buy": True},
                            {**sell, "order_type": {"limit": {"tif": "Gtc"}}}):
                with self.assertRaises(SubmissionSkipped):
                    gate.assert_allowed_action("order", kwargs=blocked)

    def test_ioc_topup_requires_both_the_flag_and_scope(self):
        gate = SafetyLatch(strict_maker_spot=True)
        gate.phase = "running"
        gate.opening_allowed = lambda: False  # an automatic rotation is draining
        buy = dict(is_buy=True, order_type={"limit": {"tif": "Ioc"}},
                   reduce_only=False)
        with self.assertRaises(SubmissionSkipped):
            gate.assert_allowed_action("order", kwargs=buy)
        gate.rotation_topup_requested = True
        with self.assertRaises(SubmissionSkipped):
            gate.assert_allowed_action("order", kwargs=buy)
        with gate.rotation_topup_scope():
            gate.assert_allowed_action("order", kwargs=buy)
            for blocked in ({**buy, "is_buy": False},
                            {**buy, "order_type": {"limit": {"tif": "Alo"}}}):
                with self.assertRaises(SubmissionSkipped):
                    gate.assert_allowed_action("order", kwargs=blocked)

    def test_ioc_miss_is_a_no_fill_not_a_paused_session(self):
        gate = SafetyLatch(strict_maker_spot=True)
        gate.rotation_taker_close_requested = True
        exchange = SimpleNamespace(order=Mock(return_value={
            "status": "ok", "response": {"data": {"statuses": [
                {"error": "Order could not immediately match against any resting orders. asset=1"}
            ]}}}))
        missed = []
        wrapped = gate.wrap(exchange, reconcile_ioc_miss=lambda reqs: missed.append(reqs))
        with gate.rotation_close_scope():
            wrapped.order(coin="#101", is_buy=False, sz=40, limit_px=.49975,
                          order_type={"limit": {"tif": "Ioc"}}, reduce_only=False)
        self.assertEqual(exchange.order.call_count, 1)
        self.assertEqual(len(missed), 1)
        self.assertFalse(gate.pending_cloids)


class RotationTakerConfigTests(unittest.TestCase):
    def test_defaults_and_bounded_overrides(self):
        cfg = build_config({"market": "#101", "order_size_usd": 15,
                            "max_position_usd": 200}, None)
        self.assertEqual(cfg.rotation_taker_after_sec, 600.0)
        self.assertEqual(cfg.rotation_taker_max_spread_bps, 0.3)
        self.assertEqual(cfg.rotation_taker_slippage_bps, 0.0)
        self.assertEqual(cfg.rotation_taker_force_after_sec, 600.0)
        self.assertEqual(cfg.rotation_taker_force_max_spread_bps, 0.3)
        self.assertEqual(cfg.rotation_taker_force_slippage_bps, 0.0)
        self.assertEqual(cfg.rotation_taker_hard_after_sec, 600.0)
        self.assertEqual(cfg.rotation_taker_hard_slippage_bps, 25.0)
        self.assertEqual(cfg.max_dust_positions, 6)
        self.assertEqual(cfg.max_dust_usd, 50.0)
        cfg = build_config({"market": "#101", "order_size_usd": 15,
                            "max_position_usd": 200,
                            "rotation_taker_after_sec": 1,
                            "rotation_taker_max_spread_bps": 500,
                            "rotation_taker_force_after_sec": 1,
                            "rotation_taker_force_max_spread_bps": 500,
                            "rotation_taker_force_slippage_bps": 500,
                            "rotation_taker_hard_after_sec": 1,
                            "rotation_taker_hard_slippage_bps": 500}, None)
        self.assertEqual(cfg.rotation_taker_after_sec, 3.0)
        self.assertEqual(cfg.rotation_taker_max_spread_bps, 100.0)
        self.assertEqual(cfg.rotation_taker_force_after_sec, 60.0)
        self.assertEqual(cfg.rotation_taker_force_max_spread_bps, 1.0)
        self.assertEqual(cfg.rotation_taker_force_slippage_bps, 5.0)
        self.assertEqual(cfg.rotation_taker_hard_after_sec, 60.0)
        self.assertEqual(cfg.rotation_taker_hard_slippage_bps, 100.0)
        with patch.dict(os.environ, {"OUTCOME_ROTATION_TAKER_AFTER_SEC": "8"}):
            cfg = build_config({"market": "#101", "order_size_usd": 15,
                                "max_position_usd": 200}, None)
        self.assertEqual(cfg.rotation_taker_after_sec, 8.0)


if __name__ == "__main__":
    unittest.main()
